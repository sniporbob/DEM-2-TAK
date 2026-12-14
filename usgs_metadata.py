"""Look up exact USGS 3DEP work-unit folders. No coordinate queries or uploads."""
from collections import defaultdict
import csv
from functools import lru_cache
import gzip
import hashlib
import io
from http.client import HTTPException
import json
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from xml.etree import ElementTree as ET

from pyproj import CRS

import source_reference as ref

BUCKET = "https://prd-tnm.s3.amazonaws.com/"
PREFIX = "StagedProducts/Elevation/metadata/"
CATALOG = BUCKET + PREFIX + "WESM.csv"
SNAPSHOT = Path(__file__).with_name("data") / "WESM.csv.gz"
MAX_XML = 4 * 1024 * 1024
MAX_CSV = 16 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, limit):
    if not url.startswith(BUCKET):
        raise ValueError("Unexpected metadata host")
    with build_opener(NoRedirect()).open(url, timeout=15) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("USGS metadata exceeds the size limit")
    return data


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        part = Path(tmp) / path.name
        part.write_bytes(data)
        part.replace(path)


def folder(url, *, link=False):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.port not in (443, None):
        return None
    host, path = parts.hostname, unquote(parts.path).strip("/")
    if re.fullmatch(r"prd-tnm\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", host or ""):
        host = "prd-tnm"
    elif re.fullmatch(r"s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", host or "") and path.startswith("prd-tnm/"):
        host, path = "prd-tnm", path[8:]
    if link and host == "prd-tnm" and path in ("", "index.html"):
        prefixes = parse_qs(parts.query).get("prefix", [])
        if len(prefixes) != 1:
            return None
        path = prefixes[0].strip("/")
    if any(piece in ("", ".", "..") for piece in path.split("/")) or "\\" in path:
        return None
    return host, path


def index(data):
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    keys = {"workunit", "workunit_id", "horiz_crs", "vert_crs", "metadata_link",
            "lpc_link", "sourcedem_link"}
    if not keys.issubset(reader.fieldnames or ()):
        raise ValueError("Missing work-unit catalog columns")
    rows = defaultdict(list)
    for row in reader:
        if None in row or None in row.values() or not row["workunit"]:
            raise ValueError("Incomplete work-unit record")
        for kind in ("lpc", "sourcedem"):
            link = folder(row[kind + "_link"], link=True)
            if link:
                rows[kind, *link].append(row)
    if not rows:
        raise ValueError("Empty work-unit catalog")
    return rows


@lru_cache(maxsize=1)
def bundled():
    return index(gzip.decompress(SNAPSHOT.read_bytes()))


def locate(url, cloud):
    parsed = folder(url)
    if not parsed:
        return None
    host, path = parsed
    root, _, filename = path.rpartition("/")
    if cloud:
        if host != "rockyweb.usgs.gov" or "/LPC/Projects/" not in path:
            return None
        kind, subdirs = "lpc", ("las", "laz")
    else:
        if host != "prd-tnm" or not path.startswith("StagedProducts/Elevation/OPR/Projects/"):
            return None
        kind, subdirs = "sourcedem", ("tif", "tiff")
    if root.split("/")[-1].lower() in subdirs:
        root = root.rsplit("/", 1)[0]
    if Path(filename).suffix.lower()[1:] not in subdirs:
        return None
    return kind, host, root


def overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def match(rows, key, xy, bounds):
    choices = rows.get(key, ())
    if not choices:
        return None
    if len(choices) > 1:
        # Some WESM rows point to another survey's folder. Never pick by order.
        choices = [row for row in choices if row["workunit"] == key[2].split("/")[-1]
                   and row["horiz_crs"].isdigit()
                   and ref.compatible_xy(xy, CRS.from_epsg(row["horiz_crs"]))]
    if len(choices) != 1:
        raise ValueError("Ambiguous USGS work-unit folder. Restore the survey sidecars or choose another survey.")
    row = choices[0]
    code = row["horiz_crs"].strip()
    if not code.isdigit():
        return None
    expected = CRS.from_epsg(code)
    if not ref.compatible_xy(xy, expected):
        raise ValueError("Map projection disagrees with the USGS work unit. Check the original URL list "
                         "and restore the matching tile and sidecars.")
    area = expected.area_of_use
    if area and area.west < area.east and not overlap(bounds, area.bounds):
        raise ValueError("Tile falls outside the USGS projection area. Check its location and original URL.")
    return row


def xml_root(data):
    # Some USGS FGDC exports declare the public DTD. Strip that single
    # declaration without retrieving it. Reject internal subsets and entities.
    data = re.sub(br'<!DOCTYPE\s+metadata\s+SYSTEM\s+"https?://[^"<>\[\]]+/fgdc-std-001-1998.dtd"\s*>',
                  b"", data, count=1)
    if len(data) > MAX_XML or b"\x00" in data or re.search(br"<!\s*(?:ENTITY|DOCTYPE)", data, re.I):
        raise ValueError("Unsupported or oversized XML document")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError) as error:
        raise ValueError("Invalid XML document") from error
    for element in root.iter():
        element.tag = element.tag.split("}")[-1].lower()
    return root


def xml_candidate(keys, prefix, cloud):
    """Prefer the single product record over a general project description."""
    ranked = defaultdict(list)
    for key in keys:
        if not key.startswith(prefix) or ".." in key.split("/"):
            continue
        name = key[len(prefix):].lower()
        if "/" in name or not name.endswith(".xml") or any(
                word in name for word in (".shp", "breakline", "boundary", "contour", "intensity", "index")):
            continue
        dem = re.search(r"(?:^|[_. -])(?:dem|dtm|bareearth)(?:[_. -]|$)", name)
        lpc = re.search(r"(?:^|[_. -])(?:lpc|las|laz|pointcloud)(?:[_. -]|$)", name)
        if dem and not cloud or lpc and cloud:
            ranked[0].append(key)
        elif not (dem or lpc) and "project" in name:
            ranked[1].append(key)
    if ranked:
        best = ranked[min(ranked)]
        if len(best) == 1:
            return best[0]
    return None


def survey_xml(row, cloud):
    parsed = folder(row["metadata_link"], link=True)
    if not parsed or parsed[0] != "prd-tnm" or not parsed[1].startswith(PREFIX):
        return None
    prefix = parsed[1] + "/best_use_xml/"
    listing = xml_root(fetch(BUCKET + "?list-type=2&prefix=" + quote(prefix) + "&max-keys=150", MAX_XML))
    if listing.findtext("istruncated", "").lower() == "true":
        return None
    key = xml_candidate([e.text or "" for e in listing.iter("key")], prefix, cloud)
    if key:
        data = fetch(BUCKET + quote(key), MAX_XML)
        xml_root(data)
        return data
    return None


class Surveys:
    """One read-only catalog selection per job and one XML request per work unit."""
    def __init__(self, args, online=False):
        self.cache = (args.cache_dir or args.output.parent / ".dem2tak") / "metadata"
        self.refresh = args.metadata == "refresh"
        self.online = self.refresh or (online and args.metadata == "auto")
        self.lock = threading.Lock()
        self.rows = None
        self.documents = {}

    @staticmethod
    def validated(data):
        rows = index(data)
        if len(rows) < len(bundled()) // 2 or not data.endswith(b"\n"):
            raise ValueError("Incomplete USGS catalog response")
        return rows

    def catalog(self):
        path = self.cache / "WESM.csv"
        if self.rows is None:
            if self.refresh or (self.online and not path.is_file()):
                try:
                    data = fetch(CATALOG, MAX_CSV)
                    rows = self.validated(data)
                    publish(path, data)
                    self.rows = rows
                except (OSError, ValueError, HTTPException, csv.Error) as error:
                    print(f"WARNING: USGS catalog refresh failed ({error}). Trying saved metadata.", flush=True)
            if self.rows is None and path.is_file():
                try:
                    self.rows = self.validated(path.read_bytes())
                except (OSError, ValueError, HTTPException, csv.Error):
                    print("WARNING: Unreadable cached catalog. Using bundled USGS metadata.", flush=True)
            if self.rows is None:
                self.rows = bundled()
        return self.rows

    def lookup(self, origin, cloud, xy, bounds, need_xml):
        key = locate(origin.url, cloud) if origin.url else None
        if not key:
            return None, None
        with self.lock:
            row = match(self.catalog(), key, xy, bounds)
            if row is None:
                return None, None
            identity = hashlib.sha256(json.dumps([key, row["workunit_id"], row["metadata_link"]]).encode()).hexdigest()
            path = self.cache / (identity + ".xml")
            if identity not in self.documents:
                data = None
                if path.is_file():
                    try:
                        saved = path.read_bytes()
                        xml_root(saved)
                        data = saved
                    except (OSError, ValueError):
                        print("WARNING: Unreadable cached survey XML. Retrying if online.", flush=True)
                if self.online and need_xml and (self.refresh or data is None):
                    try:
                        found = survey_xml(row, cloud)
                        if found:
                            publish(path, found)
                            data = found
                    except (OSError, ValueError, HTTPException) as error:
                        print(f"WARNING: {row['workunit']} survey XML unavailable ({error}).", flush=True)
                if need_xml or data:
                    self.documents[identity] = data
            return row, self.documents.get(identity)


def xml_heights(data, bounds, cloud, xy=None, declarations=None):
    """Only vertical fields of a matching FGDC record describe elevation."""
    root = xml_root(data)
    title = root.findtext("./idinfo/citation/citeinfo/title", "").lower()
    if any(w in title for w in ("breakline", "contour", "intensity", "tile index", "boundary")):
        return
    if cloud and ("bare earth" in title or "dem" in title.split()):
        return
    if not cloud and ("point cloud" in title or "classified las" in title):
        return
    extent = root.find("./idinfo/spdom/bounding")
    if extent is not None:
        box = tuple(float(extent.findtext(tag, "nan")) for tag in ("westbc", "southbc", "eastbc", "northbc"))
        if not (-180 <= box[0] < box[2] <= 180 and -90 <= box[1] < box[3] <= 90 and overlap(box, bounds)):
            raise ValueError("Survey XML does not cover this tile. Restore the matching survey metadata.")
    if xy is not None:
        name = ref.normalized_name(root.findtext("./spref/horizsys/geodetic/horizdn", ""))
        # Check explicit realizations only. A generic NAD83 label is not enough
        # to establish or contradict a particular realization.
        if "nad83" in name or "nad1983" in name or "northamericandatumof1983" in name:
            realization = 4152 if "harn" in name else 6318 if "2011" in name else None
            if realization and xy.geodetic_crs and xy.geodetic_crs.to_epsg() not in (None, realization):
                raise ValueError("Survey XML disagrees with the file's map reference. Restore the matching metadata.")
        planar = ref.normalized_name(root.findtext("./spref/horizsys/planar/planci/plandu", ""))
        factor = ref.UNIT_SCALES.get(planar)
        if factor and xy.is_projected:
            native = xy.axis_info[0].unit_conversion_factor
            if not (abs(native - factor) < 1e-9 or (ref.generic_foot(planar) and ref.foot(native))):
                raise ValueError("Survey XML disagrees with the file's map units. Restore the matching metadata.")
    for alt in root.findall("./spref/vertdef/altsys"):
        datum_label = alt.findtext("altdatum", "").strip()
        units_label = alt.findtext("altunits", "").strip()
        datum = ref.normalized_name(datum_label)
        units = ref.normalized_name(units_label)
        vertical = None
        if datum.startswith(("navd88", "northamericanverticaldatumof1988", "northamericanverticaldatum1988")):
            vertical = "EPSG:5703"
        elif datum.startswith(("prvd02", "puertoricoverticaldatumof2002", "puertoricoverticaldatum2002")):
            vertical = "EPSG:6641"
        elif datum in {"ellipsoid", "ellipsoidal", "ellipsoidheight", "ellipsoidalheight", "hae"}:
            vertical = "HAE"
        elif datum not in ("", "unknown", "undefined"):
            raise ValueError("Unrecognized height reference in survey XML. Check the matching survey or use another DEM.")
        if units not in ref.UNIT_SCALES and units not in ("", "unknown", "undefined"):
            raise ValueError("Unrecognized survey elevation units. Restore the original survey metadata.")
        if declarations is not None:
            declarations.append({"altdatum": datum_label, "altunits": units_label})
        yield vertical, ref.UNIT_SCALES.get(units), ref.generic_foot(units)
