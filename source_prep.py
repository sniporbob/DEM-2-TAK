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

from input_diagnostics import ActionRequired, InputProblems
import source_catalog as catalog
import usgs_metadata as usgs
from source_reference import CLOUD_HEIGHT_SCALE, CLOUD_VERTICAL, IDENTITY, crs_wkt, richest_crs

CLOUD = {".las", ".laz"}
RASTER = {".tif", ".tiff"}
SOURCE_ERRORS = (ValueError, RuntimeError, OSError, KeyError, OverflowError)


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
        raise ActionRequired("The downloaded file could not be recognized as an elevation tile.",
                             "Check that the original list uses direct TIFF, LAS or LAZ URLs. "
                             "Retry with a fresh --cache-dir or download the tile separately and use the local file.")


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
                    action = ("Export a fresh download list from the USGS survey." if isinstance(error, HTTPError)
                              and error.code in (401, 403, 404, 410)
                              else "Check the connection and retry the same command to reuse any partial download.")
                    raise RuntimeError(f"The tile download failed. {action} You can also download the tile "
                                       f"separately and use the local file.\nDetails: {error}") from error
                print(f"Retry queued for {path.name}: {error}", flush=True)
                stop.wait(2**(failures-1))


def parallel(label, items, workers, task, on_error=None):
    print(f"{label}: {len(items):,} files, up to {workers} workers (including cache hits)", flush=True)
    stop = threading.Event()
    results = [None]*len(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        try:
            for i, item in enumerate(items):
                futures[pool.submit(task, item, stop)] = i
            for count, future in enumerate(as_completed(futures), 1):
                index = futures[future]
                try:
                    result = future.result()
                except SOURCE_ERRORS as error:
                    if on_error is None:
                        raise
                    on_error(items[index], error)
                else:
                    results[index] = result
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
        error = job.stderr.strip()
        if "laz chunk table" in error.lower():
            raise RuntimeError("The LAZ file may be incomplete or damaged. Finish the download or replace "
                               "the tile using the original USGS list and a fresh --cache-dir. " + error)
        raise RuntimeError(f"PDAL exited {job.returncode}: {error}")
    if job.stderr.strip():
        print(job.stderr.strip(), flush=True)
    return job.stdout


def cloud_summary(path, executable):
    summary = json.loads(pdal(executable, "info", "--summary", str(path)))["summary"]
    nested = summary.get("metadata")
    wkt = richest_crs(summary, nested)
    if not wkt or len(CRS(wkt).axis_info) == 2:
        # A valid 2D summary can conceal a compound LAS reader reference.
        reader = json.loads(pdal(executable, "info", "--metadata", str(path))).get("metadata")
        wkt = richest_crs(summary, nested, reader)
    summary["srs"] = {"compoundwkt": wkt}
    return summary


def grid_spec(summary, args):
    """Header-only adapter for callers supplying a PDAL summary."""
    source = catalog.identify_cloud(catalog.Origin(Path("cloud")), summary, args)
    catalog.validate_grid(source)
    meta = source.metadata
    return meta.z_multiplier(args), meta.elevation.vertical, meta.grid.options(source.crs)


def read_cloud(origin, args, cache, version):
    """Cache evidence, never a previous invocation's choice of fallback units."""
    path = origin.path
    stat = path.stat()
    stamp = key(["header-v2", version, str(path), stat.st_size, stat.st_mtime_ns])
    target = cache / "headers" / (stamp + ".json")
    try:
        summary = json.loads(target.read_text(encoding="utf-8"))
        if not (isinstance(summary.get("srs"), dict) and crs_wkt(summary)
                and isinstance(summary.get("num_points"), int)
                and {"minx", "miny", "maxx", "maxy"}.issubset(summary["bounds"])):
            raise ValueError("Incomplete cached header")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    else:
        return catalog.identify_cloud(origin, summary, args, stat)
    raw = cloud_summary(path, args.pdal)
    summary = dict(bounds=raw["bounds"], num_points=raw["num_points"], srs=raw.get("srs"))
    source = catalog.identify_cloud(origin, summary, args, stat)
    # Atomic publication also permits multiple readers of a shared cache.
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        part = Path(tmp) / target.name
        part.write_text(json.dumps(summary), encoding="utf-8")
        part.replace(target)
    return source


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


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def cached_manifest(path, fingerprint):
    """Read the same split classifications that were published with the raster."""
    data = (path.parent / "cloud.json").read_bytes()
    checksum = fingerprint.get("cloud_manifest_sha256")
    cache_key = fingerprint.get("raster_cache_key")
    if cache_key and (not checksum or hashlib.sha256(data).hexdigest() != checksum):
        raise ValueError("Cached split classifications differ from the raster. Use a fresh --cache-dir for a new build.")
    info = json.loads(data)
    if cache_key and info.get("raster_cache_key") != cache_key:
        raise ValueError("Cached split classifications belong to a different raster.")
    return info


def no_raster_samples(mode):
    if mode == "ground":
        return ActionRequired("No valid ground samples. The selected lidar has no usable class 2 returns.",
                              "Include an overlapping bare-earth DEM or select lidar with ground-classified returns.")
    return ActionRequired(f"No valid {mode} samples. The filters kept no usable returns.",
                          "Check that the tile is intact and covers the requested area, or use another survey.")


def rasterize(source, cache, args, version, allow_empty=False):
    path = source.path
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns) != (source.fingerprint["size"], source.fingerprint["mtime"]):
        raise ValueError("Cloud changed after header inspection. Repeat the command.")
    mode = args.cloud or "surface"
    infer_roofs = mode == "split" and args.infer_roofs
    identity = key(["roofs", str(path)]) if mode == "split" else key(str(path))
    stamp = key([1, version, identity, stat.st_size, stat.st_mtime_ns, mode,
                 args.resolution, args.window_size, args.height_units, args.vertical_crs])
    if args.auto_source_crs:
        stamp = key([stamp, "per-source-reference-v1"])
    if source.resolution:
        stamp = key([stamp, source.resolution.numerical()])
    elif getattr(args, "survey_version", None):
        stamp = key([stamp, args.survey_version, source.fingerprint["crs_wkt"],
                     source.fingerprint["reference"], source.fingerprint["evidence"],
                     args.explicit_height_units, args.explicit_vertical_crs])
    if args.despike is not None:
        stamp = key([stamp, "diamond2-v1", args.despike])
    if infer_roofs:
        stamp = key([stamp, "infer-roofs-v1"])
    target = cache/"rasters"/stamp/(path.stem+".tif")
    with exclusive(target):
        if target.is_file():
            count = cached_count(target)
            if count == 0 and mode != "split" and not allow_empty:
                raise no_raster_samples(mode)
            if mode == "split":
                if source.resolution:
                    cached = gdal.Open(str(target), gdal.GA_ReadOnly)
                    try:
                        if cached.GetMetadataItem(catalog.RASTER_CACHE_KEY) != stamp:
                            raise ValueError("Cached split raster has a different interpretation. Use a fresh --cache-dir.")
                        info = cached_manifest(target, {
                            "raster_cache_key": stamp,
                            "cloud_manifest_sha256": cached.GetMetadataItem(catalog.CLOUD_MANIFEST_SHA256),
                        })
                    finally:
                        cached = None
                else:
                    info = cached_manifest(target, {})
                if count is None:
                    save_count(target.parent, info["density"])
            elif args.max_zoom is None and count is None:
                backfill_count(path, target, args, mode)
            return target
        meta = source.metadata
        if source.resolution:
            meters_per_unit = source.resolution.elevation.meters_per_unit
            factor, vertical, raster_scale = meters_per_unit, source.resolution.elevation.vertical, 1.
        else:
            factor, vertical, raster_scale = meta.z_multiplier(args), meta.elevation.vertical, meta.raster_scale(args)
            meters_per_unit = factor * raster_scale
        grid = meta.grid.options(source.crs)
        metadata = f"{IDENTITY}={identity},DEM2TAK_MODE={mode}"
        if args.auto_source_crs:
            metadata += f",{CLOUD_VERTICAL}={vertical},{CLOUD_HEIGHT_SCALE}={raster_scale}"
        if source.resolution:
            metadata += f",{catalog.RASTER_CACHE_KEY}={stamp}"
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
                roof_indices = classify_file(path, staged, xy_scale, meters_per_unit)
                if len(roof_indices):
                    stages[0]["filename"] = str(staged)
                print(f"{path.name}: inferred {len(roof_indices):,} roof returns.", flush=True)
            stages.append(dict(type="writers.gdal", filename=str(output), **grid,
                               output_type="idw" if mode == "ground" else "max",
                               window_size=args.window_size, data_type="float", nodata=-999999,
                               gdalopts="TILED=YES,COMPRESS=LZW,BIGTIFF=IF_SAFER",
                               metadata=metadata))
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
                raise no_raster_samples(mode)
            mask = band = ds = None
            count = retained_count(report)
            if mode == "split":
                bins = json.loads(report.read_text())["stages"]["filters.stats"]["statistic"][0]["bins"]
                classes = {str(int(float(k))): int(v) for k, v in bins.items()}
                count = (classes.get("2", 0) + classes.get("6", 0)) or count
                info = dict(path=str(path), size=stat.st_size, mtime=stat.st_mtime_ns,
                            classes=classes, density=count)
                if source.resolution:
                    info["raster_cache_key"] = stamp
                else:
                    info["z_scale"] = meters_per_unit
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
                    if source.resolution:
                        info["roof_indices"]["sha256"] = file_sha256(indices_path)
                manifest = json.dumps(info, sort_keys=True).encode("utf-8")
                if source.resolution:
                    # Set the manifest hash before publishing the raster. A
                    # reader can detect a stale or partially restored sidecar.
                    view = gdal.Open(str(output), gdal.GA_Update)
                    view.SetMetadataItem(catalog.CLOUD_MANIFEST_SHA256, hashlib.sha256(manifest).hexdigest())
                    view = None
                usgs.publish(target.parent/"cloud.json", manifest)
            if count:
                spacing = args.resolution * math.sqrt(width*height/count)
                print(f"{path.name}: {count:,} {mode} returns, approximate spacing {spacing:.2f} m. "
                      f"{100*valid/(width*height):.1f}% of raster cells valid after interpolation.", flush=True)
            else:
                print(f"{path.name}: no usable {mode} returns.", flush=True)
            if args.despike is not None:
                clean = Path(tmp)/"filtered.tif"
                changed = despike(output, clean, args.despike / raster_scale)
                print(f"{path.name}: lowered {changed:,} of {valid:,} valid surface cells "
                      f"({100*changed/max(1, valid):.2f}%).", flush=True)
                output = clean
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise ValueError("Cloud changed during processing")
            save_count(target.parent, count)
            output.replace(target)
    return target


def survey_hint(url):
    """Work-unit folder hint only. Never infer a CRS or Z units from its name."""
    if not url:
        return None
    parts = unquote(urlsplit(url).path).strip("/").split("/")
    if len(parts) >= 4 and parts[-2].lower() in {"laz", "las", "tiff"} and "Projects" in parts:
        return parts[-3]
    return None


def discover(root, recursive, cache, grids, local_paths, problems=None):
    """Retain the first list position and download identity through preparation."""
    origins = {}
    if root.is_dir():
        iterator = root.rglob("*") if recursive else root.iterdir()
        paths = []
        for item in iterator:
            if item.suffix.lower() not in CLOUD | RASTER or not item.is_file():
                continue
            p = item.resolve()
            if cache in p.parents or grids in p.parents or ".dem2tak" in p.parts:
                continue
            paths.append(p)
        for p in sorted(paths, key=lambda p: (str(p).casefold(), str(p))):
            origins[p] = catalog.Origin(p)
    elif root.suffix.lower() == ".txt":
        for number, line in enumerate(root.read_text(encoding="utf-8-sig").splitlines(), 1):
            entry = line.strip()
            if not entry:
                continue
            url = entry if "://" in entry else None
            try:
                path = destination(url, cache) if url else (root.parent/entry).resolve()
                if not url and not path.is_file():
                    raise ValueError("Local input is missing. Restore the file or correct this list entry.")
            except (OSError, ValueError) as error:
                if problems is None:
                    raise
                path = root.parent / Path(entry).name if url else (root.parent/entry).absolute()
                problems.add(catalog.Origin(path, url, number), error)
                continue
            origins.setdefault(path, catalog.Origin(path, url, number, survey_hint(url)))
    else:
        for path in local_paths(root):
            origins[path] = catalog.Origin(path)
    if not origins:
        if problems is not None:
            problems.check()
        raise ValueError("No matching TIFF, LAS or LAZ inputs")
    return list(origins.values())


def association(origin, cache):
    stat = origin.path.stat()
    return cache / "metadata" / "origins" / (key([str(origin.path), stat.st_size, stat.st_mtime_ns]) + ".url")


def pair_local(origins, listing, cache):
    """Bind original URLs by exact, unique basename. Never enqueue a data request."""
    links = {}
    if listing:
        if any(i.url for i in origins):
            raise ValueError("--source-urls is for local inputs. Use a URL list by itself for downloads.")
        for line, raw in enumerate(listing.read_text(encoding="utf-8-sig").splitlines(), 1):
            url = raw.strip()
            if not url:
                continue
            name = destination(url, cache).name
            if name in links and links[name][0] != url:
                raise ValueError(f"Two USGS URLs have the name {name}. Separate the surveys and their lists.")
            links[name] = (url, line)
        paired = [i.path.name for i in origins if i.path.name in links]
        if not paired or len(set(paired)) != len(paired):
            raise ValueError("No unique filename match. Keep the original names and use one survey folder per list.")
    for item in origins:
        if item.url:
            yield item
            continue
        saved = association(item, cache)
        if item.path.name in links:
            url, line = links[item.path.name]
        elif not listing and saved.is_file():
            url, line = saved.read_text(encoding="utf-8").strip(), None
            if destination(url, cache).name != item.path.name:
                raise ValueError(f"{item.path.name}: saved URL mismatch. Supply the original --source-urls list.")
        else:
            yield item
            continue
        yield catalog.Origin(item.path, url, line, survey_hint(url))


def acquire(args, local_paths, problems):
    cache = (args.cache_dir or args.output.parent/".dem2tak").resolve()
    origins = discover(args.input.resolve(), args.recursive, cache, args.grids_dir.resolve(), local_paths, problems)
    remote = {item.url: item.path for item in origins if item.url}
    clouds = [item for item in origins if item.path.suffix.lower() in CLOUD]
    if args.despike is not None and (not clouds or args.cloud in ("ground", "split")):
        raise ValueError("--despike requires surface LAS/LAZ inputs")
    version = None
    if clouds:
        if args.cloud == "split":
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
        origin_by_url = {origin.url: origin for origin in origins if origin.url}
        def failed(item, error):
            problems.add(origin_by_url[item[0]], error)
        received = parallel("Download", list(by_host_turns(remote)), args.download_workers,
                            partial(download, schedule=schedule), failed)
        available = set(received)
        origins = [item for item in origins if not item.url or item.path in available]
    if getattr(args, "survey_version", None):
        origins = list(pair_local(origins, args.source_urls, cache))
        args.surveys = usgs.Surveys(args, online=bool(remote or args.source_urls or args.download_grids))
    return origins, cache, version


def identify(origins, args, cache, version, problems):
    """Inspect every header, including files following a malformed input."""
    def inspect(item, stop):
        if stop.is_set():
            raise RuntimeError("Preparation interrupted")
        return read_cloud(item, args, cache, version)

    clouds = [origin for origin in origins if origin.path.suffix.lower() in CLOUD]
    print(f"Reading metadata for {len(origins):,} inputs...", flush=True)
    rasters = []
    for item in origins:
        if item.path.suffix.lower() not in CLOUD:
            try:
                rasters.append(catalog.identify_raster(item, args))
            except SOURCE_ERRORS as error:
                problems.add(item, error)
            if rasters and len(rasters) % 50 == 0:
                print(f"Indexed {len(rasters):,} raster headers", flush=True)
    native = parallel("Cloud header", clouds, args.cloud_workers, inspect, problems.add) if clouds else []
    return [source for source in native if source is not None] + rasters


def source_problem(problems, source, error, *, detail=None):
    evidence = source.evidence
    origin = source.metadata.origin if source.metadata else catalog.Origin(source.path)
    problems.add(origin, error, survey=evidence.get("workunit"), detail=detail)


def materialize(sources, args, cache, version, existing_dem=False):
    """Build raster views from resolved inputs, keeping cloud priority stable."""
    clouds = [s for s in sources if s.metadata.grid is not None]
    fallback = [s for s in sources if s.metadata.grid is None]
    args.cloud_paths = set()
    if not clouds:
        return fallback

    def convert(source, stop, settings, allow_empty):
        if stop.is_set():
            raise RuntimeError("Preparation interrupted")
        path = rasterize(source, cache, settings, version, allow_empty)
        return catalog.raster_view(path, source, settings)

    problems = InputProblems()
    failed = partial(source_problem, problems)
    task = partial(convert, settings=args, allow_empty=bool(fallback) or existing_dem)
    rasters = parallel("Rasterize", clouds, args.cloud_workers, task, failed)
    problems.check()
    args.cloud_paths = {r.path for r in rasters}
    if args.cloud == "split":
        usable = [s for s, r in zip(clouds, rasters)
                  if cached_manifest(r.path, r.fingerprint)["classes"].get("2")]
        if usable:
            ground = copy.copy(args)
            ground.cloud, ground.window_size = "ground", 3
            task = partial(convert, settings=ground, allow_empty=False)
            rasters.extend(parallel("Ground", usable, args.cloud_workers, task, failed))
            problems.check()
        elif not fallback:
            raise ActionRequired("Split mode needs ground. No usable class 2 ground returns were found.",
                                 "Add a bare-earth DEM that covers the crop alongside the lidar, "
                                 "or choose a lidar survey with ground-classified returns.")
    if fallback:
        print(f"Using {len(fallback):,} DEM(s) as fallback below cloud rasters.", flush=True)
    return rasters + fallback


def prepare_sources(args, local_paths, existing_dem=False, preflight=None):
    problems = InputProblems()
    origins, cache, version = acquire(args, local_paths, problems)
    sources = identify(origins, args, cache, version, problems)
    for source in sources:
        if source.metadata.grid is not None and not catalog.outside_crop(source.bounds, args):
            try:
                catalog.validate_grid(source)
            except ValueError as error:
                source_problem(problems, source, error)
    if preflight is not None:
        sources = preflight(sources, problems)
    elif getattr(args, "survey_version", None):
        sources = [s for s in sources if not catalog.outside_crop(s.bounds, args)]
    problems.check()
    if not sources:
        raise ValueError("No source overlaps the requested area")
    for source in sources:
        origin = source.metadata.origin
        if getattr(args, "survey_version", None) and origin.url:
            saved = association(origin, cache)
            link = urlsplit(origin.url)._replace(query="", fragment="").geturl()
            if not saved.is_file() or saved.read_text(encoding="utf-8") != link:
                usgs.publish(saved, link.encode())
    return materialize(sources, args, cache, version, existing_dem)


def prepare(args, local_paths, existing_dem=False):
    """Compatibility entry point returning only the paths of prepared rasters."""
    return [s.path for s in prepare_sources(args, local_paths, existing_dem)]
