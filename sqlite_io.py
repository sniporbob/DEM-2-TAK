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


def has_recovery_files(path):
    path = Path(path).resolve()
    return any(Path(str(path) + suffix).exists() for suffix in ("-journal", "-wal"))


def recover_output_if_needed(path, vfs="default"):
    """Run SQLite recovery before opening the saved job read-only."""
    path = Path(path).resolve()
    if not has_recovery_files(path):
        return
    query = "SELECT name FROM sqlite_master LIMIT 1"
    if vfs != "unix-dotfile":
        with closing(connect_database(path, vfs=vfs)) as db:
            db.execute(query).fetchall()
        return

    lock = Path(str(path) + ".lock")
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"Cannot recover {path} while {lock} exists. Confirm all connections are closed "
                         "before removing a stale lock. Preserve the SQLite journal.") from None
    try:
        # The dotfile VFS can report its own read lock as a reserved lock,
        # which prevents the pager from replaying a hot rollback journal.
        # Hold the dotfile lock ourselves throughout native SQLite recovery.
        # Other converters cannot open the database using either mode here.
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw&vfs=unix", uri=True, timeout=5)) as db:
            db.execute(query).fetchall()
    except sqlite3.Error as error:
        raise ValueError(f"SQLite could not recover {path} on this filesystem. Keep the database and its "
                         f"journal together and resume from a local disk. {error}") from error
    finally:
        lock.rmdir()
