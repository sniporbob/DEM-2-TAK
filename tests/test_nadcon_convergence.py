"""Actual NADCON5 regression, source-coordinate units and guard boundaries."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal, osr
from pyproj import CRS, Transformer
from pyproj.enums import TransformDirection

import terrain_core as core
from test_numerics import plane_dem


HERE = Path(__file__).parent
FIXTURE = json.loads((HERE / "fixtures/nadcon_convergence.json").read_text())


def dataset_in(epsg):
    dataset = gdal.GetDriverByName("MEM").Create("", 1, 1, 1, gdal.GDT_Float32)
    crs = osr.SpatialReference(); crs.ImportFromEPSG(epsg)
    dataset.SetProjection(crs.ExportToWkt())
    return dataset


class QueryMovesWithHeight:
    definition = FIXTURE["pipeline"]

    def transform(self, x, y, z, direction=TransformDirection.FORWARD, errcheck=True):
        x,y,z = [np.asarray(v, dtype=float) for v in (x,y,z)]
        return (x + z * 1e-5,y,z) if direction == TransformDirection.INVERSE else (x,y,z)


class SourcePositionTests(unittest.TestCase):
    def test_only_nadcon5_biquadratic_uses_the_alternative_check(self):
        class Operation:
            definition = FIXTURE["pipeline"]
        operation = Operation()
        self.assertTrue(core.has_nadcon5_biquadratic(operation))
        operation.definition = "proj=pipeline step proj=gridshift interpolation=bilinear grids=us_noaa_nadcon5_example.tif"
        self.assertFalse(core.has_nadcon5_biquadratic(operation))
        operation.definition = "proj=pipeline step proj=gridshift grids=other_grid.tif"
        self.assertFalse(core.has_nadcon5_biquadratic(operation))
        operation.definition = "proj=pipeline step proj=hgridshift grids=us_noaa_nadcon5_example.tif"
        self.assertFalse(core.has_nadcon5_biquadratic(operation))

    def test_unchanged_projected_query_has_zero_distance(self):
        ds = dataset_in(6350)
        tr = Transformer.from_crs(6350, 4979, always_xy=True)
        x,y = np.array([1043127.]),np.array([1571723.])
        lon,lat,h = core.transform_arrays(tr,x,y,np.zeros(1))
        error = core.sampling_position_error_m(ds,tr,lon,lat,h,x,y)
        self.assertLess(float(error[0]), 1e-7)

    def test_geographic_angular_coordinates_are_measured_in_metres(self):
        class Query:
            def transform(self, x,y,z,**kwargs): return x,np.asarray(y)+1e-6,z
        error = core.sampling_position_error_m(dataset_in(4326),Query(),np.array([-84.]),np.array([36.]),
                                               np.array([100.]),np.array([-84.]),np.array([36.]))
        self.assertGreater(error[0], .110)
        self.assertLess(error[0], .112)

    def test_us_survey_foot_projection_is_measured_in_metres(self):
        class Query:
            def transform(self, x,y,z,**kwargs): return np.asarray(x)+1,y,z
        tr = Transformer.from_crs(4326,2274,always_xy=True)
        x,y = tr.transform([-84.],[36.]); x,y=np.asarray(x),np.asarray(y)
        error = core.sampling_position_error_m(dataset_in(2274),Query(),x,y,np.array([100.]),x,y)
        self.assertGreater(error[0], .304)
        self.assertLess(error[0], .306)

    def test_nadcon_height_iteration_that_has_not_settled_is_still_rejected(self):
        with patch.object(core,"bilinear_at",side_effect=[np.array([100.]),np.array([200.])]):
            with self.assertRaises(core.SamplingConvergenceError) as caught:
                core.sample_hae(plane_dem(),QueryMovesWithHeight(),np.array([-83.9955]),np.array([35.9955]))
        self.assertGreater(caught.exception.details["sampling_position_residual_m"],80)
        self.assertIn("source sampling position",str(caught.exception))

    def test_two_cm_position_limit_is_retained_for_the_known_grid_case(self):
        for movement, accepted in [(.019,True),(.021,False)]:
            with self.subTest(movement=movement),patch.object(core,"bilinear_at",side_effect=[np.array([100.]),np.array([200.])]),patch.object(core,"sampling_position_error_m",return_value=np.array([movement])):
                if accepted:
                    h,source=core.sample_hae(plane_dem(),QueryMovesWithHeight(),np.array([-83.9955]),np.array([35.9955]))
                    np.testing.assert_array_equal(h,[200.])
                else:
                    with self.assertRaises(core.SamplingConvergenceError):
                        core.sample_hae(plane_dem(),QueryMovesWithHeight(),np.array([-83.9955]),np.array([35.9955]))

    def test_nonfinite_position_check_does_not_accept_a_known_grid_case(self):
        with patch.object(core,"bilinear_at",side_effect=[np.array([100.]),np.array([200.])]),patch.object(core,"sampling_position_error_m",return_value=np.array([np.nan])):
            with self.assertRaises(core.SamplingConvergenceError):
                core.sample_hae(plane_dem(),QueryMovesWithHeight(),np.array([-83.9955]),np.array([35.9955]))


class RealNadconRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        grids = Path(os.environ.get("ATAK_TEST_GRIDS",str(HERE/"proj_grids")))
        required = [name for name in FIXTURE["pipeline"].split() if name.startswith("grids=")]
        if any(not (grids/token.split("=",1)[1]).exists() for token in required):
            raise unittest.SkipTest("Set ATAK_TEST_GRIDS to a directory containing the additional NAD83(2011) grids")
        core.register_grids(grids)
        cls.operation = Transformer.from_pipeline(FIXTURE["pipeline"])

    def test_actual_report_samples_are_accepted_without_changing_the_heights(self):
        samples = FIXTURE["samples"]
        lon,lat,source,expected = [np.array([p[k] for p in samples]) for k in
                                  ("longitude","latitude","source_height_m","computed_hae_m")]
        with patch.object(core,"bilinear_at",return_value=source) as read:
            h,raw = core.sample_hae(dataset_in(6350),self.operation,lon,lat)
        self.assertEqual(read.call_count,2)
        np.testing.assert_allclose(h,expected,rtol=0,atol=1e-7)
        np.testing.assert_array_equal(raw,source)

    def test_actual_datum_roundtrip_error_and_source_convergence_are_different(self):
        s=FIXTURE["samples"]
        lon,lat,x,y,h,source = [np.array([p[k] for p in s]) for k in
                               ("longitude","latitude","source_x","source_y","computed_hae_m","source_height_m")]
        a,b,_=core.transform_arrays(self.operation,x,y,source)
        datum_error=np.hypot((a-lon)*111320*np.cos(np.deg2rad(lat)),(b-lat)*111320)
        self.assertGreater(float(datum_error.min()),.08)
        self.assertLess(float(datum_error.max()),.09)
        sampling_error=core.sampling_position_error_m(dataset_in(6350),self.operation,lon,lat,h,x,y)
        self.assertLess(float(sampling_error.max()),1e-6)


if __name__ == "__main__":
    unittest.main()
