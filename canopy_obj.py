"""A single Wavefront canopy model with absolute placement in a TAK ZIP."""

from datetime import datetime, timezone
from io import StringIO
from itertools import chain
import json
import zipfile

import numpy as np
from pyproj import CRS

import canopy_mesh as mesh


MATERIAL = "newmtl canopy\nKd 1.0 1.0 1.0\nd 1.0\nmap_Kd canopy_texture.png\n"


def batches(blocks, limit):
    count = 0
    for markers, points in blocks:
        count += markers
        mesh.check_limit(count, limit)
        for start in range(0, markers, mesh.LIMIT):
            yield points[start : start + mesh.LIMIT]


def write_archive(path, blocks, signature, limit, radius, bbox):
    points = batches(blocks, limit)
    first = next(points, None)
    if first is None:
        return 0

    west, south, east, north = bbox
    lon, lat, height = (west + east) / 2, (south + north) / 2, float(first[:, 2].mean())
    origin = mesh.ecef(lon, lat, height)
    a, b = np.radians([lon, lat])
    east_axis = np.array([-np.sin(a), np.cos(a), 0.0])
    up = np.array([np.cos(b) * np.cos(a), np.cos(b) * np.sin(a), np.sin(b)])
    basis = np.column_stack((east_axis, np.cross(up, east_axis), up))
    frame = np.eye(4)
    frame[:3, :3], frame[:3, 3] = basis, origin

    lower, upper = np.full(3, np.inf), np.full(3, -np.inf)
    count = 0
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=False) as archive:
        with archive.open("canopy.obj", "w") as obj:
            size = obj.write(b"# DEM-2-TAK vegetation\nmtllib canopy.mtl\no Vegetation\nvt 0.5 0.5\nusemtl canopy\n")
            for chunk in chain((first,), points):
                center, (positions, _, _, _, indices) = mesh.geometry(chunk, radius)
                # Convert the batch's glTF offsets into the archive's local ENU frame.
                offsets = positions[:, [0, 2, 1]] * [1, -1, 1] + (center - origin)
                vertices = offsets @ basis
                lower, upper = np.minimum(lower, vertices.min(axis=0)), np.maximum(upper, vertices.max(axis=0))
                faces = indices.reshape(-1, 3).astype(np.int64) + 4 * count + 1
                text = StringIO()
                np.savetxt(text, vertices, fmt="v %.4f %.4f %.4f")
                np.savetxt(text, faces, fmt="f %d/1 %d/1 %d/1")
                payload = text.getvalue().encode("ascii")
                if size + len(payload) > zipfile.ZIP64_LIMIT:
                    raise ValueError("Vegetation OBJ exceeds the standard ZIP size limit. Build a smaller crop.")
                size += obj.write(payload)
                count += len(chunk)

        bounds = dict(zip(("minX", "minY", "minZ"), lower))
        bounds.update(zip(("maxX", "maxY", "maxZ"), upper))
        # The TAK ZIP comment maps local meters to world coordinates and keeps the
        # model at its absolute ellipsoidal heights when the terrain is loaded.
        placement = dict(
            schemaVersion=1,
            envelope=bounds,
            location=dict(longitude=lon, latitude=lat, altitude=height, altitudeRef="HAE", ce90=None, le90=None),
            altitudeMode="Absolute",
            projection=dict(srid=4978, wkt=CRS.from_epsg(4978).to_wkt("WKT1_GDAL")),
            localFrame=dict(matrix=frame.ravel().tolist()),
            displayResolution=dict(max=None, min=5.0),
            resolution=None,
            metadata=[],
            date=datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S UTC"),
        )
        archive.writestr("canopy.mtl", MATERIAL)
        archive.writestr("canopy_texture.png", mesh.green_texture())
        archive.writestr("canopy.json", mesh.encode_json(dict(dem2tak=signature, markers=count)))
        archive.comment = mesh.encode_json(placement)
    return count


def existing_archive(archive, signature):
    manifest = json.loads(archive.read("canopy.json"))
    members = ("canopy.obj", "canopy.mtl", "canopy_texture.png")
    if manifest["dem2tak"] == signature and all(archive.getinfo(name).file_size for name in members):
        return manifest["markers"]
    return None
