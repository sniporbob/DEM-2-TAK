"""End-to-end and adversarial cases for Alpha 8. No network required."""
from contextlib import redirect_stdout
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np
from osgeo import gdal
from pyproj import CRS

import canopy
import dem_to_atak as app
import source_catalog as catalog
import source_prep as prep
import source_reference as ref
import terrain_core as core
import usgs_metadata as usgs
from test_batch import create_dem, native_query
from test_source_catalog import FIXTURES, RASTERS, CLOUDS


BOX = (-84.001, 35.999, -83.999, 36.001)
TN = RASTERS["TN_Eastern_2_16_B16_Del2_2016"]
XML = b"""<metadata><spref><vertdef><altsys>
<altdatum>North American Vertical Datum of 1988 (GEOID12B)</altdatum>
<altunits>Ft US</altunits></altsys></vertdef></spref></metadata>"""


class SurveyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.out = self.root / "out.sqlite"
        self.path = self.root / "example.tif"
        self.cache = self.root / "cache"
        capture = redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        blocked = patch.object(usgs, "fetch", side_effect=AssertionError("unexpected metadata request"))
        self.fetch = blocked.start()
        self.addCleanup(blocked.stop)

    def options(self, *extra, path=None):
        args = app.parse_args([str(path or self.path), str(self.out), "--workers", "1",
                               "--cache-dir", str(self.cache), *extra])
        if not args.resume:
            app.resolve_settings(args)
        return args

    def tile(self, case=TN):
        self.path = self.root / case["file"]
        with zipfile.ZipFile(FIXTURES/"samples.zip") as source:
            self.path.write_bytes(source.read(self.path.name))
        return self.path

    def test_richer_reader_alternatives_and_invalid_first_choice(self):
        xy, xyz = CRS(6576), CRS("EPSG:6576+6360")
        for metadata in ({"comp_spatialreference": xyz.to_wkt()},
                         {"srs": {"json": xyz.to_json_dict()}},
                         {"srs": {"horizontal": xy.to_wkt(), "vertical": CRS(6360).to_wkt()}}):
            summary = {"srs": {"compoundwkt": "broken", "wkt": xy.to_wkt()}, "metadata": metadata}
            with patch.object(prep, "pdal", return_value=json.dumps({"summary": summary})) as reader:
                crs = CRS(prep.crs_wkt(prep.cloud_summary("in.las", "pdal")))
                self.assertEqual(ref.height_reference(crs)[0], "EPSG:5703")
                self.assertAlmostEqual(ref.height_reference(crs)[1], 1200/3937)
                reader.assert_called_once()

    def test_second_reader_query_can_upgrade_2d(self):
        responses = [{"summary": {"srs": {"wkt": CRS(6576).to_wkt()}}},
                     {"metadata": {"spatialreference": CRS("EPSG:6576+6360").to_wkt()}}]
        with patch.object(prep, "pdal", side_effect=map(json.dumps, responses)):
            self.assertEqual(len(CRS(prep.crs_wkt(prep.cloud_summary("x", "pdal"))).axis_info), 3)

    def test_conflicting_header_alternatives(self):
        for code in ("EPSG:6576+5703", "EPSG:6576+5773", "EPSG:2919+6360"):
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                ref.richest_crs({"srs": {"compoundwkt": CRS("EPSG:6576+6360").to_wkt(),
                                         "wkt": CRS(code).to_wkt()}})

    def test_generic_foot_does_not_override_specific_axis(self):
        crs = CRS("EPSG:6576+6360")
        for label in ("ft", "US Foot", "feet", "ftUS", "US survey feet"):
            self.assertAlmostEqual(ref.height_reference(crs, label)[1], 1200/3937)
        for label in ("meters", "international foot"):
            with self.assertRaisesRegex(ValueError, "disagree"):
                ref.height_reference(crs, label)

    def test_legacy_geotiff_full_crs_is_scoped(self):
        key = "GTIFF_REPORT_COMPD_CS"
        previous = gdal.GetThreadLocalConfigOption(key)
        self.addCleanup(gdal.SetThreadLocalConfigOption, key, previous)
        gdal.SetThreadLocalConfigOption(key, "NO")
        ds = gdal.GetDriverByName("GTiff").Create(str(self.path), 4, 4, 1, gdal.GDT_Int16,
                                                  options=["GEOTIFF_VERSION=1.0"])
        ds.SetGeoTransform((-84, .0001, 0, 36, 0, -.0001))
        ds.SetProjection(CRS("EPSG:4326+5773").to_wkt())
        ds = None
        self.assertEqual(app.inspect_source(self.path).vertical_crs, "EPSG:5773")
        self.assertEqual(gdal.GetThreadLocalConfigOption(key), "NO")

    def test_missing_or_singular_pixel_location(self):
        for gt in (None, (-84, 1, 1, 36, 1, 1)):
            ds = gdal.GetDriverByName("GTiff").Create(str(self.path), 4, 4, 1, gdal.GDT_Int16)
            ds.SetProjection(CRS(4326).to_wkt())
            if gt:
                ds.SetGeoTransform(gt)
            ds = None
            with self.assertRaisesRegex(ValueError, "world file"):
                app.run(self.options())
            self.assertFalse(self.out.exists())

    def test_projection_sidecar_and_local_xml(self):
        create_dem(self.path, BOX, 100)
        ds = gdal.Open(str(self.path), gdal.GA_Update)
        ds.SetProjection("")
        ds.GetRasterBand(1).SetUnitType("")
        ds = None
        self.path.with_suffix(".prj").write_text(CRS(4326).to_wkt())
        self.path.with_suffix(".tif.xml").write_bytes(XML)
        src = catalog.identify_raster(catalog.Origin(self.path), self.options())
        self.assertEqual(src.vertical_crs, "EPSG:5703")
        self.assertAlmostEqual(src.height_scale(None), 1200/3937)
        self.assertEqual(src.crs.to_epsg(), 4326)

    def test_scaled_integer_nodata_canopy_sqlite_and_resume(self):
        ds = gdal.GetDriverByName("GTiff").Create(str(self.path), 100, 100, 1, gdal.GDT_Int16)
        ds.SetProjection(CRS(4326).to_wkt())
        ds.SetGeoTransform((BOX[0], .00002, 0, BOX[3], 0, -.00002))
        band = ds.GetRasterBand(1)
        band.Fill(1000)
        band.WriteArray(np.array([[-9999]], dtype=np.int16), 0, 0)
        band.SetNoDataValue(-9999)
        band.SetScale(.1)
        band.SetOffset(-20)
        band.SetUnitType("international foot")
        band = ds = None
        ds = gdal.Open(str(self.path))
        values = core.bilinear_at(ds, [-84, -84.00099], [36, 36.00099])
        self.assertAlmostEqual(values[0], 80)
        self.assertTrue(np.isnan(values[1]))
        ds = None
        args = self.options("--vertical-crs", "HAE", "--stop-after", "1")
        src = catalog.identify_raster(catalog.Origin(self.path), args)
        index, cache = app.SourceIndex([src]), app.DatasetCache(1)
        self.addCleanup(index.close)
        self.addCleanup(cache.close)
        ops, _ = app.operations_for([src], BOX, args)
        data = canopy.ground_heights(np.array([[-84., 36., 0.]]), index, cache, ops, 1.)
        self.assertAlmostEqual(data[0], 80 * .3048)
        self.assertEqual(app.run(args)["state"], "paused")
        with patch.object(usgs.Surveys, "lookup", side_effect=AssertionError("must stay frozen")):
            self.assertEqual(app.run(self.options("--resume"))["state"], "complete")
        self.assertAlmostEqual(native_query(self.out, -84, 36), 24.4, places=1)

    def test_url_listing_and_uget_reuse_same_verified_workunit_offline(self):
        path = self.tile()
        listing = self.root / "urls.txt"
        listing.write_text(TN["source"] + "\n")
        cached = prep.destination(TN["source"], self.cache)
        cached.parent.mkdir(parents=True)
        cached.write_bytes(path.read_bytes())
        opts = [self.options("--metadata", "offline", path=listing),
                self.options("--source-urls", str(listing), "--metadata", "offline"),
                self.options("--metadata", "offline")]
        with patch.object(prep, "transfer", side_effect=AssertionError("must not download")):
            for args in opts:
                src, = prep.prepare_sources(args, app.input_paths)
                self.assertAlmostEqual(src.height_scale(None), 1200/3937)
                self.assertEqual(src.metadata.origin.url, TN["source"])
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "source-urls"):
            prep.prepare_sources(self.options(), app.input_paths)

    def test_wrong_or_ambiguous_workunit_never_wins_by_order(self):
        ne = RASTERS["NE_NRCS_OrthoLidar_B4_2017"]
        key = usgs.locate(ne["source"], False)
        rows = usgs.bundled()
        self.assertEqual(len(rows[key]), 2)
        xy, bounds = CRS(6343), (-103., 40., -100., 41.)
        row = usgs.match(rows, key, xy, bounds)
        self.assertEqual(row["workunit"], ne["workunit"])
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            usgs.match({key: [row, row]}, key, xy, bounds)
        with self.assertRaisesRegex(ValueError, "projection"):
            usgs.match({key: [row]}, key, CRS(6576), bounds)
        with self.assertRaisesRegex(ValueError, "outside"):
            usgs.match({key: [row]}, key, xy, BOX)

    def test_bad_folder_wrong_product_and_host_never_match(self):
        url = TN["source"]
        for bad in (url.replace("prd-tnm.", "other."), url.replace("/TIFF/", "/nested/TIFF/"),
                    url.replace("/OPR/", "/S1M/"), url.replace("/TIFF/", "0/TIFF/")):
            self.assertNotIn(usgs.locate(bad, False), usgs.bundled())
        self.assertIsNone(usgs.locate(url, True))
        self.assertEqual(usgs.locate(url, False),
                         usgs.locate(url.replace("prd-tnm.s3.amazonaws.com", "s3.amazonaws.com/prd-tnm"), False))

    def test_ambiguous_local_name(self):
        self.tile()
        listing = self.root / "urls.txt"
        listing.write_text(TN["source"] + "\n" + TN["source"].replace("/TIFF/", "/other/"))
        with self.assertRaisesRegex(ValueError, "Two USGS URLs"):
            app.run(self.options("--source-urls", str(listing)))
        self.assertFalse(self.out.exists())

    def test_catalog_and_product_xml_round_trip(self):
        self.tile()
        origin = catalog.Origin(self.path, TN["source"])
        row = usgs.bundled()[usgs.locate(origin.url, False)][0]
        base = usgs.folder(row["metadata_link"], link=True)[1] + "/best_use_xml/"
        keys = ["roads.shp.xml", "LPC_points.xml", "DEM_ground.xml"]
        listing = "<ListBucketResult>" + "".join(f"<Key>{base}{k}</Key>" for k in keys) + "</ListBucketResult>"
        # This work unit's catalog height is blank. XML has to supply both fields.
        raw = gzip.decompress(usgs.SNAPSHOT.read_bytes())
        raw = b"".join(line.replace(b'"6360"', b'"Unknown"') if line.startswith(TN["workunit"].encode())
                       else line for line in raw.splitlines(keepends=True))
        self.fetch.side_effect = [raw, listing.encode(), XML]
        args = self.options("--metadata", "refresh")
        src = catalog.identify_raster(origin, args)
        self.assertTrue(self.fetch.call_args.args[0].endswith("DEM_ground.xml"))
        self.assertEqual(src.metadata.elevation.units_from, "survey XML")
        self.fetch.side_effect = AssertionError("offline requested")
        second = catalog.identify_raster(origin, self.options("--metadata", "offline"))
        self.assertEqual(second.fingerprint, src.fingerprint)
        self.fetch.side_effect = [b"<html>error</html>", OSError("offline")]
        third = catalog.identify_raster(origin, args)
        self.assertEqual(third.fingerprint, src.fingerprint)

    def test_xml_excludes_ambiguous_products_and_entities(self):
        self.assertIsNone(usgs.xml_candidate(["x/DEM_A.xml", "x/DEM_B.xml", "x/roads.shp.xml"], "x/", False))
        self.assertIsNone(usgs.xml_candidate(["x/DEM_A.xml"], "x/", True))
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            usgs.xml_root(b'<!DOCTYPE x [<!ENTITY bad SYSTEM "file:///x">]><x/>')
        with self.assertRaisesRegex(ValueError, "map reference"):
            list(usgs.xml_heights(XML.replace(b"<spref>", b"<spref><horizsys><geodetic><horizdn>NAD83 HARN"
                                           b"</horizdn></geodetic></horizsys>"), BOX, False, CRS(6576)))

    def test_conflicting_units_and_untagged_input_do_not_create_database(self):
        create_dem(self.path, BOX, 100)
        with self.assertRaisesRegex(ValueError, "height reference"):
            app.run(self.options())
        self.path.with_suffix(".xml").write_bytes(XML)
        with self.assertRaisesRegex(ValueError, "units disagree"):
            app.run(self.options("--height-units", "meters"))
        self.assertFalse(self.out.exists())

    def test_untagged_lidar_uses_its_own_workunit_or_stops(self):
        case = next(c for c in CLOUDS if c["expected"].get("horizontal") == 6576)
        summary = dict(case["summary"], srs={"wkt": CRS(6576).to_wkt()})
        orig = catalog.Origin(Path(case["source"].split("/")[-1]), case["source"])
        src = catalog.identify_cloud(orig, summary, self.options())
        self.assertAlmostEqual(src.metadata.z_multiplier(self.options()), 1200/3937)
        self.assertEqual(src.vertical_crs, "EPSG:5703")
        with self.assertRaisesRegex(ValueError, "elevation units"):
            catalog.identify_cloud(catalog.Origin(orig.path), summary, self.options())

    def test_northern_mariana_label_alone_is_insufficient(self):
        self.tile(RASTERS["PI_CNMI_hydroflattened_ellipsoid_2019"])
        with self.assertRaisesRegex(ValueError, "Unconfirmed ellipsoid"):
            app.run(self.options())
        self.assertFalse(self.out.exists())

    def test_broken_laz_chunk_table_has_a_download_remedy(self):
        with patch.object(prep.subprocess, "run") as call:
            call.return_value.returncode = 1
            call.return_value.stderr = "PDAL: readers.las: Invalid version found in LAZ chunk table."
            with self.assertRaisesRegex(RuntimeError, "Finish the download"):
                prep.pdal("pdal", "info", "--summary", "partial.laz")

    def test_crop_can_exclude_distant_unsupported_band(self):
        create_dem(self.path, BOX, 100)
        ds = gdal.Open(str(self.path), gdal.GA_Update)
        ds.GetRasterBand(1).SetUnitType("unsupported")
        ds = None
        args = self.options("--bbox", "-78", "37", "-77", "38")
        distant = catalog.identify_raster(catalog.Origin(self.path), args)
        with self.assertRaisesRegex(ValueError, "No source overlaps"):
            app.preflight_inputs(args, [distant])
        args.update = True
        with self.assertRaisesRegex(ValueError, "Unsupported raster"):
            catalog.identify_raster(catalog.Origin(self.path), args)
