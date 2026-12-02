"""Parallel results, resumability and output-path checks."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dem_to_atak as batch
from check_output import check_output_folder, reject_gvfs_output
from test_batch import create_dem, tile_rows, native_query
from test_updates import LEFT, RIGHT, FAR, TITLE


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        create_dem(self.inputs / "a.tif", LEFT, 100, 32616, nodata_hole=True)
        create_dem(self.inputs / "b.tif", RIGHT, 200, 32617)

    def args(self, name, workers=1, extra=(), source=None):
        return batch.parse_args([str(source or self.inputs), str(self.root / name),
                                 "--vertical-crs", "HAE", "--min-zoom", "12", "--max-zoom", "16",
                                 "--title", TITLE, "--workers", str(workers), "--batch-size", "3",
                                 "--prefetch-factor", "2",
                                 "--commit-every", "2", "--open-files", "1", *extra])

    def run_job(self, args):
        with contextlib.redirect_stdout(io.StringIO()):
            return batch.run(args)

    def test_parallel_payloads_match_serial_all_zooms_and_use_multiple_processes(self):
        serial = self.run_job(self.args("serial.sqlite"))
        parallel = self.run_job(self.args("parallel.sqlite", 3))
        self.assertEqual(tile_rows(self.root / "serial.sqlite"), tile_rows(self.root / "parallel.sqlite"))
        self.assertEqual(serial["written"], parallel["written"])
        self.assertGreaterEqual(len(parallel["worker_pids"]), 2)
        self.assertNotIn(os.getpid(), parallel["worker_pids"])
        self.assertLessEqual(parallel["peak_cached_sources"], 1)
        self.assertLessEqual(parallel["peak_pending_batches"], 6)

    def test_parallel_pause_resume_can_change_workers_batches_and_commit_interval(self):
        paused = self.run_job(self.args("paused.sqlite", 2, ["--stop-after", "7"]))
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["completed"], 7)
        result = self.run_job(self.args("paused.sqlite", 3,
                                       ["--resume", "--batch-size", "5", "--commit-every", "3"]))
        self.assertEqual(result["state"], "complete")
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "paused.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_parallel_update_and_nodata_replacement_match_clean_serial(self):
        self.run_job(self.args("updated.sqlite"))
        create_dem(self.inputs / "a.tif", LEFT, -9999, 32616)
        new = self.root / "new.tif"
        create_dem(new, FAR, 300, 32617)
        self.run_job(self.args("updated.sqlite", 2, ["--update"]))
        self.run_job(self.args("updated.sqlite", 3, ["--update"], source=new))
        listing = self.root / "ordered.txt"
        listing.write_text(str(new) + "\n" + str(self.inputs / "a.tif") + "\n" + str(self.inputs / "b.tif"))
        self.run_job(self.args("reference.sqlite", source=listing))
        self.assertEqual(tile_rows(self.root / "updated.sqlite"), tile_rows(self.root / "reference.sqlite"))
        with contextlib.closing(sqlite3.connect(self.root / "updated.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_legacy_v13_pending_definition_can_resume_in_parallel(self):
        self.run_job(self.args("paused.sqlite", extra=["--stop-after", "5"]))
        with contextlib.closing(sqlite3.connect(self.root / "paused.sqlite")) as db:
            db.row_factory = sqlite3.Row
            job = dict(db.execute("SELECT * FROM atak_terrain_job").fetchone())
            config = json.loads(job["config"])
            config["converter_version"] = "1.3"
            checksum = batch.digest({"config": config, "regions": json.loads(job["regions"]),
                                     "request": json.loads(job["request"]), "mode": job["mode"]})
            db.execute("UPDATE atak_terrain_job SET config=?,digest=?", (batch.serialized(config), checksum))
            db.commit()
        self.run_job(self.args("paused.sqlite", 2, ["--resume"]))
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "paused.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_worker_failure_preserves_checkpoint_and_is_resumable_after_restoring_source(self):
        path = self.inputs / "a.tif"
        backup = self.root / "source_backup.tif"
        shutil.copy2(path, backup)
        original = batch.open_work
        def remove_after_preflight(*args, **kwargs):
            opened = original(*args, **kwargs)
            path.unlink()
            return opened
        with patch.object(batch, "open_work", side_effect=remove_after_preflight), self.assertRaises(RuntimeError):
            self.run_job(self.args("failed.sqlite", 2))
        snapshot = batch.read_snapshot(self.root / "failed.sqlite")
        self.assertEqual(snapshot["job"]["completed"], 0)
        shutil.copy2(backup, path)
        self.run_job(self.args("failed.sqlite", 2, ["--resume"]))
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "failed.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_v13_initial_job_can_resume_after_output_file_is_moved(self):
        self.run_job(self.args("original.sqlite", extra=["--stop-after", "5"]))
        (self.root / "original.sqlite").rename(self.root / "moved.sqlite")
        self.run_job(self.args("moved.sqlite", 2, ["--resume"]))
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "moved.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_worker_environment_limits_are_restored(self):
        before = {name: os.environ.get(name) for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "GDAL_NUM_THREADS")}
        self.run_job(self.args("parallel.sqlite", 2))
        self.assertEqual(before, {name: os.environ.get(name) for name in before})


class OutputTests(unittest.TestCase):
    def test_actual_process_lock_rollback_and_reopen_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            keep = folder / "keep.txt"
            keep.write_text("retain")
            result = check_output_folder(folder)
            self.assertEqual(result["cross_process_lock"], "ok")
            self.assertEqual(result["write_rollback_reopen"], "ok")
            self.assertEqual(list(folder.iterdir()), [keep])

    def test_gvfs_output_has_actionable_error_before_files_are_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gvfs" / "smb-share:server=truenas.local" / "terrain.sqlite"
            with self.assertRaisesRegex(ValueError, "mount.cifs"):
                reject_gvfs_output(path)
            self.assertFalse(path.parent.exists())

    def test_directory_permissions_error_is_clear(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("Root bypasses ordinary directory permissions")
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            folder.chmod(0o555)
            try:
                with self.assertRaisesRegex(ValueError, "output check failed"):
                    check_output_folder(folder)
            finally:
                folder.chmod(0o755)

    def test_grid_path_delimiter_is_reported_without_download_loop(self):
        if os.pathsep != ":":
            self.skipTest("Linux colon-path regression")
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "search-path separator"):
                batch.core.register_grids(Path(temporary) / "smb-share:server=truenas.local")

    def test_queue_task_order_limit_and_resume_cursor(self):
        regions = [LEFT, RIGHT, LEFT]
        bbox = batch.union_bounds(regions)
        tasks = list(batch.remaining_tasks(regions, bbox, 0, 16, -1))
        keys = [batch.tile_key(t) for t in tasks]
        self.assertEqual(keys, sorted(set(keys)))
        self.assertEqual(list(batch.remaining_tasks(regions, bbox, 0, 16, keys[4], 7)), tasks[5:12])


if __name__ == "__main__":
    unittest.main()
