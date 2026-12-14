#!/usr/bin/env python3
"""Convert rasters, lidar clouds or USGS URL lists to one expandable, resumable offline ATAK terrain database.

Each source retains its own CRS. Output terrain tiles are assembled from all
intersecting sources, then checkpointed in SQLite. No large mosaic is required.
"""

import argparse
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, TimeoutError as FutureTimeout, CancelledError
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
from queue import Empty, Full
import signal
import sqlite3
import sys
import time

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer, datadir, network, __version__ as pyproj_version, proj_version_str

import terrain_core as core
import source_prep
from input_diagnostics import InputProblems
from source_catalog import BOUNDS_PAD_DEG, RESOLUTION_VERSION, Origin, Resolution, Source, inspect_source, restore
import cloud_zoom
import ground_check
import canopy
from check_output import check_output_folder, reject_gvfs_output
from sqlite_io import connect_database, has_recovery_files, recover_output_if_needed, VFS_CHOICES

VERSION = "1.7.0-rc3"
DEFAULT_COMMIT_EVERY = 250
DEFAULT_OPEN_FILES = 4
DEFAULT_GDAL_CACHE_MB = 256
DEFAULT_VERTICAL_CRS = "EPSG:5703"
DEFAULT_BATCH_SIZE = 8
_WORKER = None
_CANOPY_WORKER = None


def default_workers():
    """Conservative parallelism without assuming the machine's RAM size."""
    try:
        available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        available = os.cpu_count() or 1
    return min(4, max(1, available - 1))


def default_grids_dir():
    cache = Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home()/".cache")).expanduser()
    return cache / "atak-terrain" / "proj_grids"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def intersection(a, b):
    result = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return result if result[0] < result[2] and result[1] < result[3] else None


def union_bounds(bounds):
    return (min(b[0] for b in bounds), min(b[1] for b in bounds),
            max(b[2] for b in bounds), max(b[3] for b in bounds))


def input_paths(input_path, recursive=False, grids_dir=None):
    input_path = Path(input_path).resolve()
    if input_path.is_dir():
        iterator = input_path.rglob("*") if recursive else input_path.iterdir()
        grids_dir = Path(grids_dir).resolve() if grids_dir else None
        files = [p.resolve() for p in iterator if p.is_file() and p.suffix.lower() in (".tif", ".tiff")
                 and (grids_dir is None or grids_dir not in p.resolve().parents)]
        files.sort(key=lambda p: (str(p).casefold(), str(p)))
    elif input_path.suffix.lower() == ".txt":
        files = []
        for line in input_path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                path = Path(line.strip())
                files.append((input_path.parent/path).resolve() if not path.is_absolute() else path.resolve())
    else:
        files = [input_path]
    files = list(dict.fromkeys(files))
    if not files or any(not p.is_file() for p in files):
        raise ValueError("No TIFFs found or input missing. For a LAS/LAZ folder use --cloud ground or --cloud surface")
    return files


def catalog(input_path, recursive=False, grids_dir=None, auto_source_crs=True):
    sources = []
    paths = input_path if isinstance(input_path, list) else input_paths(input_path, recursive, grids_dir)
    print(f"Reading metadata for {len(paths):,} sources...", flush=True)
    for i, path in enumerate(paths, 1):
        sources.append(inspect_source(path, auto_source_crs))
        if i % 50 == 0:
            print(f"Indexed {i:,}/{len(paths):,} source headers", flush=True)
    return sources


def region_ranges(regions, bbox, zoom):
    """Union rectangles as integer tile intervals, without listing every tile."""
    columns = defaultdict(list)
    span = 180/(1 << zoom)
    for region in regions:
        clipped = intersection(region, bbox)
        if clipped is None:
            continue
        west, south, east, north = clipped
        y0, y1 = math.floor((90-north)/span), math.ceil((90-south)/span)
        for x in range(math.floor((west+180)/span), math.ceil((east+180)/span)):
            columns[x].append((y0, y1))
    for x in sorted(columns):
        merged = []
        for start, end in sorted(columns[x]):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        yield x, merged


def column_ranges(sources, bbox, zoom):
    return region_ranges([s.bounds for s in sources], bbox, zoom)


def plan_counts(sources, bbox, minimum, maximum):
    return {z: sum(end-start for _, intervals in column_ranges(sources, bbox, z)
                   for start, end in intervals) for z in range(minimum, maximum+1)}


def region_counts(regions, bbox, minimum, maximum):
    return {z: sum(end-start for _, intervals in region_ranges(regions, bbox, z)
                   for start, end in intervals) for z in range(minimum, maximum+1)}


class SourceIndex:
    def __init__(self, sources):
        self.sources = sources
        self.db = sqlite3.connect(":memory:")
        try:
            self.db.execute("CREATE VIRTUAL TABLE source_bounds USING rtree(id,west,east,south,north)")
            self.db.executemany("INSERT INTO source_bounds VALUES (?,?,?,?,?)",
                                [(i,s.bounds[0],s.bounds[2],s.bounds[1],s.bounds[3]) for i,s in enumerate(sources)])
            self.spatial = True
        except sqlite3.OperationalError:
            self.spatial = False

    def candidates(self, bounds):
        if self.spatial:
            rows = self.db.execute("SELECT id FROM source_bounds WHERE west<=? AND east>=? AND south<=? AND north>=? ORDER BY id",
                                   (bounds[2],bounds[0],bounds[3],bounds[1]))
            return [self.sources[row[0]] for row in rows]
        return [s for s in self.sources if intersection(s.bounds, bounds)]

    def close(self):
        self.db.close()


class DatasetCache:
    def __init__(self, limit):
        self.limit, self.files = limit, OrderedDict()
        self.peak = 0

    def get(self, source):
        key = str(source.path)
        if key in self.files:
            self.files.move_to_end(key)
            return self.files[key]
        if len(self.files) >= self.limit:
            self.files.popitem(last=False)
        self.files[key] = gdal.Open(key, gdal.GA_ReadOnly)
        self.peak = max(self.peak, len(self.files))
        return self.files[key]

    def close(self):
        self.files.clear()


def assemble_tile(z, x, y, bbox, index, operations, cache, scale, progress=None, cancelled=None):
    left, bottom, right, top = core.tile_bounds(z,x,y)
    lon, lat = np.meshgrid(np.linspace(left,right,256), np.linspace(top,bottom,256))
    inside = ((lon>=bbox[0]) & (lon<=bbox[2]) & (lat>=bbox[1]) & (lat<=bbox[3]))
    result = np.full(lon.shape, np.nan)
    if not inside.any():
        return result
    candidates = index.candidates((left, bottom, right, top))
    for number, source in enumerate(candidates, 1):
        if cancelled is not None and cancelled():
            raise CancelledError("Worker cancellation requested")
        west, south, east, north = source.bounds
        wanted = (inside & ~np.isfinite(result) & (lon>=west) & (lon<=east) & (lat>=south) & (lat<=north))
        if not wanted.any():
            continue
        if progress is not None:
            progress(z, x, y, number - 1, len(candidates), source.path.name, "reading")
        try:
            sampled, _ = core.sample_hae(cache.get(source), operations[source.operation_key],
                                        lon[wanted], lat[wanted], source.height_scale(scale), edge_extend=True)
        except core.SamplingConvergenceError as error:
            error.details["context"] = {"source_path": str(source.path), "source_crs": source.crs.to_string(),
                                        "source_crs_wkt": source.crs.to_wkt(), "source_bounds": source.bounds,
                                        "tile": {"z": z, "x": x, "y": y}, "tile_bounds": [left,bottom,right,top],
                                        "source_number": number, "candidate_sources": len(candidates)}
            raise
        result[wanted] = sampled
        if progress is not None:
            progress(z, x, y, number, len(candidates), source.path.name, "sampled")
    return result


def grid_fingerprints(operations, grids_dir):
    names = set()
    for op in operations.values():
        for value in re.findall(r"\bgrids=([^\s]+)", op.definition):
            names.update(n.lstrip("@") for n in value.split(",") if n not in ("null", "@null"))
    return fingerprint_grids(names, grids_dir)


def fingerprint_grids(names, grids_dir):
    directories = [Path(grids_dir), *[Path(p) for p in datadir.get_data_dir().split(os.pathsep)]]
    results = []
    for name in sorted(names):
        candidates = [Path(name)] if Path(name).is_absolute() else [d/name for d in directories]
        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            raise ValueError("Could not fingerprint required local grid: " + name)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while data := stream.read(1024*1024):
                digest.update(data)
        results.append({"name": name, "sha256": digest.hexdigest()})
    return results


def operations_for(sources, bbox, args, problems=None):
    report = problems if problems is not None else InputProblems()
    groups = defaultdict(list)
    for source in sources:
        area = intersection(source.bounds, bbox)
        if area:
            groups[source.operation_key].append((source, area))
    operations, info, downloaded = {}, {}, False
    for key, group in groups.items():
        source = group[0][0]
        area = union_bounds([area for _, area in group])
        vertical = source.vertical_crs or args.vertical_crs
        try:
            op, _ = core.coordinate_operation(source.crs, vertical, area, args.grids_dir, args.download_grids)
            operations[key] = op
            info[key] = {"name": op.description, "accuracy_m": op.accuracy, "pipeline": op.definition}
        except core.GridsDownloaded:
            downloaded = True
        except core.OperationCoverageError as error:
            if len(group) == 1:
                source_prep.source_problem(report, source, error, detail=f"{source.crs.name}, {vertical}")
            else:
                downloaded |= check_individual_operations(group, vertical, args, report)
        except (ValueError, RuntimeError, OSError) as error:
            for source, _ in group:
                source_prep.source_problem(report, source, error, detail=f"{source.crs.name}, {vertical}")
    if downloaded:
        raise core.GridsDownloaded()
    if problems is None:
        report.check()
    return operations, info


def check_individual_operations(group, vertical, args, report):
    """Recommend separate builds only if each clipped footprint checks out."""
    downloaded, failed = False, False
    for source, area in group:
        try:
            core.coordinate_operation(source.crs, vertical, area, args.grids_dir, args.download_grids)
        except core.GridsDownloaded:
            downloaded = True
        except (ValueError, RuntimeError, OSError) as error:
            failed = True
            source_prep.source_problem(report, source, error, detail=f"{source.crs.name}, {vertical}")
    if not downloaded and not failed:
        for source, _ in group:
            source_prep.source_problem(report, source,
                "Each file has a verified conversion, but one operation cannot cover this group. "
                "Use separate output databases for the contributing areas.")
    return downloaded


def serialized(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(serialized(value).encode()).hexdigest()


def path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def same(a, b):
    return serialized(a) == serialized(b)


def validate_bbox(bbox):
    if not (-180 < bbox[0] < bbox[2] < 180 and -90 < bbox[1] < bbox[3] < 90):
        raise ValueError("Invalid bounding box")


def rectangle_difference(outer, inner):
    """Return the positive-area strips of outer that lie outside inner."""
    clipped = intersection(outer, inner)
    if clipped is None:
        return [outer]
    w, s, e, n = outer
    a, b, c, d = clipped
    candidates = [(w, s, a, n), (c, s, e, n), (a, s, c, b), (a, d, c, n)]
    return [r for r in candidates if r[0] < r[2] and r[1] < r[3]]


def read_snapshot_db(db):
    """Read our state, or the provenance of a completed V1.2 database."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"tiles", "ATAK_catalog", "ATAK_metadata"} <= tables:
        raise ValueError("This is not an updateable converter database")
    metadata = dict(db.execute("SELECT key,value FROM ATAK_metadata"))
    if any(metadata.get(k) != v for k, v in
           {"srid": "4326", "content": "terrain", "mimeType": core.MIME, "heights": "hae"}.items()):
        raise ValueError("Unsupported terrain format or height reference")
    if {"atak_terrain_state", "atak_terrain_job"} <= tables:
        state_row = db.execute("SELECT * FROM atak_terrain_state WHERE id=1").fetchone()
        job_row = db.execute("SELECT * FROM atak_terrain_job WHERE id=1").fetchone()
        state, job = dict(state_row) if state_row else None, dict(job_row) if job_row else None
        if state is None and (job is None or job["mode"] != "create"):
            raise ValueError("Missing V1.3 conversion state")
        if state is not None and state["format_version"] != 1:
            raise ValueError("Unsupported conversion-state version")
        result = {"kind": "v13", "state": state, "job": job}
    elif "atak_conversion_job" in tables:
        row = db.execute("SELECT * FROM atak_conversion_job WHERE id=1").fetchone()
        if row is None:
            raise ValueError("Missing V1.2 conversion state")
        row = dict(row)
        if row["state"] != "complete":
            raise ValueError("Finish/resume this job with V1.2 before upgrading it with --update")
        config = json.loads(row["config"])
        if config.get("converter_version") != "1.2":
            raise ValueError("Only completed V1.2 or V1.3 databases can be updated")
        result = {"kind": "v12", "job": None,
                  "state": {"config": row["config"], "digest": row["digest"], "generation": 0,
                            "total": row["total"], "written": row["written"]}}
    else:
        raise ValueError("This database has no source history; V1.1 and unrelated databases cannot be updated")
    result["stamp"] = digest(result)
    return result


def read_snapshot(path, vfs="default"):
    try:
        db = connect_database(path, readonly=True, vfs=vfs, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            return read_snapshot_db(db)
        finally:
            db.close()
    except sqlite3.Error as error:
        raise ValueError("This file is not a resumable/updateable converter database: " + str(error)) from error


def comparison_fingerprint(record):
    """Keep provenance changes from triggering writes to unchanged terrain."""
    if "resolution" not in record:
        return record
    resolution = Resolution.from_record(record["resolution"])
    return {**record, "resolution": {**resolution.numerical(),
                                     "path": str(resolution.origin.path),
                                     "cloud_stat": resolution.cloud_stat}}


def same_source(current, registered):
    # A newly available PROJ grid can move the derived WGS84 footprint
    # without changing any input files or their native georeferencing.
    return same(comparison_fingerprint({**current, "bounds": registered["bounds"]}),
                comparison_fingerprint(registered))


def record_signature(source, path):
    """Identify the main raster even when a survey sidecar has changed."""
    return next(((item["bytes"], item["mtime_ns"]) for item in source["dependencies"]
                 if item["path"] == str(path)), None)


def check_update_resolutions(previous, incoming, problems):
    """A metadata refresh cannot silently reinterpret registered input bytes."""
    old = {}
    for source in previous["sources"]:
        if "resolution" in source:
            resolution = Resolution.from_record(source["resolution"])
            old[resolution.origin.path] = source, resolution
    for source in incoming:
        selected = source.resolution
        if selected is None or selected.origin.path not in old:
            continue
        saved, original = old[selected.origin.path]
        if selected.cloud_stat is not None:
            same_input = selected.cloud_stat == original.cloud_stat
        else:
            signature = record_signature(source.fingerprint, selected.origin.path)
            same_input = signature is not None and signature == record_signature(saved, original.origin.path)
        if same_input and selected.numerical() != original.numerical():
            source_prep.source_problem(problems, source,
                "Height or map interpretation changed for this registered file. "
                "Build to a new SQLite filename to apply the corrected metadata.")


def saved_sources(fingerprints, supplied=None):
    """Reopen registered rasters; omitted inputs never silently remove sources."""
    supplied = supplied or {}
    result = []
    problems = InputProblems()
    for fingerprint in fingerprints:
        key = path_key(fingerprint["path"])
        path = Path(fingerprint["path"])
        evidence = fingerprint.get("resolution", {}).get("evidence", fingerprint.get("evidence", {}))
        survey = evidence.get("workunit")
        try:
            source = supplied.get(key)
            if source is None:
                if "resolution" in fingerprint or "evidence" in fingerprint:
                    source = restore(inspect_source(path), fingerprint)
                else:
                    source = inspect_source(path, "reference" in fingerprint, modern=False)
        except (OSError, RuntimeError, ValueError) as error:
            problems.add(Origin(path), "Registered source is unavailable; keep original TIFFs at their "
                         f"recorded paths. {error}", survey=survey)
            continue
        if not same_source(source.fingerprint, fingerprint):
            problems.add(Origin(path), "A registered source changed. Include it in a new --update input "
                         "after finishing the current job.", survey=survey)
            continue
        result.append(Source(source.path, source.crs, tuple(fingerprint["bounds"]), fingerprint))
    problems.check()
    return result


def resolve_settings(args, previous=None, defer_zoom=False):
    args.survey_version = previous.get("survey_version") if previous else RESOLUTION_VERSION
    if args.survey_version not in (None, 0, 1, RESOLUTION_VERSION):
        raise ValueError("This database uses a newer source interpretation format. Use its original converter.")
    if previous and args.survey_version:
        for key in ("explicit_vertical_crs", "explicit_height_units"):
            setattr(args, key, previous.get(key, False) or (not args.resume and getattr(args, key)))
    args.auto_source_crs = previous is None or previous.get("auto_source_crs", False)
    defaults = {"vertical_crs": DEFAULT_VERTICAL_CRS, "height_units": "meters", "title": args.output.stem,
                "min_zoom": core.DEFAULT_MIN_ZOOM, "max_zoom": core.DEFAULT_MAX_ZOOM}
    if defer_zoom and not previous:
        defaults["max_zoom"] = None
    for name, default in defaults.items():
        requested = getattr(args, name)
        expected = previous[name] if previous else default
        if previous and requested is not None and requested != expected:
            raise ValueError(f"Conversion setting {name} changed. Use a separate database for different settings")
        setattr(args, name, expected if requested is None else requested)
    if not 0 <= args.min_zoom <= (22 if args.max_zoom is None else args.max_zoom) <= 22:
        raise ValueError("require 0 <= min-zoom <= max-zoom <= 22")


def choose_zoom(args, sources, bbox):
    if args.max_zoom is not None:
        print(f"Explicit max zoom {args.max_zoom}.", flush=True)
        return
    samples = []
    for source in sources:
        if source.path not in args.cloud_paths:
            continue
        w, s, e, n = source.bounds
        pad = BOUNDS_PAD_DEG
        w, s, e, n = w+pad, s+pad, e-pad, n-pad
        clipped = intersection((w, s, e, n), bbox)
        if not clipped:
            continue
        west, south, east, north = clipped
        # Weight by projected area times approximate fraction inside the crop.
        fraction = (east-west)/(e-w) * (north-south)/(n-s)
        width, height = source.fingerprint["shape"]
        area = width * height * args.resolution**2
        count = source_prep.cached_count(source.path)
        if count is None:
            raise ValueError("Cloud density cache missing. Repeat the command or specify --max-zoom.")
        if count == 0:
            continue
        samples.append((math.sqrt(area/count), area*fraction, (south+north)/2))
    if samples:
        args.max_zoom, reason = cloud_zoom.select(samples, args.resolution, args.min_zoom)
        print(reason, flush=True)
    else:
        args.max_zoom = core.DEFAULT_MAX_ZOOM
        if args.min_zoom > args.max_zoom:
            raise ValueError("No cloud in crop. Specify --max-zoom at least as high as --min-zoom.")
        print(f"No cloud in selected bounds. Raster default max zoom {args.max_zoom}.", flush=True)


def bounds_mode(config):
    if "bounds_mode" in config:
        return config["bounds_mode"]
    # V1.2 did not explicitly record whether --bbox was supplied.
    automatic = union_bounds([s["bounds"] for s in config["sources"]])
    return "auto" if np.allclose(automatic, config["bbox"], rtol=0, atol=1e-12) else "fixed"


def source_key(fingerprint):
    # A changed cloud gets a new immutable raster, but replaces its prior footprint.
    return fingerprint.get("cloud") or path_key(fingerprint["path"])


def prepare_update(args, previous, incoming):
    old = {source_key(s): s for s in previous["sources"]}
    incoming_map = {path_key(s.path): s for s in incoming}
    changed = [s for s in incoming if source_key(s.fingerprint) not in old or
               not same_source(s.fingerprint, old[source_key(s.fingerprint)])]
    changed_keys = {source_key(s.fingerprint) for s in changed}
    unchanged = saved_sources([s for s in previous["sources"] if source_key(s) not in changed_keys],
                              incoming_map)
    mode = bounds_mode(previous)
    old_bbox = tuple(previous["bbox"])
    if args.bbox:
        bbox, mode = tuple(args.bbox), "fixed"
        validate_bbox(bbox)
        retained = intersection(bbox, old_bbox)
        if retained is None or not np.allclose(retained, old_bbox, rtol=0, atol=1e-12):
            raise ValueError("An update --bbox must contain the existing bounds; shrinking/removal is not supported")
    elif mode == "auto" and changed:
        bbox = union_bounds([old_bbox, *[s.bounds for s in changed]])
    else:
        bbox = old_bbox
    # Newly added/changed sources take priority. Unchanged sources retain their
    # established relative order, even when the next folder scan sorts differently.
    sources = [s for s in [*changed, *unchanged] if intersection(s.bounds, bbox)]
    # Preserve cloud precedence when a fallback DEM alone changes.
    sources.sort(key=lambda s: "cloud" not in s.fingerprint)
    if not sources:
        raise ValueError("No source overlaps the updated bounds")
    regions = []
    for source in changed:
        key = source_key(source.fingerprint)
        if key in old:
            clipped = intersection(old[key]["bounds"], old_bbox)
            if clipped:
                regions.append(clipped)  # Clear heights lost by a moved/replaced raster.
        clipped = intersection(source.bounds, bbox)
        if clipped:
            regions.append(clipped)
    # Expanding a former crop can also reveal previously clipped old rasters.
    # Intersect those strips with source footprints to avoid processing huge gaps.
    for strip in rectangle_difference(bbox, old_bbox):
        for source in sources:
            clipped = intersection(strip, source.bounds)
            if clipped:
                regions.append(clipped)
    regions = list(dict.fromkeys(tuple(r) for r in regions))
    added = sum(source_key(s.fingerprint) not in old for s in changed if intersection(s.bounds, bbox))
    replaced = sum(source_key(s.fingerprint) in old for s in changed)
    return sources, bbox, mode, regions, added, replaced


def runtime_matches(config):
    if (config["gdal_version"] != gdal.VersionInfo() or config["pyproj_version"] != pyproj_version
            or config.get("proj_version", proj_version_str) != proj_version_str):
        raise ValueError("GDAL/pyproj/PROJ runtime changed. Use the original environment or rebuild a separate database")


def frozen_operations(previous, args):
    """Reopen the exact operations picked when the job started."""
    info = previous["operations"]
    try:
        grids = fingerprint_grids((grid["name"] for grid in previous["grids"]), args.grids_dir)
    except (ValueError, OSError) as error:
        raise ValueError(f"Frozen PROJ grid unavailable. Restore the original grid before resuming. {error}") from error
    if not same(grids, previous["grids"]):
        raise ValueError("Frozen PROJ grids changed. Restore the original grids before resuming.")
    operations = {key: Transformer.from_pipeline(item["pipeline"]) for key, item in info.items()}
    return operations, info, grids


def make_config(sources, bbox, mode, args, previous=None):
    if previous:
        runtime_matches(previous)
    if previous and args.resume and args.survey_version == RESOLUTION_VERSION:
        operations, info, grids = frozen_operations(previous, args)
    else:
        operations, info = operations_for(sources, bbox, args)
        grids = grid_fingerprints(operations, args.grids_dir)
    if previous:
        for crs, operation in previous["operations"].items():
            # A replaced raster can remove its former CRS entirely. Its whole
            # old footprint is already dirty; no retained samples use that CRS.
            if crs in info and not same(operation, info[crs]):
                raise ValueError("The coordinate operation for existing terrain changed or cannot cover the expanded "
                                 "area. Use a separate database or rebuild the whole collection")
        current_grids = {g["name"]: g["sha256"] for g in grids}
        if any(g["name"] in current_grids and current_grids[g["name"]] != g["sha256"]
               for g in previous["grids"]):
            raise ValueError("A transformation grid changed; incremental update refused")
    config = {"converter_version": VERSION, "sources": [s.fingerprint for s in sources], "bbox": bbox,
              "bounds_mode": mode, "vertical_crs": args.vertical_crs, "height_units": args.height_units,
              "title": args.title, "min_zoom": args.min_zoom, "max_zoom": args.max_zoom,
              "operations": info, "grids": grids, "edge_policy": "nearest value within outer half-pixel",
              "gdal_version": gdal.VersionInfo(), "pyproj_version": pyproj_version}
    if args.auto_source_crs:
        config["auto_source_crs"] = True
    if getattr(args, "survey_version", None):
        config.update(survey_version=args.survey_version,
                      explicit_vertical_crs=args.explicit_vertical_crs,
                      explicit_height_units=args.explicit_height_units)
    if args.survey_version == RESOLUTION_VERSION:
        config["proj_version"] = proj_version_str
    return config, operations


def create_state_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS atak_terrain_state (
        id INTEGER PRIMARY KEY CHECK(id=1), format_version INTEGER NOT NULL,
        generation INTEGER NOT NULL, config TEXT NOT NULL, digest TEXT NOT NULL,
        total INTEGER NOT NULL, written INTEGER NOT NULL, updated TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS atak_terrain_job (
        id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL, config TEXT NOT NULL,
        digest TEXT NOT NULL, request TEXT NOT NULL, regions TEXT NOT NULL,
        total INTEGER NOT NULL, target_total INTEGER NOT NULL, completed INTEGER NOT NULL,
        last_key INTEGER NOT NULL, written INTEGER NOT NULL, state TEXT NOT NULL,
        updated TEXT NOT NULL)""")


def write_metadata(db, config, generation):
    provenance = {"converter_version": VERSION, "generation": generation,
                  "sources": len(config["sources"]), "bbox_wsen": config["bbox"],
                  "min_zoom": config["min_zoom"], "max_zoom": config["max_zoom"],
                  "operations": config["operations"],
                  "sampling_validation": "nadcon5_inverse_sampling_position_v1"}
    values = {"srid": "4326", "content": "terrain", "mimeType": core.MIME, "heights": "hae",
              "dataSource": config["title"], "conversion_provenance_json": serialized(provenance)}
    for key, value in values.items():
        db.execute("DELETE FROM ATAK_metadata WHERE key=?", (key,))
        db.execute("INSERT INTO ATAK_metadata VALUES (?,?)", (key, value))


def open_work(args, snapshot, config, regions, request, total, target_total, resuming):
    """Lock and recheck state before creating or changing any persistent state."""
    created = snapshot is None
    if created:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(args.output), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    db = connect_database(args.output, vfs=args.sqlite_vfs, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if created:
            db.execute("PRAGMA journal_mode=DELETE")
        db.execute("BEGIN IMMEDIATE")
        if snapshot is not None and read_snapshot_db(db)["stamp"] != snapshot["stamp"]:
            raise ValueError("Database changed during preflight; another converter may be writing to it")
        if created:
            db.execute("CREATE TABLE tiles (key INTEGER PRIMARY KEY, provider TEXT, tile BLOB)")
            db.execute("CREATE TABLE ATAK_catalog (key INTEGER PRIMARY KEY, access INTEGER, expiration INTEGER, size INTEGER)")
            db.execute("CREATE TABLE ATAK_metadata (key TEXT, value TEXT)")
        create_state_tables(db)
        if snapshot and snapshot["kind"] == "v12":
            state = snapshot["state"]
            db.execute("INSERT INTO atak_terrain_state VALUES (1,1,0,?,?,?,?,?)",
                       (state["config"], state["digest"], state["total"], state["written"], utc_now()))
        if resuming:
            db.execute("UPDATE atak_terrain_job SET state='running',updated=? WHERE id=1", (utc_now(),))
        else:
            job_mode = "update" if snapshot else "create"
            job_digest = digest({"config": config, "regions": regions, "request": request, "mode": job_mode})
            written = snapshot["state"]["written"] if snapshot else 0
            db.execute("INSERT INTO atak_terrain_job VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (job_mode, serialized(config), job_digest, serialized(request), serialized(regions),
                        total, target_total, 0, -1, written, "running", utc_now()))
            if created:
                write_metadata(db, config, 0)
        db.commit()
        return db, dict(db.execute("SELECT * FROM atak_terrain_job WHERE id=1").fetchone())
    except BaseException:
        db.rollback()
        db.close()
        if created:
            args.output.unlink(missing_ok=True)
        raise


def checkpoint(db, state, completed, last_key, written):
    db.execute("UPDATE atak_terrain_job SET state=?,completed=?,last_key=?,written=?,updated=? WHERE id=1",
               (state, completed, last_key, written, utc_now()))
    db.commit()


def finish_job(db, config, job, written):
    row = db.execute("SELECT generation FROM atak_terrain_state WHERE id=1").fetchone()
    generation = row[0] + 1 if row else 1
    db.execute("INSERT OR REPLACE INTO atak_terrain_state VALUES (1,1,?,?,?,?,?,?)",
               (generation, serialized(config), digest(config), job["target_total"], written, utc_now()))
    write_metadata(db, config, generation)
    db.execute("DELETE FROM atak_terrain_job WHERE id=1")
    db.commit()
    return generation


def remaining_tasks(regions, bbox, minimum, maximum, last_key, limit=0):
    count = 0
    for zoom in range(minimum, maximum + 1):
        for x, intervals in region_ranges(regions, bbox, zoom):
            base = ((zoom << zoom) + x) << zoom
            if base + intervals[-1][1] - 1 <= last_key:
                continue
            for begin, end in intervals:
                for y in range(max(begin, last_key - base + 1), end):
                    if limit and count >= limit:
                        return
                    yield zoom, x, y
                    count += 1


def tile_key(task):
    z, x, y = task
    return (((z << z) + x) << z) + y


def task_batches(tasks, size, weight=None):
    batch, workload = [], 0
    for task in tasks:
        cost = max(1, weight(task)) if weight is not None else 1
        if batch and (task[0] != batch[0][0] or workload + cost > size):
            yield batch
            batch, workload = [], 0
        batch.append(task)
        workload += cost
        if len(batch) >= size or workload >= size:
            yield batch
            batch, workload = [], 0
    if batch:
        yield batch


def compute_record(task, config, index, operations, cache, progress=None, cancelled=None):
    z, x, y = task
    h = assemble_tile(z, x, y, config["bbox"], index, operations, cache,
                      core.HEIGHT_SCALES[config["height_units"]], progress=progress, cancelled=cancelled)
    blob = core.encode_tile(h, z, x, y, config["title"]) if np.isfinite(h).any() else None
    return tile_key(task), blob


def worker_operations(config, grids_dir, cache_mb):
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    gdal.UseExceptions()
    gdal.SetCacheMax(cache_mb * 1024 * 1024)
    core.register_grids(grids_dir)
    return {crs: Transformer.from_pipeline(info["pipeline"])
            for crs, info in config["operations"].items()}


def worker_init(config, grids_dir, open_files, cache_mb, cancel, progress_queue):
    """Each spawned worker owns its GDAL handles and PROJ operations."""
    global _WORKER
    operations = worker_operations(config, grids_dir, cache_mb)
    progress_queue.cancel_join_thread()  # Diagnostics must never delay worker shutdown.
    sources = [Source(Path(s["path"]), CRS.from_wkt(s["crs_wkt"]), tuple(s["bounds"]), s)
               for s in config["sources"]]
    _WORKER = {"config": config, "index": SourceIndex(sources), "operations": operations,
               "cache": DatasetCache(open_files), "cancel": cancel, "progress_queue": progress_queue}


def worker_batch(tasks):
    state = _WORKER
    records = []
    batch_id = tile_key(tasks[0])
    last_report = [0.0]
    def report(z, x, y, done, total, source, phase):
        now = time.monotonic()
        if now - last_report[0] >= 5:
            try:
                state["progress_queue"].put_nowait((batch_id, os.getpid(), z, x, y, done, total, source, phase))
                last_report[0] = now
            except Full:
                pass
    for task in tasks:
        if state["cancel"].is_set():
            break
        try:
            records.append(compute_record(task, state["config"], state["index"],
                                          state["operations"], state["cache"],
                                          progress=report, cancelled=state["cancel"].is_set))
        except CancelledError:
            break
    return records, state["cache"].peak, os.getpid()


@contextmanager
def one_native_thread_per_worker():
    # Spawn imports NumPy/GDAL before calling the initializer. Set these in the
    # inherited environment, then restore the caller's environment afterwards.
    names = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
             "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "GDAL_NUM_THREADS")
    saved = {name: os.environ.get(name) for name in names}
    try:
        os.environ.update({name: "1" for name in names})
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def generated_records(args, tasks, config, sources, operations, stats, on_wait=None):
    if args.workers == 1:
        index, cache = SourceIndex(sources), DatasetCache(args.open_files)
        try:
            stats["worker_pids"].add(os.getpid())
            for task in tasks:
                record = compute_record(task, config, index, operations, cache)
                stats["peak_cached_sources"] = cache.peak
                yield record
        finally:
            cache.close()
            index.close()
        return
    context = multiprocessing.get_context("spawn")
    cancel = context.Event()
    progress_queue = context.Queue(maxsize=args.workers * 8)
    latest_progress = {}
    pending = deque()
    scheduling_index = SourceIndex(sources)
    def source_weight(task):
        return len(scheduling_index.candidates(core.tile_bounds(*task)))
    batches = iter(task_batches(tasks, args.batch_size, source_weight))
    pool = None
    with one_native_thread_per_worker():
        try:
            pool = ProcessPoolExecutor(max_workers=args.workers, mp_context=context,
                                       initializer=worker_init,
                                       initargs=(config, str(args.grids_dir.resolve()), args.open_files,
                                                 args.gdal_cache_mb, cancel, progress_queue))
            def submit_next():
                batch = next(batches, None)
                if batch is None:
                    return False
                pending.append((batch, pool.submit(worker_batch, batch), time.monotonic()))
                stats["peak_pending_batches"] = max(stats["peak_pending_batches"], len(pending))
                return True
            for _ in range(args.workers * args.prefetch_factor):
                if not submit_next():
                    break
            heartbeat = time.monotonic()
            while pending:
                tasks_in_batch, future, submitted = pending[0]
                while True:
                    try:
                        records, peak, pid = future.result(timeout=1)
                        break
                    except FutureTimeout:
                        if on_wait is not None:
                            on_wait()
                        while True:
                            try:
                                message = progress_queue.get_nowait()
                                if any(tile_key(batch[0]) == message[0] for batch, _, _ in pending):
                                    latest_progress[message[0]] = message
                            except Empty:
                                break
                        if future.done():
                            # Propagate a TimeoutError raised by the worker,
                            # rather than mistaking it for a polling timeout.
                            records, peak, pid = future.result()
                            break
                        if time.monotonic() - heartbeat >= 15:
                            z, x, y = tasks_in_batch[0]
                            ready = sum(f.done() for _, f, _ in pending)
                            detail = ""
                            message = latest_progress.get(tile_key(tasks_in_batch[0]))
                            if message:
                                _, pid, wz, wx, wy, done, total, filename, phase = message
                                detail = (f" worker {pid}, tile z={wz}/{wx}/{wy}, sources {done}/{total}, "
                                          f"{phase} {filename};")
                            print(f"Waiting for z={z}/{x}/{y}, {len(tasks_in_batch)} tile(s), "
                                  f"batch age {time.monotonic() - submitted:.0f}s;{detail} "
                                  f"{ready}/{len(pending)} queued batches ready; "
                                  f"{stats.get('received_tiles', 0)} tiles received this run", flush=True)
                            heartbeat = time.monotonic()
                pending.popleft()
                latest_progress.pop(tile_key(tasks_in_batch[0]), None)
                if [r[0] for r in records] != [tile_key(t) for t in tasks_in_batch]:
                    raise ValueError("Worker returned an incomplete or incorrectly ordered tile batch")
                stats["worker_pids"].add(pid)
                stats["peak_cached_sources"] = max(stats["peak_cached_sources"], peak)
                for record in records:
                    yield record
                submit_next()
        finally:
            cancel.set()
            for _, future, _ in pending:
                future.cancel()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            progress_queue.close()
            progress_queue.join_thread()
            scheduling_index.close()


def process_job(args, db, job, config, sources, operations, regions, started):
    completed, last_key, written = job["completed"], job["last_key"], job["written"]
    committed = completed, last_key, written
    total, new_count = job["total"], 0
    stats = {"worker_pids": set(), "peak_cached_sources": 0, "peak_pending_batches": 0}
    tasks = remaining_tasks(regions, config["bbox"], args.min_zoom, args.max_zoom, last_key, args.stop_after)
    checkpoint_clock = time.monotonic()
    def save_progress(force=False):
        nonlocal committed, checkpoint_clock
        elapsed_checkpoint = time.monotonic() - checkpoint_clock
        timed = args.checkpoint_seconds > 0 and elapsed_checkpoint >= args.checkpoint_seconds
        if completed > committed[0] and (force or completed - committed[0] >= args.commit_every or timed):
            checkpoint(db, "running", completed, last_key, written)
            committed = completed, last_key, written
            checkpoint_clock = time.monotonic()
            elapsed = time.perf_counter() - started
            print(f"Saved {completed:,}/{total:,} affected tiles ({100 * completed / total:.2f}%); "
                  f"{written:,} terrain tiles; {new_count / max(elapsed, .001):.2f} tiles/s this run", flush=True)
    records = generated_records(args, tasks, config, sources, operations, stats, on_wait=save_progress)
    print(f"Starting at {completed:,}/{total:,} checkpointed affected tiles; "
          f"{args.workers} compute worker(s), one SQLite writer; "
          f"GDAL cache {args.gdal_cache_mb} MiB and {args.open_files} source handles per worker", flush=True)
    try:
        for key, blob in records:
            existed = db.execute("SELECT 1 FROM tiles WHERE key=?", (key,)).fetchone() is not None
            if blob is not None:
                db.execute("INSERT OR REPLACE INTO tiles VALUES (?,?,?)", (key, args.title, blob))
                db.execute("INSERT OR REPLACE INTO ATAK_catalog VALUES (?,?,?,?)",
                           (key, 0, 9223372036854775807, len(blob)))
                written += int(not existed)
            elif existed:
                db.execute("DELETE FROM tiles WHERE key=?", (key,))
                db.execute("DELETE FROM ATAK_catalog WHERE key=?", (key,))
                written -= 1
            completed, last_key = completed + 1, key
            new_count += 1
            stats["received_tiles"] = new_count
            save_progress()
            if args.stop_after and new_count >= args.stop_after and completed < total:
                checkpoint(db, "paused", completed, last_key, written)
                print("Paused cleanly. Repeat with --resume; additional downloads wait for the next --update.", flush=True)
                return {"state": "paused", "completed": completed, "written": written, "total": total,
                        "peak_cached_sources": stats["peak_cached_sources"], "workers": args.workers}
        if completed != total:
            raise ValueError("Saved task plan and processed tile count do not match")
        saved_sources(config["sources"])
        generation = finish_job(db, config, job, written)
        elapsed = time.perf_counter() - started
        print(f"Complete: generation {generation}; {written:,} terrain tiles; "
              f"{args.output.stat().st_size / 1024**2:.1f} MiB; {elapsed:.1f} seconds", flush=True)
        return {"state": "complete", "completed": completed, "written": written, "total": total,
                "generation": generation, "peak_cached_sources": stats["peak_cached_sources"],
                "workers": args.workers, "worker_pids": sorted(stats["worker_pids"]),
                "peak_pending_batches": stats["peak_pending_batches"], "seconds": elapsed}
    except KeyboardInterrupt:
        db.rollback()
        print(f"Stopped. {committed[0]:,}/{total:,} affected tiles are checkpointed; use --resume.", flush=True)
        return {"state": "interrupted", "completed": committed[0], "written": committed[2], "total": total}
    except core.SamplingConvergenceError as error:
        db.rollback()
        error.details["checkpoint"] = {"completed": committed[0], "last_key": committed[1],
                                       "written": committed[2], "total": total}
        print(f"Stopped at saved checkpoint {committed[0]:,}/{total:,}; uncommitted work rolled back.", flush=True)
        raise
    except BaseException:
        db.rollback()
        raise
    finally:
        try:
            records.close()
        finally:
            db.close()


def canopy_worker_init(config, ground, grids_dir, open_files, cache_mb, cancel):
    global _CANOPY_WORKER
    os.environ["RAYON_NUM_THREADS"] = "1"  # Lazrs uses Rayon to decode LAZ.
    operations = worker_operations(config, grids_dir, cache_mb)
    _CANOPY_WORKER = canopy.Processor(
        config, SourceIndex(ground), DatasetCache(open_files), operations, cancel.is_set
    )


def partition_canopy_source(folder, source, info):
    return _CANOPY_WORKER.partition_source(folder, source, info)


def build_canopy_block(folder, key, infer, format_name):
    return _CANOPY_WORKER.build_block(folder, key, infer, format_name)


@contextmanager
def canopy_processors(args, config, sources, operations):
    files = config["split"]["files"]
    ground = [source for source in sources if str(source.path) not in files]
    if args.workers == 1:
        index = SourceIndex(ground)
        cache = DatasetCache(args.open_files)
        try:
            processor = canopy.Processor(config, index, cache, operations)
            yield None, processor.partition_source, processor.build_block
        finally:
            cache.close()
            index.close()
        return

    context = multiprocessing.get_context("spawn")
    cancel = context.Event()
    with one_native_thread_per_worker():
        pool = ProcessPoolExecutor(
            max_workers=args.workers, mp_context=context, initializer=canopy_worker_init,
            initargs=(config, ground, str(args.grids_dir.resolve()), args.open_files, args.gdal_cache_mb, cancel),
        )
        try:
            print(f"Canopy export using up to {args.workers} workers.", flush=True)
            yield pool, partition_canopy_source, build_canopy_block
        finally:
            cancel.set()
            pool.shutdown(wait=True, cancel_futures=True)


def export_canopy(args, config, sources, operations):
    open_processors = partial(canopy_processors, args, config, sources, operations)
    return canopy.export(args, config, sources, open_processors, saved_sources)


def preflight_inputs(args, sources, problems=None, previous=None):
    """Limit a new build to native footprints that can contribute to its crop.

    Updates must retain moved replacements so the old coverage can be cleared.
    A resume always bypasses input discovery and uses its frozen raster list.
    """
    if not args.update and args.bbox:
        validate_bbox(args.bbox)
        kept = [s for s in sources if intersection(s.bounds, args.bbox)]
        if not kept:
            if problems is not None:
                problems.check()
            raise ValueError("No source overlaps the requested area. Check --bbox order (west south east north) or add a tile that covers the crop.")
        if len(kept) != len(sources):
            print(f"Skipping {len(sources)-len(kept):,} inputs outside the padded crop.", flush=True)
        sources = kept

    if getattr(args, "survey_version", None):
        interpretations = defaultdict(int)
        for source in sources:
            elevation = source.metadata.elevation
            unit = min(core.HEIGHT_SCALES, key=lambda name: abs(
                core.HEIGHT_SCALES[name] - elevation.meters_per_unit))
            interpretations[elevation.vertical, unit] += 1
        for (datum, unit), count in sorted(interpretations.items()):
            print(f"Input heights: {count:,} file(s) in {unit}, {datum}.", flush=True)
    assumptions = defaultdict(list)
    for source in sources:
        missing = source.metadata.elevation.assumptions
        if missing:
            assumptions[missing].append(source.name)
    for missing, names in assumptions.items():
        print(f"WARNING: Using defaults for {', '.join(missing)} in {len(names):,} file(s) "
              f"including {names[0]}. Verify survey metadata before relying on these heights.", flush=True)

    if previous and args.survey_version == RESOLUTION_VERSION:
        check_update_resolutions(previous, sources, problems)
    if sources:
        # A fixed update retains its crop. Moved replacements are still passed
        # to the update planner so it can clear their old coverage.
        bbox = args.bbox
        if not bbox and previous and bounds_mode(previous) == "fixed":
            bbox = previous["bbox"]
        if not bbox:
            bbox = union_bounds([s.bounds for s in sources])
        validate_bbox(bbox)
        operations, _ = operations_for(sources, bbox, args, problems)
        if args.survey_version and not (problems and problems.entries):
            ground_check.report(sources, bbox, operations, args, DatasetCache(args.open_files),
                                intersection, SourceIndex)
    return sources


def run(args):
    started = time.perf_counter()
    gdal.UseExceptions()
    network.set_network_enabled(False)
    gdal.SetCacheMax(args.gdal_cache_mb * 1024 * 1024)
    if args.output.exists() and not (args.resume or args.update):
        raise ValueError("Output exists. Use --update to add/replace sources, --resume for a paused job, "
                         "or choose a new filename")
    reject_gvfs_output(args.output)
    if args.output.exists():
        if args.plan and args.sqlite_vfs == "unix-dotfile" and has_recovery_files(args.output):
            raise ValueError("SQLite recovery is needed before planning. Repeat the resume or update without "
                             "--plan and preserve the SQLite journal.")
        if not args.plan:
            recover_output_if_needed(args.output, args.sqlite_vfs)
    snapshot = read_snapshot(args.output, args.sqlite_vfs) if args.output.exists() else None
    if snapshot is None and (args.resume or args.update):
        raise ValueError("Resume/update requested but the output database does not exist")
    if snapshot and snapshot["job"] and not args.resume:
        raise ValueError("A conversion/update is unfinished. Resume that frozen job before starting a new --update")
    core.register_grids(args.grids_dir)
    previous = json.loads(snapshot["state"]["config"]) if snapshot and snapshot["state"] else None
    pending = snapshot["job"] if snapshot else None
    resuming = bool(args.resume and pending)
    split = None
    if not args.resume and (args.cloud == "split" or (previous and "split" in previous)):
        if args.update:
            raise ValueError("Split pairs need a separate rebuild. --update could leave the canopy out of sync.")
        if args.output.suffix.lower() != ".sqlite":
            raise ValueError("Split mode requires a .sqlite output filename.")
        for dest in canopy.destinations(args, {}).values():
            if dest.exists() or dest.is_symlink():
                raise ValueError(f"Companion already exists: {dest}. Choose a new SQLite filename.")
    if args.resume:
        split = (json.loads(pending["config"]) if pending else previous).get("split")
        if (args.cloud == "split" or args.canopy_requested or args.canopy_limit or args.canopy_format) and not split:
            raise ValueError("Existing database is not a split pair.")
        if split:
            if (args.cloud not in (None, "split") or args.despike is not None or
                    any(split.get(k) != v for k, v in args.canopy_requested.items())):
                raise ValueError("Frozen canopy settings changed. Build a new split pair.")
            print("Using frozen split-mode sources and canopy settings.", flush=True)
    if resuming:
        frozen = json.loads(pending["config"])
        request = json.loads(pending["request"])
        if path_key(args.input) != path_key(request["input"]):
            raise ValueError("Resume input path changed; repeat the original command")
        resolve_settings(args, frozen)
        if args.bbox and not same(args.bbox, frozen["bbox"]):
            raise ValueError("Bounding box changed; resume refused")
        sources = saved_sources(frozen["sources"])
        bbox, mode = tuple(frozen["bbox"]), frozen["bounds_mode"]
        regions = json.loads(pending["regions"])
        target_total = pending["target_total"]
        added = replaced = 0
        print("Resuming the saved source snapshot; newly downloaded TIFFs are deferred to the next update.", flush=True)
    elif args.resume:
        resolve_settings(args, previous)
        if args.bbox and not same(args.bbox, previous["bbox"]):
            raise ValueError("Bounding box changed; resume refused")
        sources = saved_sources(previous["sources"])
        if split:
            cfg, ops = make_config(sources, previous["bbox"], previous["bounds_mode"], args, previous)
            if not same(cfg["grids"], previous["grids"]):
                raise ValueError("Frozen PROJ grids changed")
            if args.plan:
                canopy.preflight_export(args, previous)
                print("Terrain is complete. Canopy inputs and requested destinations checked.", flush=True)
            else:
                markers = export_canopy(args, previous, sources, ops)
                return {"state": "complete", "markers": markers, "written": snapshot["state"]["written"]}
        if args.plan:
            print("Plan only: no output database was created or modified.")
            return {"state": "plan", "total": 0, "sources": len(sources)}
        # This is a no-op; --update is required to admit extra files or replacements.
        print("This saved conversion is already complete. Use --update to admit new/changed TIFFs.")
        return {"state": "complete", "completed": snapshot["state"]["total"],
                "written": snapshot["state"]["written"], "total": snapshot["state"]["total"]}
    else:
        resolve_settings(args, previous, defer_zoom=True)
        existing_dem = bool(previous) and any("cloud" not in s for s in previous["sources"])
        incoming = source_prep.prepare_sources(args, input_paths, existing_dem=existing_dem,
                                              preflight=partial(preflight_inputs, args, previous=previous))
        if len({source_key(s.fingerprint) for s in incoming}) != len(incoming):
            raise ValueError("Duplicate versions of the same cloud in input")
        modes = {s.fingerprint["cloud_mode"] for s in incoming if "cloud" in s.fingerprint}
        if previous:
            modes.update(s["cloud_mode"] for s in previous["sources"] if "cloud" in s)
        if args.cloud == "split":
            modes.discard("ground")  # Class 2 ground beneath split-mode roofs
        if len(modes) > 1:
            raise ValueError("Keep surface and ground clouds in separate databases. Repeat --cloud ground for ground updates")
        request = {"input": str(args.input.resolve()), "recursive": args.recursive}
        if args.update:
            sources, bbox, mode, regions, added, replaced = prepare_update(args, previous, incoming)
        else:
            bbox = tuple(args.bbox) if args.bbox else union_bounds([s.bounds for s in incoming])
            validate_bbox(bbox)
            sources = [s for s in incoming if intersection(s.bounds, bbox)]
            if not sources:
                raise ValueError("No source overlaps the requested area. Check --bbox order (west south east north) or add a tile that covers the crop.")
            if args.cloud == "split":
                split = canopy.plan(sources, args)
            choose_zoom(args, sources, bbox)
            mode, regions = "fixed" if args.bbox else "auto", [s.bounds for s in sources]
            added, replaced = len(sources), 0
        target_total = sum(plan_counts(sources, bbox, args.min_zoom, args.max_zoom).values())
    counts = region_counts(regions, bbox, args.min_zoom, args.max_zoom)
    total = sum(counts.values())
    if resuming and total != pending["total"]:
        raise ValueError("Saved tile plan changed; resume refused")
    crs_counts = defaultdict(int)
    for source in sources:
        crs_counts[source.crs.to_string()] += 1
    if resuming or args.update:
        print(f"Keeping saved max zoom {args.max_zoom}.", flush=True)
    print("Source coordinate systems:", dict(crs_counts), flush=True)
    if args.survey_version:
        print("Input heights resolved per file. Output: WGS84 HAE in meters.", flush=True)
    elif args.auto_source_crs:
        print(f"Input heights use file metadata when present. Fallback: {args.vertical_crs}, {args.height_units}. "
              "Output: WGS84 HAE in meters.", flush=True)
    else:
        print(f"Input heights: {args.vertical_crs}, {args.height_units}; output: WGS84 HAE in meters", flush=True)
    print("Bounds (west south east north):", *[round(v, 7) for v in bbox], flush=True)
    print(f"Registered sources: {len(sources):,}; new: {added:,}; replaced: {replaced:,}", flush=True)
    print("Affected candidate tiles by zoom:", counts, flush=True)
    print(f"Affected candidate tiles: {total:,}; full collection candidate tiles: {target_total:,}", flush=True)
    if total == 0:
        if args.plan:
            print("Plan only: no affected tiles. Output database unchanged.", flush=True)
            return {"state": "plan", "total": total, "target_total": target_total, "sources": len(sources),
                    "added_sources": added, "replaced_sources": replaced, "crs_counts": dict(crs_counts)}
        print("No new/changed source or newly exposed terrain; database unchanged.")
        return {"state": "unchanged", "total": 0, "written": snapshot["state"]["written"],
                "added_sources": 0, "replaced_sources": 0}
    if args.tile_limit and total > args.tile_limit:
        raise ValueError(f"Plan exceeds --tile-limit {args.tile_limit:,}; choose a smaller update or raise the limit")
    config, operations = make_config(sources, bbox, mode, args, frozen if resuming else previous)
    if split:
        config["split"] = split
    if resuming:
        # Worker count/batching do not alter the numerical definition. Keep
        # V1.3's stored definition version when resuming an in-progress job.
        config["converter_version"] = frozen["converter_version"]
        expected = digest({"config": config, "regions": regions, "request": request, "mode": pending["mode"]})
        if pending["digest"] != expected:
            raise ValueError("Conversion configuration changed; resume refused")
        if split:
            canopy.preflight_export(args, config)
    if total:
        check_output_folder(args.output.parent, process_lock=False, vfs=args.sqlite_vfs)
    if args.plan:
        print("Plan only: no output database was created or modified.")
        return {"state": "plan", "total": total, "target_total": target_total, "sources": len(sources),
                "added_sources": added, "replaced_sources": replaced, "crs_counts": dict(crs_counts)}
    db, job = open_work(args, snapshot, config, regions, request, total, target_total, resuming)
    result = process_job(args, db, job, config, sources, operations, regions, started)
    if split and result["state"] == "complete":
        print("Terrain is complete. Building canopy. Use --resume to retry this stage.",flush=True)
        result["markers"] = export_canopy(args, config, sources, operations)
    return result


def max_zoom_option(value):
    return None if value.lower() == "auto" else int(value)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, epilog=(
        "New databases use verified elevation units and height references per file. "
        "Zooms default to 8-16 for rasters and automatic max zoom for clouds. "
        "Resume/update inherits the saved numerical settings. See docs/USAGE.md for every option."))
    p.add_argument("--version", action="version", version="ATAK Lidar Converter " + VERSION)
    p.add_argument("input", type=Path, help="Raster or cloud, folder, or .txt list of paths/USGS HTTPS URLs")
    p.add_argument("output", type=Path, help="Terrain .sqlite on a local disk or normal CIFS mount")
    p.add_argument("--bbox", type=float, nargs=4, metavar=("WEST", "SOUTH", "EAST", "NORTH"),
                   help="Optional crop; updates may expand but cannot shrink the stored bounds")
    p.add_argument("--vertical-crs", choices=["EPSG:5703", "EPSG:5773", "HAE"],
                   help="Verified missing height reference: NAVD88, EGM96, or source-ellipsoid HAE")
    p.add_argument("--height-units", choices=core.HEIGHT_SCALES, default=None,
                   help="Verified elevation units for inputs with missing units")
    p.add_argument("--title", default=None, help="ATAK terrain label (new default: output filename without extension)")
    p.add_argument("--min-zoom", type=int, default=None, help="Lowest stored zoom (new default: 8)")
    p.add_argument("--max-zoom", type=max_zoom_option, metavar="auto|N", default=None,
                   help="Finest zoom (0-22). Default auto uses cloud density, 16 for rasters, or saved zoom on resume/update")
    p.add_argument("--cloud", choices=["ground", "surface", "split"],
                   help="Surface (default), ground, or split: terrain + roofs SQLite and separate vegetation")
    p.add_argument("--vegetation", choices=["auto","classified","infer"],
                   help="Split: auto uses class 3/4/5, inferring only for unlabeled files. Infer supplements labels")
    p.add_argument("--infer-roofs", action="store_true",
                   help="Split: infer roofs from connected planar class 1 returns before vegetation selection")
    p.add_argument("--canopy-radius", type=float, help="Split pyramid center-to-vertex distance in meters (default 0.54)")
    p.add_argument("--canopy-format", choices=["3tz", "obj", "both"],
                   help="Split vegetation output: 3tz (default), georeferenced obj ZIP for TAKX, or both in one pass")
    p.add_argument("--canopy-max-height", type=float,
                   help="Maximum inferred height above local bare earth in meters (default unlimited)")
    p.add_argument("--canopy-limit", type=int, default=0, help="Abort companion export above this marker count (0 unlimited)")
    p.add_argument("--despike", type=float, metavar="METERS",
                   help="Lower narrow surface peaks exceeding this local height difference in meters "
                        "(off by default, try 12). May remove real wires or masts.")
    p.add_argument("--resolution", type=float, default=0.5, help="Cloud grid cell size in meters (default: 0.5)")
    p.add_argument("--window-size", type=int, default=None, help="PDAL fallback cells (default 3, split roofs 1, 0 disables)")
    p.add_argument("--pdal", default="pdal", help="PDAL executable, needed only for LAS/LAZ")
    p.add_argument("--source-urls", type=Path, metavar="LIST",
                   help="Match a USGS URL list to existing local filenames without downloading tiles")
    p.add_argument("--metadata", choices=("auto", "offline", "refresh"), default="auto",
                   help="Survey catalog and XML lookup (default auto). Offline uses saved and bundled data.")
    p.add_argument("--cache-dir", type=Path, help="Persistent sources (default: .dem2tak beside output)")
    p.add_argument("--download-start-interval", type=float, default=5, metavar="SECONDS",
                   help="Minimum seconds between file request starts, including retries (default 5; 0 disables spacing)")
    p.add_argument("--download-workers", type=int, default=4, help="Simultaneous URL downloads (default: 4)")
    p.add_argument("--cloud-workers", type=int, default=2, help="Simultaneous PDAL processes (default: 2)")
    p.add_argument("--recursive", action="store_true")
    p.add_argument("--update", action="store_true", help="Admit new/replaced TIFFs; rebuild affected tiles only")
    p.add_argument("--resume", action="store_true", help="Resume the frozen job; takes priority over --update and defers extra files")
    p.add_argument("--plan", action="store_true", help="Prepare inputs, check transformations and count affected tiles without modifying SQLite")
    p.add_argument("--commit-every", type=int, default=DEFAULT_COMMIT_EVERY,
                   help="Checkpoint after this many candidate tiles (default: 250)")
    p.add_argument("--checkpoint-seconds", type=float, default=30,
                   help="Also checkpoint completed tiles after this many seconds; 0 uses tile count only")
    p.add_argument("--open-files", type=int, default=DEFAULT_OPEN_FILES, help="Cached source handles per worker (default: 4)")
    p.add_argument("--gdal-cache-mb", type=int, default=DEFAULT_GDAL_CACHE_MB,
                   help="GDAL block cache per worker in MiB (default: 256); not a total RAM limit")
    p.add_argument("--workers", type=int, default=default_workers(),
                   help="Terrain and canopy compute processes (default: up to 4, reserving one available CPU)")
    p.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                   help="Maximum tiles/source contributions per task (default 8); coarse tasks are smaller")
    p.add_argument("--prefetch-factor", type=int, default=4,
                   help="Maximum queued batches per worker (default 4); controls the result buffer")
    p.add_argument("--sqlite-vfs", choices=VFS_CHOICES, default="default",
                   help="SQLite locking method; unix-dotfile uses an adjacent lock directory (Unix only)")
    p.add_argument("--stop-after", type=int, default=0, help="Pause after this many new candidate tiles; zero finishes")
    p.add_argument("--tile-limit", type=int, default=0, help="Cap affected candidate tiles; zero means no cap")
    p.add_argument("--grids-dir", type=Path, default=default_grids_dir(),
                   help="Local PROJ grid cache (default: $XDG_CACHE_HOME/atak-terrain/proj_grids, or ~/.cache/atak-terrain/proj_grids)")
    p.add_argument("--download-grids", action="store_true", help="Download missing open-license PROJ datum grids over HTTPS before conversion")
    p.add_argument("--_grids-reloaded", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.infer_roofs and args.cloud != "split" and not args.resume:
        p.error("--infer-roofs requires --cloud split")
    if args.cloud != "split" and not args.resume and (args.vegetation or args.canopy_radius is not None or
                                                       args.canopy_max_height is not None or args.canopy_limit or
                                                       args.canopy_format):
        p.error("canopy options require --cloud split")
    args.canopy_requested = {k: v for k, v in (("vegetation", args.vegetation),
                                               ("radius", args.canopy_radius),
                                               ("max_height", args.canopy_max_height)) if v is not None}
    if args.infer_roofs:
        args.canopy_requested["infer_roofs"] = True
    if args.vegetation is None:
        args.vegetation = "auto"
    if args.canopy_radius is None:
        args.canopy_radius = 0.54
    if not .01 <= args.canopy_radius <= 10 or args.canopy_limit < 0:
        p.error("canopy-radius must be 0.01 to 10 meters and canopy-limit nonnegative")
    if args.canopy_max_height is not None and (not math.isfinite(args.canopy_max_height) or args.canopy_max_height <= 1.5):
        p.error("canopy-max-height must exceed 1.5 meters and be finite")
    if args.window_size is None:
        args.window_size = 1 if args.cloud == "split" else 3
    if args.despike is not None and (not math.isfinite(args.despike) or args.despike <= 0):
        p.error("despike must be a finite positive threshold in meters")
    args.explicit_height_units = args.height_units is not None
    args.explicit_vertical_crs = args.vertical_crs is not None
    if not math.isfinite(args.resolution) or args.resolution <= 0 or not 0 <= args.window_size <= 16:
        p.error("resolution must be finite and positive, window-size must be 0 to 16")
    if not math.isfinite(args.download_start_interval) or args.download_start_interval < 0:
        p.error("download-start-interval must be finite and nonnegative")
    if not 1 <= args.download_workers <= 32 or not 1 <= args.cloud_workers <= 32:
        p.error("download-workers and cloud-workers must be 1 to 32")
    if min(args.commit_every, args.open_files, args.gdal_cache_mb) < 1 or min(args.stop_after, args.tile_limit) < 0:
        p.error("commit-every, open-files and cache must be positive; stop-after/tile-limit cannot be negative")
    if not 1 <= args.workers <= 256 or args.batch_size < 1:
        p.error("workers must be between 1 and 256; batch-size must be positive")
    if args.checkpoint_seconds < 0 or not math.isfinite(args.checkpoint_seconds):
        p.error("checkpoint-seconds must be a finite nonnegative value")
    if args.prefetch_factor < 1:
        p.error("prefetch-factor must be positive")
    return args


def write_sampling_report(args, error):
    """Write beside the output without reopening or changing the terrain database."""
    report = {"report_type": "atak_sampling_convergence", "converter_version": VERSION, "created": utc_now(),
              "gdal_version": gdal.VersionInfo(), "pyproj_version": pyproj_version,
              "proj_version": proj_version_str, "numpy_version": np.__version__,
              "input": str(args.input.resolve()), "output": str(args.output.resolve()),
              "grids_dir": str(args.grids_dir.resolve()), "sqlite_vfs": args.sqlite_vfs,
              "vertical_crs": args.vertical_crs, "height_units": args.height_units,
              "details": error.details}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = args.output.with_name(args.output.name + f".sampling-error-{stamp}.json")
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    return path


def main():
    args = parse_args()
    try:
        result = run(args)
        return 130 if result["state"] == "interrupted" else 0
    except KeyboardInterrupt:
        print("Interrupted. Completed cache entries are retained.", file=sys.stderr)
        return 130
    except core.GridsDownloaded:
        if args._grids_reloaded:
            print("ERROR: Additional transformation grids were installed. Repeat the same command "
                  "to check them in a fresh process. Keep the same --grids-dir.", file=sys.stderr)
            return 1
        print("Grid preflight complete. Restarting with a fresh PROJ context.", flush=True)
        os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:], "--_grids-reloaded"])
    except core.SamplingConvergenceError as error:
        print("ERROR:", error, file=sys.stderr)
        try:
            path = write_sampling_report(args, error)
            print("Sampling diagnostic report:", path, file=sys.stderr)
        except OSError as report_error:
            print("Could not save sampling report:", report_error, file=sys.stderr)
            print(json.dumps(error.details, indent=2), file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print("ERROR: SQLite operation failed for", args.output, ":", error, file=sys.stderr)
        print("Check the output folder with check_output.py; network output requires a normal CIFS mount.",
              file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        print("ERROR:", error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())


