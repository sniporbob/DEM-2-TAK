"""Mixed-CRS composition, boundary, and checkpoint integration tests."""

import contextlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal, osr
from pyproj import CRS, Transformer

import dem_to_atak as batch
import terrain_core as core
from grid_paths import GRIDS

gdal.UseExceptions()
ROI = (-84.004, 35.998, -83.994, 36.003)


def create_dem(path, bbox, value, epsg=4326, nodata_hole=False):
    tr = Transformer.from_crs(4326, epsg, always_xy=True)
    west,south,east,north = bbox
    x,y = tr.transform([west,east,west,east],[south,south,north,north])
    left,right,bottom,top = min(x),max(x),min(y),max(y)
    width=height=96
    ds = gdal.GetDriverByName("GTiff").Create(str(path),width,height,1,gdal.GDT_Float32)
    ds.SetGeoTransform((left,(right-left)/width,0,top,0,-(top-bottom)/height))
    crs=osr.SpatialReference();crs.ImportFromEPSG(epsg);ds.SetProjection(crs.ExportToWkt())
    data=np.full((height,width),value,dtype=np.float32)
    if nodata_hole:
        data[30:66,30:66]=-9999
    ds.GetRasterBand(1).SetUnitType("m")
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds.GetRasterBand(1).WriteArray(data)
    ds=None


def read_tile(path, z, x, y):
    key=(((z<<z)+x)<<z)+y
    with contextlib.closing(sqlite3.connect(path)) as db:
        result=db.execute("SELECT tile FROM tiles WHERE key=?",(key,)).fetchone()
    if result is None:
        return None
    name="/vsimem/atak_batch_test.png"
    gdal.FileFromMemBuffer(name,result[0])
    try:
        ds=gdal.Open(name)
        raw=ds.ReadAsArray().astype(np.uint32)
        ds=None
    finally:
        gdal.Unlink(name)
    return -10000+(raw[0]*65536+raw[1]*256+raw[2])*.1,raw[3]


def native_query(path, lon, lat, z=16):
    span=180/(1<<z)
    x,y=int(np.floor((lon+180)/span)),int(np.floor((90-lat)/span))
    data=read_tile(path,z,x,y)
    if data is None:
        return np.nan
    values,alpha=data
    px=(lon-(-180+x*span))/span*255
    py=(90-y*span-lat)/span*255
    ix,iy=int(np.floor(px)),int(np.floor(py))
    jx,jy=int(np.ceil(px)),int(np.ceil(py))
    fx,fy=px-ix,py-iy
    result=0
    for col,row,w in ((ix,iy,(1-fx)*(1-fy)),(jx,iy,fx*(1-fy)),(ix,jy,(1-fx)*fy),(jx,jy,fx*fy)):
        if alpha[row,col]==0 and w>1e-12:
            return np.nan
        result+=values[row,col]*w
    return result


def tile_rows(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        return list(db.execute("SELECT key,tile FROM tiles ORDER BY key"))


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.inputs=self.root/"inputs";self.inputs.mkdir()

    def args(self,name="out.sqlite",extra=(),input_path=None):
        return batch.parse_args([str(input_path or self.inputs),str(self.root/name),"--bbox",*map(str,ROI),
                                 "--vertical-crs","HAE","--min-zoom","14","--max-zoom","16",
                                 "--title","batch test","--workers","1","--commit-every","2",*extra])

    def run_job(self,args):
        with contextlib.redirect_stdout(io.StringIO()):
            return batch.run(args)

    def common_inputs(self):
        create_dem(self.inputs/"a_left.tif",(-84.004,35.998,-83.999,36.003),100,32616)
        create_dem(self.inputs/"b_right.tiff",(-84.0005,35.998,-83.994,36.003),200,32617)

    def test_mixed_utm_zones_and_overlap_priority(self):
        self.common_inputs()
        result=self.run_job(self.args())
        self.assertEqual(result["state"],"complete")
        out=self.root/"out.sqlite"
        self.assertAlmostEqual(native_query(out,-84.002,36.0005),100,places=5)
        self.assertAlmostEqual(native_query(out,-83.997,36.0005),200,places=5)
        self.assertAlmostEqual(native_query(out,-83.9997,36.0005),100,places=5)

    @unittest.skipUnless((GRIDS / "us_noaa_g1999u07.tif").is_file(), "Install the NAVD88 test grid")
    def test_tagged_tiffs_mix_vertical_datums_and_units_on_resume(self):
        left = self.inputs / "a_ellipsoid.tif"
        right = self.inputs / "b_navd88.tiff"
        create_dem(left, (-84.004, 35.998, -84.000, 36.003), 100)
        create_dem(right, (-83.999, 35.998, -83.994, 36.003), 100 / core.HEIGHT_SCALES["us-survey-feet"])
        for path, epsg, units in ((left, 4979, "m"), (right, "EPSG:4326+6360", "US survey foot")):
            ds = gdal.Open(str(path), gdal.GA_Update)
            ds.SetProjection(CRS(epsg).to_wkt())
            ds.GetRasterBand(1).SetUnitType(units)
            ds = None

        opts = ["--grids-dir", str(GRIDS), "--workers", "2"]
        self.assertEqual(self.run_job(self.args(extra=[*opts, "--stop-after", "1"]))["state"], "paused")
        self.assertEqual(self.run_job(self.args(extra=[*opts, "--resume"]))["state"], "complete")
        path = self.root / "out.sqlite"
        self.assertAlmostEqual(native_query(path, -84.002, 36.0005), 100)
        lon, lat = -83.996, 36.0005
        operation, _ = core.coordinate_operation(CRS(4326), "EPSG:5703", ROI, GRIDS, False)
        x, y, _ = operation.transform(lon, lat, 0, direction="INVERSE")
        expected = operation.transform(x, y, 100)[2]
        self.assertAlmostEqual(native_query(path, lon, lat), expected, delta=.051)

    def test_nodata_in_first_source_falls_back_to_next(self):
        create_dem(self.inputs/"a.tif",ROI,100,nodata_hole=True)
        create_dem(self.inputs/"b.tif",ROI,200,3857)
        self.run_job(self.args())
        self.assertAlmostEqual(native_query(self.root/"out.sqlite",-83.999,36.0005),200,places=5)
        self.assertAlmostEqual(native_query(self.root/"out.sqlite",-84.0025,36.0005),100,places=5)

    def test_touching_sources_without_overlap_leave_no_pixel_gap(self):
        create_dem(self.inputs/"a.tif",(-84.004,35.998,-83.999,36.003),100)
        create_dem(self.inputs/"b.tif",(-83.999,35.998,-83.994,36.003),100)
        self.run_job(self.args())
        for lon in np.linspace(-83.99906,-83.99894,21):
            self.assertAlmostEqual(native_query(self.root/"out.sqlite",float(lon),36.0005),100,places=5)

    def test_pause_resume_matches_uninterrupted_output_exactly(self):
        self.common_inputs()
        paused=self.run_job(self.args(extra=["--stop-after","5"]))
        self.assertEqual(paused["state"],"paused")
        self.assertEqual(paused["completed"],5)
        finished=self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(finished["state"],"complete")
        self.run_job(self.args("clean.sqlite"))
        self.assertEqual(tile_rows(self.root/"out.sqlite"),tile_rows(self.root/"clean.sqlite"))

    def test_interrupted_uncommitted_batch_rolls_back_and_resumes(self):
        self.common_inputs()
        original=batch.assemble_tile
        calls=0
        def interrupt(*a,**kw):
            nonlocal calls
            calls+=1
            if calls==4:
                raise KeyboardInterrupt()
            return original(*a,**kw)
        with patch.object(batch,"assemble_tile",side_effect=interrupt):
            stopped=self.run_job(self.args())
        self.assertEqual(stopped["state"],"interrupted")
        self.assertEqual(stopped["completed"],2)
        with contextlib.closing(sqlite3.connect(self.root/"out.sqlite")) as db:
            self.assertEqual(db.execute("SELECT completed FROM atak_terrain_job").fetchone()[0],2)
        self.run_job(self.args(extra=["--resume"]))
        self.run_job(self.args("clean.sqlite"))
        self.assertEqual(tile_rows(self.root/"out.sqlite"),tile_rows(self.root/"clean.sqlite"))

    def test_changed_input_is_rejected_without_modifying_old_job(self):
        self.common_inputs()
        self.run_job(self.args(extra=["--stop-after","2"]))
        before=tile_rows(self.root/"out.sqlite")
        ds=gdal.Open(str(self.inputs/"a_left.tif"),gdal.GA_Update)
        ds.GetRasterBand(1).Fill(700);ds=None
        with self.assertRaisesRegex(ValueError,"changed"):
            self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(before,tile_rows(self.root/"out.sqlite"))

    def test_changed_settings_are_rejected(self):
        self.common_inputs()
        self.run_job(self.args(extra=["--stop-after","2"]))
        args=self.args(extra=["--resume"]);args.max_zoom=17
        with self.assertRaisesRegex(ValueError,"changed"):
            self.run_job(args)

    def test_plan_does_not_create_database(self):
        self.common_inputs()
        result=self.run_job(self.args(extra=["--plan"]))
        self.assertEqual(result["state"],"plan")
        self.assertEqual(len(result["crs_counts"]),2)
        self.assertFalse((self.root/"out.sqlite").exists())

    def test_source_file_cache_is_bounded_for_many_inputs(self):
        for i in range(9):
            create_dem(self.inputs/f"{i:02}.tif",ROI,-9999 if i<8 else 100)
        result=self.run_job(self.args(extra=["--open-files","2"]))
        self.assertEqual(result["peak_cached_sources"],2)
        self.assertAlmostEqual(native_query(self.root/"out.sqlite",-83.999,36.0005),100,places=5)

    def test_input_list_preserves_explicit_priority(self):
        self.common_inputs()
        listing=self.root/"sources.txt"
        listing.write_text(str(self.inputs/"b_right.tiff")+"\n"+str(self.inputs/"a_left.tif")+"\n",encoding="utf-8-sig")
        self.run_job(self.args(input_path=listing))
        self.assertAlmostEqual(native_query(self.root/"out.sqlite",-83.9997,36.0005),200,places=5)

    def test_refuses_to_overwrite_or_resume_an_unrelated_database(self):
        self.common_inputs()
        out=self.root/"out.sqlite"
        with contextlib.closing(sqlite3.connect(out)) as db:
            db.execute("CREATE TABLE user_data (value TEXT)")
            db.execute("INSERT INTO user_data VALUES ('keep me')")
            db.commit()
        with self.assertRaisesRegex(ValueError,"Output exists"):
            self.run_job(self.args())
        with self.assertRaisesRegex(ValueError,"not an updateable"):
            self.run_job(self.args(extra=["--resume"]))
        with contextlib.closing(sqlite3.connect(out)) as db:
            self.assertEqual(db.execute("SELECT value FROM user_data").fetchone()[0],"keep me")

    def test_completed_resume_is_a_noop(self):
        self.common_inputs()
        result=self.run_job(self.args())
        before=tile_rows(self.root/"out.sqlite")
        repeated=self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(result["completed"],repeated["completed"])
        self.assertEqual(before,tile_rows(self.root/"out.sqlite"))


if __name__=="__main__":
    unittest.main()
