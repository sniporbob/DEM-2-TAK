"""Offline source metadata characterization and preparation-order checks."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from osgeo import gdal
from pyproj import CRS

import dem_to_atak as batch
import source_catalog as catalog
import source_prep as prep
from terrain_core import HEIGHT_SCALES
from test_batch import create_dem


FIXTURES = Path(__file__).parent / "fixtures" / "metadata"
RASTERS = {c["workunit"]: c for c in json.loads((FIXTURES/"cases.json").read_text())}
CLOUDS = json.loads((FIXTURES/"clouds.json").read_text())


class SourceCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.args = self.options()
        capture = redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def options(self, *flags):
        args = batch.parse_args([str(self.root), str(self.root/"out.sqlite"), *flags])
        batch.resolve_settings(args)
        return args

    def raster(self, unit):
        case = RASTERS[unit]
        path = self.root / case["file"]
        with zipfile.ZipFile(FIXTURES/"samples.zip") as archive:
            path.write_bytes(archive.read(path.name))
        ds = gdal.Open(str(path))
        self.assertEqual(float(ds.ReadAsArray(*case["sample_pixel"], 1, 1)[0, 0]), case["raw"])
        url = case["source"]
        origin = catalog.Origin(path, url, 1, prep.survey_hint(url))
        return catalog.identify_raster(origin, self.args)

    def test_opr_headers_and_resolved_heights(self):
        self.assertEqual(len(RASTERS), 9)
        for unit, case in RASTERS.items():
            with self.subTest(unit=unit):
                source = self.raster(unit)
                self.assertEqual(source.crs.to_epsg(), case["expected_horizontal"])
                height = source.metadata.elevation
                self.assertEqual(height.assumptions, ())
                self.assertEqual(height.vertical, case["expected_ref"])
                self.assertAlmostEqual(height.meters_per_unit, HEIGHT_SCALES[case["expected_unit"]], places=10)
                self.assertEqual(source.evidence["workunit"], unit)
                self.assertEqual(source.vertical_crs, height.vertical)

    def test_eight_pdal_header_variants(self):
        self.assertEqual(len(CLOUDS), 8)
        for case in CLOUDS:
            url, expected = case.get("source"), case["expected"]
            origin = catalog.Origin(Path(url.rsplit("/", 1)[1] if url else case["synthetic"]), url)
            with self.subTest(source=origin.path.name), patch.object(prep, "pdal", return_value=json.dumps(case)):
                summary = prep.cloud_summary(origin.path, "pdal")
                if expected.get("needs_evidence"):
                    with self.assertRaisesRegex(ValueError, "Missing CRS"):
                        catalog.identify_cloud(origin, summary, self.args)
                    continue
                source = catalog.identify_cloud(origin, summary, self.args)
                xy = source.crs.source_crs if source.crs.is_bound else source.crs
                self.assertEqual(xy.to_epsg(), expected["horizontal"])
                self.assertEqual(source.metadata.elevation.vertical, expected["height"])
                self.assertAlmostEqual(source.metadata.elevation.meters_per_unit,
                                       HEIGHT_SCALES[expected["unit"]], places=10)

    def test_discovery_retains_line_origin_and_order(self):
        listing = self.root/"list.txt"
        url = RASTERS["MI_31Co_Jackson_2016"]["source"]
        (self.root/"local.tif").touch()
        listing.write_text(f"\n{url}\nlocal.tif\n{url}\n")
        remote, local = prep.discover(listing, False, self.root/"cache", self.root/"grids", batch.input_paths)
        self.assertEqual((remote.url, remote.line, remote.survey), (url, 2, "MI_31Co_Jackson_2016"))
        self.assertEqual((local.path, local.url, local.line), (self.root/"local.tif", None, 3))

    def test_header_cache_cannot_turn_explicit_units_into_a_default(self):
        path = self.root/"ambiguous.laz"
        path.touch()
        origin = catalog.Origin(path)
        data = dict(bounds=dict(minx=2577600, miny=598000, maxx=2577610, maxy=598010),
                    num_points=100, srs={"wkt": CRS(6576).to_wkt()})
        with patch.object(prep, "cloud_summary", return_value=data) as read:
            explicit = self.options("--height-units", "meters", "--vertical-crs", "HAE")
            source = prep.read_cloud(origin, explicit, self.root, "test")
            self.assertEqual(source.metadata.elevation.units_from, "option")
            with self.assertRaisesRegex(ValueError, "Unverified"):
                prep.read_cloud(origin, self.args, self.root, "test")
            read.assert_called_once()
            path.write_bytes(b"new version")
            prep.read_cloud(origin, explicit, self.root, "test")
            self.assertEqual(read.call_count, 2)

    def test_preflight_prunes_distant_cloud_before_gridding_but_preserves_updates(self):
        item = next(c for c in CLOUDS if c["expected"].get("horizontal") == 2919)
        summary = item["summary"]
        origin = catalog.Origin(self.root/"far.laz")
        cloud = catalog.identify_cloud(origin, summary, self.args)
        dem = self.raster("TN_Scott_1_D24")
        self.args.bbox = dem.bounds
        with patch.object(prep, "rasterize", side_effect=AssertionError("unexpected gridding")), \
                patch.object(batch, "operations_for", return_value=({}, {})):
            kept = batch.preflight_inputs(self.args, [cloud, dem])
            self.assertEqual(prep.materialize(kept, self.args, self.root, "test"), [dem])
        self.args.update = True
        with patch.object(batch, "operations_for", return_value=({}, {})):
            self.assertEqual(batch.preflight_inputs(self.args, [cloud, dem]), [cloud, dem])

    def test_plan_checks_transform_before_opening_output(self):
        path = self.root/"dem.tif"
        create_dem(path, (-84.001, 35.999, -83.999, 36.001), 100)
        for flags in [[], ["--plan"]]:
            args = self.options("--vertical-crs", "HAE", *flags)
            with patch.object(batch.core, "coordinate_operation", side_effect=ValueError("grid unavailable")):
                with self.assertRaisesRegex(ValueError, "dem.tif.*grid unavailable"):
                    batch.run(args)
            self.assertFalse(args.output.exists())

    def test_failure_precedes_cloud_pipeline(self):
        item = next(c for c in CLOUDS if c["expected"].get("horizontal") == 2919)
        path = self.root/"legacy.laz"
        path.touch()
        args = self.options("--plan")
        with patch.object(prep.shutil, "which", return_value="pdal"), \
                patch.object(prep, "pdal", side_effect=["version", json.dumps(item)]) as cli, \
                patch.object(batch.core, "coordinate_operation", side_effect=ValueError("bad operation")):
            with self.assertRaisesRegex(ValueError, "legacy.laz.*bad operation"):
                batch.run(args)
        self.assertEqual([c.args[1] for c in cli.call_args_list], ["--version", "info"])
        self.assertFalse(args.output.exists())

    def test_band_encoding_and_option_evidence(self):
        path = self.root/"test.tif"
        create_dem(path, (-84.001, 35.999, -83.999, 36.001), 100)
        ds = gdal.Open(str(path), gdal.GA_Update)
        ds.GetRasterBand(1).SetScale(0.1)
        ds.GetRasterBand(1).SetOffset(-20)
        ds = None
        args = self.options("--vertical-crs", "HAE")
        meta = catalog.identify_raster(catalog.Origin(path), args).metadata
        self.assertEqual((meta.band_scale, meta.band_offset), (0.1, -20))
        self.assertEqual(meta.elevation.datum_from, "option")
        self.assertEqual(meta.elevation.assumptions, ())
