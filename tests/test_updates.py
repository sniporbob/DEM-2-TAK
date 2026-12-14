"""Incremental output must match a fresh build, including deletions and edges."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal

import dem_to_atak as batch
from test_batch import create_dem, native_query, tile_rows


LEFT = (-84.004, 35.998, -83.999, 36.003)
RIGHT = (-84.0005, 35.998, -83.994, 36.003)
FAR = (-83.960, 35.998, -83.954, 36.003)
TITLE = "incremental test"


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def legacy_fixture(path, state="complete"):
    """Replace tracking with the exact V1.2 schema/config representation.

    The terrain core is unchanged. A separate validation uses the original
    V1.2 writer on a real USGS raster, rather than this portable schema fixture.
    """
    with contextlib.closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT config,total,written FROM atak_terrain_state").fetchone()
        config = json.loads(row[0])
        config.pop("bounds_mode")
        config["converter_version"] = "1.2"
        db.execute("DROP TABLE atak_terrain_state")
        db.execute("DROP TABLE atak_terrain_job")
        db.execute("CREATE TABLE atak_conversion_done (key INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE atak_conversion_job (id INTEGER PRIMARY KEY,digest TEXT,config TEXT,state TEXT,total INTEGER,completed INTEGER,written INTEGER,updated TEXT)")
        db.execute("INSERT INTO atak_conversion_job VALUES (1,?,?,?,?,?,?,?)",
                   (batch.digest(config), batch.serialized(config), state, row[1], row[1], row[2], batch.utc_now()))
        db.commit()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.out = self.root / "terrain.sqlite"

    def args(self, source=None, extra=(), output=None, create=False):
        argv = [str(source or self.inputs), str(output or self.out)]
        if create:
            argv += ["--vertical-crs", "HAE", "--min-zoom", "12", "--max-zoom", "16", "--title", TITLE]
        return batch.parse_args([*argv, "--workers", "1", "--commit-every", "2", *extra])

    def run_job(self, args):
        with contextlib.redirect_stdout(io.StringIO()):
            return batch.run(args)

    def base(self, far=False):
        create_dem(self.inputs / "a.tif", LEFT, 100, 32616)
        if far:
            create_dem(self.inputs / "remote.tif", FAR, 400, 32617)
        return self.run_job(self.args(create=True))

    def clean(self, ordered, bbox=None, name="clean.sqlite"):
        listing = self.root / (name + ".txt")
        listing.write_text("\n".join(map(str, ordered)), encoding="utf-8")
        extra = ["--bbox", *map(str, bbox)] if bbox else []
        out = self.root / name
        self.run_job(self.args(listing, extra=extra, output=out, create=True))
        return out

    def assert_consistent(self):
        with contextlib.closing(sqlite3.connect(self.out)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            written = db.execute("SELECT written FROM atak_terrain_state").fetchone()[0]
            self.assertEqual(written, db.execute("SELECT count(*) FROM tiles").fetchone()[0])
            self.assertEqual(written, db.execute("SELECT count(*) FROM ATAK_catalog").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM atak_terrain_job").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM tiles t JOIN ATAK_catalog c USING(key) WHERE length(t.tile) != c.size").fetchone()[0], 0)

    def test_add_mixed_crs_matches_clean_build_at_every_zoom(self):
        self.base()
        create_dem(self.inputs / "b.tiff", RIGHT, 200, 32617)
        result = self.run_job(self.args(extra=["--update"]))
        clean = self.clean([self.inputs / "b.tiff", self.inputs / "a.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertEqual(result["generation"], 2)
        self.assertAlmostEqual(native_query(self.out, -84.002, 36.0005), 100)
        self.assertAlmostEqual(native_query(self.out, -83.9997, 36.0005), 200)
        self.assert_consistent()

    def test_only_new_file_input_preserves_other_sources(self):
        self.base(far=True)
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 250, 32617)
        self.run_job(self.args(new, extra=["--update"]))
        clean = self.clean([new, self.inputs / "a.tif", self.inputs / "remote.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertAlmostEqual(native_query(self.out, -83.957, 36.0005), 400)

    def test_new_nodata_falls_back_to_existing_source(self):
        create_dem(self.inputs / "old.tif", LEFT, 100)
        self.run_job(self.args(create=True))
        new = self.root / "new.tif"
        create_dem(new, LEFT, 250, nodata_hole=True)
        self.run_job(self.args(new, extra=["--update"]))
        self.assertAlmostEqual(native_query(self.out, -84.0015, 36.0005), 100)
        self.assertAlmostEqual(native_query(self.out, -84.003, 36.0005), 250)
        self.assertEqual(tile_rows(self.out), tile_rows(self.clean([new, self.inputs / "old.tif"])))

    def test_replaced_file_clears_stale_nodata_heights(self):
        self.base()
        create_dem(self.inputs / "a.tif", LEFT, 700, 32616, nodata_hole=True)
        self.run_job(self.args(extra=["--update"]))
        clean = self.clean([self.inputs / "a.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertTrue(np.isnan(native_query(self.out, -84.0015, 36.0005)))
        self.assert_consistent()

    def test_moved_replacement_removes_obsolete_tiles(self):
        self.base()
        before = set(dict(tile_rows(self.out)))
        create_dem(self.inputs / "a.tif", FAR, 700, 32617)
        self.run_job(self.args(extra=["--update"]))
        config = json.loads(batch.read_snapshot(self.out)["state"]["config"])
        clean = self.clean([self.inputs / "a.tif"], config["bbox"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertTrue(before - set(dict(tile_rows(self.out))))
        self.assertTrue(np.isnan(native_query(self.out, -84.002, 36.0005)))
        self.assertAlmostEqual(native_query(self.out, -83.957, 36.0005), 700)
        self.assert_consistent()

    def test_unchanged_update_is_byte_exact_noop(self):
        self.base()
        before = file_hash(self.out)
        result = self.run_job(self.args(extra=["--update"]))
        self.assertEqual(result["state"], "unchanged")
        self.assertEqual(before, file_hash(self.out))

    def test_saved_source_footprint_survives_a_grid_change(self):
        create_dem(self.inputs / "a.tif", LEFT, 100, 32616)
        paused = self.run_job(self.args(create=True, extra=["--stop-after", "1"]))
        self.assertEqual(paused["state"], "paused")
        snapshot = batch.read_snapshot(self.out)
        saved = json.loads(snapshot["job"]["config"])["sources"]
        original = batch.inspect_source
        grids = self.root / "grids"

        def shifted_footprint(path, auto_source_crs=True):
            self.assertIn(str(grids), batch.datadir.get_data_dir().split(os.pathsep))
            source = original(path, auto_source_crs)
            bounds = tuple(coordinate + .000003 for coordinate in source.bounds)
            return batch.Source(path, source.crs, bounds, {**source.fingerprint, "bounds": bounds})

        with patch.object(batch, "inspect_source", side_effect=shifted_footprint):
            resumed = self.run_job(self.args(extra=["--resume", "--grids-dir", str(grids)]))
            self.assertEqual(resumed["state"], "complete")
            before = file_hash(self.out)
            updated = self.run_job(self.args(extra=["--update", "--grids-dir", str(grids)]))
            self.assertEqual(updated["state"], "unchanged")
            self.assertEqual(before, file_hash(self.out))
        self.assertEqual(json.loads(batch.read_snapshot(self.out)["state"]["config"])["sources"], saved)

    def test_update_plan_does_not_write_existing_database(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        before = file_hash(self.out)
        result = self.run_job(self.args(extra=["--update", "--plan"]))
        self.assertGreater(result["total"], 0)
        self.assertEqual(result["added_sources"], 1)
        self.assertEqual(before, file_hash(self.out))

    def test_only_affected_tiles_are_assembled_remote_payloads_unchanged(self):
        self.base(far=True)
        before = dict(tile_rows(self.out))
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 200)
        touched = set()
        original = batch.assemble_tile
        def record(z, x, y, *args, **kwargs):
            touched.add((((z << z) + x) << z) + y)
            return original(z, x, y, *args, **kwargs)
        with patch.object(batch, "assemble_tile", side_effect=record):
            self.run_job(self.args(new, extra=["--update"]))
        after = dict(tile_rows(self.out))
        untouched = set(before) - touched
        self.assertTrue(untouched)
        self.assertTrue(all(before[k] == after[k] for k in untouched))
        region = batch.inspect_source(new).bounds
        allowed = set()
        for z in range(12, 17):
            for x, intervals in batch.region_ranges([region], region, z):
                for start, end in intervals:
                    allowed.update((((z << z) + x) << z) + y for y in range(start, end))
        self.assertLessEqual(touched, allowed)

    def test_paused_update_ignores_new_downloads_until_next_update(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        result = self.run_job(self.args(extra=["--update", "--stop-after", "3"]))
        self.assertEqual(result["state"], "paused")
        create_dem(self.inputs / "c.tif", FAR, 400)
        self.run_job(self.args(extra=["--update", "--resume"]))
        clean = self.clean([self.inputs / "b.tif", self.inputs / "a.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.run_job(self.args(extra=["--update"]))
        final = self.clean([self.inputs / "c.tif", self.inputs / "b.tif", self.inputs / "a.tif"], name="final.sqlite")
        self.assertEqual(tile_rows(self.out), tile_rows(final))

    def test_initial_resume_also_ignores_new_downloads(self):
        create_dem(self.inputs / "a.tif", LEFT, 100)
        self.run_job(self.args(create=True, extra=["--stop-after", "3"]))
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        self.run_job(self.args(extra=["--resume"]))
        clean = self.clean([self.inputs / "a.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.run_job(self.args(extra=["--update"]))
        final = self.clean([self.inputs / "b.tif", self.inputs / "a.tif"], name="expanded.sqlite")
        self.assertEqual(tile_rows(self.out), tile_rows(final))

    def test_interrupted_update_rolls_back_batch_then_resumes_exactly(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        original = batch.assemble_tile
        calls = 0
        def interrupt(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise KeyboardInterrupt()
            return original(*args, **kwargs)
        with patch.object(batch, "assemble_tile", side_effect=interrupt):
            stopped = self.run_job(self.args(extra=["--update"]))
        self.assertEqual(stopped["state"], "interrupted")
        self.assertEqual(stopped["completed"], 2)
        snapshot = batch.read_snapshot(self.out)
        self.assertEqual(snapshot["job"]["completed"], 2)
        self.assertEqual(snapshot["state"]["generation"], 1)
        self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(tile_rows(self.out), tile_rows(self.clean([self.inputs / "b.tif", self.inputs / "a.tif"])))
        self.assert_consistent()

    def test_cannot_start_another_update_while_one_is_paused(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        self.run_job(self.args(extra=["--update", "--stop-after", "2"]))
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "unfinished"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_resume_refuses_modified_registered_input_without_writing(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        self.run_job(self.args(extra=["--update", "--stop-after", "2"]))
        before = file_hash(self.out)
        create_dem(self.inputs / "b.tif", RIGHT, 900)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(before, file_hash(self.out))

    def test_missing_original_is_rejected_before_any_update(self):
        self.base()
        (self.inputs / "a.tif").unlink()
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 200)
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.run_job(self.args(new, extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_changed_omitted_original_must_be_explicitly_submitted(self):
        self.base()
        create_dem(self.inputs / "a.tif", LEFT, 700, 32616)
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 200)
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "registered source changed"):
            self.run_job(self.args(new, extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_conversion_settings_cannot_change_on_update(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        before = file_hash(self.out)
        for options in [["--max-zoom", "17"], ["--title", "changed"], ["--vertical-crs", "EPSG:5703"],
                        ["--height-units", "feet"]]:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "setting .*changed"):
                self.run_job(self.args(extra=["--update", *options]))
        self.assertEqual(before, file_hash(self.out))

    def test_fixed_crop_requires_explicit_expansion(self):
        crop = (-84.003, 35.999, -84.001, 36.002)
        create_dem(self.inputs / "a.tif", LEFT, 100)
        self.run_job(self.args(create=True, extra=["--bbox", *map(str, crop)]))
        new = self.root / "new.tif"
        create_dem(new, FAR, 200)
        before = file_hash(self.out)
        self.assertEqual(self.run_job(self.args(new, extra=["--update"]))["state"], "unchanged")
        self.assertEqual(before, file_hash(self.out))
        expanded = (-84.005, 35.997, -83.953, 36.004)
        self.run_job(self.args(new, extra=["--update", "--bbox", *map(str, expanded)]))
        clean = self.clean([new, self.inputs / "a.tif"], expanded)
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertAlmostEqual(native_query(self.out, -84.0038, 36.0005), 100)

    def test_shrinking_crop_is_rejected_without_writing(self):
        self.base()
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "shrinking"):
            self.run_job(self.args(extra=["--update", "--bbox", "-84.003", "35.999", "-84.001", "36.002"]))
        self.assertEqual(before, file_hash(self.out))

    def test_v12_upgrade_plan_and_update_preserve_existing_payloads(self):
        self.base(far=True)
        legacy_fixture(self.out)
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 200, 32617)
        before = file_hash(self.out)
        self.run_job(self.args(new, extra=["--update", "--plan"]))
        self.assertEqual(before, file_hash(self.out))
        self.run_job(self.args(new, extra=["--update"]))
        clean = self.clean([new, self.inputs / "a.tif", self.inputs / "remote.tif"])
        self.assertEqual(tile_rows(self.out), tile_rows(clean))
        self.assertEqual(batch.read_snapshot(self.out)["kind"], "v13")
        self.assert_consistent()

    def test_unfinished_v12_upgrade_is_rejected_without_writing(self):
        self.base()
        legacy_fixture(self.out, state="paused")
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "V1.2 before upgrading"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_runtime_change_rejected_before_writing(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        before = file_hash(self.out)
        with patch.object(batch, "pyproj_version", "different"), self.assertRaisesRegex(ValueError, "runtime changed"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_changed_coordinate_operation_rejected_before_writing(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        before = file_hash(self.out)
        original = batch.operations_for
        def changed(*args, **kwargs):
            operations, info = original(*args, **kwargs)
            for value in info.values():
                value["name"] += " changed"
            return operations, info
        with patch.object(batch, "operations_for", side_effect=changed), self.assertRaisesRegex(ValueError, "operation .* changed"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(before, file_hash(self.out))

    def test_all_nodata_replacement_removes_every_old_tile(self):
        self.base()
        create_dem(self.inputs / "a.tif", LEFT, -9999, 32616)
        result = self.run_job(self.args(extra=["--update"]))
        self.assertEqual(result["written"], 0)
        self.assertEqual(tile_rows(self.out), [])
        self.assert_consistent()

    def test_update_exception_rolls_back_and_allows_resume_with_new_tuning(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        original = batch.assemble_tile
        calls = 0
        def fail(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("simulated storage failure")
            return original(*args, **kwargs)
        with patch.object(batch, "assemble_tile", side_effect=fail), self.assertRaisesRegex(OSError, "storage failure"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(batch.read_snapshot(self.out)["job"]["completed"], 2)
        self.run_job(self.args(extra=["--resume", "--commit-every", "3", "--open-files", "1"]))
        self.assertEqual(tile_rows(self.out), tile_rows(self.clean([self.inputs / "b.tif", self.inputs / "a.tif"])))

    def test_database_change_during_preflight_is_detected_before_tile_writes(self):
        self.base()
        create_dem(self.inputs / "b.tif", RIGHT, 200)
        original = batch.make_config
        before = tile_rows(self.out)
        def concurrent_change(*args, **kwargs):
            result = original(*args, **kwargs)
            with contextlib.closing(sqlite3.connect(self.out)) as db:
                db.execute("UPDATE atak_terrain_state SET generation=generation+1")
                db.commit()
            return result
        with patch.object(batch, "make_config", side_effect=concurrent_change), self.assertRaisesRegex(ValueError, "changed during preflight"):
            self.run_job(self.args(extra=["--update"]))
        self.assertEqual(before, tile_rows(self.out))
        self.assertIsNone(batch.read_snapshot(self.out)["job"])

    def test_resume_rejects_different_input_path_without_writing(self):
        self.base()
        new = self.root / "new.tif"
        create_dem(new, RIGHT, 200)
        self.run_job(self.args(new, extra=["--update", "--stop-after", "2"]))
        before = file_hash(self.out)
        with self.assertRaisesRegex(ValueError, "input path changed"):
            self.run_job(self.args(extra=["--resume"]))
        self.assertEqual(before, file_hash(self.out))


if __name__ == "__main__":
    unittest.main()
