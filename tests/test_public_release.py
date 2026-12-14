"""Public defaults, documented options and legacy numerical-setting inheritance."""

import ast
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from osgeo import gdal

import dem_to_atak as batch
from grid_paths import GRIDS
from test_batch import create_dem, native_query, tile_rows


ROOT = Path(__file__).resolve().parent.parent


class PublicReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root/"input.tif"
        self.output = self.root/"Local terrain.sqlite"

    def run_job(self, argv):
        with redirect_stdout(io.StringIO()):
            return batch.run(batch.parse_args(argv))

    @unittest.skipUnless(all((GRIDS/name).is_file() for name in
                            ("us_noaa_g1999u07.tif", "us_noaa_nadcon5_nad83_1986_nad83_harn_conus.tif")),
                         "Download test grids with tools/download_test_grids.py")
    def test_fresh_defaults_produce_navd88_to_hae_terrain_at_zoom16(self):
        self.source = self.root/"USGS_1M_17_x24y399_test.tif"
        create_dem(self.source,(-83.921,35.960,-83.920,35.961),300,26917)
        ds = gdal.Open(str(self.source), gdal.GA_Update)
        x, _, _, y, _, _ = ds.GetGeoTransform()
        ds.SetGeoTransform((x, 1, 0, y, 0, -1))
        ds.GetRasterBand(1).SetUnitType("")
        ds = None
        result=self.run_job([str(self.source),str(self.output),"--workers","1","--grids-dir",str(GRIDS)])
        self.assertEqual(result["state"],"complete")
        config=json.loads(batch.read_snapshot(self.output)["state"]["config"])
        self.assertEqual(config["vertical_crs"],"EPSG:5703")
        self.assertEqual(config["height_units"],"meters")
        self.assertEqual((config["min_zoom"],config["max_zoom"]),(8,16))
        self.assertEqual(config["title"],"Local terrain")
        height=native_query(self.output,-83.9205,35.9605)
        self.assertGreater(height,265)
        self.assertLess(height,272)

    def test_resume_inherits_old_explicit_height_zoom_and_label_despite_new_defaults(self):
        create_dem(self.source,(-84.001,35.999,-83.999,36.001),100,32617)
        inputs=[str(self.source),str(self.output)]
        settings=["--vertical-crs","HAE","--min-zoom","14","--max-zoom","17","--title","Existing label","--workers","1"]
        paused=self.run_job(inputs+settings+["--stop-after","2"])
        self.assertEqual(paused["state"],"paused")
        self.run_job(inputs+["--resume","--workers","2"])
        config=json.loads(batch.read_snapshot(self.output)["state"]["config"])
        self.assertEqual((config["vertical_crs"],config["max_zoom"],config["title"]),("HAE",17,"Existing label"))
        reference=self.root/"Different filename.sqlite"
        self.run_job([str(self.source),str(reference)]+settings)
        self.assertEqual(tile_rows(self.output),tile_rows(reference))

    def test_every_public_flag_has_a_usage_table_row_and_example(self):
        tree=ast.parse((ROOT/"dem_to_atak.py").read_text())
        public={"-h","--help"}
        for node in ast.walk(tree):
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and node.func.attr=="add_argument":
                for arg in node.args:
                    if isinstance(arg,ast.Constant) and isinstance(arg.value,str) and arg.value.startswith("-") and not arg.value.startswith("--_"):
                        public.add(arg.value)
        rows=[line.split("|") for line in (ROOT/"docs/USAGE.md").read_text().splitlines() if line.startswith("|")]
        for option in public:
            matches=[row for row in rows if len(row)>=6 and re.search(re.escape(option)+r"(?![\w-])",row[1])]
            self.assertTrue(matches,option+" needs a usage-reference table row")
            self.assertTrue(any(row[4].strip() for row in matches),option+" needs an example")

    def test_default_worker_count_respects_small_cpu_allocations(self):
        for cpus in (1,2,3,8):
            with self.subTest(cpus=cpus),patch.object(batch.os,"sched_getaffinity",return_value=set(range(cpus)),create=True):
                workers=batch.default_workers()
                self.assertGreaterEqual(workers,1)
                self.assertLessEqual(workers,4)
                self.assertLessEqual(workers,max(1,cpus-1))

    def test_default_grid_cache_uses_xdg_or_home_and_not_the_source_folder(self):
        with patch.dict(os.environ,{"XDG_CACHE_HOME":str(self.root/"cache")},clear=False):
            self.assertEqual(batch.default_grids_dir(),self.root/"cache/atak-terrain/proj_grids")
        with patch.dict(os.environ,{"XDG_CACHE_HOME":""},clear=False),patch.object(batch.Path,"home",return_value=self.root):
            self.assertEqual(batch.default_grids_dir(),self.root/".cache/atak-terrain/proj_grids")


if __name__ == "__main__":
    unittest.main()
