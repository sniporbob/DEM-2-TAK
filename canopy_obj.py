"""A single Wavefront canopy model with absolute placement in a TAK ZIP."""

from datetime import datetime, timezone
from io import StringIO
from contextlib import ExitStack
import json
import zipfile

import numpy as np
from pyproj import CRS

import canopy_mesh as mesh


MATERIAL = "newmtl canopy\nKd 1.0 1.0 1.0\nd 1.0\nmap_Kd canopy_texture.png\n"


class ObjWriter:
    """One local frame per model, anchored at the first batch's mean height."""

    def __init__(self, stack, path, bbox):
        self.archive = stack.enter_context(zipfile.ZipFile(
            path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=False))
        self.obj = stack.enter_context(self.archive.open("canopy.obj", "w"))
        self.size = self.obj.write(b"# DEM-2-TAK vegetation\nmtllib canopy.mtl\no Vegetation\nvt 0.5 0.5\nusemtl canopy\n")
        west, south, east, north = bbox
        self.lon, self.lat = (west + east) / 2, (south + north) / 2
        a, b = np.radians([self.lon, self.lat])
        east_axis = np.array([-np.sin(a), np.cos(a), 0.0])
        up = np.array([np.cos(b) * np.cos(a), np.cos(b) * np.sin(a), np.sin(b)])
        self.basis = np.column_stack((east_axis, np.cross(up, east_axis), up))
        self.lower, self.upper = np.full(3, np.inf), np.full(3, -np.inf)
        self.count = 0

    def write(self, payload):
        height, center, positions, indices = payload
        if not self.count:
            self.height = height
            self.origin = mesh.ecef(self.lon, self.lat, height)
        # Convert the batch's glTF offsets into the archive's local ENU frame.
        offsets = positions[:, [0, 2, 1]] * [1, -1, 1] + (center - self.origin)
        vertices = offsets @ self.basis
        self.lower = np.minimum(self.lower, vertices.min(axis=0))
        self.upper = np.maximum(self.upper, vertices.max(axis=0))
        faces = indices.reshape(-1, 3).astype(np.int64) + 4 * self.count + 1
        text = StringIO()
        np.savetxt(text, vertices, fmt="v %.4f %.4f %.4f")
        np.savetxt(text, faces, fmt="f %d/1 %d/1 %d/1")
        data = text.getvalue().encode("ascii")
        if self.size + len(data) > zipfile.ZIP64_LIMIT:
            raise ValueError("Vegetation OBJ exceeds the standard ZIP size limit. Build a smaller crop.")
        self.size += self.obj.write(data)
        self.count += len(positions) // 4

    def finish(self, signature, count):
        if count != self.count:
            raise ValueError("Vegetation OBJ marker count mismatch")
        self.obj.close()
        frame = np.eye(4)
        frame[:3, :3], frame[:3, 3] = self.basis, self.origin
        bounds = dict(zip(("minX", "minY", "minZ"), self.lower))
        bounds.update(zip(("maxX", "maxY", "maxZ"), self.upper))
        # The TAK ZIP comment maps local meters to world coordinates and keeps the
        # model at its absolute ellipsoidal heights when the terrain is loaded.
        placement = dict(
            schemaVersion=1,
            envelope=bounds,
            location=dict(longitude=self.lon, latitude=self.lat, altitude=self.height, altitudeRef="HAE", ce90=None, le90=None),
            altitudeMode="Absolute",
            projection=dict(srid=4978, wkt=CRS.from_epsg(4978).to_wkt("WKT1_GDAL")),
            localFrame=dict(matrix=frame.ravel().tolist()),
            displayResolution=dict(max=None, min=5.0),
            resolution=None,
            metadata=[],
            date=datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S UTC"),
        )
        self.archive.writestr("canopy.mtl", MATERIAL)
        self.archive.writestr("canopy_texture.png", mesh.green_texture())
        self.archive.writestr("canopy.json", mesh.encode_json(dict(dem2tak=signature, markers=count)))
        self.archive.comment = mesh.encode_json(placement)


def write_archive(path, blocks, signature, limit, radius, bbox):
    count = 0
    with ExitStack() as stack:
        writer = None
        for markers, points in blocks:
            count += markers
            mesh.check_limit(count, limit)
            for start in range(0, markers, mesh.LIMIT):
                if writer is None:
                    writer = ObjWriter(stack, path, bbox)
                chunk = points[start : start + mesh.LIMIT]
                center, arrays = mesh.geometry(chunk, radius)
                writer.write((float(chunk[:, 2].mean()), center, arrays[0], arrays[4]))
        if writer:
            writer.finish(signature, count)
    return count


def existing_archive(archive, signature):
    manifest = json.loads(archive.read("canopy.json"))
    members = ("canopy.obj", "canopy.mtl", "canopy_texture.png")
    if manifest["dem2tak"] == signature and all(archive.getinfo(name).file_size for name in members):
        return manifest["markers"]
    return None
