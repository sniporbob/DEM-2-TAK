#!/usr/bin/env python3
"""Numerical sampling, coordinate transformations and PNG encoding for V1.5.0.

Run dem_to_atak.py for the folder/single-file batch converter.
Requires GDAL, NumPy and pyproj; preserves the tested V1.1 height pipeline.
"""

from functools import lru_cache
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import urllib.request
import warnings
import zlib

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer, datadir, network, __version__ as pyproj_version
from pyproj.crs import CompoundCRS
from pyproj.enums import TransformDirection
from pyproj.transformer import AreaOfInterest, TransformerGroup

from input_diagnostics import ActionRequired

VERSION = "1.5.0"
DEFAULT_MIN_ZOOM = 8
DEFAULT_MAX_ZOOM = 16
TILE_SIZE = 256
MAX_READ_PIXELS = 4_000_000
SPARSE_READ_RATIO = 32
SPARSE_READ_MIN_PIXELS = 65536
MIME = "application/vnd.mapbox-terrain-rgb"
HEIGHT_SCALES = {"meters": 1.0, "feet": 0.3048, "us-survey-feet": 1200 / 3937}


class GridsDownloaded(Exception):
    pass


class OperationCoverageError(ValueError):
    """No complete verified operation covers the given contributing area."""


class SamplingConvergenceError(ValueError):
    """Keep a small, pickle-safe numerical report across process boundaries."""

    def __init__(self, details):
        self.details = details
        # Retain the dictionary as the constructor argument for multiprocessing.
        super().__init__(details)

    def __str__(self):
        context = self.details.get("context", {})
        location = (f"; TIFF {context['source_path']}, tile {context['tile']}"
                    if context else "")
        position = self.details.get("sampling_position_residual_m")
        measured = (f"{position:.6g} m at the source sampling position; "
                    f"datum round trip {self.details['maximum_residual_m']:.6g} m"
                    if position is not None else f"{self.details['maximum_residual_m']:.6g} m")
        return ("Horizontal sampling iteration did not converge within 2 cm"
                f" (measured {measured} after 2 passes{location})")


def register_grids(grids_dir):
    """Register local grids; PROJ treats path-list delimiters literally."""
    grids_dir = Path(grids_dir).resolve()
    if os.pathsep in str(grids_dir):
        raise ValueError("PROJ grid directory contains the search-path separator " + repr(os.pathsep)
                         + ": " + str(grids_dir) + ". Use --grids-dir with a local, delimiter-free folder, "
                         "for example ~/.cache/atak-terrain/proj_grids")
    grids_dir.mkdir(parents=True, exist_ok=True)
    if str(grids_dir) not in datadir.get_data_dir().split(os.pathsep):
        datadir.append_data_dir(str(grids_dir))
    network.set_network_enabled(False)
    return grids_dir


def covers(area, bbox):
    if area is None:
        return False
    west, south, east, north = area.bounds
    return west <= bbox[0] and south <= bbox[1] and east >= bbox[2] and north >= bbox[3]


def downloadable_grid(grid):
    return (grid.open_license and grid.direct_download
            and grid.url.startswith("https://cdn.proj.org/")
            and Path(grid.short_name).name == grid.short_name)


def download_grid(grid, grids_dir):
    """Publish only a complete grid. Parallel commands use separate temporary files."""
    dest = grids_dir / grid.short_name
    print("Downloading transformation grid:", grid.short_name, flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix=".proj-download-", dir=grids_dir) as work:
            partial = Path(work) / dest.name
            with urllib.request.urlopen(grid.url, timeout=60) as response, partial.open("wb") as out:
                size = 0
                while block := response.read(1024 * 1024):
                    size += len(block)
                    if size > 200 * 1024 * 1024:
                        raise ValueError("Grid exceeds the 200 MiB automatic-download limit.")
                    out.write(block)
            if not size:
                raise ValueError("The grid download was empty.")
            if dest.suffix.lower() in {".tif", ".tiff"}:
                with partial.open("rb") as stream:
                    if stream.read(4) not in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"):
                        raise ValueError("The grid download has an invalid TIFF header.")
            os.replace(partial, dest)
    except (OSError, ValueError, HTTPException) as error:
        raise ActionRequired(f"Could not download transformation grid {grid.short_name}.",
                             "Check your connection and that --grids-dir is writable, then retry "
                             "with --download-grids.", detail=str(error)) from error


def require_grids(grids, grids_dir, allow_download):
    names = ", ".join(grid.short_name for grid in grids)
    manual = [grid.short_name for grid in grids if not downloadable_grid(grid)]
    if manual:
        raise ActionRequired("A required grid must be obtained manually. " + ", ".join(manual) + ".",
                             f"Install it from the survey or grid provider in {grids_dir}, "
                             "or select a different survey with a supported height conversion.")
    if not allow_download:
        raise ActionRequired(f"Missing PROJ grids: {names}.",
                             "Run the same command online with --download-grids. "
                             "Keep the grid folder to use the data offline.")
    pending = [grid for grid in grids if not (grids_dir / grid.short_name).exists()]
    if not pending:
        raise ActionRequired(f"PROJ could not use these existing grid files: {names}.",
                             "For a new build, choose a fresh --grids-dir and run with --download-grids. "
                             "For a saved job, restore the original grid files.")
    for grid in pending:
        download_grid(grid, grids_dir)
    # PROJ can cache an initial missing-grid lookup for the process lifetime.
    raise GridsDownloaded()


def coordinate_operation(horizontal, vertical, bbox, grids_dir, allow_download):
    """Choose a non-ballpark operation and require its grids to be present."""
    grids_dir = register_grids(grids_dir)
    horizontal = CRS.from_user_input(horizontal).to_2d()
    if vertical == "HAE":
        source = horizontal.to_3d()
    else:
        source = CompoundCRS("DEM horizontal reference + " + vertical,
                             [horizontal, CRS.from_user_input(vertical)])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        group = TransformerGroup(source, "EPSG:4979", always_xy=True,
                                 area_of_interest=AreaOfInterest(*bbox), allow_ballpark=False)
    if not group.best_available or not group.transformers:
        candidates = [op for op in group.unavailable_operations if covers(op.area_of_use, bbox)]
        if not candidates:
            raise OperationCoverageError("No verified height conversion covers this area. "
                                         "Restore the matching survey metadata or choose a different survey.")
        missing = [grid for grid in candidates[0].grids if not grid.available]
        if not missing:
            raise ActionRequired("The required coordinate operation is unavailable.",
                                 "Check that the original projection and survey files are present, "
                                 "or select a different survey for the area.")
        require_grids(missing, grids_dir, allow_download)
    operation = next((op for op in group.transformers if covers(op.area_of_use, bbox)), None)
    if operation is None:
        raise OperationCoverageError("No single verified height conversion covers the whole requested area. "
                                     "Check the crop and choose a survey that covers it.")
    if vertical != "HAE" and "vgridshift" not in operation.definition:
        raise ActionRequired("The available conversion cannot convert the file’s elevations to the required height reference.",
                             "Restore the survey’s original height metadata or choose a different survey.")
    return operation, source


def bilinear_at(dataset, x, y, height_scale=None, edge_extend=False):
    """Sample DEM pixel centers, with bounded read windows and strict nodata."""
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    shape = x.shape
    x, y = x.ravel(), y.ravel()
    inverse = gdal.InvGeoTransform(dataset.GetGeoTransform())
    if inverse is None:
        raise ValueError("DEM geotransform is singular")
    px = inverse[0] + inverse[1] * x + inverse[2] * y - 0.5
    py = inverse[3] + inverse[4] * x + inverse[5] * y - 0.5
    width, height = dataset.RasterXSize, dataset.RasterYSize
    margin = 0.5 if edge_extend else 0.0
    valid = (np.isfinite(px) & np.isfinite(py) & (px >= -margin) & (py >= -margin)
             & (px <= width - 1 + margin) & (py <= height - 1 + margin))
    if edge_extend:
        px = np.clip(px, 0, width - 1)
        py = np.clip(py, 0, height - 1)
    result = np.full(px.shape, np.nan)
    band = dataset.GetRasterBand(1)
    if height_scale is None:
        # A standalone read has no frozen interpretation. Batch jobs pass an
        # explicit factor (legacy) or an explicit encoding (new scaled data).
        scale = band.GetScale() if hasattr(band, "GetScale") else None
        offset = band.GetOffset() if hasattr(band, "GetOffset") else None
        height_scale = (1., scale if scale is not None else 1., offset or 0.)
    nodata = band.GetNoDataValue()
    has_mask = band.GetMaskFlags() != gdal.GMF_ALL_VALID

    def read(indices, group_sparse=True):
        if len(indices) == 0:
            return
        ix = np.floor(px[indices]).astype(int)
        iy = np.floor(py[indices]).astype(int)
        jx, jy = np.minimum(ix + 1, width - 1), np.minimum(iy + 1, height - 1)
        left, top = int(ix.min()), int(iy.min())
        right, bottom = int(jx.max()) + 1, int(jy.max()) + 1
        pixels = (right - left) * (bottom - top)
        if (group_sparse and len(indices) > 1
                and pixels > max(SPARSE_READ_MIN_PIXELS, SPARSE_READ_RATIO * len(indices))):
            # A small set of sample points can span a whole 10,000 x 10,000
            # projected TIFF. Group their native-pixel neighbourhoods by TIFF
            # block, rather than materializing vast mostly unused rectangles.
            # This reads the same full-resolution pixels: no overview or
            # resampling approximation is introduced.
            block_x, block_y = band.GetBlockSize()
            block_x, block_y = max(1, block_x), max(1, block_y)
            columns = (width + block_x - 1) // block_x
            keys = (iy // block_y) * columns + ix // block_x
            order = np.argsort(keys, kind="stable")
            cuts = np.r_[0, np.flatnonzero(np.diff(keys[order])) + 1, len(order)]
            if len(cuts) > 2:
                for start, end in zip(cuts[:-1], cuts[1:]):
                    read(indices[order[start:end]], group_sparse=False)
                return
        if (right - left) * (bottom - top) > MAX_READ_PIXELS and len(indices) > 1:
            middle = len(indices) // 2
            read(indices[:middle], group_sparse=False)
            read(indices[middle:], group_sparse=False)
            return
        data = band.ReadAsArray(left, top, right - left, bottom - top)
        mask = (band.GetMaskBand().ReadAsArray(left, top, right - left, bottom - top)
                if has_mask else None)
        fx, fy = px[indices] - ix, py[indices] - iy
        weighted = np.zeros(len(indices))
        accepted = np.ones(len(indices), dtype=bool)
        for cx, cy, weight in ((ix, iy, (1-fx)*(1-fy)), (jx, iy, fx*(1-fy)),
                               (ix, jy, (1-fx)*fy), (jx, jy, fx*fy)):
            values = data[cy-top, cx-left].astype(float)
            good = np.isfinite(values)
            if nodata is not None:
                good &= values != nodata
            if mask is not None:
                good &= mask[cy-top, cx-left] != 0
            accepted &= good | (weight <= 1e-12)
            weighted += np.where(good, values, 0) * weight
        # Affine encoding commutes with interpolation. Only transform accepted
        # raw samples so a stored NoData sentinel never becomes a valid height.
        values = weighted[accepted]
        if isinstance(height_scale, tuple):
            units, scale, offset = height_scale
            values = (values * scale + offset) * units
        else:
            values = values * height_scale
        result[indices[accepted]] = values

    read(np.flatnonzero(valid))
    return result.reshape(shape)


def transform_arrays(operation, x, y, z, direction=TransformDirection.FORWARD):
    """Avoid pyproj's deprecated NumPy length-one scalar coercion path."""
    values = [np.asarray(value, dtype=float) for value in (x, y, z)]
    shape = values[0].shape
    inputs = ([value.reshape(-1).tolist() for value in values]
              if values[0].size == 1 else values)
    return tuple(np.asarray(value).reshape(shape) for value in
                 operation.transform(*inputs, direction=direction, errcheck=True))


def has_nadcon5_biquadratic(operation):
    """Recognize the official grid method whose inverse is non-iterative.

    PROJ follows NOAA NCAT for biquadratic NADCON5 reverse operations. Near
    interpolation-window boundaries, forward/reverse positions need not close
    to 2 cm even after the DEM sampling position has fully settled. Keep the
    original round-trip guard for other pipelines.
    https://github.com/OSGeo/PROJ/blob/9.5.1/src/transformations/gridshift.cpp#L646
    """
    for step in operation.definition.replace("+", "").split(" step "):
        params = dict(token.split("=", 1) for token in step.split() if "=" in token)
        if (params.get("proj") == "gridshift"
                and params.get("interpolation", "biquadratic") == "biquadratic"
                and any(Path(name.lstrip("@")).name.startswith("us_noaa_nadcon5_")
                        for name in params.get("grids", "").split(","))):
            return True
    return False


@lru_cache(maxsize=16)
def source_metric(crs_wkt):
    """Projection-only conversion to the source datum's geodetic coordinates."""
    crs = CRS.from_wkt(crs_wkt).to_2d()
    geographic = crs.geodetic_crs.to_2d()
    # always_xy changes axis order, not the CRS's angular unit (e.g. grads).
    factors = [axis.unit_conversion_factor for axis in geographic.axis_info[:2]]
    if len(factors) != 2 or not all(math.isfinite(f) and f > 0 for f in factors) or factors[0] != factors[1]:
        raise ValueError("Unsupported geographic angular units for sampling convergence check")
    return Transformer.from_crs(crs, geographic, always_xy=True), crs.get_geod(), factors[0] * 180 / math.pi


def sampling_position_error_m(dataset, operation, longitude, latitude, hae, x, y):
    """Measure the next height iteration's movement on the source ellipsoid.

    This compares two inverse queries at the SAME target longitude/latitude,
    rather than requiring an approximate datum transformation to be its own
    exact inverse. No source raster is read or sampled a third time.
    """
    nx, ny, _ = transform_arrays(operation, longitude, latitude, hae,
                                  direction=TransformDirection.INVERSE)
    projection, geod, degrees = source_metric(dataset.GetProjection())
    shape = np.asarray(x).shape
    zeros = np.zeros(shape)
    ax, ay, _ = transform_arrays(projection, x, y, zeros)
    bx, by, _ = transform_arrays(projection, nx, ny, zeros)
    inputs = [(value * degrees).ravel().tolist() for value in (ax,ay,bx,by)]
    return np.asarray(geod.inv(*inputs)[2]).reshape(shape)


def sample_hae(dataset, operation, longitude, latitude, height_scale=None, edge_extend=False):
    """Inverse-map sample positions, then transform measured DEM heights to HAE.

    Two passes account for the very small height dependence of the horizontal
    geocentric transformation. Keep the original horizontal round-trip guard,
    except that a known non-iterative NADCON5 method is checked for actual
    source sampling-position convergence instead.
    """
    longitude, latitude = np.asarray(longitude, dtype=float), np.asarray(latitude, dtype=float)
    estimated_h = np.zeros(longitude.shape)
    source_height = np.full(longitude.shape, np.nan)
    iteration_summaries = []
    for _ in range(2):
        x, y, _ = transform_arrays(operation, longitude, latitude, estimated_h,
                                   direction=TransformDirection.INVERSE)
        source_height = bilinear_at(dataset, x, y, height_scale, edge_extend=edge_extend)
        good = np.isfinite(source_height)
        h = np.full(source_height.shape, np.nan)
        if good.any():
            previous_h = estimated_h[good].copy()
            lon2, lat2, transformed = transform_arrays(operation, np.asarray(x)[good], np.asarray(y)[good],
                                                        source_height[good])
            h[good] = transformed
            estimated_h[good] = transformed
            east_error = (np.asarray(lon2)-longitude[good]) * 111320 * np.cos(np.deg2rad(latitude[good]))
            north_error = (np.asarray(lat2)-latitude[good]) * 111320
            errors = np.hypot(east_error, north_error)
            iteration_summaries.append({"pass": len(iteration_summaries) + 1,
                                        "valid_samples": int(good.sum()),
                                        "maximum_residual_m": float(np.max(errors)),
                                        "source_height_range_m": [float(source_height[good].min()),
                                                                  float(source_height[good].max())],
                                        "maximum_hae_change_m": float(np.max(np.abs(transformed-previous_h)))})
    if good.any():
        if np.max(errors) > 0.02:
            position_error = None
            if has_nadcon5_biquadratic(operation):
                bad = errors > 0.02
                position_errors = sampling_position_error_m(dataset, operation,
                                                            longitude[good][bad], latitude[good][bad], transformed[bad],
                                                            np.asarray(x)[good][bad], np.asarray(y)[good][bad])
                if np.isfinite(position_errors).all() and np.max(position_errors) <= 0.02:
                    return h, source_height
                position_error = float(np.max(position_errors))
            worst = np.argsort(errors)[-8:][::-1]
            samples = []
            for i in worst:
                samples.append({"longitude": float(longitude[good][i]), "latitude": float(latitude[good][i]),
                                "source_x": float(np.asarray(x)[good][i]), "source_y": float(np.asarray(y)[good][i]),
                                "source_height_m": float(source_height[good][i]),
                                "estimated_hae_used_m": float(previous_h[i]), "computed_hae_m": float(transformed[i]),
                                "returned_longitude": float(lon2[i]), "returned_latitude": float(lat2[i]),
                                "east_error_m": float(east_error[i]), "north_error_m": float(north_error[i]),
                                "residual_m": float(errors[i])})
            details = {"maximum_residual_m": float(np.max(errors)),
                                            "tolerance_m": 0.02, "passes": 2,
                                            "iterations": iteration_summaries, "samples": samples,
                                            "height_scale": height_scale, "edge_extend": edge_extend,
                                            "pipeline": operation.definition}
            if position_error is not None:
                details["sampling_position_residual_m"] = position_error
                details["check"] = "source sampling position; non-iterative NADCON5 datum round trip recorded separately"
            raise SamplingConvergenceError(details)
    return h, source_height


def png_chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind+body) & 0xffffffff)


def encode_tile(heights, z, x, y, title):
    valid = np.isfinite(heights)
    if valid.any() and (heights[valid].min() < -10000 or heights[valid].max() > 1667721.5):
        raise ValueError("Elevation exceeds Terrain-RGB's representable range")
    values = np.rint((np.where(valid, heights, -10000) + 10000) * 10).astype(np.uint32)
    rgba = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.uint8)
    rgba[:, :, 0] = (values >> 16) & 255
    rgba[:, :, 1] = (values >> 8) & 255
    rgba[:, :, 2] = values & 255
    rgba[:, :, 3] = np.where(valid, 255, 0)
    scanlines = b"".join(b"\0" + row.tobytes() for row in rgba)
    metadata = {"srid": 4326, "tileIndex": {"z": z, "x": x, "y": y},
                "heights": "ellipsoidal", "dataSource": title}
    return (b"\x89PNG\r\n\x1a\n"
            + png_chunk(b"IHDR", struct.pack(">IIBBBBB", TILE_SIZE, TILE_SIZE, 8, 6, 0, 0, 0))
            + png_chunk(b"tAKa", json.dumps(metadata, separators=(",", ":")).encode())
            + png_chunk(b"IDAT", zlib.compress(scanlines, 6)) + png_chunk(b"IEND", b""))


def tile_bounds(z, x, y):
    span = 180 / (1 << z)
    return -180 + x*span, 90-(y+1)*span, -180+(x+1)*span, 90-y*span


def tile_indices(bbox, min_zoom, max_zoom):
    west, south, east, north = bbox
    for z in range(min_zoom, max_zoom+1):
        span = 180 / (1 << z)
        for x in range(math.floor((west+180)/span), math.ceil((east+180)/span)):
            for y in range(math.floor((90-north)/span), math.ceil((90-south)/span)):
                yield z, x, y

