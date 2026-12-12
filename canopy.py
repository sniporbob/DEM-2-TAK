"""Split-mode source manifest, bounded spatial processing and companion export."""

from collections import deque
from concurrent.futures import CancelledError
from contextlib import closing
from itertools import islice
import json
import math
from pathlib import Path
import shutil
import tempfile
import zipfile

import numpy as np

import canopy_mesh
import canopy_obj
import source_prep
import terrain_core as core

BLOCK = 100  # meters in projected XY. Neighbor halo covers both inference tests.
HALO = 4
RECORD = np.dtype([("xyz", "<f8", 3), ("llh", "<f8", 3), ("cls", "u1"), ("multi", "?")])


def output_format(args, settings):
    return args.canopy_format or settings.get("format", "3tz")


def companion(output, format_name="3tz"):
    if format_name == "obj":
        return output.with_name(f"{output.stem}_vegetation_obj")
    return output.with_suffix(".3tz")


def check_raw(info):
    inputs = [info]
    if "roof_indices" in info:
        inputs.append(info["roof_indices"])
    for item in inputs:
        path = Path(item["path"])
        st = path.stat()
        if st.st_size != item["size"] or st.st_mtime_ns != item["mtime"]:
            raise ValueError(f"Frozen cloud or roof index changed: {path}. Restore it before resuming.")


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
        inferred_roofs = info.get("roof_indices", {}).get("count", 0)
        roof_note = f" ({inferred_roofs:,} inferred)" if args.infer_roofs else ""
        print(
            f"{s.path.stem}: class 6 buildings {bins.get('6', 0):,}{roof_note}, vegetation labels {labeled:,}, "
            f"class 1 inference {'ON' if infer else 'off'}.",
            flush=True,
        )
        if not bins.get("6"):
            message = "No roof planes met the inference criteria." if args.infer_roofs else "Buildings are not inferred."
            print(f"WARNING: No classified roofs in this source. {message}", flush=True)
    if len(files) == len(sources):
        raise ValueError("Split crop needs class 2 ground or overlapping bare-earth DEM coverage.")
    format_name = output_format(args, {})
    estimate = f" ({168 * upper / 2**20:,.1f} MiB geometry, plus archive overhead)" if format_name == "3tz" else ""
    print(f"Companion {companion(args.output, format_name)}: up to {upper:,} candidate returns before crop/filter"
          f"{estimate}.", flush=True)
    settings = dict(
        files=files,
        radius=args.canopy_radius,
        max_height=args.canopy_max_height,
        vegetation=args.vegetation,
    )
    if args.infer_roofs:
        settings["infer_roofs"] = True
    if format_name == "obj":
        settings["format"] = format_name
    return settings


def inside(llh, bbox, margin=0):
    w, s, e, n = bbox
    lon, lat = llh[:, 0], llh[:, 1]
    dy = margin / 110000
    dx = dy / max(1e-9, math.cos(math.radians(max(abs(n), abs(s)) + dy)))
    return (lon >= w - dx) & (lon <= e + dx) & (lat >= s - dy) & (lat <= n + dy)


def bucket_path(folder, key):
    x, y = key
    return folder / f"{x}_{y}.bin"


def partition(folder, info, source, op, bbox, cancelled):
    """Stream LAS chunks into spatial buckets, retaining neighbors across chunk boundaries."""
    import laspy

    buckets = set()
    codes = [1, 3, 4, 5, 6, 17] if info["infer"] else [3, 4, 5]
    unit = source.crs.axis_info[0].unit_conversion_factor
    roof_indices = None
    if info["infer"] and "roof_indices" in info:
        roof_indices = np.load(info["roof_indices"]["path"], mmap_mode="r", allow_pickle=False)
    offset = 0
    scanned = 0
    try:
        with laspy.open(info["path"]) as reader:
            for chunk in reader.chunk_iterator(200000):
                if cancelled():
                    raise CancelledError("Canopy partition interrupted")
                cls = np.asarray(chunk.classification)
                if roof_indices is not None:
                    start, end = roof_indices.searchsorted((offset, offset + len(chunk)))
                    if start < end:
                        cls = cls.copy()
                        cls[roof_indices[start:end] - offset] = 6
                    offset += len(chunk)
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
                    buckets.add(k)
                    with bucket_path(folder, k).open("ab") as out:
                        rows[group].tofile(out)
    except laspy.errors.LaspyException as exc:
        raise RuntimeError(f"LAS decoding failed for {info['path']}: {exc}") from exc
    expected = sum(info["classes"].get(str(i), 0) for i in codes)
    if scanned != expected:
        raise ValueError(f"LAS reader counts differ from PDAL ({scanned} versus {expected}). Check source.")
    return sorted(buckets)


def neighbors(folder, key, infer):
    x, y = key
    parts = [np.fromfile(bucket_path(folder, key), dtype=RECORD)]
    owned = len(parts[0])
    if infer:
        for i in range(x - 1, x + 2):
            for j in range(y - 1, y + 2):
                path = bucket_path(folder, (i, j))
                if (i, j) == key or not path.is_file():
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


class Processor:
    """Canopy computation with raster handles and transforms owned by this process."""

    def __init__(self, config, index, cache, operations, cancelled=None):
        self.bbox = config["bbox"]
        self.settings = config["split"]
        self.scale = core.HEIGHT_SCALES[config["height_units"]]
        self.index, self.cache, self.operations = index, cache, operations
        self.cancelled = cancelled or (lambda: False)

    def partition_source(self, folder, source, info):
        if self.cancelled():
            raise CancelledError("Canopy partition interrupted")
        check_raw(info)
        folder.mkdir()
        print("Reading vegetation from", info["path"], flush=True)
        keys = partition(folder, info, source, self.operations[source.crs.to_wkt()], self.bbox, self.cancelled)
        check_raw(info)
        return keys

    def ground(self, llh):
        return ground_heights(llh, self.index, self.cache, self.operations, self.scale)

    def build_block(self, folder, key, infer, format_name):
        if self.cancelled():
            raise CancelledError("Canopy block interrupted")
        rows, owned = neighbors(folder, key, infer)
        points, labeled, missing = select(
            rows, owned, self.bbox, infer, self.ground, self.settings["max_height"]
        )
        payload = points if format_name == "obj" else list(
            canopy_mesh.models(points, self.settings["radius"], self.cancelled)
        )
        return len(points), labeled, missing, payload


def ordered_jobs(pool, work, jobs, limit):
    """Keep at most limit tasks queued and consume results in input order."""
    if pool is None:
        for job in jobs:
            yield job, work(*job)
        return

    jobs = iter(jobs)
    pending = deque((job, pool.submit(work, *job)) for job in islice(jobs, limit))
    while pending:
        job, future = pending.popleft()
        yield job, future.result()
        next_job = next(jobs, None)
        if next_job is not None:
            pending.append((next_job, pool.submit(work, *next_job)))


def model_blocks(root, config, sources, pool, partition_source, build_block, workers, format_name):
    files = config["split"]["files"]
    partitions = ((root / str(i), source, files[str(source.path)])
                  for i, source in enumerate(sources) if str(source.path) in files)
    for (folder, source, info), keys in ordered_jobs(pool, partition_source, partitions, workers):
        total = labeled = missing = 0
        blocks = ((folder, key, info["infer"], format_name) for key in keys)
        for i, (_, (count, n, m, payload)) in enumerate(
            ordered_jobs(pool, build_block, blocks, workers), 1
        ):
            total += count
            labeled += n
            missing += m
            if count:
                yield count, payload
            if i % 50 == 0:
                print(f"Canopy {source.path.stem}: {i:,}/{len(keys):,} blocks, {total:,} markers", flush=True)
        shutil.rmtree(folder)
        print(
            f"{source.path.stem}: {labeled:,} labeled, {total - labeled:,} inferred markers. "
            f"{missing:,} unclassified points lack a ground height.",
            flush=True,
        )


def export(args, config, sources, open_processors, verify):
    """Publish a complete companion only. A finished SQLite can retry the export."""
    format_name = output_format(args, config["split"])
    dest = companion(args.output, format_name)
    signature = source_prep.key(config)
    with source_prep.exclusive(companion(args.output).with_suffix(".3tz.build")):
        if dest.exists() or dest.is_symlink():
            try:
                if format_name == "obj":
                    count = canopy_obj.existing_models(dest, signature)
                else:
                    with zipfile.ZipFile(dest) as arc:
                        extras = json.loads(arc.read("tileset.json"))["extras"]
                        count = extras["markers"] if extras["dem2tak"] == signature else None
                if count is not None:
                    print(f"Matching canopy output already exists: {dest}", flush=True)
                    return count
            except (OSError, zipfile.BadZipFile, ValueError, KeyError, TypeError, AttributeError):
                pass
            raise ValueError(f"Refusing to replace unrelated or incomplete canopy output: {dest}")
        if not config["split"]["files"]:
            verify(config["sources"])
            return 0
        source_prep.check_split_dependencies()
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            staged = Path(tmp) / dest.name
            with tempfile.TemporaryDirectory(prefix="dem2tak-points-") as scratch:
                with open_processors() as (pool, partition_source, build_block):
                    blocks = model_blocks(
                        Path(scratch), config, sources, pool, partition_source, build_block, args.workers, format_name
                    )
                    with closing(blocks):
                        if format_name == "obj":
                            count = canopy_obj.write_models(staged, blocks, signature, args.canopy_limit,
                                                            config["split"]["radius"])
                        else:
                            count = canopy_mesh.write_archive(staged, blocks, signature, args.canopy_limit)
            verify(config["sources"])
            for info in config["split"]["files"].values():
                check_raw(info)
            if not count:
                print("WARNING: No vegetation selected. Terrain is complete.", flush=True)
                return 0
            if dest.exists() or dest.is_symlink():
                raise ValueError(f"Companion appeared during export: {dest}")
            staged.rename(dest)
    size = sum(path.stat().st_size for path in dest.glob("*.zip")) if format_name == "obj" else dest.stat().st_size
    print(f"{dest}: {count:,} opaque green markers, {size / 2**20:,.2f} MiB.", flush=True)
    return count
