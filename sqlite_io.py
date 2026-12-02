"""SQLite connections using one consistent, explicit locking protocol."""

from pathlib import Path
from contextlib import closing
import sqlite3

VFS_CHOICES = ("default", "unix-dotfile")


def connect_database(path, *, readonly=False, vfs="default", timeout=5):
    if vfs not in VFS_CHOICES:
        raise ValueError("Unsupported SQLite VFS: " + str(vfs))
    path = Path(path).resolve()
    lock_directory = Path(str(path) + ".lock")
    if vfs == "default" and lock_directory.is_dir():
        raise ValueError("A dotfile lock directory exists for " + str(path)
                         + ". A unix-dotfile connection may be active. Use the same --sqlite-vfs "
                         "setting and do not open the database in other programs during conversion. "
                         "After a crash, remove a stale lock directory only after confirming all "
                         "connections on all machines are closed; preserve any SQLite journal.")
    uri = path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    if vfs != "default":
        uri += "&vfs=" + vfs
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def recover_output_if_needed(path, vfs="default"):
    """Allow SQLite to recover an interrupted transaction before an RO snapshot.

    This does not remove lock directories or journals. SQLite itself decides
    whether recovery is required while using the selected locking protocol.
    Call only for an authorized update/resume, never for a read-only plan.
    """
    path = Path(path).resolve()
    if any(Path(str(path) + suffix).exists() for suffix in ("-journal", "-wal")):
        with closing(connect_database(path, vfs=vfs)) as db:
            db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
