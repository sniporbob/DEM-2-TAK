"""Exact sparse raster reads, balanced work batches and visible checkpoints."""

from contextlib import redirect_stdout
import io
import itertools
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal

import dem_to_atak as batch
import terrain_core as core
from test_batch import create_dem, tile_rows
from test_updates import LEFT, RIGHT


class CountingBand:
    def __init__(self, owner, mask=False):
        self.owner, self.mask = owner, mask

    def GetNoDataValue(self):
        return -9999

    def GetMaskFlags(self):
        return gdal.GMF_PER_DATASET if self.owner.masked else gdal.GMF_ALL_VALID

    def GetBlockSize(self):
        return self.owner.block_size

    def GetMaskBand(self):
        return CountingBand(self.owner, True)

    def ReadAsArray(self, x, y, width, height):
        self.owner.pixels += width * height
        self.owner.peak = max(self.owner.peak, width * height)
        self.owner.calls += 1
        xx = np.arange(x, x + width)[None, :]
        yy = np.arange(y, y + height)[:, None]
        if self.mask:
            return np.where((xx + yy) % 83 == 0, 0, 255).astype(np.uint8)
        values = (100 + .017 * xx + .029 * yy + np.sin(xx / 57) * 3).astype(np.float32)
        if self.owner.masked:
            values = np.where((xx % 97 == 0) & (yy % 101 == 0), -9999, values)
        return values


class CountingDataset:
    RasterXSize = 10000
    RasterYSize = 10000

    def __init__(self, masked=False, block_size=(512, 512)):
        self.masked, self.block_size = masked, block_size
        self.pixels = self.calls = self.peak = 0

    def GetGeoTransform(self):
        return 0, 1, 0, 10000, 0, -1

    def GetRasterBand(self, n):
        return CountingBand(self)


def old_window_result(dataset, px, py, edge=False):
    # Disabling only the new grouping reproduces V1.4.1's window strategy;
    # interpolation/masking/edge arithmetic remains exactly the same.
    with patch.object(core, "SPARSE_READ_MIN_PIXELS", 10**18):
        return core.bilinear_at(dataset, px + .5, 10000 - py - .5, edge_extend=edge)


class SparseReadTests(unittest.TestCase):
    def test_rotated_sparse_reads_match_old_values_and_request_far_fewer_pixels(self):
        u, v = np.meshgrid(np.linspace(-4700, 4700, 32), np.linspace(-4700, 4700, 32))
        angle = np.deg2rad(15)
        px = 5000 + u * np.cos(angle) - v * np.sin(angle)
        py = 5000 + u * np.sin(angle) + v * np.cos(angle)
        old, new = CountingDataset(), CountingDataset()
        expected = old_window_result(old, px, py)
        actual = core.bilinear_at(new, px + .5, 10000 - py - .5)
        np.testing.assert_array_equal(actual, expected)
        self.assertLess(new.pixels, old.pixels / 3)
        self.assertLessEqual(new.peak, core.MAX_READ_PIXELS)

    def test_masks_nodata_block_boundaries_and_extended_edges_are_identical(self):
        coordinates = np.r_[np.linspace(0, 9999, 24), -.4, 0, 511, 511.75, 512, 512.25,
                            1023.8, 1024.2, 9700, 9797, 9898, 9999, 9999.4]
        px, py = np.meshgrid(coordinates, coordinates[::-1])
        old, new = CountingDataset(masked=True), CountingDataset(masked=True)
        expected = old_window_result(old, px, py, True)
        actual = core.bilinear_at(new, px + .5, 10000 - py - .5, edge_extend=True)
        np.testing.assert_array_equal(actual, expected)
        self.assertTrue(np.isnan(actual).any())

    def test_dense_fine_zoom_window_stays_one_read(self):
        px, py = np.meshgrid(np.linspace(4000, 4255, 256), np.linspace(5000, 5255, 256))
        dataset = CountingDataset()
        result = core.bilinear_at(dataset, px + .5, 10000 - py - .5)
        self.assertTrue(np.isfinite(result).all())
        self.assertEqual(dataset.calls, 1)

    def test_large_strip_blocks_still_obey_window_memory_bound(self):
        px, py = np.meshgrid(np.linspace(0, 9999, 32), np.linspace(0, 9999, 32))
        dataset = CountingDataset(block_size=(10000, 2000))
        result = core.bilinear_at(dataset, px + .5, 10000 - py - .5)
        self.assertTrue(np.isfinite(result).all())
        self.assertLessEqual(dataset.peak, core.MAX_READ_PIXELS)


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        create_dem(self.inputs / "a.tif", LEFT, 100)
        create_dem(self.inputs / "b.tif", RIGHT, 200)

    def args(self, name, extra=()):
        return batch.parse_args([str(self.inputs), str(self.root / name), "--vertical-crs", "HAE",
                                 "--min-zoom", "12", "--max-zoom", "16", "--title", "startup test", "--workers", "1", *extra])

    def test_heavy_coarse_tiles_are_individual_batches_without_reordering(self):
        tasks = [(8, i, 1) for i in range(3)] + [(9, i, 1) for i in range(12)]
        weight = lambda task: 50 if task[0] == 8 else 1
        batches = list(batch.task_batches(iter(tasks), 8, weight))
        self.assertEqual(batches[:3], [[task] for task in tasks[:3]])
        self.assertEqual([task for group in batches for task in group], tasks)
        self.assertTrue(all(len(group) <= 8 for group in batches))
        self.assertTrue(all(len({t[0] for t in group}) == 1 for group in batches))

    def test_medium_source_cost_limits_batch_work(self):
        tasks = [(10, i, 1) for i in range(8)]
        batches = list(batch.task_batches(tasks, 8, lambda task: 3))
        self.assertEqual([len(group) for group in batches], [2, 2, 2, 2])
        self.assertEqual([task for group in batches for task in group], tasks)

    def test_elapsed_time_checkpoint_saves_before_large_tile_count_threshold(self):
        output = io.StringIO()
        clock = itertools.count()
        with patch.object(batch.time, "monotonic", side_effect=lambda: next(clock)), redirect_stdout(output):
            paused = batch.run(self.args("paused.sqlite", ["--commit-every", "100000", "--checkpoint-seconds", "1", "--stop-after", "3"]))
        self.assertEqual(paused["state"], "paused")
        self.assertIn("Saved ", output.getvalue())
        with redirect_stdout(io.StringIO()):
            batch.run(self.args("paused.sqlite", ["--resume", "--checkpoint-seconds", "0", "--workers", "2"]))
            batch.run(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "paused.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_cooperative_cancellation_is_checked_between_sources(self):
        args = self.args("unused.sqlite")
        batch.resolve_settings(args)
        sources = batch.catalog(self.inputs)
        bbox = batch.union_bounds([s.bounds for s in sources])
        operations, _ = batch.operations_for(sources, bbox, args)
        index, cache = batch.SourceIndex(sources), batch.DatasetCache(2)
        cancel = threading.Event()
        seen = []
        def progress(z, x, y, done, total, filename, phase):
            seen.append((done, total, filename, phase))
            if phase == "sampled":
                cancel.set()
        z = 16
        x = int((-83.9997 + 180) / (180 / (1 << z)))
        y = int((90 - 36.0005) / (180 / (1 << z)))
        try:
            with self.assertRaises(batch.CancelledError):
                batch.assemble_tile(z, x, y, bbox, index, operations, cache, 1,
                                    progress=progress, cancelled=cancel.is_set)
            self.assertTrue(any(item[3] == "sampled" for item in seen))
            self.assertEqual(cache.peak, 1)
        finally:
            cache.close()
            index.close()


if __name__ == "__main__":
    unittest.main()
