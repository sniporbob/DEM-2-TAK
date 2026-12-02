#!/usr/bin/env python3
"""Check SQLite output-directory writes, rollback, reopen and process locking.

Pure Python standard library. Probe files are created in a temporary child
directory of the requested output directory, then removed. A passing check
does not certify network-server power-loss or disconnect behavior.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from sqlite_io import connect_database, VFS_CHOICES


def reject_gvfs_output(path):
    parts = Path(path).resolve().parts
    if "gvfs" in parts or any(p.startswith("smb-share:") for p in parts):
        raise ValueError("SQLite output is on a GUI/GVFS share path: " + str(path)
                         + ". Mount the SMB share with mount.cifs at a normal path such as /mnt/atak, "
                         "then write the SQLite there. Source TIFFs may remain on the share.")


def child_writer(path, expect_locked, vfs="default"):
    code = r'''
import sqlite3,sys
from pathlib import Path
expected=sys.argv[2]=='locked'
uri=Path(sys.argv[1]).resolve().as_uri()+'?mode=rw'
if sys.argv[3]!='default':uri+='&vfs='+sys.argv[3]
db=sqlite3.connect(uri,uri=True,timeout=0.5 if expected else 10)
try:
    db.execute('BEGIN IMMEDIATE')
    if expected:
        raise RuntimeError('Second process acquired a write lock while the first held it')
    db.execute('UPDATE probe SET value=3 WHERE id=1')
    db.commit()
except sqlite3.OperationalError as error:
    if not expected or ('locked' not in str(error).lower() and 'busy' not in str(error).lower()):
        raise
finally:
    db.close()
'''
    result = subprocess.run([sys.executable, "-c", code, str(path), "locked" if expect_locked else "write", vfs],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("Cross-process SQLite lock/write check failed: " + result.stderr.strip())


def check_output_folder(folder, process_lock=True, vfs="default", verbose=False):
    folder = Path(folder).resolve()
    reject_gvfs_output(folder)
    started = time.perf_counter()
    folder.mkdir(parents=True, exist_ok=True)
    phase = "creating the probe directory"
    def step(name):
        nonlocal phase
        phase = name
        if verbose:
            print("CHECK:", name, "(VFS=" + vfs + ")", flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix="atak-sqlite-probe-", dir=folder) as temporary:
            path = Path(temporary) / "probe.sqlite"
            payload = bytes(range(256)) * 512
            step("opening a new probe database")
            with closing(connect_database(path, vfs=vfs)) as db:
                step("setting rollback-journal mode")
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                step("creating the probe table")
                db.execute("CREATE TABLE probe(id INTEGER PRIMARY KEY,value INTEGER,payload BLOB)")
                step("inserting and committing probe data")
                db.execute("INSERT INTO probe VALUES(1,1,?)", (payload,))
                db.commit()
                step("updating then rolling back probe data")
                db.execute("UPDATE probe SET value=2 WHERE id=1")
                db.rollback()
                if db.execute("SELECT value,payload FROM probe").fetchone() != (1, payload):
                    raise ValueError("SQLite rollback/payload verification failed")
                if process_lock:
                    step("checking that another writer is blocked while this writer holds a lock")
                    db.execute("BEGIN IMMEDIATE")
                    child_writer(path, True, vfs)
                    db.rollback()
                    step("checking that another writer can proceed after the lock is released")
                    child_writer(path, False, vfs)
            step("reopening and verifying data integrity")
            with closing(connect_database(path, vfs=vfs)) as db:
                expected = 3 if process_lock else 1
                if db.execute("SELECT value,payload FROM probe").fetchone() != (expected, payload):
                    raise ValueError("SQLite reopen/payload verification failed")
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("SQLite probe integrity check failed")
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        hint = (" Try the probe with --sqlite-vfs unix-dotfile to test directory-based locking."
                if vfs == "default" else " All connections must use this same VFS; a crashed writer may leave a stale .lock directory.")
        raise ValueError("SQLite output check failed in " + str(folder) + " during " + phase
                         + " (VFS=" + vfs + "): " + str(error) + hint) from error
    return {"folder": str(folder), "write_rollback_reopen": "ok",
            "cross_process_lock": "ok" if process_lock else "not tested",
            "sqlite_vfs": vfs,
            "seconds": round(time.perf_counter() - started, 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Output directory on a local disk or normal CIFS mount")
    parser.add_argument("--sqlite-vfs", choices=VFS_CHOICES, default="default",
                        help="unix-dotfile uses lock directories instead of POSIX byte-range locks")
    parser.add_argument("--verbose", action="store_true", help="Print each probe stage")
    args = parser.parse_args()
    try:
        print(json.dumps(check_output_folder(args.folder, vfs=args.sqlite_vfs, verbose=args.verbose), indent=2))
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print("ERROR:", error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
