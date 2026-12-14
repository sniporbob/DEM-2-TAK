"""Directory-lock mode, native-format interoperability and diagnostic checks."""

from contextlib import closing, redirect_stdout
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import dem_to_atak as batch
import check_output as probe
from sqlite_io import connect_database
from test_batch import create_dem, tile_rows
from test_updates import LEFT, RIGHT


@unittest.skipUnless(os.name == "posix", "unix-dotfile is a Unix VFS")
class SqliteModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        create_dem(self.inputs / "a.tif", LEFT, 100, 32616)
        create_dem(self.inputs / "b.tif", RIGHT, 200, 32617)

    def args(self, name, mode="default", extra=()):
        return batch.parse_args([str(self.inputs), str(self.root / name), "--vertical-crs", "HAE",
                                 "--min-zoom", "12", "--max-zoom", "16", "--title", "lock mode test",
                                 "--workers", "1", "--commit-every", "2", "--sqlite-vfs", mode, *extra])

    def run_job(self, args):
        with redirect_stdout(io.StringIO()):
            return batch.run(args)

    def test_dotfile_probe_checks_real_child_process_locks_and_cleans_up(self):
        text = io.StringIO()
        with redirect_stdout(text):
            result = probe.check_output_folder(self.root, vfs="unix-dotfile", verbose=True)
        self.assertEqual(result["cross_process_lock"], "ok")
        self.assertEqual(result["sqlite_vfs"], "unix-dotfile")
        self.assertIn("after the lock is released", text.getvalue())
        self.assertEqual(list(self.root.iterdir()), [self.inputs])

    def test_dotfile_parallel_conversion_is_byte_identical_to_native_mode(self):
        self.run_job(self.args("native.sqlite"))
        self.run_job(self.args("dotfile.sqlite", "unix-dotfile", ["--workers", "2"]))
        self.assertEqual(tile_rows(self.root / "native.sqlite"), tile_rows(self.root / "dotfile.sqlite"))
        self.assertFalse((self.root / "dotfile.sqlite.lock").exists())
        # After closing, ordinary SQLite readers need no alternate VFS.
        with closing(sqlite3.connect(self.root / "dotfile.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_paused_native_job_can_resume_using_dotfile_locks(self):
        self.run_job(self.args("paused.sqlite", extra=["--stop-after", "5"]))
        self.run_job(self.args("paused.sqlite", "unix-dotfile", ["--resume", "--workers", "2"]))
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(self.root / "paused.sqlite"), tile_rows(self.root / "reference.sqlite"))
        self.assertFalse((self.root / "paused.sqlite.lock").exists())

    def test_dotfile_update_and_pause_resume_preserve_all_terrain(self):
        (self.inputs / "b.tif").unlink()
        self.run_job(self.args("updated.sqlite", "unix-dotfile"))
        create_dem(self.inputs / "b.tif", RIGHT, 250, 32617)
        self.run_job(self.args("updated.sqlite", "unix-dotfile", ["--update", "--workers", "2", "--stop-after", "5"]))
        self.assertFalse((self.root / "updated.sqlite.lock").exists())
        self.run_job(self.args("updated.sqlite", "unix-dotfile", ["--resume", "--workers", "3"]))
        listing = self.root / "priority.txt"
        listing.write_text(str(self.inputs / "b.tif") + "\n" + str(self.inputs / "a.tif"))
        args = self.args("reference.sqlite")
        args.input = listing
        self.run_job(args)
        self.assertEqual(tile_rows(self.root / "updated.sqlite"), tile_rows(self.root / "reference.sqlite"))

    def test_default_open_detects_an_active_dotfile_lock_directory(self):
        path = self.root / "active.sqlite"
        with closing(connect_database(path, vfs="unix-dotfile")) as db:
            db.execute("CREATE TABLE test(value)")
            db.execute("BEGIN IMMEDIATE")
            self.assertTrue(Path(str(path) + ".lock").is_dir())
            with self.assertRaisesRegex(ValueError, "dotfile lock directory exists"):
                connect_database(path)
            db.rollback()
        with closing(connect_database(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM test").fetchone()[0], 0)

    def test_dotfile_contention_blocks_readers_and_never_auto_deletes_lock(self):
        path = self.root / "active.sqlite"
        with closing(connect_database(path, vfs="unix-dotfile")) as first:
            first.execute("CREATE TABLE test(value)")
            first.execute("BEGIN IMMEDIATE")
            with closing(connect_database(path, readonly=True, vfs="unix-dotfile", timeout=.05)) as second:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    second.execute("SELECT * FROM test").fetchall()
            self.assertTrue(Path(str(path) + ".lock").is_dir())
            first.rollback()
        self.assertFalse(Path(str(path) + ".lock").exists())

    def test_probe_failure_identifies_the_phase_and_selected_vfs(self):
        with patch.object(probe, "connect_database", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaisesRegex(ValueError, r"during opening a new probe database .*VFS=default.*database is locked"):
                probe.check_output_folder(self.root)
        self.assertEqual(list(self.root.iterdir()), [self.inputs])

    def test_crashed_dotfile_writer_journal_recovers_after_confirmed_stale_lock_removed(self):
        self.run_job(self.args("crash.sqlite", "unix-dotfile", ["--stop-after", "5"]))
        path = self.root / "crash.sqlite"
        code = r'''
from pathlib import Path
import os,sqlite3,sys
uri=Path(sys.argv[1]).resolve().as_uri()+'?mode=rw&vfs=unix-dotfile'
db=sqlite3.connect(uri,uri=True)
db.execute('PRAGMA cache_size=5')
db.execute('BEGIN IMMEDIATE')
db.execute('CREATE TABLE transient_spill(data BLOB)')
db.executemany('INSERT INTO transient_spill VALUES(?)',[(bytes(4096),)]*100)
os._exit(42)
'''
        child = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, timeout=20)
        self.assertEqual(child.returncode, 42)
        lock = Path(str(path) + ".lock")
        self.assertTrue(lock.is_dir())
        self.assertTrue(Path(str(path) + "-journal").exists())
        # The child is confirmed dead. Only this test, never the converter,
        # explicitly removes the stale empty lock directory.
        lock.rmdir()
        with self.assertRaisesRegex(ValueError, "SQLite recovery is needed"):
            self.run_job(self.args("crash.sqlite", "unix-dotfile", ["--resume", "--plan"]))
        self.assertTrue(Path(str(path) + "-journal").exists())
        self.run_job(self.args("crash.sqlite", "unix-dotfile", ["--resume", "--workers", "2"]))
        self.assertFalse(Path(str(path) + "-journal").exists())
        self.run_job(self.args("reference.sqlite"))
        self.assertEqual(tile_rows(path), tile_rows(self.root / "reference.sqlite"))
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name='transient_spill'").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
