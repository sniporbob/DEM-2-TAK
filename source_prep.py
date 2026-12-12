"""Optional HTTPS download and PDAL rasterization before the normal raster catalog."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from functools import partial
from collections import deque
from itertools import count
import copy
import hashlib
import http.client
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.error import HTTPError

import numpy as np
from osgeo import gdal
from pyproj import CRS

from terrain_core import HEIGHT_SCALES

CLOUD = {".las", ".laz"}
RASTER = {".tif", ".tiff"}
IDENTITY = "DEM2TAK_CLOUD"
MAX_CELLS = 64_000_000


def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def check_url(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    bucket = r"(?:prd-tnm|usgs-lidar-public)"
    s3 = r"s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com"
    allowed = (host.endswith(".usgs.gov") or host.endswith(".nationalmap.gov")
               or re.fullmatch(bucket + r"\." + s3, host)
               or (re.fullmatch(s3, host) and re.match("/" + bucket + "/", parts.path)))
    if (parts.scheme != "https" or not allowed or parts.port not in (None, 443)
            or parts.username is not None or ".." in unquote(parts.path).split("/")):
        raise ValueError("Expected a direct USGS HTTPS link or supported USGS S3 bucket: " + host)


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def destination(url, cache):
    check_url(url)
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    if (Path(name).suffix.lower() not in RASTER | CLOUD or
            not re.fullmatch(r"[a-zA-Z0-9_ .()+-]+", name)):
        raise ValueError("Expected a direct .tif/.tiff/.las/.laz URL: " + name)
    return cache / "downloads" / key(url) / name


@contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"Cache entry locked. Only if all jobs have stopped, remove {lock}") from None
    try:
        yield
    finally:
        lock.rmdir()


def signature(path, suffix):
    with path.open("rb") as stream:
        magic = stream.read(4)
    allowed = (b"LASF",) if suffix in CLOUD else (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+")
    if magic not in allowed:
        raise ValueError(f"Invalid file signature (possibly an HTML error page): {path}")


def transfer(url, path, stop, on_start=None):
    part = path.with_suffix(".part")
    state = path.with_suffix(".etag")
    headers = {"Accept-Encoding": "identity", "User-Agent": "DEM-2-TAK/1.7"}
    size = part.stat().st_size if part.exists() else 0
    tag = state.read_text() if state.exists() else ""
    if size and re.fullmatch(r'"[^"\r\n]*"', tag):
        headers.update({"Range": f"bytes={size}-", "If-Range": tag})
    req = Request(url, headers=headers)
    with build_opener(Redirect()).open(req, timeout=60) as response:
        h = response.headers
        if h.get("Content-Encoding", "identity") != "identity":
            raise ValueError("Unexpected HTTP content encoding")
        etag = h.get("ETag", "")
        if response.status == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", h.get("Content-Range", ""))
            if ("Range" not in headers or etag != tag or not match or
                    int(match[1]) != size or int(match[2])+1 != int(match[3]) or size >= int(match[3])):
                state.unlink(missing_ok=True)
                raise OSError("Invalid partial response, restarting download")
            expected = int(match[3])
            mode = "ab"
        elif response.status == 200:
            expected = int(h["Content-Length"]) if "Content-Length" in h else None
            if expected is None and h.get("Transfer-Encoding", "").lower() != "chunked":
                raise OSError("Response has no verifiable length or chunk framing")
            mode = "wb"
        else:
            raise OSError(f"Unexpected HTTP status {response.status}")
        if on_start is not None:
            on_start()
        with part.open(mode) as out:
            if mode == "wb":
                state.write_text(etag)
            tick = time.monotonic()
            while not stop.is_set():
                block = response.read(1024*1024)
                if not block:
                    break
                out.write(block)
                if time.monotonic() - tick >= 15:
                    total = f" / {expected/2**20:,.1f}" if expected else ""
                    print(f"{path.name}: {out.tell()/2**20:,.1f}{total} MiB", flush=True)
                    tick = time.monotonic()
            else:
                raise RuntimeError("Download interrupted")
    if expected is not None and part.stat().st_size != expected:
        raise OSError("Incomplete download")
    try:
        signature(part, path.suffix.lower())
    except ValueError:
        part.unlink()
        raise
    part.replace(path)
    state.unlink(missing_ok=True)


def retry_after_seconds(value):
    """Accept delta seconds and HTTP dates. Return zero for absent or invalid hints."""
    if not value:
        return 0
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]+", value):
            seconds = int(value)
            return seconds if math.isfinite(seconds) else 0
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(0, math.ceil(date.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        pass
    return 0


def by_host_turns(remote):
    """Submit different hosts early while keeping each host's own list order."""
    groups = {}
    for url, path in remote.items():
        groups.setdefault(urlsplit(url).hostname, deque()).append((url, path))
    waiting = deque(groups.values())
    while waiting:
        group = waiting.popleft()
        yield group.popleft()
        if group:
            waiting.append(group)


class DownloadSchedule:
    """Space new requests and retries, with a shared cooldown after HTTP 429."""
    INITIAL_BACKOFF = 30
    MAX_BACKOFF = 300

    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_start = 0.
        self.backoff = self.INITIAL_BACKOFF
        self.created = time.monotonic()

    def wait_to_start(self, stop, host, filename, attempt):
        while True:
            with self.lock:
                if stop.is_set():
                    raise RuntimeError("Download interrupted")
                now = time.monotonic()
                delay = self.next_start - now
                if delay <= 0:
                    self.next_start = now + self.interval
                    print(f"[+{now-self.created:.1f}s] Starting {host}/{filename} (attempt {attempt})", flush=True)
                    return
            stop.wait(min(delay, threading.TIMEOUT_MAX))

    def download_started(self):
        # An overlapping response can succeed during a cooldown. Keep the
        # current deadline and reset the backoff for the next 429.
        with self.lock:
            self.backoff = self.INITIAL_BACKOFF

    def throttled(self, retry_after, host, filename, attempt):
        hint = retry_after_seconds(retry_after)
        with self.lock:
            now = time.monotonic()
            self.next_start = max(self.next_start, now + max(self.backoff, hint))
            self.backoff = min(2 * self.backoff, self.MAX_BACKOFF)
            print(f"[+{now-self.created:.1f}s] HTTP 429 for {host}/{filename} "
                  f"(attempt {attempt}). Next start at or after +{self.next_start-self.created:.1f}s.",
                  flush=True)


def download(item, stop, schedule):
    url, path = item
    host = urlsplit(url).hostname
    with exclusive(path):
        if path.exists():
            signature(path, path.suffix.lower())
            return path
        failures = 0
        for attempt in count(1):
            schedule.wait_to_start(stop, host, path.name, attempt)
            try:
                transfer(url, path, stop, on_start=schedule.download_started)
                return path
            except (OSError, http.client.HTTPException) as error:
                if isinstance(error, HTTPError):
                    error.close()
                    if error.code == 429:
                        schedule.throttled((error.headers or {}).get("Retry-After"), host, path.name, attempt)
                        continue
                    if error.code == 416:
                        path.with_suffix(".etag").unlink(missing_ok=True)
                failures += 1
                if failures == 4:
                    raise RuntimeError(f"{path.name}: {error}") from error
                print(f"Retry queued for {path.name}: {error}", flush=True)
                stop.wait(2**(failures-1))


def parallel(label, items, workers, task):
    print(f"{label}: {len(items):,} files, up to {workers} workers (including cache hits)", flush=True)
    stop = threading.Event()
    results = [None]*len(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        try:
            for i, item in enumerate(items):
                futures[pool.submit(task, item, stop)] = i
            for count, future in enumerate(as_completed(futures), 1):
                result = results[futures[future]] = future.result()
                print(f"{label} {count:,}/{len(items):,}: {result.name}", flush=True)
        except BaseException:
            stop.set()
            for future in futures:
                future.cancel()
            raise
    return results


def check_split_dependencies():
    try:
        import laspy
        from scipy.spatial import cKDTree  # noqa: F401 - load native library before opening SQLite
    except ImportError as exc:
        raise RuntimeError("Split mode needs laspy[lazrs] and SciPy. See README.md.") from exc
    if not laspy.LazBackend.detect_available():
        raise RuntimeError("Install laspy[lazrs] from requirements-split.txt for split mode")


def pdal(exe, *args, pipeline=None):
    job = subprocess.run([exe, *args], input=json.dumps(pipeline) if pipeline else None,
                         text=True, capture_output=True)
    if job.returncode:
        raise RuntimeError(f"PDAL exited {job.returncode}: {job.stderr.strip()}")
    if job.stderr.strip():
        print(job.stderr.strip(), flush=True)
    return job.stdout


def crs_wkt(info):
    srs = info.get("srs") or {}
    return srs.get("compoundwkt") or srs.get("wkt")


def cloud_summary(path, executable):
    summary = json.loads(pdal(executable, "info", "--summary", str(path)))["summary"]
    if not crs_wkt(summary):
        # PDAL can expose the spatial reference only in the LAS reader metadata.
        metadata = summary.get("metadata") or {}
        if not crs_wkt(metadata):
            metadata = json.loads(pdal(executable, "info", "--metadata", str(path))).get("metadata") or {}
        summary["srs"] = metadata.get("srs")
    return summary


def grid_spec(summary, args):
    wkt = crs_wkt(summary)
    if not wkt:
        raise ValueError("Missing CRS; assign the correct projected CRS to the cloud first")
    crs = CRS(wkt)
    xy = crs.to_2d()
    if not xy.is_projected or len(xy.axis_info) != 2:
        raise ValueError("Cloud must use projected horizontal coordinates")
    unit, other = (axis.unit_conversion_factor for axis in xy.axis_info)
    if not unit or not math.isfinite(unit) or unit <= 0 or unit != other:
        raise ValueError("Unsupported horizontal units")
    factor = 1.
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
        factor = z.unit_conversion_factor / HEIGHT_SCALES[args.height_units]
        print(f"Tagged Z: {z.unit_name} -> {args.height_units}; datum {args.vertical_crs}", flush=True)
    else:
        if not math.isclose(unit, 1.) and not args.explicit_height_units:
            raise ValueError("Non-meter XY and untagged Z. Verify and specify --height-units")
        print(f"WARNING: No vertical CRS. Assuming {args.vertical_crs}, {args.height_units}.", flush=True)
    cell = args.resolution/unit
    b = summary["bounds"]
    x, y = math.floor(b["minx"]/cell), math.floor(b["miny"]/cell)
    w = math.floor(b["maxx"]/cell)-x+1
    h = math.floor(b["maxy"]/cell)-y+1
    if not summary.get("num_points") or min(w, h) <= 0 or w*h > MAX_CELLS:
        raise ValueError(f"Empty or oversized grid ({w} x {h}); split the cloud or increase --resolution")
    spacing = args.resolution * math.sqrt(w*h/summary["num_points"])
    print(f"{xy.name}: {w} x {h}, {args.resolution:g} m cells. "
          f"Approx. all-return spacing {spacing:.2f} m (ground may be sparser).", flush=True)
    return factor, dict(origin_x=x*cell, origin_y=y*cell, width=w, height=h,
                        resolution=cell, override_srs=xy.to_wkt())


def lower_peaks(data, nodata, threshold):
    """Thresholded grayscale opening with a two-cell diamond; preserve gaps.

    Two successive cross operations equal one diamond. Infinity protects
    missing data from being interpreted as a low neighbor. Edge replication
    assumes no additional evidence beyond the raster.
    """
    valid = np.isfinite(data) & (data != nodata)
    ref = np.where(valid, data, np.inf)
    for op in (np.minimum, np.minimum, np.maximum, np.maximum):
        dest = ref.copy()
        op(dest[1:], ref[:-1], out=dest[1:])
        op(dest[:-1], ref[1:], out=dest[:-1])
        op(dest[:, 1:], ref[:, :-1], out=dest[:, 1:])
        op(dest[:, :-1], ref[:, 1:], out=dest[:, :-1])
        ref = dest
    change = valid & (data - ref > threshold)
    return np.where(change, ref, data), change


def despike(source, target, threshold):
    """Read untouched neighbors across internal block boundaries."""
    src = gdal.Open(str(source))
    w, h = src.RasterXSize, src.RasterYSize
    dst = gdal.GetDriverByName("GTiff").Create(str(target), w, h, 1, gdal.GDT_Float32,
                                               ["TILED=YES", "COMPRESS=LZW", "BIGTIFF=IF_SAFER"])
    dst.SetProjection(src.GetProjection())
    dst.SetGeoTransform(src.GetGeoTransform())
    dst.SetMetadata(src.GetMetadata())
    nodata = src.GetRasterBand(1).GetNoDataValue()
    band = dst.GetRasterBand(1)
    band.SetNoDataValue(nodata)
    changed = 0
    for y in range(0, h, 512):
        for x in range(0, w, 512):
            x0, y0 = max(0, x-4), max(0, y-4)
            x1, y1 = min(w, x+512), min(h, y+512)
            data = src.ReadAsArray(x0, y0, min(w, x1+4)-x0, min(h, y1+4)-y0)
            result, mask = lower_peaks(data, nodata, threshold)
            core = np.s_[y-y0:y1-y0, x-x0:x1-x0]
            changed += np.count_nonzero(mask[core])
            band.WriteArray(result[core], x, y)
    band = dst = src = None
    return changed


def retained_stages(path, mode):
    condition = ("Classification == 2" if mode == "ground" else
                 "Classification != 7 && Classification != 18")
    return [{"type": "readers.las", "filename": str(path)},
            {"type": "filters.expression", "expression": "Withheld == 0 && " + condition}]


def retained_count(report):
    count = json.loads(report.read_text())["stages"]["filters.stats"]["statistic"][0]["count"]
    if type(count) is not int or count < 0:
        raise ValueError("Invalid retained return count")
    return count


def save_count(folder, count):
    # Separate from the TIFF and GDAL sidecars to preserve frozen fingerprints.
    temp = folder / "returns.tmp"
    temp.write_text(str(count), encoding="ascii")
    temp.replace(folder / "returns.txt")


def cached_count(target):
    try:
        count = int((target.parent / "returns.txt").read_text(encoding="ascii"))
        if count >= 0:
            return count
    except (FileNotFoundError, ValueError):
        pass
    return None


def backfill_count(path, target, args, mode):
    """One streaming stats pass for a pre-rc3 raster, without rewriting it."""
    print(f"{path.name}: counting retained returns for cached cloud raster", flush=True)
    stages = retained_stages(path, mode)
    stages.extend([{"type": "filters.stats", "dimensions": "Z"}, {"type": "writers.null"}])
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        report = Path(tmp) / "metadata.json"
        pdal(args.pdal, "pipeline", "--stream", "--stdin", "--metadata", str(report),
             pipeline={"pipeline": stages})
        save_count(target.parent, retained_count(report))


def rasterize(path, cache, args, version, allow_empty=False):
    stat = path.stat()
    mode = args.cloud or "surface"
    infer_roofs = mode == "split" and args.infer_roofs
    identity = key(["roofs", str(path)]) if mode == "split" else key(str(path))
    stamp = key([1, version, identity, stat.st_size, stat.st_mtime_ns, mode,
                 args.resolution, args.window_size, args.height_units, args.vertical_crs])
    if args.despike is not None:
        stamp = key([stamp, "diamond2-v1", args.despike])
    if infer_roofs:
        stamp = key([stamp, "infer-roofs-v1"])
    target = cache/"rasters"/stamp/(path.stem+".tif")
    with exclusive(target):
        if target.is_file():
            count = cached_count(target)
            if count == 0 and mode != "split" and not allow_empty:
                raise ValueError(f"No valid {mode} samples; check point classifications")
            if mode == "split":
                info = json.loads((target.parent/"cloud.json").read_text())
                if count is None:
                    save_count(target.parent, info["density"])
            elif args.max_zoom is None and count is None:
                backfill_count(path, target, args, mode)
            return target
        summary = cloud_summary(path, args.pdal)
        factor, grid = grid_spec(summary, args)
        stages = retained_stages(path, mode)
        if factor != 1:
            stages.append({"type": "filters.assign", "value": f"Z = Z * {factor:.17g}"})
        if mode == "split":
            stages.extend([{"type": "filters.stats", "dimensions": "Classification", "count": "Classification"},
                           {"type": "filters.expression", "expression": "Classification == 6"}])
        else:
            stages.append({"type": "filters.stats", "dimensions": "Z"})
        if mode == "split" or allow_empty:
            grid["allow_empty"] = True
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            output = Path(tmp)/"grid.tif"
            roof_indices = ()
            if infer_roofs:
                from roof_inference import classify_file

                staged = Path(tmp) / "classified.las"
                xy_scale = args.resolution / grid["resolution"]
                roof_indices = classify_file(path, staged, xy_scale, factor * HEIGHT_SCALES[args.height_units])
                if len(roof_indices):
                    stages[0]["filename"] = str(staged)
                print(f"{path.name}: inferred {len(roof_indices):,} roof returns.", flush=True)
            stages.append(dict(type="writers.gdal", filename=str(output), **grid,
                               output_type="idw" if mode == "ground" else "max",
                               window_size=args.window_size, data_type="float", nodata=-999999,
                               gdalopts="TILED=YES,COMPRESS=LZW,BIGTIFF=IF_SAFER",
                               metadata=f"{IDENTITY}={identity},DEM2TAK_MODE={mode}"))
            report = Path(tmp)/"metadata.json"
            pdal(args.pdal, "pipeline", "--stream", "--stdin", "--metadata", str(report),
                 pipeline={"pipeline": stages})
            ds = gdal.Open(str(output))
            if not ds or ds.RasterCount != 1 or ds.GetMetadataItem(IDENTITY) != identity:
                raise ValueError("Invalid PDAL raster; check PDAL version")
            band = ds.GetRasterBand(1)
            mask = band.GetMaskBand()
            width, height = ds.RasterXSize, ds.RasterYSize
            if (width, height) != (grid["width"], grid["height"]):
                raise ValueError("Unexpected PDAL raster dimensions")
            valid = sum(np.count_nonzero(mask.ReadAsArray(0, y, width, min(128, height-y)))
                        for y in range(0, height, 128))
            if not valid and mode != "split" and not allow_empty:
                raise ValueError(f"No valid {mode} samples; check point classifications")
            mask = band = ds = None
            count = retained_count(report)
            if mode == "split":
                bins = json.loads(report.read_text())["stages"]["filters.stats"]["statistic"][0]["bins"]
                classes = {str(int(float(k))): int(v) for k, v in bins.items()}
                count = (classes.get("2", 0) + classes.get("6", 0)) or count
                info = dict(path=str(path), size=stat.st_size, mtime=stat.st_mtime_ns,
                            z_scale=factor*HEIGHT_SCALES[args.height_units], classes=classes, density=count)
                if len(roof_indices):
                    # Canopy export replays these labels on the original LAS/LAZ.
                    # Keep the small index and discard the temporary classified copy.
                    temporary = Path(tmp) / "roof_indices.npy"
                    indices_path = target.parent / temporary.name
                    np.save(temporary, roof_indices, allow_pickle=False)
                    temporary.replace(indices_path)
                    index_stat = indices_path.stat()
                    info["roof_indices"] = dict(path=str(indices_path), size=index_stat.st_size,
                                                mtime=index_stat.st_mtime_ns, count=len(roof_indices))
                (target.parent/"cloud.json").write_text(json.dumps(info))
            if count:
                spacing = args.resolution * math.sqrt(width*height/count)
                print(f"{path.name}: {count:,} {mode} returns, approximate spacing {spacing:.2f} m. "
                      f"{100*valid/(width*height):.1f}% of raster cells valid after interpolation.", flush=True)
            else:
                print(f"{path.name}: no usable {mode} returns.", flush=True)
            if args.despike is not None:
                clean = Path(tmp)/"filtered.tif"
                changed = despike(output, clean, args.despike / HEIGHT_SCALES[args.height_units])
                print(f"{path.name}: lowered {changed:,} of {valid:,} valid surface cells "
                      f"({100*changed/valid:.2f}%).", flush=True)
                output = clean
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise ValueError("Cloud changed during processing")
            save_count(target.parent, count)
            output.replace(target)
    return target


def prepare(args, local_paths, existing_dem=False):
    """Return only requested rasters, in deterministic priority order."""
    args.cloud_paths = set()
    root = args.input.resolve()
    cache = (args.cache_dir or args.output.parent/".dem2tak").resolve()
    remote = {}
    if root.is_dir():
        iterator = root.rglob("*") if args.recursive else root.iterdir()
        grids = args.grids_dir.resolve()
        paths = []
        for item in iterator:
            suffix = item.suffix.lower()
            if suffix not in CLOUD | RASTER or not item.is_file():
                continue
            p = item.resolve()
            if cache in p.parents or grids in p.parents or ".dem2tak" in p.parts:
                continue
            paths.append(p)
        paths.sort(key=lambda p: (str(p).casefold(), str(p)))
    elif root.suffix.lower() == ".txt":
        paths = []
        for line in root.read_text(encoding="utf-8-sig").splitlines():
            entry = line.strip()
            if not entry:
                continue
            if "://" in entry:
                path = destination(entry, cache)
                remote[entry] = path
            else:
                path = (root.parent/entry).resolve()
                if not path.is_file():
                    raise ValueError(f"Missing input: {path}")
            paths.append(path)
    else:
        paths = local_paths(root)
    paths = list(dict.fromkeys(paths))
    if not paths:
        raise ValueError("No matching TIFF, LAS or LAZ inputs")
    clouds = [p for p in paths if p.suffix.lower() in CLOUD]
    if args.despike is not None and (not clouds or args.cloud in ("ground", "split")):
        raise ValueError("--despike requires surface LAS/LAZ inputs")
    if clouds:
        if args.cloud == "split" and (not args.plan or args.infer_roofs):
            check_split_dependencies()
        if args.pdal == "pdal" and not shutil.which(args.pdal):
            user_pdal = Path.home() / ".local" / "bin" / "pdal"
            if shutil.which(str(user_pdal)):
                args.pdal = str(user_pdal)
        if not shutil.which(args.pdal):
            raise ValueError(f"Could not find PDAL executable {args.pdal!r}. LAS/LAZ input requires the PDAL CLI. "
                             "Run bash tools/install_pdal.sh from the "
                             "project directory, or pass --pdal /absolute/path/to/pdal.")
        version = pdal(args.pdal, "--version").strip()
        if args.resolution < 1 and args.max_zoom is not None and args.max_zoom <= 16:
            print("WARNING: Zoom 16 or lower can discard sub-meter detail. Consider --max-zoom 17.", flush=True)
        if args.cloud in (None, "surface"):
            print("WARNING: Surface elevations include trees and roofs.", flush=True)
    if remote or clouds:
        print(f"Preparing persistent inputs under {cache} (also required for --plan)", flush=True)
    if remote:
        schedule = DownloadSchedule(args.download_start_interval)
        print(f"Minimum interval between file request starts: {schedule.interval:g}s", flush=True)
        parallel("Download", list(by_host_turns(remote)), args.download_workers, partial(download, schedule=schedule))
    if clouds:
        fallback = [p for p in paths if p.suffix.lower() not in CLOUD]
        def convert(path, stop):
            if stop.is_set():
                raise RuntimeError("Preparation interrupted")
            try:
                return rasterize(path, cache, args, version, allow_empty=bool(fallback) or existing_dem)
            except (RuntimeError, ValueError, KeyError, OverflowError) as exc:
                raise ValueError(f"{path.name}: {exc}") from exc
        rasters = parallel("Rasterize", clouds, args.cloud_workers, convert)
        args.cloud_paths = set(rasters)
        if args.cloud == "split":
            usable = [p for p, r in zip(clouds, rasters)
                      if json.loads((r.parent/"cloud.json").read_text())["classes"].get("2")]
            if usable:
                ground = copy.copy(args)
                ground.cloud, ground.window_size = "ground", 3
                ground_rasters = parallel("Ground", usable, args.cloud_workers,
                                          lambda p, stop: rasterize(p, cache, ground, version))
                rasters.extend(ground_rasters)
            elif not fallback:
                raise ValueError("Split mode needs ground. Include a matching bare-earth DEM or class 2 returns")
        if fallback:
            print(f"Using {len(fallback):,} DEM(s) as fallback below cloud rasters.", flush=True)
        return rasters + fallback
    return paths
