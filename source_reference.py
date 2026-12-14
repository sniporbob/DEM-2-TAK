"""Interpret the CRS and elevation units declared by a source file."""

from dataclasses import dataclass
from functools import lru_cache
import math
import re

from pyproj import CRS
from pyproj.exceptions import CRSError
from pyproj.crs import CompoundCRS

from terrain_core import HEIGHT_SCALES


RESOLUTION_VERSION = 2
IDENTITY = "DEM2TAK_CLOUD"
CLOUD_VERTICAL = "DEM2TAK_VERTICAL"
CLOUD_HEIGHT_SCALE = "DEM2TAK_HEIGHT_SCALE"
UNIT_SCALES = {
    **dict.fromkeys(("m", "meter", "meters", "metre", "metres"), HEIGHT_SCALES["meters"]),
    **dict.fromkeys(("ft", "foot", "feet", "internationalfoot", "internationalfeet", "footinternational",
                     "feetinternational", "ftint", "intft", "internationalft"), HEIGHT_SCALES["feet"]),
    **dict.fromkeys(("ftus", "usft", "usfoot", "usfeet", "ftussurvey", "footus", "feetus", "ussurveyft", "ussurveyfoot", "ussurveyfeet",
                     "surveyfoot", "surveyfeet"),
                    HEIGHT_SCALES["us-survey-feet"]),
}


def crs_wkt(info):
    srs = info.get("srs") or {}
    return srs.get("compoundwkt") or srs.get("wkt")


def richest_crs(*records):
    """Collect PDAL reader and summary encodings before choosing a representation."""
    choices, verticals = [], []
    seen = set()
    for info in records:
        if not isinstance(info, dict):
            continue
        srs = info.get("srs") or {}
        if not isinstance(srs, dict):
            srs = {"wkt": srs}
        for raw in (srs.get("compoundwkt"), info.get("comp_spatialreference"),
                    srs.get("wkt"), info.get("spatialreference"), srs.get("json"),
                    srs.get("projjson"), srs.get("horizontal"), srs.get("vertical")):
            if not raw or str(raw) in seen:
                continue
            seen.add(str(raw))
            try:
                c = CRS(raw)
            except (CRSError, TypeError, ValueError):
                continue
            if c.is_vertical and not c.is_compound:
                verticals.append(c)
                continue
            if not (c.is_projected or c.is_geographic):
                continue
            choices.append(c)
    if not choices:
        return None
    best = max(choices, key=lambda c: len(c.axis_info))
    for vertical in verticals:
        combined = CompoundCRS("LAS horizontal and vertical references", [best.to_2d(), vertical])
        combined = CRS.from_wkt(combined.to_wkt())
        if len(best.axis_info) == 2:
            best = combined
        else:
            choices.append(combined)
    for c in choices:
        if c is best:
            continue
        if not compatible_xy(best, c):
            raise ValueError("Conflicting map projections in the file. Restore the original survey file.")
        if len(c.axis_info) == 3 and not compatible_heights(best, c):
            raise ValueError("Conflicting elevation references in the file. Restore the original survey file.")
    return best.to_wkt()


def compatible_heights(first, second):
    a, b = height_reference(first), height_reference(second)
    return a[0] == b[0] and math.isclose(a[1], b[1], rel_tol=1e-9)


def compatible_xy(first, second):
    def base(c):
        xy = c.to_2d()
        return xy.source_crs if xy.is_bound else xy
    a, b = base(first), base(second)
    return a.equals(b, ignore_axis_order=True) or (
        horizontal_crs(a).equals(horizontal_crs(b), ignore_axis_order=True))


def normalized_name(value):
    return re.sub(r"[^a-z0-9]", "", value.lower())


def horizontal_crs(crs):
    xy = crs.to_2d()
    base = xy.geodetic_crs
    if not xy.is_projected or base is None or xy.datum.name.lower() not in {"unnamed", "unknown"}:
        return xy
    # Some older USGS LAS GeoKeys spell out HARN but leave the base datum unnamed.
    # Require both that explicit label and a unique EPSG match for the projection.
    label = normalized_name(base.name.removeprefix("datum:"))
    if label not in {"dnorthamerican1983harn", "nad83harn", "nad83highaccuracyreferencenetwork"}:
        return xy
    matches = xy.list_authority("EPSG", min_confidence=70)
    if len(matches) == 1:
        canonical = CRS.from_epsg(matches[0].code)
        if canonical.geodetic_crs.to_epsg() == 4152:
            print(f"Recognized legacy {xy.name} as EPSG:{matches[0].code} from its HARN label and projection.",
                  flush=True)
            return canonical
    return xy


@lru_cache(maxsize=2)
def vertical_datum(code):
    return CRS.from_epsg(code).datum


def generic_foot(unit):
    return normalized_name(unit) in {"ft", "foot", "feet"}


def foot(scale):
    return any(math.isclose(scale, f, rel_tol=1e-9) for f in (0.3048, 1200 / 3937))


def ellipsoid_label(crs):
    return any(c.is_vertical and normalized_name(c.name) in {"ellipsoidheight", "ellipsoidalheight"}
               and normalized_name(c.datum.name) in {"unknown", "unnamed"} for c in crs.sub_crs_list)


def height_reference(crs, band_unit="", *, allow_unconfirmed=False):
    """Return a meter-based vertical reference and native Z-to-meter scale, if tagged."""
    vertical = next((part for part in crs.sub_crs_list if part.is_vertical), None)
    axis_scale = None
    reference = None
    if len(crs.axis_info) == 3:
        axis = crs.axis_info[2]
        axis_scale = axis.unit_conversion_factor
        if axis.direction != "up" or not any(math.isclose(axis_scale, f, rel_tol=1e-9)
                                              for f in HEIGHT_SCALES.values()):
            raise ValueError("Unsupported vertical axis or units")
        if vertical is None:
            reference = "HAE"
    if vertical is not None:
        for code in (5703, 5773):
            if vertical.datum == vertical_datum(code):
                reference = f"EPSG:{code}"
                break
        if reference is None and axis_scale == 1:
            code = vertical.to_epsg()
            if code is not None:
                reference = f"EPSG:{code}"
        if reference is None and not (allow_unconfirmed and ellipsoid_label(crs)):
            raise ValueError(f"Unsupported tagged vertical reference {vertical.name}. "
                             "Choose a different survey or a standard USGS 1-meter DEM.")

    label = normalized_name(band_unit)
    band_scale = UNIT_SCALES.get(label)
    if label and label not in {"unknown", "undefined"} and band_scale is None:
        raise ValueError(f"Unsupported raster elevation units {band_unit!r}")
    if band_scale is not None and axis_scale is not None and not math.isclose(band_scale, axis_scale, rel_tol=1e-9):
        if generic_foot(band_unit) and foot(axis_scale):
            return reference, axis_scale
        raise ValueError(f"Raster band units {band_unit!r} disagree with its vertical CRS units "
                         f"({crs.axis_info[2].unit_name}). Download a fresh copy or choose a different survey.")
    return reference, band_scale or axis_scale


@dataclass(frozen=True)
class Elevation:
    """Native height interpretation, before any cloud-to-raster normalization."""
    vertical: str | None
    meters_per_unit: float | None
    datum_from: str
    units_from: str

    @property
    def assumptions(self):
        return tuple(name for name, evidence in (
            ("vertical datum", self.datum_from), ("height units", self.units_from)
        ) if evidence in ("default", "missing"))

    def with_defaults(self, args):
        return Elevation(
            self.vertical or args.vertical_crs,
            self.meters_per_unit or HEIGHT_SCALES[args.height_units],
            self.datum_from if self.vertical else ("option" if args.explicit_vertical_crs else "default"),
            self.units_from if self.meters_per_unit else ("option" if args.explicit_height_units else "default"),
        )


def tagged_height(crs, band_unit="", *, allow_unconfirmed=False):
    datum, factor = height_reference(crs, band_unit, allow_unconfirmed=allow_unconfirmed)
    evidence = "band" if normalized_name(band_unit) in UNIT_SCALES else "axis"
    return Elevation(datum, factor, "CRS" if datum else "missing", evidence if factor else "missing")


def raster_height(dataset, native_crs, unit, cloud, automatic):
    if not automatic:
        return Elevation(None, None, "saved settings", "saved settings")
    scale = dataset.GetMetadataItem(CLOUD_HEIGHT_SCALE) if cloud else None
    if scale is None:
        return tagged_height(native_crs, unit)
    vertical = dataset.GetMetadataItem(CLOUD_VERTICAL)
    scale = float(scale)
    if not vertical or scale not in HEIGHT_SCALES.values():
        raise ValueError("Incomplete elevation metadata in cached cloud raster")
    return Elevation(vertical, scale, "cloud raster", "cloud raster")


def cloud_height(crs, unit, args):
    """Resolve the native Z scale once for all outputs from a LAS or LAZ."""
    if args.auto_source_crs:
        tagged = tagged_height(crs)
        if tagged.meters_per_unit is None and not math.isclose(unit, 1.) and not args.explicit_height_units:
            raise ValueError("Non-meter XY and untagged Z. Verify and specify --height-units")
        return tagged.with_defaults(args)
    # Jobs predating per-file CRS detection stored their raster heights in
    # the requested output units. Retain those checks and that cache format.
    if len(crs.axis_info) > 2:
        z = crs.axis_info[2]
        if z.direction != "up" or not any(math.isclose(z.unit_conversion_factor, v, rel_tol=1e-9)
                                          for v in HEIGHT_SCALES.values()):
            raise ValueError("Unsupported vertical axis or units")
        vert = next((c for c in crs.sub_crs_list if c.is_vertical), None)
        if vert is not None:
            if args.vertical_crs == "HAE" or vert.datum != CRS(args.vertical_crs).datum:
                raise ValueError(f"Cloud vertical datum {vert.name} disagrees with --vertical-crs {args.vertical_crs}")
        elif args.vertical_crs != "HAE":
            raise ValueError("Cloud declares 3D ellipsoidal heights; check --vertical-crs HAE")
        return Elevation(args.vertical_crs, z.unit_conversion_factor, "saved settings", "axis")
    if not math.isclose(unit, 1.) and not args.explicit_height_units:
        raise ValueError("Non-meter XY and untagged Z. Verify and specify --height-units")
    return Elevation(args.vertical_crs, HEIGHT_SCALES[args.height_units], "saved settings", "saved settings")
