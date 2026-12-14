"""Keep the same height interpretation through cache hits, updates and resumes."""
from contextlib import redirect_stdout
import io
import json
import os
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer

import dem_to_atak as app
import source_catalog as catalog
import source_prep as prep
import usgs_metadata
from terrain_core import HEIGHT_SCALES
from test_batch import create_dem, native_query
from test_split import SPLIT, inspect as canopy_centers

CENTER_X, CENTER_Y = 245000, 3980000
XY = CRS(32617)
TO_MAP = Transformer.from_crs(XY, 4326, always_xy=True)


def xml(units):
    return (f"<metadata><spref><vertdef><altsys><altdatum>HAE</altdatum><altunits>{units}</altunits>"
            "</altsys></vertdef></spref></metadata>")


class FrozenResolutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "terrain.sqlite"
        self.dem = self.root / "fallback.tif"
        self.cloud = self.root / "sample.laz"
        w, s = TO_MAP.transform(CENTER_X - 20, CENTER_Y - 20)
        e, n = TO_MAP.transform(CENTER_X + 75, CENTER_Y + 60)
        create_dem(self.dem, (w, s, e, n), 400, 32617)
        dst = gdal.Open(str(self.dem), gdal.GA_Update)
        dst.GetRasterBand(1).SetScale(.25)
        dst.GetRasterBand(1).SetOffset(-5.)
        dst = None
        self.listing = self.root / "inputs.txt"
        self.listing.write_text(f"{self.dem.name}\n")
        capture = redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def args(self, *flags, db=None):
        return app.parse_args([str(self.listing), str(db or self.db), "--vertical-crs", "HAE",
                               "--min-zoom", "16", "--max-zoom", "17", "--workers", "1",
                               "--metadata", "offline", "--grids-dir", str(self.root/"grids"), *flags])

    def query(self, x, y, db=None):
        lon, lat = TO_MAP.transform(CENTER_X+x, CENTER_Y+y)
        return native_query(db or self.db, lon, lat, 17)

    def make_cloud(self):
        import laspy

        f = laspy.create(point_format=6, file_version="1.4")
        f.header.add_crs(XY)
        points = [(x, y, 100, 2, 1) for x in range(36) for y in range(30)]
        points += [(x, y, 106 - .36*abs(x-12), 1, 1 if 7 < y < 19 else 2)
                   for x in np.arange(6, 18.5, .5) for y in np.arange(7, 19.5, .5)]
        # The labeled tree is away from the roof and above the DEM gap.
        points += [(46, 16, 118, 5, 1)]
        x, y, z, cls, returns = np.array(points).T
        f.x = x + CENTER_X
        f.y = y + CENTER_Y
        f.z = z / HEIGHT_SCALES["us-survey-feet"]
        f.classification = cls.astype("u1")
        f.number_of_returns = returns.astype("u1")
        f.return_number = np.ones(len(points), dtype="u1")
        f.write(self.cloud)
        self.sidecar = self.cloud.with_suffix(".laz.xml")
        self.sidecar.write_text(xml("Ft US"))
        self.listing.write_text(f"{self.dem.name}\n{self.cloud.name}\n")

    @unittest.skipUnless(SPLIT, "PDAL and split dependencies are required")
    def test_mixed_units_roof_canopy_and_scaled_tiff_survive_metadata_refresh(self):
        self.make_cloud()
        setup = ("--cloud", "split", "--infer-roofs", "--vegetation", "infer")
        paused = app.run(self.args(*setup, "--stop-after", "1"))
        self.assertEqual(paused["state"], "paused")
        cfg = json.loads(app.read_snapshot(self.db)["job"]["config"])
        roofs = next(s for s in cfg["sources"] if s.get("cloud_mode") == "split")
        ground = next(s for s in cfg["sources"] if s.get("cloud_mode") == "ground")
        self.assertEqual(roofs["resolution"], ground["resolution"])
        self.assertEqual(roofs["resolution"]["origin"]["line"], 2)
        self.assertEqual(roofs["resolution"]["evidence"]["xml_height_fields"][self.sidecar.name][0]["altunits"], "Ft US")
        self.assertNotIn("z_scale", cfg["split"]["files"][roofs["path"]])
        index = cfg["split"]["files"][roofs["path"]]["roof_indices"]
        self.assertGreater(index["count"], 0)
        index_path = Path(index["path"])
        original = index_path.read_bytes()
        index_path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        os.utime(index_path, ns=(index_path.stat().st_atime_ns, index["mtime"]))
        with self.assertRaisesRegex(ValueError, "Frozen roof index contents changed"):
            app.run(self.args("--resume", "--plan"))
        index_path.write_bytes(original)
        os.utime(index_path, ns=(index_path.stat().st_atime_ns, index["mtime"]))
        self.sidecar.write_text(xml("meters"))
        # Frozen terrain and canopy use the saved definition. No catalog lookup
        # or operation selection is needed even if newer metadata is requested.
        with patch.object(usgs_metadata.Surveys, "lookup", side_effect=AssertionError("lookup during resume")), \
                patch.object(app.core, "coordinate_operation", side_effect=AssertionError("reselected operation")):
            resumed = app.run(self.args("--resume", "--metadata", "refresh", "--workers", "2"))
        self.assertEqual(resumed["markers"], 1)
        self.assertAlmostEqual(self.query(3, 5), 100, places=1)
        self.assertAlmostEqual(self.query(12, 13), 106, delta=.3)
        self.assertAlmostEqual(self.query(49, 16), 95, places=1)
        llh = Transformer.from_crs(4978, 4979, always_xy=True).transform(*canopy_centers(self.db.with_suffix(".3tz")).T.tolist())
        self.assertAlmostEqual(float(llh[2][0]), 118, delta=.01)
        other = self.root / "fresh.sqlite"
        app.run(self.args("--cloud", "ground", db=other))
        self.assertAlmostEqual(self.query(3, 5, other), 100 / HEIGHT_SCALES["us-survey-feet"], delta=.1)

    @unittest.skipUnless(SPLIT, "PDAL and split dependencies are required")
    def test_inconsistent_split_cache_is_detected_before_writing_database(self):
        self.make_cloud()
        app.run(self.args("--cloud", "split", "--plan"))
        manifest, = (self.root/".dem2tak"/"rasters").glob("*/cloud.json")
        previous = manifest.read_bytes()
        broken = json.loads(previous)
        broken["classes"]["5"] = 0
        manifest.write_text(json.dumps(broken))
        with self.assertRaisesRegex(ValueError, "Cached split classifications differ"):
            app.run(self.args("--cloud", "split"))
        self.assertFalse(self.db.exists())
        manifest.write_bytes(previous)
        self.assertEqual(app.run(self.args("--cloud", "split"))["markers"], 1)

    @unittest.skipUnless(shutil.which("pdal"), "PDAL is required for the State Plane grid round trip")
    def test_state_plane_origin_rounding_does_not_invalidate_cache(self):
        table = self.root/"survey.csv"
        table.write_text("X,Y,Z,Classification\n2128000,13693001,400,2\n2128001,13693001,401,2\n")
        prep.pdal("pdal", "pipeline", "--stdin", pipeline={"pipeline": [
            {"type": "readers.text", "filename": str(table)},
            {"type": "writers.las", "filename": str(self.cloud), "a_srs": CRS(2919).to_wkt()}]})
        args = self.args("--cloud", "ground", "--height-units", "us-survey-feet")
        app.resolve_settings(args)
        native = prep.read_cloud(catalog.Origin(self.cloud), args, self.root/"cache", "test")
        path = prep.rasterize(native, self.root/"cache", args, "test")
        view = catalog.raster_view(path, native, args)
        self.assertIs(view.resolution, native.resolution)
        ds = gdal.Open(str(path), gdal.GA_Update)
        left, *gt = ds.GetGeoTransform()
        ds.SetGeoTransform((left + .25, *gt))
        ds = None
        with self.assertRaisesRegex(ValueError, "Cached raster differs"):
            catalog.raster_view(path, native, args)

    def test_metadata_only_update_cannot_reinterpret_existing_raster(self):
        ds = gdal.Open(str(self.dem), gdal.GA_Update)
        ds.GetRasterBand(1).SetUnitType("")
        ds = None
        sidecar = self.dem.with_suffix(".xml")
        sidecar.write_text(xml("meters"))
        app.run(self.args())
        original = self.db.read_bytes()
        sidecar.write_text(xml("international feet"))
        for flags in ((), ("--plan",)):
            with self.assertRaisesRegex(ValueError, "Build to a new SQLite filename"):
                app.run(self.args("--update", *flags))
            self.assertEqual(original, self.db.read_bytes())
        other = self.root / "corrected.sqlite"
        app.run(self.args(db=other))
        self.assertAlmostEqual(self.query(20, 16, other), 95 * HEIGHT_SCALES["feet"], delta=.1)

    def test_provenance_changes_keep_saved_resolution_without_rewriting_tiles(self):
        app.run(self.args())
        before = self.db.read_bytes()
        self.listing.write_text("\n\n" + self.dem.name + "\n")
        self.assertEqual(app.run(self.args("--update"))["state"], "unchanged")
        self.assertEqual(before, self.db.read_bytes())
        saved = json.loads(app.read_snapshot(self.db)["state"]["config"])
        self.assertEqual(saved["sources"][0]["resolution"]["origin"]["line"], 1)

    def test_missing_or_changed_frozen_grid_requires_original(self):
        grid = self.root/"pinned.tif"
        grid.write_bytes(b"original grid bytes")
        expected = app.fingerprint_grids([grid.name], self.root)
        cfg = {"operations": {}, "grids": expected}
        args = self.args("--resume")
        args.grids_dir = self.root
        self.assertEqual(app.frozen_operations(cfg, args)[2], expected)
        grid.write_bytes(b"different bytes")
        with self.assertRaisesRegex(ValueError, "Frozen PROJ grids changed"):
            app.frozen_operations(cfg, args)
        grid.unlink()
        with self.assertRaisesRegex(ValueError, "Frozen PROJ grid unavailable"):
            app.frozen_operations(cfg, args)
