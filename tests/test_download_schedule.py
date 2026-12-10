"""Offline download pacing, shared cooldown and cache regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from email.utils import formatdate
import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import dem_to_atak as cli
import source_prep as prep
from test_source_prep import Response, URL

ROCKYWEB_URL = "https://rockyweb.usgs.gov/data.tif"


def too_many_requests(url):
    return HTTPError(url, 429, "Too many requests", {}, io.BytesIO())


class DownloadScheduleTests(unittest.TestCase):
    def test_rockyweb_downloads_stagger_and_overlap_after_throttling(self):
        schedule = prep.DownloadSchedule(.075)
        schedule.backoff = .01
        for attempt in (1, 2):
            schedule.throttled(None, "rockyweb.usgs.gov", "data.tif", attempt)
        stop = threading.Event()
        second = threading.Event()
        starts = []

        def open_file(req, timeout):
            starts.append(time.monotonic())
            if len(starts) == 1:
                self.assertTrue(second.wait(3))
            else:
                second.set()
            return Response(b"II*\x00test")

        with tempfile.TemporaryDirectory() as folder, patch.object(prep, "build_opener") as opener:
            opener.return_value.open.side_effect = open_file
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(prep.download, (ROCKYWEB_URL, Path(folder)/f"{i}.tif"), stop, schedule)
                           for i in range(3)]
                files = [f.result() for f in futures]
            self.assertEqual(len(starts), 3)
            self.assertTrue(all(b-a >= .06 for a,b in zip(starts, starts[1:])))
            with patch.object(schedule, "wait_to_start", side_effect=AssertionError):
                self.assertEqual(prep.download((ROCKYWEB_URL, files[0]), stop, schedule), files[0])

    def test_retry_until_accepted_with_capped_backoff_and_reset_at_start(self):
        stop = threading.Event()
        clock = [100.]
        starts = []
        outcomes = iter([too_many_requests(URL) for _ in range(7)] + [
            Response(b"II*\x00first"), too_many_requests(URL), Response(b"II*\x00second")
        ])

        def advance(timeout):
            clock[0] += timeout

        def open_file(req, timeout):
            starts.append(clock[0])
            result = next(outcomes)
            if isinstance(result, HTTPError):
                raise result

            def read(size):
                self.assertEqual(schedule.backoff, 30)
                return io.BytesIO.read(result, size)

            result.read = read
            return result

        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), \
                patch.object(prep.time, "monotonic", lambda: clock[0]), \
                patch.object(stop, "wait", side_effect=advance), patch.object(prep, "build_opener") as opener:
            schedule = prep.DownloadSchedule(5)
            opener.return_value.open.side_effect = open_file
            first = prep.download((URL, Path(folder)/"first.tif"), stop, schedule)
            second = prep.download((URL, Path(folder)/"second.tif"), stop, schedule)
            self.assertEqual(first.read_bytes(), b"II*\x00first")
            self.assertEqual(second.read_bytes(), b"II*\x00second")
        self.assertEqual([b - a for a, b in zip(starts, starts[1:])],
                         [30, 60, 120, 240, 300, 300, 300, 5, 30])

    def test_successful_start_preserves_pending_retry_after(self):
        clock = [100.]
        stop = threading.Event()

        def advance(timeout):
            clock[0] += timeout

        with redirect_stdout(io.StringIO()), patch.object(prep.time, "monotonic", lambda: clock[0]):
            schedule = prep.DownloadSchedule(0)
            schedule.throttled("420", "rockyweb.usgs.gov", "first.tif", 1)
            schedule.download_started()
            self.assertEqual(schedule.backoff, 30)
            with patch.object(stop, "wait", side_effect=advance) as wait:
                schedule.wait_to_start(stop, "rockyweb.usgs.gov", "second.tif", 1)
                wait.assert_called_once_with(420)

    def test_other_errors_still_have_four_attempts_between_429s(self):
        stop = threading.Event()
        clock = [100.]

        def advance(timeout):
            clock[0] += timeout

        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), \
                patch.object(prep.time, "monotonic", lambda: clock[0]), \
                patch.object(stop, "wait", side_effect=advance), patch.object(prep, "build_opener") as opener:
            schedule = prep.DownloadSchedule(0)
            opener.return_value.open.side_effect = [
                error for _ in range(4) for error in (too_many_requests(URL), OSError("link dropped"))
            ]
            with self.assertRaisesRegex(RuntimeError, "link dropped"):
                prep.download((URL, Path(folder)/"file.tif"), stop, schedule)
            self.assertEqual(opener.return_value.open.call_count, 8)

    def test_cancel_during_cooldown_releases_cache_lock(self):
        schedule = prep.DownloadSchedule(0)
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), \
                patch.object(stop, "wait", side_effect=lambda seconds: stop.set()), \
                patch.object(prep, "build_opener") as opener:
            path = Path(folder)/"file.tif"
            error = too_many_requests(URL)
            opener.return_value.open.side_effect = error
            with self.assertRaisesRegex(RuntimeError, "Download interrupted"):
                prep.download((URL, path), stop, schedule)
            opener.return_value.open.assert_called_once()
            self.assertTrue(error.fp.closed)
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_retry_after_date_and_cli(self):
        with patch.object(prep.time,"time",return_value=1200):
            self.assertEqual(prep.retry_after_seconds(formatdate(1290,usegmt=True)),90)
        for value in ("invalid",None,"-1","9"*400):
            self.assertEqual(prep.retry_after_seconds(value),0)
        self.assertEqual(cli.parse_args(["a","b"]).download_start_interval,5)
        self.assertEqual(cli.parse_args(["a","b","--download-start-interval","0"]).download_start_interval,0)

    def test_mixed_hosts_submitted_early(self):
        urls = ["https://rockyweb.usgs.gov/a", "https://rockyweb.usgs.gov/b", URL]
        self.assertEqual([url for url, _ in prep.by_host_turns(dict.fromkeys(urls))],
                         [urls[0], URL, urls[1]])
