#!/usr/bin/env python3
"""Package TAK Terrain-RGB PNG tiles into an offline OSMDroid SQLite file.

This packages already converted terrain tiles. It does NOT convert a DEM,
reproject coordinates, resample elevations, or change the vertical datum.
Requires Python 3.10+; uses only the Python standard library.
"""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import zlib

VERSION = "1.5.0"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MIME = "application/vnd.mapbox-terrain-rgb"


def osm_key(z, x, y):
    """ATAK OSMUtils.getOSMDroidSQLiteIndex(), including its 4326 grid."""
    return (((z << z) + x) << z) + y


def decode_key(key):
    for z in range(29):
        if key < ((z + 1) << (2 * (z + 1))):
            return z, (key >> z) - (z << z), key & ((1 << z) - 1)
    raise ValueError("Tile key exceeds ATAK's supported range")


def png_metadata(blob):
    if not blob.startswith(PNG_SIGNATURE):
        raise ValueError("Not a PNG")
    offset = 8
    metadata = None
    ihdr = None
    ended = False
    while offset < len(blob):
        if offset + 12 > len(blob):
            raise ValueError("Truncated PNG chunk header")
        length = struct.unpack_from(">I", blob, offset)[0]
        kind = blob[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(blob):
            raise ValueError("Truncated PNG chunk body")
        body = blob[offset + 8:offset + 8 + length]
        crc = struct.unpack_from(">I", blob, offset + 8 + length)[0]
        if zlib.crc32(kind + body) & 0xffffffff != crc:
            raise ValueError("PNG checksum mismatch")
        if kind == b"IHDR":
            if ihdr is not None or offset != 8 or length != 13:
                raise ValueError("Invalid PNG image header")
            ihdr = struct.unpack(">IIBBBBB", body)
        elif kind == b"tAKa":
            if metadata is not None:
                raise ValueError("Multiple tAKa metadata chunks")
            metadata = json.loads(body.decode("utf-8"))
        elif kind == b"IEND":
            if length != 0 or end != len(blob):
                raise ValueError("Invalid PNG end marker")
            ended = True
            break
        offset = end
    if not ended or ihdr is None:
        raise ValueError("Incomplete PNG")
    # ATAK's published TerrainRGB sampler assumes a 256 x 256 tile.
    if ihdr != (256, 256, 8, 6, 0, 0, 0):
        raise ValueError("Expected a 256 x 256, 8-bit, non-interlaced RGBA PNG")
    if not isinstance(metadata, dict):
        raise ValueError("Missing TAK tAKa metadata: ordinary map images are not terrain")
    return metadata


def validate_tile(blob, z, x, y, srid):
    meta = png_metadata(blob)
    if meta.get("srid") != srid:
        raise ValueError("PNG coordinate system does not match config.json")
    if meta.get("tileIndex") != {"z": z, "x": x, "y": y}:
        raise ValueError("PNG tileIndex does not match its z/x/y filename")
    # These are the strings consumed by TerrainRGBChunkSpi.blobMetadata().
    heights = meta.get("heights")
    if heights not in ("ellipsoidal", "orthometric"):
        raise ValueError("tAKa heights must be 'ellipsoidal' or 'orthometric'")
    if not 0 <= z <= 28:
        raise ValueError("Unsupported zoom level")
    columns = (2 if srid == 4326 else 1) << z
    if not (0 <= x < columns and 0 <= y < 1 << z):
        raise ValueError("Tile index is outside this coordinate system's grid")
    if decode_key(osm_key(z, x, y)) != (z, x, y):
        raise ValueError("Tile index cannot round-trip through ATAK's key format")
    return heights


def build_database(tile_dir, output, title=None):
    """Create a NEW database atomically. Refuse to overwrite any existing file."""
    tile_dir, output = Path(tile_dir), Path(output)
    if output.exists():
        raise ValueError(f"Output already exists: {output}; choose a new filename")
    config = json.loads((tile_dir / "config.json").read_text(encoding="utf-8"))
    if config.get("content") != "terrain" or config.get("mimeType") != MIME:
        raise ValueError("config.json must describe TAK Terrain-RGB terrain")
    srs = config.get("srs")
    if srs not in ("EPSG:4326", "EPSG:3857"):
        raise ValueError("Only EPSG:4326 and EPSG:3857 tile grids are supported")
    srid = int(srs.split(":")[1])
    if config.get("invertYAxis", False):
        raise ValueError("This utility expects north-origin XYZ tiles, not inverted TMS rows")
    title = title or config.get("title") or output.stem
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Dataset title must be a non-empty string")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=output.name + ".", suffix=".partial", dir=output.parent)
    os.close(fd)
    count, min_z, max_z = 0, 29, -1
    height_type = None
    db = None
    try:
        db = sqlite3.connect(temporary)
        db.executescript("""
            PRAGMA page_size=4096;
            CREATE TABLE tiles (key INTEGER PRIMARY KEY, provider TEXT, tile BLOB);
            CREATE TABLE ATAK_catalog
                (key INTEGER PRIMARY KEY, access INTEGER, expiration INTEGER, size INTEGER);
            CREATE TABLE ATAK_metadata (key TEXT, value TEXT);
        """)
        # Walk by zoom and column, so this does not collect millions of filenames.
        zdirs = sorted((p for p in tile_dir.iterdir() if p.is_dir() and p.name.isdecimal()), key=lambda p: int(p.name))
        for zdir in zdirs:
            z = int(zdir.name)
            xdirs = sorted((p for p in zdir.iterdir() if p.is_dir() and p.name.isdecimal()), key=lambda p: int(p.name))
            for xdir in xdirs:
                x = int(xdir.name)
                for file in sorted(xdir.glob("*.png")):
                    if not file.stem.isdecimal():
                        raise ValueError(f"Invalid tile filename: {file}")
                    y = int(file.stem)
                    if file.stat().st_size > 2 * 1024 * 1024:
                        raise ValueError(f"Unexpectedly large 256 x 256 PNG: {file}")
                    blob = file.read_bytes()
                    try:
                        heights = validate_tile(blob, z, x, y, srid)
                    except (ValueError, TypeError, KeyError) as e:
                        raise ValueError(f"{file}: {e}") from e
                    if height_type is None:
                        height_type = heights
                    elif height_type != heights:
                        raise ValueError("Mixed height references; convert to a single datum first")
                    key = osm_key(z, x, y)
                    db.execute("INSERT INTO tiles VALUES (?,?,?)", (key, title, blob))
                    db.execute("INSERT INTO ATAK_catalog VALUES (?,?,?,?)", (key, 0, 9223372036854775807, len(blob)))
                    count += 1
                    min_z, max_z = min(min_z, z), max(max_z, z)
                    if count % 1000 == 0:
                        db.commit()
                        print(f"Packaged {count:,} tiles", flush=True)
        if not count:
            raise ValueError("No z/x/y.png tiles found")
        metadata = {
            "srid": str(srid),
            "content": "terrain",
            "mimeType": MIME,
            "heights": "hae" if height_type == "ellipsoidal" else "msl",
            "dataSource": str(config.get("metadata", {}).get("dataSource", title)),
            "minzoom": str(min_z),
            "maxzoom": str(max_z),
            "packer": "ATAK Offline Terrain " + VERSION,
        }
        if "bounds" in config:
            metadata["source_bounds_json"] = json.dumps(config["bounds"], separators=(",", ":"))
        db.executemany("INSERT INTO ATAK_metadata VALUES (?,?)", metadata.items())
        db.commit()
        check = db.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise ValueError("SQLite integrity check failed: " + check)
        db.close()
        db = None
        # All work happened in a temporary sibling. Never truncate an old output.
        if output.exists():
            raise ValueError("Output appeared during processing; refusing to replace it")
        os.replace(temporary, output)
        print(f"Created {output}: {count:,} tiles, zooms {min_z}-{max_z}, {height_type} heights")
        return count
    finally:
        if db is not None:
            db.close()
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(temporary + suffix).unlink(missing_ok=True)


def inspect_database(path):
    """Read-only structural validation, suitable for a file copied back from a phone."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        meta = dict(db.execute("SELECT key,value FROM ATAK_metadata"))
        if meta.get("content") != "terrain":
            raise ValueError("Database is not marked as terrain")
        count = db.execute("SELECT count(*) FROM tiles").fetchone()[0]
        if not count:
            raise ValueError("No tiles")
        for key, blob in db.execute("SELECT key,tile FROM tiles ORDER BY key LIMIT 3"):
            z, x, y = decode_key(key)
            validate_tile(blob, z, x, y, int(meta["srid"]))
        result = {"tiles": count, "metadata": meta}
        print(json.dumps(result, indent=2))
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    pack = sub.add_parser("pack", help="Package an existing TAK Terrain-RGB tile directory")
    pack.add_argument("tile_directory", type=Path)
    pack.add_argument("output_sqlite", type=Path)
    pack.add_argument("--title")
    inspect = sub.add_parser("inspect", help="Read-only structural check of a terrain database")
    inspect.add_argument("database", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            build_database(args.tile_directory, args.output_sqlite, args.title)
        else:
            inspect_database(args.database)
    except (OSError, ValueError, sqlite3.Error) as e:
        print("ERROR: " + str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
