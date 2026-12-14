"""Native input descriptions and the raster views consumed by terrain workers.

New jobs freeze effective heights and evidence in the fingerprint. Older jobs
keep their original reader settings and fingerprint format.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cached_property
import json
import math
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer
from pyproj.exceptions import CRSError

import elevation_resolution
from input_diagnostics import ActionRequired

import source_reference as reference
from source_reference import RESOLUTION_VERSION
from terrain_core import HEIGHT_SCALES

BOUNDS_PAD_DEG = 0.001
MAX_CELLS = 64_000_000


@dataclass(frozen=True)
class Origin:
    path: Path
    url: str | None = None
    line: int | None = None
    survey: str | None = None


RASTER_CACHE_KEY = "DEM2TAK_CACHE_KEY"
CLOUD_MANIFEST_SHA256 = "DEM2TAK_MANIFEST_SHA256"


@dataclass(frozen=True)
class Resolution:
    """Save the evidence and the numerical decision independently of its raster view."""
    origin: Origin
    horizontal_wkt: str
    native_wkt: str
    elevation: reference.Elevation
    band_unit: str
    encoding: tuple[float, float]
    evidence_json: str
    # A derived ground/roof/surface TIFF has its own file signature. The
    # original LAS/LAZ signature must survive alongside that TIFF's signature.
    cloud_stat: tuple[int, int] | None = None

    @property
    def evidence(self):
        return json.loads(self.evidence_json)

    def numerical(self):
        return {
            "version": RESOLUTION_VERSION,
            "horizontal_wkt": self.horizontal_wkt,
            "vertical_crs": self.elevation.vertical,
            "meters_per_unit": self.elevation.meters_per_unit,
            "encoding": self.encoding,
        }

    def record(self):
        origin = asdict(self.origin)
        origin["path"] = str(self.origin.path)
        return {**self.numerical(), "origin": origin, "native_wkt": self.native_wkt,
                "band_unit": self.band_unit, "cloud_stat": self.cloud_stat,
                "evidence": self.evidence}

    @classmethod
    def from_record(cls, record):
        if record["version"] != RESOLUTION_VERSION:
            raise ValueError("Unsupported source interpretation version. Use the original converter or rebuild.")
        origin = Origin(**{**record["origin"], "path": Path(record["origin"]["path"])})
        evidence = record["evidence"]
        elevation = reference.Elevation(record["vertical_crs"], record["meters_per_unit"],
                                         evidence["datum_from"], evidence["units_from"])
        return cls(origin, record["horizontal_wkt"], record["native_wkt"], elevation, record["band_unit"],
                   tuple(record["encoding"]), json.dumps(evidence, sort_keys=True),
                   tuple(record["cloud_stat"]) if record["cloud_stat"] is not None else None)


@dataclass(frozen=True)
class CloudGrid:
    left: float
    bottom: float
    width: int
    height: int
    cell: float
    points: int

    def options(self, xy):
        return dict(origin_x=self.left, origin_y=self.bottom, width=self.width,
                    height=self.height, resolution=self.cell, override_srs=xy.to_wkt())


@dataclass(frozen=True)
class Metadata:
    origin: Origin
    elevation: reference.Elevation
    horizontal_from: str
    band_scale: float | None = None
    band_offset: float | None = None
    grid: CloudGrid | None = None
    native: CRS | None = None

    def raster_scale(self, args):
        return 1.0 if args.auto_source_crs else HEIGHT_SCALES[args.height_units]

    def z_multiplier(self, args):
        return self.elevation.meters_per_unit / self.raster_scale(args)


@dataclass(frozen=True)
class Source:
    path: Path
    crs: CRS
    bounds: tuple
    fingerprint: dict
    metadata: Metadata | None = None
    resolution: Resolution | None = None

    def __post_init__(self):
        if self.resolution is None and "resolution" in self.fingerprint:
            object.__setattr__(self, "resolution", Resolution.from_record(self.fingerprint["resolution"]))

    @property
    def evidence(self):
        return self.resolution.evidence if self.resolution else self.fingerprint.get("evidence", {})

    @property
    def name(self):
        return self.path.name

    @property
    def vertical_crs(self):
        if self.resolution:
            return self.resolution.elevation.vertical
        return self.fingerprint.get("reference", {}).get("vertical_crs")

    @cached_property
    def operation_key(self):
        vertical = self.vertical_crs
        wkt = self.fingerprint["crs_wkt"]
        return f"{vertical}\n{wkt}" if vertical else wkt

    def height_scale(self, fallback):
        if self.resolution and "cloud" not in self.fingerprint:
            units = self.resolution.elevation.meters_per_unit
            scale, offset = self.resolution.encoding
            return units if (scale, offset) == (1., 0.) else (units, scale, offset)
        units = self.fingerprint.get("reference", {}).get("height_scale") or fallback
        if "encoding" in self.fingerprint:
            return (units, *self.fingerprint["encoding"])
        return units


def footprint(crs, gt, width, height, path):
    # Densify all four raster edges. A projected rectangle can be diagonal or
    # curved in latitude/longitude, including across its nominal UTM zone edge.
    t = np.linspace(0, 1, 33)
    px = np.r_[t*width, np.full_like(t, width), (1-t)*width, np.zeros_like(t)]
    py = np.r_[np.zeros_like(t), t*height, np.full_like(t, height), (1-t)*height]
    x, y = gt[0]+gt[1]*px+gt[2]*py, gt[3]+gt[4]*px+gt[5]*py
    transformer = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    lon, lat = transformer.transform(x, y, errcheck=True)
    bounds = (float(np.min(lon))-BOUNDS_PAD_DEG, float(np.min(lat))-BOUNDS_PAD_DEG,
              float(np.max(lon))+BOUNDS_PAD_DEG, float(np.max(lat))+BOUNDS_PAD_DEG)
    if not (-180 < bounds[0] < bounds[2] < 180 and -90 < bounds[1] < bounds[3] < 90):
        raise ValueError(f"Unsupported footprint (including antimeridian crossings): {path}")
    return bounds


@contextmanager
def full_projection(enabled):
    key = "GTIFF_REPORT_COMPD_CS"
    previous = gdal.GetThreadLocalConfigOption(key) if enabled else None
    if enabled:
        gdal.SetThreadLocalConfigOption(key, "YES")
    try:
        yield
    finally:
        if enabled:
            gdal.SetThreadLocalConfigOption(key, previous)


def projection(path, wkt, modern):
    sidecar = path.with_suffix(".prj")
    extra = sidecar.read_text(encoding="utf-8-sig") if modern and sidecar.is_file() else None
    try:
        selected = reference.richest_crs({"spatialreference": wkt, "comp_spatialreference": extra})
        if selected:
            return CRS(selected)
    except CRSError:
        pass
    raise ActionRequired("Missing CRS. The file has no usable map projection.",
                         f"Restore the matching {sidecar.name} if the survey supplied one. "
                         "Otherwise, download the original tile again or choose a georeferenced survey.")


def inspect_source(path, auto_source_crs=True, *, modern=True, crop_args=None):
    with full_projection(modern):
        try:
            ds = gdal.Open(str(path), gdal.GA_ReadOnly)
        except RuntimeError as error:
            raise ActionRequired("The elevation TIFF could not be opened.",
                                 "Finish the download or replace the file with the original elevation TIFF.",
                                 detail=str(error)) from error
        if ds is None or ds.RasterCount != 1:
            raise ActionRequired("A single-band elevation DEM is required.",
                                 "Select the elevation GeoTIFF from the survey. Use the DEM product "
                                 "instead of imagery, shaded relief, or a grid of another measurement.")
        wkt = ds.GetProjection()
        native_crs = projection(path, wkt, True) if modern else CRS.from_wkt(wkt)
    crs = reference.horizontal_crs(native_crs) if auto_source_crs else native_crs.to_2d()
    gt, width, height = ds.GetGeoTransform(can_return_null=True), ds.RasterXSize, ds.RasterYSize
    if not gt or not all(map(math.isfinite, gt)) or not gdal.InvGeoTransform(gt):
        raise ActionRequired("No usable pixel placement. The TIFF does not say where its pixels belong.",
                             "Restore the matching world file (.tfw) if the survey supplied one, "
                             "or download the original georeferenced DEM.")
    bounds = footprint(crs, gt, width, height, path)
    if crop_args is not None and outside_crop(bounds, crop_args):
        # Preflight needs only placement to discard a reliably distant tile.
        placeholder = reference.Elevation(None, None, "outside", "outside")
        return Source(path, crs, bounds, {}, Metadata(Origin(path), placeholder, "GeoTIFF"))
    dependencies = []
    files = set(ds.GetFileList() or [str(path)])
    if modern and path.with_suffix(".prj").is_file():
        files.add(str(path.with_suffix(".prj")))
    for filename in sorted(files):
        item = Path(filename).resolve()
        if not item.is_file():
            raise ValueError("Resume tracking requires local input dependencies: " + str(item))
        stat = item.stat()
        dependencies.append({"path": str(item), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    band = ds.GetRasterBand(1)
    fingerprint = {"path": str(path), "dependencies": dependencies, "crs_wkt": crs.to_wkt(),
                   "geotransform": gt, "shape": [width, height], "nodata": band.GetNoDataValue(),
                   "datatype": band.DataType, "unit": band.GetUnitType(), "bounds": bounds}
    identity = ds.GetMetadataItem(reference.IDENTITY)
    if identity:
        fingerprint["cloud"] = identity
        fingerprint["cloud_mode"] = ds.GetMetadataItem("DEM2TAK_MODE")
        if stamp := ds.GetMetadataItem(RASTER_CACHE_KEY):
            fingerprint["raster_cache_key"] = stamp
        if manifest := ds.GetMetadataItem(CLOUD_MANIFEST_SHA256):
            fingerprint["cloud_manifest_sha256"] = manifest
    try:
        if modern and auto_source_crs and not identity:
            elevation = reference.tagged_height(native_crs, fingerprint["unit"], allow_unconfirmed=True)
        else:
            elevation = reference.raster_height(ds, native_crs, fingerprint["unit"], identity, auto_source_crs)
    except ValueError as error:
        raise ValueError(f"{path.name}: {error}") from error
    if auto_source_crs:
        fingerprint["reference"] = {"vertical_crs": elevation.vertical,
                                    "height_scale": elevation.meters_per_unit}
    evidence = "GeoTIFF" if crs == native_crs.to_2d() else "legacy projection match"
    scale, offset = band.GetScale(), band.GetOffset()
    if modern:
        if ((scale is not None and (not math.isfinite(scale) or not scale)) or
                (offset is not None and not math.isfinite(offset))):
            raise ValueError("Invalid band scale or offset. Replace the DEM with an original survey file.")
        if scale not in (None, 1) or offset not in (None, 0):
            fingerprint["encoding"] = [scale if scale is not None else 1., offset or 0.]
    if not wkt:
        evidence = "projection sidecar"
    metadata = Metadata(Origin(path), elevation, evidence, scale, offset, native=native_crs)
    return Source(path, crs, bounds, fingerprint, metadata)


def outside_crop(bounds, args):
    if args.update or not args.bbox:
        return False
    w, s, e, n = args.bbox
    return bounds[2] <= w or bounds[0] >= e or bounds[3] <= s or bounds[1] >= n


def freeze(source, elevation, evidence):
    fp = source.fingerprint.copy()
    fp["native_reference"] = fp["reference"]
    fp["reference"] = {"vertical_crs": elevation.vertical, "height_scale": elevation.meters_per_unit}
    fp["evidence"] = {"horizontal_from": source.metadata.horizontal_from, **evidence}
    return replace(source, fingerprint=fp, metadata=replace(source.metadata, elevation=elevation))


def attach_resolution(source, elevation, evidence, cloud_stat=None):
    meta = source.metadata
    origin = meta.origin
    if origin.url:
        url = urlsplit(origin.url)._replace(query="", fragment="").geturl()
        origin = replace(origin, url=url)
    resolved = Resolution(origin, source.crs.to_wkt(), meta.native.to_wkt(), elevation,
                          source.fingerprint.get("unit", ""), tuple(source.fingerprint.get("encoding", (1., 0.))),
                          json.dumps({"horizontal_from": meta.horizontal_from, **evidence}, sort_keys=True),
                          cloud_stat)
    return attach_record(source, resolved)


def attach_record(source, resolution):
    return replace(source, fingerprint={**source.fingerprint, "resolution": resolution.record()},
                   resolution=resolution)


def restore(source, fingerprint):
    """Retain saved decisions while rechecking the actual file and native tags."""
    if "resolution" in fingerprint:
        return attach_record(source, Resolution.from_record(fingerprint["resolution"]))
    if "evidence" in fingerprint:
        current = source.fingerprint.copy()
        current["native_reference"] = current["reference"]
        current["reference"] = fingerprint["reference"]
        current["evidence"] = fingerprint["evidence"]
        source = replace(source, fingerprint=current)
    return source


def identify_raster(origin, args):
    modern = args.auto_source_crs and bool(getattr(args, "survey_version", None))
    source = inspect_source(origin.path, args.auto_source_crs, modern=modern, crop_args=args if modern else None)
    meta = replace(source.metadata, origin=origin)
    source = replace(source, metadata=meta)
    if modern:
        if outside_crop(source.bounds, args) or "cloud" in source.fingerprint:
            return source
        elevation, evidence = elevation_resolution.resolve(
            origin, meta.native, source.crs, source.bounds, args,
            gt=source.fingerprint["geotransform"], band_unit=source.fingerprint["unit"])
        if args.survey_version >= RESOLUTION_VERSION:
            source = replace(source, metadata=replace(meta, elevation=elevation))
            return attach_resolution(source, elevation, evidence)
        return freeze(source, elevation, evidence)
    return replace(source, metadata=replace(meta, elevation=meta.elevation.with_defaults(args)))


def identify_cloud(origin, summary, args, stat=None):
    """Plan the exact aligned raster envelope without reading the points."""
    modern = args.auto_source_crs and bool(getattr(args, "survey_version", None))
    wkt = reference.crs_wkt(summary)
    crs = projection(origin.path, wkt, modern)
    xy = reference.horizontal_crs(crs) if args.auto_source_crs else crs.to_2d()
    if not xy.is_projected or len(xy.axis_info) != 2:
        raise ValueError("Cloud must use projected horizontal coordinates. Use a projected LAS/LAZ "
                         "from this survey or a standard USGS 1-meter DEM for ground.")
    unit, other = (axis.unit_conversion_factor for axis in xy.axis_info)
    if not unit or not math.isfinite(unit) or unit <= 0 or unit != other:
        raise ValueError("Unsupported horizontal units")
    cell = args.resolution/unit
    b = summary["bounds"]
    if any(not math.isfinite(b[k]) for k in ("minx", "miny", "maxx", "maxy")) or (
            b["minx"] > b["maxx"] or b["miny"] > b["maxy"]):
        raise ValueError("Invalid cloud bounds. Replace the tile with the original survey file.")
    x, y = math.floor(b["minx"]/cell), math.floor(b["miny"]/cell)
    w = math.floor(b["maxx"]/cell)-x+1
    h = math.floor(b["maxy"]/cell)-y+1
    if not summary.get("num_points") or min(w, h) <= 0:
        raise ValueError(f"Empty grid ({w} x {h}). Check the point count and extent.")
    grid = CloudGrid(x*cell, y*cell, w, h, cell, summary["num_points"])
    gt = (grid.left, cell, 0., grid.bottom+h*cell, 0., -cell)
    bounds = footprint(xy, gt, w, h, origin.path)
    if modern:
        if outside_crop(bounds, args):
            elevation, evidence_data = reference.Elevation(None, None, "outside", "outside"), {}
        else:
            elevation, evidence_data = elevation_resolution.resolve(origin, crs, xy, bounds, args)
    else:
        elevation = reference.cloud_height(crs, unit, args)
    evidence = "PDAL" if xy == crs.to_2d() else "legacy projection match"
    if not wkt:
        evidence = "projection sidecar"
    meta = Metadata(origin, elevation, evidence, grid=grid, native=crs)
    fp = {"path": str(origin.path), "crs_wkt": xy.to_wkt(), "bounds": bounds,
          "geotransform": gt, "shape": [w, h]}
    if stat is not None:
        fp.update(size=stat.st_size, mtime=stat.st_mtime_ns)
    if args.auto_source_crs:
        fp["reference"] = {"vertical_crs": elevation.vertical, "height_scale": elevation.meters_per_unit}
    source = Source(origin.path, xy, bounds, fp, meta)
    if modern and args.survey_version >= RESOLUTION_VERSION and elevation.vertical:
        cloud_stat = (stat.st_size, stat.st_mtime_ns) if stat is not None else None
        return attach_resolution(source, elevation, evidence_data, cloud_stat)
    if modern:
        fp["evidence"] = dict(evidence_data, horizontal_from=evidence)
    return source


def validate_grid(source):
    grid = source.metadata.grid
    if grid.width * grid.height > MAX_CELLS:
        spacing = grid.cell * source.crs.axis_info[0].unit_conversion_factor
        coarser = math.ceil(1.01 * spacing * math.sqrt(grid.width * grid.height / MAX_CELLS) * 10) / 10
        raise ActionRequired(f"The lidar would create an oversized grid ({grid.width:,} × {grid.height:,} cells).",
                             f"Try --resolution {coarser:g} for coarser terrain, or use smaller lidar tiles "
                             "to keep the requested detail. The output crop does not shrink the input grid.")


def raster_view(path, native, args):
    """Use the writer's actual georeferencing, retaining the native input evidence."""
    raster = inspect_source(path, args.auto_source_crs, modern=bool(getattr(args, "survey_version", None)))
    if args.auto_source_crs and (raster.vertical_crs != native.vertical_crs or
                                 raster.height_scale(None) != native.metadata.raster_scale(args)):
        raise ValueError(f"{native.name}: cached raster height metadata differs from its source")
    if native.resolution:
        if (not raster.fingerprint.get("raster_cache_key")
                or raster.fingerprint["raster_cache_key"] != path.parent.name
                or not reference.compatible_xy(raster.crs, native.crs)
                or raster.fingerprint["shape"] != native.fingerprint["shape"]
                # GDAL can round origins to about 15 significant digits.
                or not np.allclose(raster.fingerprint["geotransform"], native.fingerprint["geotransform"],
                                   rtol=1e-14, atol=1e-8)
                or "encoding" in raster.fingerprint):
            raise ValueError("Cached raster differs from its resolved source. Use a fresh --cache-dir for a new build.")
        raster = attach_record(raster, native.resolution)
    elif "evidence" in native.fingerprint:
        raster = freeze(raster, raster.metadata.elevation, native.fingerprint["evidence"])
    return replace(raster, metadata=native.metadata)
