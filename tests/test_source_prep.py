"""Offline download tests and real PDAL -> LAZ -> SQLite integration tests."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from osgeo import gdal
from pyproj import CRS, Transformer

import dem_to_atak as batch
import source_prep as prep
from test_batch import native_query, tile_rows, create_dem

URL = "https://prd-tnm.s3.amazonaws.com/a/data.tif"


class Response(io.BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data)), **headers}


class Preparation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.list = self.root/"urls.txt"
        self.db = self.root/"output.sqlite"
        self.opts = ["--title", "test", "--workers", "1", "--vertical-crs", "HAE", "--height-units", "meters", "--min-zoom", "16", "--max-zoom", "17"]

    def job(self, source, *extra, db=None):
        with redirect_stdout(io.StringIO()):
            return batch.run(batch.parse_args([str(source), str(db or self.db), *self.opts, *extra]))

    def test_urls(self):
        self.assertNotEqual(prep.destination(URL, self.root), prep.destination(URL.replace("/a/", "/b/"), self.root))
        for url in ("https://prd-tnm.s3.amazonaws.com.evil.com/a.tif", URL+"%2Fb.tif",
                    URL.replace("https:", "http:"), URL+".zip", "https://s3.amazonaws.com/other/file.laz"):
            with self.assertRaises(ValueError):
                prep.destination(url, self.root)
        with self.assertRaises(ValueError):
            prep.Redirect().redirect_request(None, None, 302, "", {}, "http://rockyweb.usgs.gov/x")

    def test_alpha6_completed_downloads_are_reused_without_network(self):
        # Directory names captured from Alpha 6. Do not derive them with the current key function.
        cache = self.root / "old" / ".dem2tak"
        rows = [
            ("https://rockyweb.usgs.gov/example.laz", b"LASF",
             "716d54c6e8a67855a023e321d692afd2059e599b52bc528b044bfe63396ca1da"),
            (URL, b"II*\0", "0ff2a7ccc724e97013cc8d9b40fc9af7304d60d024f26335633628b9dae1a865"),
        ]
        self.list.write_text("\n".join(url for url, _, _ in rows))
        origins = prep.discover(self.list, False, cache, self.root/"grids", batch.input_paths)
        self.assertEqual(len(origins), len(rows))
        with patch.object(prep, "transfer", side_effect=AssertionError("Unexpected tile download")):
            for origin, (url, signature, key) in zip(origins, rows):
                path = cache / "downloads" / key / url.rsplit("/", 1)[1]
                path.parent.mkdir(parents=True)
                path.write_bytes(signature + b"fixture")
                self.assertEqual(origin.path, path)
                hit = prep.download((origin.url, origin.path), threading.Event(), prep.DownloadSchedule(0))
                self.assertEqual(hit, path)

    @patch("source_prep.build_opener")
    def test_partial(self, opener):
        path = self.root/"file.tif"
        client = opener.return_value.open
        client.side_effect = [Response(b"II*\0", ETag='"a"', **{"Content-Length":"8"}),
                              Response(b"data", 206, ETag='"a"', **{"Content-Range":"bytes 4-7/8"})]
        stop = threading.Event()
        with self.assertRaises(OSError):
            prep.transfer(URL, path, stop)
        self.assertFalse(path.exists())
        prep.transfer(URL, path, stop)
        self.assertEqual(client.call_args.args[0].get_header("Range"), "bytes=4-")
        self.assertEqual(path.read_bytes(), b"II*\0data")

    @patch("source_prep.build_opener")
    def test_changed_object_and_bad_payload(self, opener):
        path = self.root/"file.tif"
        path.with_suffix(".part").write_bytes(b"old!")
        path.with_suffix(".etag").write_text('"old"')
        client = opener.return_value.open
        client.side_effect = [Response(b"data", 206, ETag='"new"', **{"Content-Range":"bytes 4-7/8"}),
                              Response(b"<html>"), Response(b"II*\0new")]
        for error in [OSError, ValueError]:
            with self.assertRaises(error):
                prep.transfer(URL, path, threading.Event())
            self.assertFalse(path.exists())
        prep.transfer(URL, path, threading.Event())
        self.assertEqual(path.read_bytes(), b"II*\0new")

    @patch("source_prep.build_opener")
    def test_download_tif_matches_local_no_pdal(self, opener):
        src = self.root/"input.tif"
        create_dem(src,(-84.001,35.999,-83.999,36.001),100,32617)
        opener.return_value.open.return_value = Response(src.read_bytes())
        self.list.write_text(URL+"\n"+URL,encoding="utf-8-sig")
        self.job(self.list,"--plan","--pdal","nonexistent")
        self.assertFalse(self.db.exists())
        self.job(self.list)
        self.assertEqual(opener.return_value.open.call_count,1)
        other = self.root/"local.sqlite"
        self.job(self.root,"--recursive",db=other)
        self.assertEqual(tile_rows(self.db),tile_rows(other))

    def test_feet_and_datum(self):
        args = batch.parse_args(["a","b"])
        batch.resolve_settings(args)
        summary = dict(srs={"compoundwkt":CRS("EPSG:6576+6360").to_wkt()},
                       bounds=dict(minx=0,miny=0,maxx=10,maxy=10),num_points=10)
        scale, vertical, grid = prep.grid_spec(summary,args)
        self.assertAlmostEqual(scale,1200/3937)
        self.assertAlmostEqual(grid["resolution"]*scale,0.5)
        self.assertEqual(vertical, "EPSG:5703")
        args.vertical_crs = "HAE"
        self.assertEqual(prep.grid_spec(summary, args)[1], "EPSG:5703")
        args.auto_source_crs = False
        with self.assertRaises(ValueError):
            prep.grid_spec(summary,args)
        summary["srs"] = {"wkt":CRS(6576).to_wkt()}
        with self.assertRaises(ValueError):
            prep.grid_spec(summary,args)

    def test_crs_in_las_reader_metadata(self):
        args = batch.parse_args(["a", "b"])
        batch.resolve_settings(args)
        metadata = {"srs": {"compoundwkt": CRS("EPSG:6576+6360").to_wkt(),
                            "wkt": CRS("EPSG:6576").to_wkt()}}
        for location in ("summary", "nested metadata", "metadata query", "missing"):
            with self.subTest(location=location):
                summary = dict(bounds=dict(minx=1732000, miny=644000, maxx=1732010, maxy=644010),
                               num_points=100)
                if location == "summary":
                    summary.update(metadata)
                elif location == "nested metadata":
                    summary["metadata"] = metadata
                else:
                    summary["srs"] = {}
                response = [json.dumps({"summary": summary})]
                if location in ("metadata query", "missing"):
                    response.append(json.dumps({"metadata": metadata if location == "metadata query" else {}}))
                with patch.object(prep, "pdal", side_effect=response) as pdal:
                    result = prep.cloud_summary("tile.laz", args.pdal)
                self.assertEqual([c.args[2] for c in pdal.call_args_list],
                                 ["--summary"] if len(response) == 1 else ["--summary", "--metadata"])
                if location == "missing":
                    with self.assertRaisesRegex(ValueError, "Missing CRS"):
                        prep.grid_spec(result, args)
                else:
                    scale, vertical, grid = prep.grid_spec(result, args)
                    self.assertAlmostEqual(scale, 1200/3937)
                    self.assertEqual(vertical, "EPSG:5703")
                    self.assertEqual(CRS(grid["override_srs"]).to_epsg(), 6576)

    def test_legacy_harn_label_requires_matching_projection(self):
        args = batch.parse_args(["a", "b"])
        batch.resolve_settings(args)
        compound = CRS("EPSG:2919+6360").to_json_dict()
        projected = compound["components"][0]
        projected.pop("id")
        base = projected["base_crs"]
        base.pop("id")
        base["name"] = "datum: D_North_American_1983_HARN"
        base["datum"].pop("id", None)
        base["datum"]["name"] = "unnamed"

        def detected():
            summary = dict(srs={"compoundwkt": CRS.from_json_dict(compound).to_wkt()},
                           bounds=dict(minx=0, miny=0, maxx=10, maxy=10), num_points=100)
            return prep.grid_spec(summary, args)

        factor, vertical, grid = detected()
        self.assertEqual(vertical, "EPSG:5703")
        self.assertAlmostEqual(factor, 1200 / 3937)
        self.assertEqual(CRS(grid["override_srs"]).datum, CRS(2919).datum)
        base["name"] = "unidentified local datum"
        self.assertEqual(CRS(detected()[2]["override_srs"]).datum.name, "unnamed")
        base["name"] = "datum: D_North_American_1983_HARN"
        easting = next(p for p in projected["conversion"]["parameters"] if p["id"]["code"] == 8826)
        easting["value"] += 10000
        self.assertEqual(CRS(detected()[2]["override_srs"]).datum.name, "unnamed")

    def cloud(self, height, code=2):
        points = self.root/"points.csv"
        with points.open("w") as out:
            print("X,Y,Z,Classification,Withheld",file=out)
            for x in range(245000,245030):
                for y in range(3980000,3980030):
                    for z,c,w in ((height,code,0),(140,6,0),(900,18,0),(800,2,1)):
                        print(x,y,z,c,w,sep=",",file=out)
        path = self.root/"points.laz"
        prep.pdal("pdal","pipeline","--stdin",pipeline={"pipeline":[
            {"type":"readers.text","filename":str(points)},
            {"type":"writers.las","filename":str(path),"a_srs":"EPSG:32617",
             "minor_version":4,"dataformat_id":6}]})
        return path

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_real_cloud_modes_resume_and_update(self):
        self.opts += ["--cloud","ground"]
        src = self.cloud(100)
        lon,lat = Transformer.from_crs(32617,4326,always_xy=True).transform(245015,3980015)
        self.assertEqual(self.job(src,"--stop-after","1")["state"],"paused")
        self.cloud(110)
        self.job(src,"--resume","--pdal","nonexistent")
        self.assertAlmostEqual(native_query(self.db,lon,lat,17),100,places=1)
        self.assertEqual(self.job(src,"--update","--plan")["replaced_sources"],1)
        self.job(src,"--update")
        self.assertAlmostEqual(native_query(self.db,lon,lat,17),110,places=1)
        self.assertEqual(self.job(src,"--update")["state"],"unchanged")
        with self.assertRaises(ValueError):
            self.job(src,"--update","--cloud","surface")
        other = self.root/"surface.sqlite"
        self.job(self.root,"--cloud","surface",db=other)
        self.assertAlmostEqual(native_query(other,lon,lat,17),140,places=1)
        self.cloud(110,code=1)
        with self.assertRaises(ValueError):
            self.job(src,"--update")

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_adjacent_feet_clouds_in_parallel(self):
        # Real uncompressed LAS files with a horizontal + vertical US-foot CRS.
        paths = []
        points = self.root/"points.csv"
        for i in range(2):
            path = self.root/f"tile{i}.las"
            paths.append(path)
            with points.open("w") as out:
                print("X,Y,Z,Classification",file=out)
                for x in range(2577600+20*i,2577620+20*i):
                    for y in range(598000,598020):
                        print(x,y,1000,2,sep=",",file=out)
            prep.pdal("pdal","pipeline","--stdin",pipeline={"pipeline":[
                {"type":"readers.text","filename":str(points)},
                {"type":"writers.las","filename":str(path),"a_srs":"EPSG:6576+6360",
                 "minor_version":4,"dataformat_id":6}]})
        self.list.write_text("\n".join(p.name for p in reversed(paths)))
        args = batch.parse_args([str(self.list),str(self.db)])
        batch.resolve_settings(args)
        with redirect_stdout(io.StringIO()):
            rasters = prep.prepare(args,batch.input_paths)
        self.assertEqual([p.stem for p in rasters],["tile1","tile0"])
        ds = [gdal.Open(str(path)) for path in rasters]
        east,west = [item.GetGeoTransform() for item in ds]
        self.assertAlmostEqual(west[1]*1200/3937,0.5)
        offset = (east[0]-west[0])/west[1]
        self.assertAlmostEqual(offset,round(offset))
        for item in ds:
            self.assertAlmostEqual(float(item.ReadAsArray()[5,5]),1000*1200/3937,places=4)

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_ground_has_priority_over_updated_fallback(self):
        src = self.cloud(110)
        lon,lat = Transformer.from_crs(32617,4326,always_xy=True).transform(245015,3980015)
        box = (lon-.0007,lat-.0007,lon+.0007,lat+.0007)
        base = self.root/"base.tif"
        create_dem(base,box,50,32617)
        self.list.write_text(base.name+"\n"+src.name)
        self.job(self.list,"--cloud","ground")
        for z in [50,60]:
            if z == 60:
                create_dem(base,box,z,32617)
                self.job(base,"--update")
            self.assertAlmostEqual(native_query(self.db,lon,lat,17),110,places=1)
            self.assertAlmostEqual(native_query(self.db,lon+.0005,lat,17),z,places=1)
        # Replacing the cloud with one lacking class 2 must reveal the saved DEM.
        self.cloud(110, code=1)
        self.job(src,"--cloud","ground","--update")
        self.assertAlmostEqual(native_query(self.db,lon,lat,17),60,places=1)

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_default_surface_and_mixed_folder(self):
        src = self.cloud(110)
        lon,lat = Transformer.from_crs(32617,4326,always_xy=True).transform(245015,3980015)
        self.job(self.root)
        self.assertAlmostEqual(native_query(self.db,lon,lat,17),140,places=1)
        base = self.root/"base.tif"
        create_dem(base,(lon-.0007,lat-.0007,lon+.0007,lat+.0007),50,32617)
        for mode, expected in [(None, 140), ("ground", 110), ("surface", 140)]:
            with self.subTest(mode=mode):
                output = self.root/f"mixed_{mode}.sqlite"
                options = ["--cloud",mode] if mode else []
                self.job(self.root,*options,db=output)
                self.assertAlmostEqual(native_query(output,lon,lat,17),expected,places=1)
                self.assertAlmostEqual(native_query(output,lon+.0005,lat,17),50,places=1)
        self.list.write_text(base.name+"\n"+src.name)
        self.job(self.list,"--update")
        self.assertAlmostEqual(native_query(self.db,lon,lat,17),140,places=1)
        self.assertAlmostEqual(native_query(self.db,lon+.0005,lat,17),50,places=1)

    def test_despike_keeps_broad_roof_slope_gaps_and_small_peaks(self):
        import numpy as np
        nodata = -999999.
        data = np.full((40,40),100.,dtype="f")
        data[5:25,5:25] = 140
        data[12,12] = 167
        data[10,16] = 151
        data[35,:] = 145
        data[8:12,29:33] = nodata
        original = data.copy()
        a,mask = prep.lower_peaks(data,nodata,12)
        np.testing.assert_array_equal(data,original)
        self.assertEqual(a[12,12],140)
        self.assertEqual(a[10,16],151)
        self.assertEqual(a[16,5],140)
        self.assertFalse(mask[8:12,29:33].any())
        self.assertTrue(np.all(a[35,:]==100))
        ramp = np.indices((30,30)).sum(axis=0).astype("f")
        self.assertFalse(prep.lower_peaks(ramp,nodata,12)[1].any())

    def test_despike_blocks_match_whole_grid(self):
        import numpy as np
        data = np.random.default_rng(44).uniform(100,140,(518,520)).astype("f")
        src, dst = self.root/"in.tif",self.root/"out.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(src),520,518,1,gdal.GDT_Float32)
        ds.SetGeoTransform((10,1,0,10,0,-1))
        ds.SetMetadataItem(prep.IDENTITY,"test")
        ds.GetRasterBand(1).SetNoDataValue(-999999)
        ds.GetRasterBand(1).WriteArray(data)
        ds = None
        count = prep.despike(src,dst,12)
        expected,mask = prep.lower_peaks(data,-999999,12)
        self.assertEqual(count,mask.sum())
        ds = gdal.Open(str(dst))
        self.assertEqual(ds.GetMetadataItem(prep.IDENTITY),"test")
        np.testing.assert_array_equal(ds.ReadAsArray(),expected)

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_filtered_raster_has_distinct_cache_and_updates_in_place(self):
        src = self.cloud(100)
        self.job(src)
        self.assertEqual(self.job(src,"--update","--despike","12","--plan")["replaced_sources"],1)
        self.job(src,"--update","--despike","12")
        self.assertEqual(self.job(src,"--update","--despike","12")["state"],"unchanged")
        self.assertEqual(self.job(src,"--update","--plan")["replaced_sources"],1)
        with self.assertRaisesRegex(ValueError, "requires surface"):
            self.job(src,"--cloud","ground","--despike","12","--update")

    @unittest.skipUnless(shutil.which("pdal"), "Install optional PDAL CLI for integration tests")
    def test_auto_zoom_cache_migration_and_frozen_zoom(self):
        src = self.cloud(100)
        self.opts = ["--vertical-crs","HAE","--height-units","meters","--workers","1"]
        self.job(src,"--plan")
        cached, = (self.root/".dem2tak"/"rasters").glob("*/*.tif")
        self.assertEqual(prep.cached_count(cached),1800)
        before = cached.stat().st_mtime_ns
        (cached.parent/"returns.txt").unlink()
        self.job(src,"--plan","--max-zoom","15")
        self.assertIsNone(prep.cached_count(cached))
        self.job(src,"--plan","--max-zoom","auto")
        self.assertEqual(prep.cached_count(cached),1800)
        self.assertEqual(cached.stat().st_mtime_ns,before)
        with patch("source_prep.pdal",wraps=prep.pdal) as cli:
            self.job(src,"--stop-after","1")
            self.assertEqual([c.args[1] for c in cli.call_args_list],["--version"])
        self.job(src,"--resume","--pdal","unavailable")
        def zoom(path):
            return json.loads(batch.read_snapshot(path)["state"]["config"])["max_zoom"]
        self.assertEqual(zoom(self.db),17)
        self.job(src,"--update","--resolution","2","--max-zoom","auto")
        self.assertEqual(zoom(self.db),17)
        other = self.root/"ground.sqlite"
        self.job(src,"--cloud","ground",db=other)
        self.assertEqual(zoom(other),16)
        with self.assertRaisesRegex(ValueError,"setting max_zoom changed"):
            self.job(src,"--update","--max-zoom","16")
