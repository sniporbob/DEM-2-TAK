"""Per-file resolution. A map's XY units are never evidence for its heights."""
import hashlib
import math
import re

from pyproj import CRS

from input_diagnostics import ActionRequired
import source_reference as ref
from terrain_core import HEIGHT_SCALES
import usgs_metadata as usgs


def standard_dem(origin, xy, bounds, gt):
    if gt is None or not xy.is_projected:
        return False
    if not re.match(r"^(?:USGS_(?:1M_\d{1,2}_x\d+y\d+_|one_meter_)|(?:USGS_)?S1M_n\d+e\d+_)", origin.path.name, re.I):
        return False
    if origin.url and not any(p in origin.url for p in ("/Elevation/1m/", "/Elevation/S1M/", "/Elevation/1M/")):
        return False
    west, south, east, north = bounds
    return (-126 < west < east < -65 and 24 < south < north < 51
            and xy.geodetic_crs.to_epsg() in (4269, 6318, 4152)
            and all(math.isclose(math.hypot(gt[i], gt[i+3]) * xy.axis_info[0].unit_conversion_factor,
                                 1, rel_tol=0.001) for i in (1, 2)))


def workunit_height(row):
    value = row["vert_crs"].strip()
    if value.lower() in ("", "unknown", "undefined"):
        return None, None
    if value == "Ellipsoidal":
        return "HAE", None
    if value.isdigit():
        crs = CRS.from_epsg(value)
        if crs.is_vertical and crs.axis_info[0].direction == "up":
            axis = crs.axis_info[0].unit_conversion_factor
            if crs.datum == ref.vertical_datum(5703):
                return "EPSG:5703", axis
            if axis == 1:
                return f"EPSG:{value}", axis
    raise ValueError(f"Unsupported USGS height reference {value}. Choose another survey or a standard 1-meter DEM.")


def height_label(vertical):
    if vertical == "HAE":
        return "height above the source ellipsoid"
    return CRS(vertical).name


def unit_label(factor, generic=False):
    if generic:
        return "feet (type unspecified)"
    unit = min(HEIGHT_SCALES, key=lambda name: abs(HEIGHT_SCALES[name] - factor))
    return {"meters": "meters", "feet": "international feet", "us-survey-feet": "US survey feet"}[unit]


def resolve(origin, native, xy, bounds, args, *, gt=None, band_unit=""):
    cloud = gt is None
    tagged = ref.tagged_height(native, band_unit, allow_unconfirmed=True)
    vertical, scale = tagged.vertical, tagged.meters_per_unit
    datum_from, units_from = tagged.datum_from, tagged.units_from
    generic = ref.generic_foot(band_unit) and len(native.axis_info) < 3
    if len(native.axis_info) == 3:
        units_from = "axis"
    evidence = {}
    if origin.url:
        evidence["url"] = origin.url.split("?")[0].split("#")[0]
    conflict = ("Restore the tile and its matching metadata from the original USGS list. "
                "If the original files still disagree, use a different survey.")

    def merge(label, datum, factor, vague=False):
        nonlocal vertical, scale, datum_from, units_from, generic
        if datum:
            if vertical and vertical != datum:
                raise ActionRequired(f"Height references disagree. {datum_from} says {height_label(vertical)} "
                                     f"and {label} says {height_label(datum)}.", conflict)
            if not vertical:
                vertical, datum_from = datum, label
        if factor:
            if scale and not math.isclose(scale, factor, rel_tol=1e-9) and not (
                    (generic or vague) and ref.foot(scale) and ref.foot(factor)):
                raise ActionRequired(f"Elevation units disagree. {units_from} says {unit_label(scale, generic)} "
                                     f"and {label} says {unit_label(factor, vague)}.", conflict)
            if not scale or (generic and not vague):
                scale, units_from, generic = factor, label, vague

    def merge_xml(label, data, sha_key):
        declarations = [] if getattr(args, "survey_version", None) == ref.RESOLUTION_VERSION else None
        for item in usgs.xml_heights(data, bounds, cloud, xy, declarations):
            merge(label, *item)
            evidence[sha_key] = hashlib.sha256(data).hexdigest()
        if declarations:
            evidence.setdefault("xml_height_fields", {})[label] = declarations

    if standard_dem(origin, xy, bounds, gt):
        merge("USGS 1-meter DEM", "EPSG:5703", 1.)
    for path in dict.fromkeys((origin.path.with_suffix(origin.path.suffix + ".xml"),
                               origin.path.with_suffix(".xml"))):
        if path.is_file():
            with path.open("rb") as stream:
                data = stream.read(usgs.MAX_XML + 1)
            merge_xml(path.name, data, path.name)

    surveys = getattr(args, "surveys", None) or usgs.Surveys(args)
    row, xml = surveys.lookup(origin, cloud, xy, bounds, not vertical or not scale or generic)
    if row:
        label = "USGS " + row["workunit"]
        evidence.update({k: row[k] for k in ("workunit", "workunit_id", "horiz_crs", "vert_crs")})
        merge(label, *workunit_height(row))
        if xml:
            merge_xml("survey XML", xml, "survey_xml")
        if getattr(args, "survey_version", None) == ref.RESOLUTION_VERSION:
            evidence["metadata_link"] = row.get("metadata_link", "")
    if ref.ellipsoid_label(native) and vertical != "HAE":
        raise ActionRequired("Unconfirmed ellipsoid height. The file labels its heights but leaves the reference undefined.",
                             "Use the file’s original USGS URL or restore its matching survey XML. "
                             "If the height reference is still unclear, choose another survey.")
    if args.explicit_vertical_crs and not vertical:
        merge("option", args.vertical_crs, None)
    if args.explicit_height_units and (not scale or generic):
        merge("option", None, HEIGHT_SCALES[args.height_units])
    if not vertical or not scale or generic:
        missing = []
        if not vertical:
            missing.append("height reference")
        if not scale or generic:
            missing.append("foot type" if generic else "elevation units")
        if origin.url:
            remedy = "Verify the original link and retry online with --metadata refresh."
        else:
            remedy = "For a USGS download, keep its original filename and add --source-urls urls.txt using its download list."
        raise ActionRequired(f"Unverified {' and '.join(missing)}. The file can be located on the map.",
                             f"{remedy} Restore the matching survey XML if one came with the file. "
                             "If the survey still lacks this information, choose another survey. "
                             "For ground only, use a standard USGS 1-meter DEM.")
    elevation = ref.Elevation(vertical, scale, datum_from, units_from)
    evidence.update(datum_from=datum_from, units_from=units_from, vertical=vertical, meters_per_unit=scale)
    return elevation, evidence
