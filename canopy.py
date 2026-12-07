"""Split-mode source manifest, bounded spatial processing and companion export."""

from contextlib import closing
import json
import math
from pathlib import Path
import tempfile
import zipfile

import numpy as np

import canopy_mesh
import source_prep
import terrain_core as core

BLOCK = 100  # meters in projected XY. Neighbor halo covers both inference tests.
HALO = 4
RECORD = np.dtype([("xyz", "<f8", 3), ("llh", "<f8", 3), ("cls", "u1"), ("multi", "?")])


def dependencies():
    try:
        import laspy
        from scipy.spatial import cKDTree  # noqa: F401 - load native library before opening SQLite
    except ImportError as exc:
        raise RuntimeError("Split mode needs laspy[lazrs] and SciPy. See README.md.") from exc
    if not laspy.LazBackend.detect_available():
        raise RuntimeError("Install laspy[lazrs] from requirements-split.txt for split mode")


def companion(output):
    return output.with_suffix(".3tz")


def check_raw(info):
    path = Path(info["path"])
    st = path.stat()
    if st.st_size != info["size"] or st.st_mtime_ns != info["mtime"]:
        raise ValueError(f"Frozen cloud changed: {path}. Restore it before resuming.")


def plan(sources, args):
    files = {}
    upper = 0
    for s in sources:
        if s.path not in args.cloud_paths:
            continue
        info = json.loads((s.path.parent / "cloud.json").read_text())
        check_raw(info)
        bins = info["classes"]
        labeled = sum(bins.get(i, 0) for i in ("3", "4", "5"))
        infer = args.vegetation == "infer" or (args.vegetation == "auto" and not labeled)
        info["infer"] = infer
        files[str(s.path)] = info
        upper += labeled + (bins.get("1", 0) if infer else 0)
        print(
            f"{s.path.stem}: class 6 buildings {bins.get('6', 0):,}, vegetation labels {labeled:,}, "
            f"class 1 inference {'ON' if infer else 'off'}.",
            flush=True,
        )
        if not bins.get("6"):
            print("WARNING: No classified roofs in this source. Buildings are not inferred.", flush=True)
    if not files or len(files) == len(sources):
        raise ValueError("Split crop needs both a cloud and overlapping ground coverage.")
    print(
        f"Companion {companion(args.output)}: up to {upper:,} candidate returns before crop/filter "
        f"({168 * upper / 2**20:,.1f} MiB geometry, plus archive overhead). No thinning.",
        flush=True,
    )
    return dict(
        files=files,
        radius=args.canopy_radius,
        max_height=args.canopy_max_height,
        vegetation=args.vegetation,
    )


def inside(llh, bbox, margin=0):
    w, s, e, n = bbox
    lon, lat = llh[:, 0], llh[:, 1]
    dy = margin / 110000
    dx = dy / max(1e-9, math.cos(math.radians(max(abs(n), abs(s)) + dy)))
    return (lon >= w - dx) & (lon <= e + dx) & (lat >= s - dy) & (lat <= n + dy)


def partition(folder, info, source, op, bbox):
    """Stream LAS chunks into spatial buckets, retaining neighbors across chunk boundaries."""
    import laspy

    buckets = {}
    codes = [1, 3, 4, 5, 6, 17] if info["infer"] else [3, 4, 5]
    unit = source.crs.axis_info[0].unit_conversion_factor
    scanned = 0
    try:
        with laspy.open(info["path"]) as reader:
            for chunk in reader.chunk_iterator(200000):
                cls = np.asarray(chunk.classification)
                keep = np.isin(cls, codes) & (np.asarray(chunk.withheld) == 0)
                count = np.count_nonzero(keep)
                if not count:
                    continue
                scanned += count
                x, y, z = (np.asarray(v)[keep] for v in (chunk.x, chunk.y, chunk.z))
                z *= info["z_scale"]
                llh = np.column_stack(core.transform_arrays(op, x, y, z))
                nearby = inside(llh, bbox, HALO * 2)
                if not nearby.any():
                    continue
                rows = np.empty(np.count_nonzero(nearby), dtype=RECORD)
                rows["llh"] = llh[nearby]
                rows["xyz"] = np.column_stack((x[nearby] * unit, y[nearby] * unit, z[nearby]))
                rows["cls"] = cls[keep][nearby]
                rows["multi"] = np.asarray(chunk.number_of_returns)[keep][nearby] >= 2
                ix, iy = np.floor(rows["xyz"][:, :2] / BLOCK).astype(np.int64).T
                order = np.lexsort((iy, ix))
                breaks = np.flatnonzero(np.diff(ix[order]) | np.diff(iy[order])) + 1
                for group in np.split(order, breaks):
                    k = int(ix[group[0]]), int(iy[group[0]])
                    dest = buckets.setdefault(k, folder / f"{k[0]}_{k[1]}.bin")
                    with dest.open("ab") as out:
                        rows[group].tofile(out)
    except laspy.errors.LaspyException as exc:
        raise RuntimeError(f"LAS decoding failed for {info['path']}: {exc}") from exc
    expected = sum(info["classes"].get(str(i), 0) for i in codes)
    if scanned != expected:
        raise ValueError(f"LAS reader counts differ from PDAL ({scanned} versus {expected}). Check source.")
    return buckets


def neighbors(buckets, key, infer):
    x, y = key
    parts = [np.fromfile(buckets[key], dtype=RECORD)]
    owned = len(parts[0])
    if infer:
        for i in range(x - 1, x + 2):
            for j in range(y - 1, y + 2):
                path = buckets.get((i, j))
                if (i, j) == key or not path:
                    continue
                data = np.memmap(path, dtype=RECORD, mode="r")
                a, b = data["xyz"][:, 0], data["xyz"][:, 1]
                near = (
                    (a >= x * BLOCK - HALO)
                    & (a <= (x + 1) * BLOCK + HALO)
                    & (b >= y * BLOCK - HALO)
                    & (b <= (y + 1) * BLOCK + HALO)
                )
                parts.append(data[near])
    return np.concatenate(parts), owned


def ground_heights(llh, index, cache, operations, scale):
    lo, hi = llh.min(axis=0), llh.max(axis=0)
    result = np.full(len(llh), np.nan)
    for source in index.candidates((lo[0] - 1e-10, lo[1] - 1e-10, hi[0] + 1e-10, hi[1] + 1e-10)):
        use = ~np.isfinite(result) & inside(llh, source.bounds)
        if use.any():
            result[use], _ = core.sample_hae(
                cache.get(source),
                operations[source.crs.to_wkt()],
                llh[use, 0],
                llh[use, 1],
                scale,
                edge_extend=True,
            )
    return result


def select(rows, owned, bbox, infer, ground, ceiling):
    """Always preserve labeled vegetation. Never manufacture or average positions."""
    from scipy.spatial import cKDTree

    cls, xyz, llh = rows["cls"], rows["xyz"], rows["llh"]
    emit = inside(llh, bbox) & (np.arange(len(rows)) < owned)
    keep = np.isin(cls, [3, 4, 5]) & emit
    labeled = np.count_nonzero(keep)
    missing = 0
    if infer and np.any((cls == 1) & emit):
        candidates = np.flatnonzero(cls == 1)
        height = llh[candidates, 2] - ground(llh[candidates])
        missing = np.count_nonzero(~np.isfinite(height) & emit[candidates])
        eligible = np.isfinite(height) & (height > 1.5)
        if ceiling is not None:
            eligible &= height <= ceiling
        structures = np.isin(cls, [6, 17])
        if structures.any():
            distance, _ = cKDTree(xyz[structures]).query(xyz[candidates], distance_upper_bound=1.2)
            eligible &= distance >= 1.2
        candidates = candidates[eligible]
        seeds = candidates[rows["multi"][candidates]]
        targets = candidates[emit[candidates]]
        if len(seeds) >= 3 and len(targets):
            support = cKDTree(xyz[seeds]).query_ball_point(xyz[targets], 2.5, return_length=True)
            keep[targets[support >= 3]] = True
    return llh[keep], labeled, missing


def chunks(config, sources, operations, index, cache):
    settings = config["split"]

    def ground(llh):
        return ground_heights(llh, index, cache, operations, core.HEIGHT_SCALES[config["height_units"]])

    for source in sources:
        info = settings["files"].get(str(source.path))
        if not info:
            continue
        check_raw(info)
        print("Reading vegetation from", info["path"], flush=True)
        with tempfile.TemporaryDirectory(prefix="dem2tak-points-") as tmp:
            buckets = partition(Path(tmp), info, source, operations[source.crs.to_wkt()], config["bbox"])
            total = labeled = missing = 0
            for i, key in enumerate(sorted(buckets), 1):
                rows, owned = neighbors(buckets, key, info["infer"])
                points, n, m = select(
                    rows, owned, config["bbox"], info["infer"], ground, settings["max_height"]
                )
                total += len(points)
                labeled += n
                missing += m
                if len(points):
                    yield points
                if i % 50 == 0:
                    print(f"Canopy blocks {i:,}/{len(buckets):,}, {total:,} markers", flush=True)
            print(
                f"{source.path.stem}: {labeled:,} labeled, {total - labeled:,} inferred markers. "
                f"{missing:,} unclassified points lack a ground height.",
                flush=True,
            )
        check_raw(info)


def export(args, config, sources, operations, index, cache, verify):
    """Publish a complete companion only. A finished SQLite can retry the export."""
    dest = companion(args.output)
    signature = source_prep.key(config)
    with source_prep.exclusive(dest.with_suffix(".3tz.build")):
        if dest.exists():
            try:
                with zipfile.ZipFile(dest) as arc:
                    extras = json.loads(arc.read("tileset.json"))["extras"]
                    if extras["dem2tak"] == signature:
                        print(f"Matching canopy archive already exists: {dest}", flush=True)
                        return extras["markers"]
            except (zipfile.BadZipFile, ValueError, KeyError):
                pass
            raise ValueError(f"Refusing to replace unrelated canopy archive: {dest}")
        dependencies()
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            staged = Path(tmp) / "canopy.3tz"
            with closing(chunks(config, sources, operations, index, cache)) as points:
                count = canopy_mesh.write_archive(
                    staged, points, config["split"]["radius"], signature, args.canopy_limit
                )
            verify(config["sources"])
            for info in config["split"]["files"].values():
                check_raw(info)
            if not count:
                print("WARNING: No vegetation selected. Terrain is complete. No 3TZ written.", flush=True)
                return 0
            if dest.exists():
                raise ValueError(f"Companion appeared during export: {dest}")
            staged.rename(dest)
    print(f"{dest}: {count:,} opaque green markers, {dest.stat().st_size / 2**20:,.2f} MiB.", flush=True)
    return count
