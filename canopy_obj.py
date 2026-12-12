"""Wavefront canopy meshes with absolute placement in TAK model ZIPs."""

from datetime import datetime, timezone
from io import StringIO
import json
import zipfile

import numpy as np
from pyproj import CRS

import canopy_mesh as mesh


MANIFEST = "canopy.json"
MATERIAL = "newmtl canopy\nKd 1.0 1.0 1.0\nd 1.0\nmap_Kd canopy_texture.png\n"


def chunks(blocks, limit):
    """Group nearby blocks while bounding each model's vertex count and extent."""
    count = size = 0
    parts = []
    for markers, points in blocks:
        count += markers
        mesh.check_limit(count, limit)
        center = mesh.ecef(*points[0])
        for start in range(0, markers, mesh.LIMIT):
            part = points[start : start + mesh.LIMIT]
            if parts and (size + len(part) > mesh.LIMIT or np.linalg.norm(center - anchor) > 2000):
                yield np.concatenate(parts)
                parts, size = [], 0
            if not parts:
                anchor = center
            parts.append(part)
            size += len(part)
    if parts:
        yield np.concatenate(parts)


def write_model(path, points, radius, wkt, date):
    lon, lat, height = points.mean(axis=0)
    center, (positions, _, _, _, indices) = mesh.geometry(points, radius)
    # OBJ vertices use local east, north and up. The row-major frame sends
    # those meter offsets to EPSG:4978 with a double-precision translation.
    a, b = np.radians([lon, lat])
    east = np.array([-np.sin(a), np.cos(a), 0.0])
    up = np.array([np.cos(b) * np.cos(a), np.cos(b) * np.sin(a), np.sin(b)])
    basis = np.column_stack((east, np.cross(up, east), up))
    vertices = (positions[:, [0, 2, 1]] * [1, -1, 1]) @ basis
    frame = np.eye(4)
    frame[:3, :3], frame[:3, 3] = basis, center

    obj = StringIO()
    obj.write("# DEM-2-TAK vegetation\nmtllib canopy.mtl\no Vegetation\n")
    np.savetxt(obj, vertices, fmt="v %.4f %.4f %.4f")
    obj.write("vt 0.5 0.5\nusemtl canopy\n")
    np.savetxt(obj, indices.reshape(-1, 3) + 1, fmt="f %d/1 %d/1 %d/1")

    # TAK's ZIP-comment georeferencer reads its schema from the outer ZIP.
    # The model must keep absolute ellipsoidal heights when terrain is loaded.
    bounds = dict(zip(("minX", "minY", "minZ"), vertices.min(axis=0)))
    bounds.update(zip(("maxX", "maxY", "maxZ"), vertices.max(axis=0)))
    placement = dict(
        schemaVersion=1,
        envelope=bounds,
        location=dict(longitude=lon, latitude=lat, altitude=height, altitudeRef="HAE", ce90=None, le90=None),
        altitudeMode="Absolute",
        projection=dict(srid=4978, wkt=wkt),
        localFrame=dict(matrix=frame.ravel().tolist()),
        displayResolution=dict(max=None, min=5.0),
        resolution=None,
        metadata=[],
        date=date,
    )
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        archive.writestr("canopy.obj", obj.getvalue())
        archive.writestr("canopy.mtl", MATERIAL)
        archive.writestr("canopy_texture.png", mesh.green_texture())
        archive.comment = mesh.encode_json(placement)


def write_models(folder, blocks, signature, limit, radius):
    folder.mkdir()
    wkt = CRS.from_epsg(4978).to_wkt("WKT1_GDAL")
    date = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S UTC")
    count = 0
    files = {}
    for i, points in enumerate(chunks(blocks, limit), 1):
        path = folder / f"canopy_{i:06d}.zip"
        write_model(path, points, radius, wkt, date)
        count += len(points)
        files[path.name] = path.stat().st_size
    if count:
        (folder / MANIFEST).write_bytes(mesh.encode_json(dict(dem2tak=signature, markers=count, files=files)))
    return count


def existing_models(folder, signature):
    manifest = json.loads((folder / MANIFEST).read_bytes())
    if manifest["dem2tak"] == signature and manifest["files"] and all(
        name == f"canopy_{i:06d}.zip" and (folder / name).stat().st_size == size
        for i, (name, size) in enumerate(manifest["files"].items(), 1)
    ):
        return manifest["markers"]
    return None
