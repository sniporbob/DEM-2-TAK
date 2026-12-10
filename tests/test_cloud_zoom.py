import unittest
from pathlib import Path
from unittest.mock import patch

import cloud_zoom as z
import dem_to_atak as batch


class CloudZoomTests(unittest.TestCase):
    def test_knoxville_cell_floor_and_sparse_ground(self):
        for spacing,cell,expected in [(.484,.5,17),(.677,.5,17),(.01,1.,16),(2.,.5,15)]:
            self.assertEqual(z.select([(spacing,1.,36.)],cell,8)[0],expected)
        x,y = z.sample_spacing(17,36)
        self.assertAlmostEqual(x,.486,places=3)
        self.assertAlmostEqual(y,.598,places=3)

    def test_zoom_limits_and_latitude(self):
        self.assertEqual(z.select([(1e-5,1,36)],1e-5,8)[0],22)
        self.assertEqual(z.select([(8.,1,36)],1,18)[0],18)
        self.assertLess(z.select([(1.,1,82)],1,8)[0],z.select([(1.,1,0)],1,8)[0])

    def test_area_weight_and_tie(self):
        self.assertEqual(z.weighted_median([(0.4,1),(1.,5)]),1.)
        self.assertEqual(z.weighted_median([(1.,1),(0.4,1)]),1.)

    def test_crop_ignores_dem_and_weights_visible_cloud_fraction(self):
        pad = batch.BOUNDS_PAD_DEG
        def item(name,w,e):
            return batch.Source(Path(name),None,(w-pad,35-pad,e+pad,36+pad),{"shape":[100,100]})
        sources = [item("a",-85,-84),item("b",-84,-83),item("dem",-90,-80)]
        args = batch.parse_args(["a","out"])
        args.cloud_paths = {Path("a"),Path("b")}
        args.min_zoom = 8
        with patch("source_prep.cached_count",side_effect=lambda p: 10000 if p.name=="a" else 625):
            for w,e,expected in [(-85,-83.8,17),(-84.1,-83,15),(-82,-81,16)]:
                args.max_zoom = None
                batch.choose_zoom(args,sources,(w,35,e,36))
                self.assertEqual(args.max_zoom,expected)
