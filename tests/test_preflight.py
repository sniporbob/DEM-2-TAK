"""Planning and conversion use the same verified source and output checks."""
from contextlib import redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer

import dem_to_atak as app
import ground_check
import source_catalog as catalog
import source_prep as prep
import terrain_core as core
from test_batch import create_dem
from test_source_catalog import CLOUDS

VIEW = (-84.004, 35.998, -83.998, 36.004)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sqlite = self.root / "terrain.sqlite"
        self.dem = self.root / "dem.tif"
        create_dem(self.dem, VIEW, 100)
        self.log = io.StringIO()
        capture = redirect_stdout(self.log)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def args(self, source, *flags):
        return app.parse_args([str(source), str(self.sqlite), "--workers", "1", "--metadata", "offline",
                               "--grids-dir", str(self.root/"grids"), *flags])

    def test_groups_header_transform_and_oversized_errors_before_rasterizing(self):
        a = self.root / "a_missing_crs.laz"
        b = self.root / "b_oversized.laz"
        c = self.root / "c_bad_units.tif"
        a.touch()
        b.touch()
        create_dem(c, VIEW, 100)
        ds = gdal.Open(str(c), gdal.GA_Update)
        ds.GetRasterBand(1).SetUnitType("invalid")
        ds = None
        listing = self.root / "inputs.txt"
        listing.write_text("c_bad_units.tif\nb_oversized.laz\ndem.tif\na_missing_crs.laz\n")
        case = next(c["summary"] for c in CLOUDS if c["expected"].get("horizontal") == 6576)
        case = {**case, "bounds": dict(case["bounds"])}
        case["bounds"]["maxx"] += 20_000
        case["bounds"]["maxy"] += 20_000
        bad = {**case, "srs": {}}
        messages = []
        for flags in ((), ("--plan",)):
            with patch.object(prep, "cloud_summary", side_effect=lambda path, _: bad if path == a else case), \
                    patch.object(prep.shutil, "which", return_value="pdal"), \
                    patch.object(prep, "pdal", return_value="version"), \
                    patch.object(core, "coordinate_operation", side_effect=ValueError("test grid unavailable")), \
                    patch.object(prep, "rasterize", side_effect=AssertionError("preflight must abort first")):
                with self.assertRaises(ValueError) as found:
                    app.run(self.args(listing, "--vertical-crs", "HAE", *flags))
            messages.append(str(found.exception))
            self.assertFalse(self.sqlite.exists())
        self.assertEqual(*messages)
        self.assertIn("4 input file(s)", messages[0])
        expected = ["a_missing_crs.laz (list line 4)", "b_oversized.laz (list line 2)",
                    "c_bad_units.tif (list line 1)", "dem.tif (list line 3)"]
        indices = [messages[0].index(item) for item in expected]
        self.assertEqual(indices, sorted(indices))
        for text in ("Missing CRS", "oversized grid", "Unsupported raster", "test grid unavailable"):
            self.assertIn(text, messages[0])

    def test_split_suggestion_requires_verified_per_file_operations(self):
        args = self.args(self.dem, "--vertical-crs", "HAE")
        app.resolve_settings(args)
        a = catalog.identify_raster(catalog.Origin(self.dem, survey="Zulu"), args)
        west, south, east, north = VIEW
        mid = (west + east) / 2
        left, right = (west, south, mid, north), (mid, south, east, north)
        a = replace(a, bounds=left)
        b = replace(a, path=self.root/"other.tif", bounds=right,
                    metadata=replace(a.metadata, origin=catalog.Origin(self.root/"other.tif", survey="Alpha")))
        op = SimpleNamespace(description="verified", accuracy=0., definition="proj=noop")
        missing = ValueError("Missing PROJ grids: test.tif. Use --download-grids to obtain them")
        no_group = core.OperationCoverageError("No operation for group")
        for last, expected in (((op, None), "Use separate output databases"), (missing, "test.tif")):
            with patch.object(core, "coordinate_operation", side_effect=[no_group, (op, None), last]) as configure:
                with self.assertRaises(ValueError) as error:
                    app.operations_for([a, b], VIEW, args)
                self.assertEqual([c.args[2] for c in configure.call_args_list], [VIEW, left, right])
            msg = str(error.exception)
            self.assertIn(expected, msg)
            if isinstance(last, Exception):
                self.assertNotIn(a.name, msg)
                self.assertNotIn("separate output", msg)
            else:
                self.assertLess(msg.index("Alpha"), msg.index("Zulu"))

    def test_collects_missing_grids_for_distinct_reference_groups(self):
        args = self.args(self.dem, "--vertical-crs", "HAE", "--download-grids")
        app.resolve_settings(args)
        a = catalog.identify_raster(catalog.Origin(self.dem), args)
        b_path = self.root / "b.tif"
        create_dem(b_path, VIEW, 100, 32617)
        b = catalog.identify_raster(catalog.Origin(b_path), args)
        with patch.object(core, "coordinate_operation", side_effect=core.GridsDownloaded) as op:
            with self.assertRaises(core.GridsDownloaded):
                app.operations_for([a, b], VIEW, args)
            self.assertEqual(op.call_count, 2)
            self.assertTrue(all(call.args[-1] for call in op.call_args_list))

    def test_plan_and_build_enforce_tile_limit_and_companion_destination(self):
        for flags in ((), ("--plan",)):
            with self.assertRaisesRegex(ValueError, "exceeds --tile-limit 1"):
                app.run(self.args(self.dem, "--vertical-crs", "HAE", "--tile-limit", "1", *flags))
            self.assertFalse(self.sqlite.exists())
        archive = self.sqlite.with_suffix(".3tz")
        archive.write_bytes(b"existing")
        for flags in ((), ("--plan",)):
            with self.assertRaisesRegex(ValueError, "Companion already exists"):
                app.run(self.args(self.dem, "--cloud", "split", *flags))
            self.assertEqual(archive.read_bytes(), b"existing")
            self.assertFalse(self.sqlite.exists())

    def test_no_lidar_coverage_has_a_remedy_in_plan_and_build(self):
        planned = app.run(self.args(self.dem, "--vertical-crs", "HAE", "--cloud", "split", "--plan"))
        self.assertEqual(planned["state"], "plan")
        self.assertFalse(self.sqlite.exists())
        converted = app.run(self.args(self.dem, "--vertical-crs", "HAE", "--cloud", "split"))
        self.assertEqual(converted["state"], "complete")
        self.assertEqual(converted["markers"], 0)
        self.assertFalse(self.sqlite.with_suffix(".3tz").exists())
        self.assertEqual(self.log.getvalue().count("No lidar covers this split crop"), 2)

    def test_pending_resume_plan_checks_frozen_configuration(self):
        result = app.run(self.args(self.dem, "--vertical-crs", "HAE", "--stop-after", "1"))
        self.assertEqual(result["state"], "paused")
        before = self.sqlite.read_bytes()
        original = app.make_config

        def change(*args, **kwargs):
            config, ops = original(*args, **kwargs)
            config["edge_policy"] = "changed"
            return config, ops

        with patch.object(app, "make_config", side_effect=change):
            for flags in ((), ("--plan",)):
                with self.assertRaisesRegex(ValueError, "configuration changed"):
                    app.run(self.args(self.dem, "--resume", *flags))
                self.assertEqual(before, self.sqlite.read_bytes())

    @unittest.skipUnless(shutil.which("pdal"), "PDAL needed to check actual ground return sampling")
    def test_class_two_samples_exclude_vegetation_withheld_and_dem_nodata(self):
        ds = gdal.Open(str(self.dem), gdal.GA_Update)
        band = ds.GetRasterBand(1)
        data = band.ReadAsArray()
        data[:, :20] = -9999
        band.WriteArray(data)
        band = ds = None
        xy = CRS(32617)
        to_xy = Transformer.from_crs(4326, xy, always_xy=True)
        csv = self.root / "points.csv"
        with csv.open("w") as stream:
            print("X,Y,Z,Classification,Withheld", file=stream)
            for lon in np.linspace(-84.0038, -83.9982, 18):
                for lat in np.linspace(35.9982, 36.0038, 18):
                    x, y = to_xy.transform(lon, lat)
                    for z, cls, withheld in ((125, 2, 0), (400, 2, 1), (600, 5, 0)):
                        print(x, y, z, cls, withheld, sep=",", file=stream)
        path = self.root/"sample.laz"
        prep.pdal("pdal", "pipeline", "--stdin", pipeline={"pipeline": [
            {"type": "readers.text", "filename": str(csv)},
            {"type": "writers.las", "filename": str(path), "a_srs": xy.to_wkt(),
             "minor_version": 4, "dataformat_id": 6}]})
        args = self.args(path, "--vertical-crs", "HAE", "--height-units", "meters")
        app.resolve_settings(args)
        cloud = catalog.identify_cloud(catalog.Origin(path), prep.cloud_summary(path, "pdal"), args)
        dem = catalog.identify_raster(catalog.Origin(self.dem), args)
        ops, _ = app.operations_for([cloud, dem], VIEW, args)
        cache = app.DatasetCache(1)
        self.addCleanup(cache.close)
        points = ground_check.ground_points(cloud, "pdal")
        self.assertEqual(len(points), 18**2)
        np.testing.assert_array_equal(points[:, 2], 125)
        count, delta = ground_check.compare(cloud, dem, points, VIEW, ops, cache)
        self.assertLess(count, ground_check.SPATIAL_BINS**2)
        self.assertGreaterEqual(count, ground_check.MIN_COMPARISONS)
        self.assertAlmostEqual(delta, 25., places=2)
        points[:, 2] -= 24.
        self.assertIsNone(ground_check.compare(cloud, dem, points, VIEW, ops, cache)[1])
        self.assertIsNone(ground_check.compare(cloud, dem, points[:1], VIEW, ops, cache)[1])
