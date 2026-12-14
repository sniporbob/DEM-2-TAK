"""Recovery instructions for failures users encountered in the field."""
import io
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from input_diagnostics import InputProblems
import source_catalog
import terrain_core as core
from test_batch import create_dem

CLI = Path(__file__).resolve().parents[1] / "dem_to_atak.py"


class ReleaseDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "out.sqlite"

    def test_cli_lists_missing_files_and_unverified_heights_without_creating_output(self):
        tile = self.root / "unverified.tif"
        create_dem(tile, (-84.001, 35.999, -83.999, 36.001), 100)
        files = self.root / "inputs.txt"
        files.write_text(f"{tile.name}\nmissing.tif\n")
        for extra in ([], ["--plan"]):
            result = subprocess.run([sys.executable, str(CLI), str(files), str(self.output),
                                     "--grids-dir", str(self.root / "grids"), "--metadata", "offline", *extra],
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("2 input file(s)", result.stderr)
            self.assertIn("missing.tif (list line 2)", result.stderr)
            self.assertIn("Restore the file or correct this list entry", result.stderr)
            self.assertIn("unverified.tif (list line 1)", result.stderr)
            self.assertIn("--source-urls urls.txt", result.stderr)
            self.assertIn("standard USGS 1-meter DEM", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(self.output.exists())

    def test_report_prints_public_source_and_omits_url_credentials_and_query(self):
        url = "https://rockyweb.usgs.gov/survey/one.laz"
        problems = InputProblems()
        problems.add(source_catalog.Origin(self.root / "one.laz", url + "?secret=1#private", 3, "Survey A"),
                     ValueError("Missing map information.\nRestore the projection file."))
        problems.add(source_catalog.Origin(self.root / "two.laz", "https://private:password@example.com/two.laz"),
                     ValueError("Missing map information."))
        with self.assertRaises(ValueError) as found:
            problems.check()
        msg = str(found.exception)
        self.assertIn("one.laz (list line 3)", msg)
        self.assertIn("      Restore the projection file.", msg)
        self.assertIn(url, msg)
        self.assertNotIn("secret=1", msg)
        self.assertNotIn("private", msg)
        self.assertNotIn("password", msg)

    def grid(self, *, open_license=True):
        return SimpleNamespace(short_name="test.tif", url="https://cdn.proj.org/test.tif",
                               direct_download=True, open_license=open_license)

    def test_grid_remedy_distinguishes_downloadable_manual_and_existing(self):
        for grid, download, phrase in [
            (self.grid(), False, "online with --download-grids"),
            (self.grid(open_license=False), True, "grid must be obtained manually"),
        ]:
            with patch.object(core.urllib.request, "urlopen", side_effect=AssertionError("unexpected fetch")):
                with self.assertRaisesRegex(ValueError, phrase):
                    core.require_grids([grid], self.root, download)
        damaged = self.root / "test.tif"
        damaged.write_bytes(b"original contents")
        with self.assertRaisesRegex(ValueError, "fresh --grids-dir"):
            core.require_grids([self.grid()], self.root, True)
        self.assertEqual(damaged.read_bytes(), b"original contents")

    def test_grid_download_rejects_html_and_preserves_other_partial_files(self):
        other = self.root / "test.tif.partial"
        other.write_bytes(b"request in progress")
        for payload in (b"", b"<html>Gateway error</html>"):
            with patch.object(core.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
                with self.assertRaisesRegex(ValueError, "Could not download transformation grid test.tif"):
                    core.download_grid(self.grid(), self.root)
            self.assertEqual(list(self.root.iterdir()), [other])
            self.assertEqual(other.read_bytes(), b"request in progress")
        expected = b"II*\0mock TIFF"
        with patch.object(core.urllib.request, "urlopen", return_value=io.BytesIO(expected)):
            with self.assertRaises(core.GridsDownloaded):
                core.require_grids([self.grid()], self.root, True)
        self.assertEqual((self.root / "test.tif").read_bytes(), expected)
