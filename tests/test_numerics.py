"""Numerical and encoding checks. Run with the same GDAL Python as the converter."""

from pathlib import Path
import unittest

import numpy as np
from osgeo import gdal, osr
from pyproj import CRS

from terrain_core import bilinear_at, coordinate_operation, encode_tile, sample_hae, tile_bounds
from pack_terrain import validate_tile
from grid_paths import GRIDS

gdal.UseExceptions()


def plane_dem():
    ds = gdal.GetDriverByName("MEM").Create("", 10, 10, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((-84, 0.001, 0, 36, 0, -0.001))
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(4326)
    ds.SetProjection(crs.ExportToWkt())
    rows, cols = np.mgrid[0:10, 0:10]
    ds.GetRasterBand(1).WriteArray(100 + 2*cols + 3*rows)
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    return ds


class ConverterTests(unittest.TestCase):
    def test_pixel_center_and_bilinear_plane(self):
        ds = plane_dem()
        cols, rows = np.array([0., 3.25, 8.]), np.array([0., 5.5, 8.])
        x, y = -84+(cols+.5)*.001, 36-(rows+.5)*.001
        np.testing.assert_allclose(bilinear_at(ds, x, y), 100+2*cols+3*rows, atol=1e-8)

    def test_outside_raster_is_missing(self):
        ds = plane_dem()
        self.assertTrue(np.isnan(bilinear_at(ds, np.array([-85.]), np.array([36.]))[0]))

    def test_nodata_neighbour_is_not_interpolated_across(self):
        ds = plane_dem()
        data = ds.ReadAsArray()
        data[5, 4] = -9999
        ds.GetRasterBand(1).WriteArray(data)
        self.assertTrue(np.isnan(bilinear_at(ds, np.array([-84+4*.001]), np.array([36-5.5*.001]))[0]))

    def test_zero_weight_nodata_neighbour_does_not_poison_pixel_center(self):
        ds = plane_dem()
        data = ds.ReadAsArray()
        data[4, 5] = -9999
        ds.GetRasterBand(1).WriteArray(data)
        value = bilinear_at(ds, np.array([-84+4.5*.001]), np.array([36-4.5*.001]))[0]
        self.assertAlmostEqual(value, 120, places=7)

    def test_feet_to_meters(self):
        ds = plane_dem()
        value = bilinear_at(ds, np.array([-83.9995]), np.array([35.9995]), .3048)[0]
        self.assertAlmostEqual(value, 30.48, places=7)

    def test_hae_identity_operation_samples_plane(self):
        ds = plane_dem()
        tr, _ = coordinate_operation(CRS.from_epsg(4326), "HAE", (-84, 35.99, -83.99, 36),
                                     GRIDS, False)
        lon, lat = np.array([-83.9955]), np.array([35.9955])
        hae, source = sample_hae(ds, tr, lon, lat)
        np.testing.assert_allclose(hae, [120], atol=1e-7)
        np.testing.assert_allclose(hae, source, atol=1e-9)

    def test_png_decoded_by_independent_gdal_png_driver(self):
        values = np.linspace(-10, 2300, 256*256).reshape(256,256)
        values[0,0] = np.nan
        blob = encode_tile(values, 16, 34980, 19675, "test")
        validate_tile(blob, 16, 34980, 19675, 4326)
        path = "/vsimem/test_atak_encoding.png"
        gdal.FileFromMemBuffer(path, blob)
        try:
            ds = gdal.Open(path)
            pixels = ds.ReadAsArray().astype(np.uint32)
            decoded = -10000+(pixels[0]*65536+pixels[1]*256+pixels[2])*.1
            good = np.isfinite(values)
            self.assertLessEqual(float(np.max(np.abs(decoded[good]-values[good]))), .05000001)
            self.assertEqual(pixels[3,0,0], 0)
            self.assertTrue((pixels[3][good] == 255).all())
            ds = None
        finally:
            gdal.Unlink(path)

    def test_adjacent_tiles_share_exact_endpoints(self):
        first, second = tile_bounds(17, 69960, 39350), tile_bounds(17, 69961, 39350)
        self.assertEqual(first[2], second[0])
        self.assertEqual(first[1], second[1])
        self.assertEqual(first[3], second[3])

    @unittest.skipUnless(all((GRIDS/name).is_file() for name in
                             ("us_noaa_g1999u07.tif", "us_noaa_nadcon5_nad83_1986_nad83_harn_conus.tif")),
                         "Download test grids with tools/download_test_grids.py")
    def test_navd88_operation_has_real_height_shift(self):
        tr, _ = coordinate_operation(CRS.from_epsg(26917), "EPSG:5703",
                                     (-83.927,35.955,-83.914,35.966),
                                     GRIDS, False)
        self.assertIn("vgridshift", tr.definition)
        from pyproj.enums import TransformDirection
        x, y, _ = tr.transform(-83.92024, 35.96064, 0, direction=TransformDirection.INVERSE)
        _, _, height = tr.transform(x, y, 300)
        self.assertGreater(height, 265)
        self.assertLess(height, 272)


if __name__ == "__main__":
    unittest.main()
