"""Opaque textured tetrahedra in indexed 3TZ (3D Tiles 1.0 / b3dm / glTF 2).

Archive, RTC and texture conventions adapted from ATAK Building Converter.
See docs/BUILDING_CONVERTER_LICENSE.txt.
"""

from concurrent.futures import CancelledError
from contextlib import ExitStack
import hashlib
import itertools
import json
import math
import struct
import zipfile
import zlib

import numpy as np

from terrain_core import png_chunk

LIMIT = 16000  # Four vertices per return, avoid 65535 (primitive restart).
RGBA = bytes([83, 164, 82, 255])


def encode_json(obj):
    return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()


def green_texture():
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 6, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress((b"\0" + RGBA * 2) * 2))
        + png_chunk(b"IEND", b"")
    )


def ecef(lon, lat, z):
    a, b = np.radians(lon), np.radians(lat)
    e2 = 0.0066943799901413165
    n = 6378137 / np.sqrt(1 - e2 * np.sin(b) ** 2)
    return np.stack(
        ((n + z) * np.cos(b) * np.cos(a), (n + z) * np.cos(b) * np.sin(a), (n * (1 - e2) + z) * np.sin(b)),
        axis=-1,
    )


def gltf_axes(v):
    return np.asarray(v)[..., [0, 2, 1]] * [1, 1, -1]


def geometry(points, radius):
    """Local float32 offsets from a float64 ECEF center, with outward winding."""
    lon, lat, z = points.mean(axis=0)
    center = ecef(lon, lat, z)
    pts = gltf_axes(ecef(*points.T) - center)
    up = gltf_axes(ecef(lon, lat, 1) - ecef(lon, lat, 0))
    east = gltf_axes([-math.sin(math.radians(lon)), math.cos(math.radians(lon)), 0])
    north = np.cross(up, east)
    corners = np.array(
        [up]
        + [
            -up / 3 + (east * math.cos(i) + north * math.sin(i)) * math.sqrt(8) / 3
            for i in (0, 2 * math.pi / 3, 4 * math.pi / 3)
        ]
    )
    faces = []
    for face in itertools.combinations(range(4), 3):
        a, b, c = corners[list(face)]
        faces.append(face if np.cross(b - a, c - a) @ a > 0 else face[::-1])
    positions = (pts[:, None, :] + radius * corners).reshape(-1, 3).astype("<f4")
    indices = (np.arange(len(pts))[:, None] * 4 + np.ravel(faces)).ravel().astype("<u2")
    return center, [
        positions,
        np.tile(corners, (len(pts), 1)).astype("<f4"),
        np.zeros(len(positions), "<f4"),
        np.full((len(positions), 2), 0.5, "<f4"),
        indices,
    ]


def model(points, radius):
    if not 0 < len(points) <= LIMIT or not np.isfinite(points).all():
        raise ValueError("Invalid canopy mesh size or coordinates")
    return encode_model(points, radius, *geometry(points, radius))


def encode_model(points, radius, center, arrays):
    views, accessors = [], []
    offset = 0
    for i, arr in enumerate(arrays):
        views.append(
            dict(buffer=0, byteOffset=offset, byteLength=arr.nbytes, target=34963 if i == 4 else 34962)
        )
        accessors.append(
            dict(
                bufferView=i,
                componentType=5123 if i == 4 else 5126,
                count=len(arr),
                type=("VEC3", "VEC3", "SCALAR", "VEC2", "SCALAR")[i],
            )
        )
        offset += arr.nbytes
    accessors[0].update(min=arrays[0].min(axis=0).tolist(), max=arrays[0].max(axis=0).tolist())
    png = green_texture()
    views.append(dict(buffer=0, byteOffset=offset, byteLength=len(png)))
    data = b"".join(a.tobytes() for a in arrays) + png
    doc = {
        "asset": {"version": "2.0", "generator": "DEM-2-TAK"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "buffers": [{"byteLength": len(data)}],
        "bufferViews": views,
        "accessors": accessors,
        "images": [{"bufferView": 5, "mimeType": "image/png"}],
        "samplers": [{"magFilter": 9728, "minFilter": 9728, "wrapS": 33071, "wrapT": 33071}],
        "textures": [{"source": 0, "sampler": 0}],
        "materials": [
            {
                "name": "Canopy green",
                "alphaMode": "OPAQUE",
                "doubleSided": False,
                "pbrMetallicRoughness": {
                    "baseColorFactor": [1, 1, 1, 1],
                    "baseColorTexture": {"index": 0},
                    "metallicFactor": 0,
                    "roughnessFactor": 1,
                },
            }
        ],
        "meshes": [
            {
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1, "_BATCHID": 2, "TEXCOORD_0": 3},
                        "indices": 4,
                        "mode": 4,
                        "material": 0,
                    }
                ]
            }
        ],
    }
    data += b"\0" * (-len(data) % 4)
    js = encode_json(doc)
    js += b" " * (-(28 + len(js) + len(data)) % 8)
    glb = (
        struct.pack("<4sII", b"glTF", 2, 28 + len(js) + len(data))
        + struct.pack("<I4s", len(js), b"JSON")
        + js
        + struct.pack("<I4s", len(data), b"BIN\0")
        + data
    )
    ft = encode_json({"BATCH_LENGTH": 1, "RTC_CENTER": center.tolist()})
    ft += b" " * (-(28 + len(ft)) % 8)
    bt = b'{"source_id":["Canopy"]}'
    bt += b" " * (-len(bt) % 8)
    header = struct.pack("<4s6I", b"b3dm", 1, 28 + len(ft) + len(bt) + len(glb), len(ft), 0, len(bt), 0)
    lo, hi = points.min(axis=0), points.max(axis=0)
    pad = radius + 0.05
    dy = pad / 110000
    dx = dy / max(1e-9, math.cos(math.radians(max(abs(lo[1]), abs(hi[1])) + dy)))
    region = list(np.radians([lo[0] - dx, lo[1] - dy, hi[0] + dx, hi[1] + dy])) + [lo[2] - pad, hi[2] + pad]
    return header + ft + bt + glb, region


def tree(leaves):
    """Median split along the longer axis, so distant leaves can be culled."""
    bounds = np.array([item["boundingVolume"]["region"] for item in leaves])
    w, s, _, _, low, _ = bounds.min(axis=0)
    _, _, e, n, _, high = bounds.max(axis=0)
    width, height = (e - w) * math.cos((n + s) / 2), n - s
    children = leaves
    if len(leaves) > 8:
        axis = int(height > width)
        order = np.argsort(bounds[:, axis] + bounds[:, axis + 2], kind="stable")
        children = [tree([leaves[i] for i in part]) for part in np.array_split(order, 2)]
    error = max(1.0, max(width, height) * 6378137 / 4, max(c["geometricError"] for c in children))
    return dict(
        boundingVolume=dict(region=[w, s, e, n, low, high]),
        geometricError=error,
        refine="ADD",
        children=children,
    )


def models(points, radius, cancelled=None):
    for start in range(0, len(points), LIMIT):
        if cancelled is not None and cancelled():
            raise CancelledError("Canopy mesh interrupted")
        yield model(points[start : start + LIMIT], radius)


def check_limit(count, limit):
    if limit and count > limit:
        raise ValueError("Canopy exceeds --canopy-limit. Raise it on --resume or rebuild a smaller crop.")


class TileWriter:
    """Stream b3dm payloads, retaining only the tile directory and spatial index."""

    def __init__(self, stack, path):
        self.archive = stack.enter_context(zipfile.ZipFile(path, "x", compression=zipfile.ZIP_STORED, allowZip64=True))
        self.leaves, self.entries = [], []

    def _add(self, name, payload):
        self.archive.writestr(zipfile.ZipInfo(name), payload)
        digest = hashlib.md5(name.encode(), usedforsecurity=False).digest()
        self.entries.append((digest, self.archive.getinfo(name).header_offset))

    def write(self, payload):
        blob, region = payload
        name = f"models/{len(self.leaves)}.b3dm"
        self._add(name, blob)
        self.leaves.append(dict(boundingVolume=dict(region=region), geometricError=0, content=dict(uri=name)))

    def finish(self, signature, count):
        root = tree(self.leaves)
        self._add("tileset.json", encode_json(dict(
            asset={"version": "1.0"}, root=root, geometricError=root["geometricError"],
            extras=dict(dem2tak=signature, markers=count),
        )))
        self.entries.sort(key=lambda pair: struct.unpack("<QQ", pair[0]))
        index = b"".join(h + struct.pack("<Q", offset) for h, offset in self.entries)
        self.archive.writestr(zipfile.ZipInfo("@3dtilesIndex1@"), index)


def write_archive(path, blocks, signature, limit):
    count = 0
    with ExitStack() as stack:
        writer = TileWriter(stack, path)
        for markers, payloads in blocks:
            count += markers
            check_limit(count, limit)
            for payload in payloads:
                writer.write(payload)
        if count:
            writer.finish(signature, count)
    return count
