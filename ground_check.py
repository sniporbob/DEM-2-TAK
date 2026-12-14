"""Compare class 2 returns with USGS bare-earth terrain when height tags needed help."""
import math
from pathlib import Path
import tempfile

import numpy as np
from pyproj.exceptions import ProjError

import elevation_resolution
import source_prep
from source_catalog import BOUNDS_PAD_DEG
import terrain_core as core
import usgs_metadata as usgs

SAMPLE_WINDOWS = 8
POINTS_PER_WINDOW = 512
SPATIAL_BINS = 8
MIN_COMPARISONS = 8
LARGE_DIFFERENCE_M = 10.0


def ground_points(source, executable):
    """Read bounded point windows without rescanning or rasterizing the cloud."""
    count = source.metadata.grid.points
    size = min(count, POINTS_PER_WINDOW)
    if count <= SAMPLE_WINDOWS * POINTS_PER_WINDOW:
        readers = [{"type": "readers.las", "filename": str(source.path), "count": count}]
    else:
        readers = [{"type": "readers.las", "filename": str(source.path), "count": size, "start": int(start)}
                   for start in np.linspace(0, count - size, SAMPLE_WINDOWS, dtype=np.int64)]
    stages = [*readers, {"type": "filters.expression", "expression": "Withheld == 0 && Classification == 2"}]
    with tempfile.TemporaryDirectory(prefix="dem2tak-ground-check-") as folder:
        target = Path(folder) / "ground.csv"
        stages.append({"type": "writers.text", "filename": str(target),
                       "order": "X,Y,Z", "keep_unspecified": False, "precision": 9})
        source_prep.pdal(executable, "pipeline", "--stream", "--stdin", pipeline={"pipeline": stages})
        with target.open(encoding="utf-8") as stream:
            next(stream, None)
            return np.array([tuple(map(float, line.split(","))) for line in stream]).reshape(-1, 3)


def trustworthy_dem(source):
    evidence = source.evidence
    if source.metadata.grid or "cloud" in source.fingerprint:
        return False
    if any(evidence.get(key) in (None, "option", "default") for key in ("datum_from", "units_from")):
        return False
    if elevation_resolution.standard_dem(source.metadata.origin, source.crs, source.bounds,
                                         source.fingerprint.get("geotransform")):
        return True
    return bool(evidence.get("workunit_id") and evidence.get("url")
                and usgs.locate(evidence["url"], False))


def needs_comparison(source):
    if not source.metadata.grid:
        return False
    elevation = source.metadata.elevation
    return elevation.datum_from != "CRS" or elevation.units_from != "axis"


def compare(cloud, dem, points, area, operations, cache):
    """Summarize independent locations, masking DEM gaps and ignoring high returns."""
    if not len(points):
        return 0, None
    op = operations[cloud.operation_key]
    meters = points[:, 2] * cloud.metadata.elevation.meters_per_unit
    lon, lat, hae = map(np.asarray, op.transform(points[:, 0].tolist(), points[:, 1].tolist(), meters.tolist()))
    west, south, east, north = area
    valid = (np.isfinite(hae) & (lon >= west) & (lon < east) & (lat >= south) & (lat < north))
    if not valid.any():
        return 0, None
    lon, lat, hae = lon[valid], lat[valid], hae[valid]
    ground, _ = core.sample_hae(cache.get(dem), operations[dem.operation_key], lon, lat, dem.height_scale(1.))
    ix = np.floor((lon - west) * SPATIAL_BINS / (east - west)).astype(int)
    iy = np.floor((lat - south) * SPATIAL_BINS / (north - south)).astype(int)
    cells = ix * SPATIAL_BINS + iy
    differences = hae - ground
    finite = np.isfinite(differences)
    medians = np.array([np.median(differences[finite & (cells == cell)]) for cell in np.unique(cells[finite])])
    if len(medians) < MIN_COMPARISONS:
        return len(medians), None
    median = float(np.median(medians))
    agree = np.count_nonzero(medians * math.copysign(1., median) >= LARGE_DIFFERENCE_M)
    return len(medians), median if agree >= .75 * len(medians) else None


def report(sources, bbox, operations, args, cache, intersection, index_dem):
    """Advisory only. The chosen transformation and file priorities are immutable."""
    dems = [source for source in sources if trustworthy_dem(source)]
    clouds = [source for source in sources if needs_comparison(source)]
    if not dems or not clouds:
        return
    index = index_dem(dems)
    try:
        for cloud in clouds:
            west, south, east, north = cloud.bounds
            # The catalog pads footprints for transformation search and tile
            # coverage. That padding should not dominate the sample bins.
            footprint = (west + BOUNDS_PAD_DEG, south + BOUNDS_PAD_DEG,
                         east - BOUNDS_PAD_DEG, north - BOUNDS_PAD_DEG)
            area = intersection(footprint, bbox)
            if not area:
                continue
            neighbors = index.candidates(area)
            if not neighbors:
                continue
            try:
                points = ground_points(cloud, args.pdal)
            except (OSError, RuntimeError, ValueError) as error:
                print(f"WARNING: Could not sample class 2 returns from {cloud.name} for a ground comparison. "
                      f"{error}", flush=True)
                continue
            checked = 0
            for dem in neighbors:
                overlap = intersection(area, dem.bounds)
                if not overlap:
                    continue
                try:
                    count, difference = compare(cloud, dem, points, overlap, operations, cache)
                except (OSError, ProjError, RuntimeError, ValueError) as error:
                    print(f"WARNING: Could not compare {cloud.name} with {dem.name}. {error}", flush=True)
                    continue
                checked += count >= MIN_COMPARISONS
                if difference is not None:
                    print(f"WARNING: {cloud.name} class 2 ground is {abs(difference):.1f} m "
                          f"{'above' if difference > 0 else 'below'} {dem.name} "
                          f"(median across {count} sampled areas after conversion to WGS84 HAE). "
                          "Verify the height units, height reference and survey dates before using the output.",
                          flush=True)
            if not checked:
                print(f"{cloud.name}: too few overlapping class 2 samples for a ground height comparison.", flush=True)
    finally:
        index.close()
        cache.close()
