"""Independent canopy decoding, inference and split-job integration."""

from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer

import canopy
import canopy_mesh as mesh
import canopy_obj
import dem_to_atak as batch
from test_batch import create_dem, native_query

SCI = importlib.util.find_spec("scipy") is not None
LAZ = SCI and importlib.util.find_spec("laspy") and importlib.util.find_spec("lazrs")
SPLIT = SCI and shutil.which("pdal") and importlib.util.find_spec("laspy")


def decode(blob):
    magic, version, n, fj, fb, bj, bb = struct.unpack_from("<4s6I", blob)
    assert (magic, version, n) == (b"b3dm", 1, len(blob)) and not n % 8
    ft = json.loads(blob[28 : 28 + fj])
    glb = blob[28 + fj + fb + bj + bb :]
    assert struct.unpack_from("<4sII", glb) == (b"glTF", 2, len(glb))
    js, tag = struct.unpack_from("<I4s", glb, 12)
    assert tag == b"JSON"
    doc = json.loads(glb[20 : 20 + js])
    data = glb[28 + js :]
    assert struct.unpack_from("<I4s", glb, 20 + js) == (len(data), b"BIN\0")

    def get(i):
        v = doc["bufferViews"][i]
        return data[v["byteOffset"] : v["byteOffset"] + v["byteLength"]]

    assert doc["materials"][0]["alphaMode"] == "OPAQUE"
    assert doc["materials"][0]["pbrMetallicRoughness"]["baseColorTexture"] == {"index": 0}
    assert doc["meshes"][0]["primitives"][0]["indices"] == 4
    pos = np.frombuffer(get(0), "<f4").astype(float).reshape(-1, 4, 3)
    ids = np.frombuffer(get(4), "<u2").reshape(-1, 4, 3)
    assert np.all(ids // 4 == np.arange(len(pos))[:, None, None])
    assert np.all(np.sort(ids % 4, axis=2) == [[0, 1, 2], [0, 1, 3], [0, 2, 3], [1, 2, 3]])
    tri = pos.reshape(-1, 3)[ids]
    normal = np.cross(tri[:, :, 1] - tri[:, :, 0], tri[:, :, 2] - tri[:, :, 0])
    mid = pos.mean(axis=1)
    assert np.all(np.sum(normal * (tri[:, :, 0] - mid[:, None, :]), axis=-1) > 0)
    return mid[:, [0, 2, 1]] * [1, -1, 1] + ft["RTC_CENTER"], get(doc["images"][0]["bufferView"])


def inspect(path):
    with zipfile.ZipFile(path) as arc:
        assert arc.testzip() is None
        infos = arc.infolist()
        assert infos[-1].filename == "@3dtilesIndex1@"
        entries = sorted(
            (*struct.unpack("<QQ", hashlib.md5(i.filename.encode()).digest()), i.header_offset)
            for i in infos[:-1]
        )
        assert list(struct.iter_unpack("<QQQ", arc.read(infos[-1]))) == entries

        def models(node):
            if "content" in node:
                yield node["content"]["uri"]
            for child in node.get("children", []):
                yield from models(child)

        js = json.loads(arc.read("tileset.json"))
        names = list(models(js["root"]))
        assert sorted(names) == sorted(i.filename for i in infos if i.filename.endswith(".b3dm"))
        pts = np.concatenate([decode(arc.read(name))[0] for name in names])
        assert len(pts) == js["extras"]["markers"]
        return pts


class SplitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "test.sqlite"
        self.arc = self.db.with_suffix(".3tz")

    def test_mesh_center_color_and_index_limit(self):
        p = np.array([[-83.91975, 35.95844, 244.0], [-83.91976, 35.95844, 245.0]])
        centers, png = decode(mesh.model(p, 0.54)[0])
        expected = np.column_stack(Transformer.from_crs(4979, 4978, always_xy=True).transform(*p.T))
        np.testing.assert_allclose(centers, expected, atol=1e-5, rtol=0)
        (self.root / "texture.png").write_bytes(png)
        color = gdal.Open(str(self.root / "texture.png")).ReadAsArray()
        self.assertTrue(np.all(color == np.array([83, 164, 82, 255])[:, None, None]))
        chunks = [np.tile(p, (8001, 1))] + [p] * 9
        blocks = ((len(chunk), mesh.models(chunk, 0.54)) for chunk in chunks)
        n = mesh.write_archive(self.arc, blocks, "hash", 0)
        self.assertEqual(n, 16020)
        self.assertEqual(len(inspect(self.arc)), n)

    def test_obj_archive_keeps_all_batches_above_16_bit_index_range(self):
        points = np.tile([[-83.91975, 35.95844, 244.0]], (mesh.LIMIT + 385, 1))
        last = np.array([[-83.88, 35.96, 260.0]])
        path = self.root / "vegetation.zip"
        blocks = [(len(points), points), (1, last)]
        count = canopy_obj.write_archive(path, blocks, "hash", 0, .54, (-83.93, 35.95, -83.87, 36.0))
        self.assertEqual(count, len(points) + 1)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual([name for name in archive.namelist() if name.endswith(".obj")], ["canopy.obj"])
            frame = np.array(json.loads(archive.comment)["localFrame"]["matrix"]).reshape(4, 4)
            lines = archive.read("canopy.obj").splitlines()
        vertices = [line for line in lines if line.startswith(b"v ")]
        faces = [line for line in lines if line.startswith(b"f ")]
        self.assertEqual(len(vertices), 4 * count)
        self.assertEqual(len(faces), 4 * count)
        indices = {int(token.split(b"/")[0]) for line in faces[-4:] for token in line.split()[1:]}
        self.assertEqual(indices, set(range(4 * count - 3, 4 * count + 1)))
        center = np.array([line.split()[1:] for line in vertices[-4:]], dtype=float).mean(axis=0)
        np.testing.assert_allclose(
            center @ frame[:3, :3].T + frame[:3, 3], mesh.ecef(*last[0]), atol=.0001, rtol=0
        )

    @unittest.skipUnless(SCI, "SciPy required")
    def test_inference_halo_ceiling_and_labels(self):
        rows = np.zeros(7, dtype=canopy.RECORD)
        rows["xyz"] = [
            [99, 0, 8],
            [100, 0, 9],
            [101, 0, 8],
            [99, 0, 31],
            [94, 0, 8],
            [94, 0, 8],
            [90, 0, 40],
        ]
        rows["llh"] = rows["xyz"]
        rows["cls"] = [1, 1, 1, 1, 1, 6, 5]
        rows["multi"] = True
        for i in (0, 1):
            path = canopy.bucket_path(self.root, (i, 0))
            rows[(rows["xyz"][:, 0] // 100) == i].tofile(path)
        points = []
        for i in (0, 1):
            b, owned = canopy.neighbors(self.root, (i, 0), True)
            p, _, _ = canopy.select(b, owned, (89, -1, 100, 1), True, lambda xyz: np.zeros(len(xyz)), 28)
            points.extend(p[:, 0])
        self.assertEqual(sorted(points), [90, 99, 100])

    @unittest.skipUnless(LAZ, "SciPy and laspy[lazrs] required")
    def test_parallel_canopy_matches_serial_and_cleans_up_on_limit(self):
        import laspy

        bbox = (-83.84, 35.93, -83.81, 35.96)
        tr = Transformer.from_crs(4326, 32617, always_xy=True)
        x, y = tr.transform(-83.825, 35.945)
        x = int(x // canopy.BLOCK * canopy.BLOCK)
        ground = self.root / "ground.tif"
        create_dem(ground, bbox, 100, 32617)
        sources = []
        files = {}
        for i, classes in enumerate(([1, 1, 1, 5], [3, 4, 5, 5])):
            raster = self.root / f"roofs{i}.tif"
            create_dem(raster, bbox, 120, 32617)
            sources.append(batch.inspect_source(raster))
            raw = raster.with_suffix(".laz")
            las = laspy.create(point_format=6, file_version="1.4")
            las.x = x + np.array([-1.0, 0.1, 0.6, 101.0])
            las.y = np.full(4, y + i)
            las.z = np.full(4, 110.0)
            las.classification = np.array(classes, dtype="u1")
            las.number_of_returns = np.full(4, 2, dtype="u1")
            las.return_number = np.ones(4, dtype="u1")
            las.write(raw)
            stat = raw.stat()
            files[str(raster)] = dict(
                path=str(raw), size=stat.st_size, mtime=stat.st_mtime_ns, z_scale=1.0,
                classes={str(k): classes.count(k) for k in set(classes)}, infer=i == 0,
            )
        sources.append(batch.inspect_source(ground))
        args = batch.parse_args(
            [str(ground), str(self.db), "--vertical-crs", "HAE", "--height-units", "meters", "--workers", "1",
             "--grids-dir", str(self.root / "grids")]
        )
        batch.resolve_settings(args)
        config, operations = batch.make_config(sources, bbox, "crop", args)
        config["split"] = dict(files=files, radius=0.54, max_height=None, vegetation="auto")

        with redirect_stdout(io.StringIO()):
            self.assertEqual(batch.export_canopy(args, config, sources, operations), 8)
            serial = self.arc.read_bytes()
            self.arc.unlink()
            args.workers = 2
            args.canopy_limit = 1
            with self.assertRaisesRegex(ValueError, "canopy-limit"):
                batch.export_canopy(args, config, sources, operations)
            self.assertFalse(self.arc.exists())
            args.canopy_limit = 0
            self.assertEqual(batch.export_canopy(args, config, sources, operations), 8)
        self.assertEqual(self.arc.read_bytes(), serial)
        self.assertEqual(len(inspect(self.arc)), 8)

    def cloud(self, roofs=True, labels=True):
        import laspy

        f = laspy.create(point_format=6, file_version="1.4")
        f.header.add_crs(CRS(32617))
        pts = [(x, y, 100, 2) for x in range(30) for y in range(30)]
        if roofs:
            pts += [(x, y, 120, 6) for x in range(12, 22) for y in range(12, 22)]
        if labels:
            pts += [(6, 6, 118, 3), (6, 6, 118.1, 4), (6, 6, 119, 5)]
        pts += [(8, 8, 110, 1), (8.2, 8, 110, 1), (8.4, 8, 110, 1), (5, 5, 123, 5)]
        x, y, z, cls = np.array(pts).T
        f.x = x + 245000
        f.y = y + 3980000
        f.z = z
        f.classification = cls.astype("u1")
        f.number_of_returns = np.full(len(pts), 2, dtype="u1")
        f.return_number = np.ones(len(pts), dtype="u1")
        f.withheld[-1] = 1
        self.src = self.root / "test.laz"
        f.write(self.src)

    def run_job(self, *opts):
        with redirect_stdout(io.StringIO()):
            return batch.run(
                batch.parse_args(
                    [str(self.src), str(self.db), "--vertical-crs", "HAE", "--height-units", "meters", "--workers", "1", *opts]
                )
            )

    @unittest.skipUnless(SCI, "SciPy required")
    def test_both_stream_batches_across_index_boundary(self):
        n = mesh.LIMIT + 1
        rows = np.zeros(n, dtype=canopy.RECORD)
        rows["cls"] = 5
        rows["llh"] = [-83.92, 35.96, 100.]
        rows["llh"][-1, 2] = 120.
        config = dict(bbox=(-84, 35, -83, 36), height_units="meters",
                      split=dict(radius=.54, max_height=None))
        proc = canopy.Processor(config, None, None, None)
        pending = {"3tz": self.arc, "obj": canopy.companion(self.db, "obj")}
        with patch.object(canopy, "neighbors", return_value=(rows, n)), \
                patch.object(mesh, "geometry", wraps=mesh.geometry) as geometry:
            count, _, _, batches = proc.build_block(self.root, (0, 0), False, "both")
            self.assertEqual(geometry.call_count, 2)
        self.assertEqual(count, n)
        self.assertEqual(len(batches), 2)

        def stream():
            yield count, batches
            # Each writer must have consumed the first block before the next is requested.
            self.assertTrue(all(p.exists() for p in pending.values()))
            yield 1, batches[-1:]

        self.assertEqual(canopy.write_companions(self.root, pending, stream(), config, 0), (n + 1, {}))
        self.assertEqual(len(inspect(self.arc)), n + 1)
        with zipfile.ZipFile(pending["obj"]) as archive:
            self.assertEqual(json.loads(archive.read("canopy.json"))["markers"], n + 1)
            self.assertEqual(json.loads(archive.comment)["location"]["altitude"], 100.)
            faces = archive.read("canopy.obj").splitlines()[-4:]
            indices = {int(token.split(b"/")[0]) for line in faces for token in line.split()[1:]}
            self.assertEqual(indices, set(range(4 * n + 1, 4 * n + 5)))

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_both_one_selection_and_geometry_pass_matches_individual_exports(self):
        self.cloud()
        opts = ("--cloud", "split", "--canopy-format", "both", "--max-zoom", "16")
        obj = canopy.companion(self.db, "obj")
        with patch.object(canopy, "partition", wraps=canopy.partition) as read, \
                patch.object(canopy, "select", wraps=canopy.select) as select, \
                patch.object(mesh, "geometry", wraps=mesh.geometry) as geometry:
            self.assertEqual(self.run_job(*opts)["markers"], 3)
            self.assertEqual((read.call_count, select.call_count, geometry.call_count), (1, 1, 1))
        db_bytes = self.db.read_bytes()
        original = self.arc.read_bytes()
        centers = inspect(self.arc)
        with zipfile.ZipFile(obj) as archive:
            self.assertIsNone(archive.testzip())
            contents = {name: archive.read(name) for name in archive.namelist()}
            frame = np.reshape(json.loads(archive.comment)["localFrame"]["matrix"], (4, 4))
            vertices = np.array([line.split()[1:] for line in contents["canopy.obj"].splitlines()
                                 if line.startswith(b"v ")], dtype=float)
            world = vertices.reshape(-1, 4, 3).mean(axis=1) @ frame[:3, :3].T + frame[:3, 3]
            np.testing.assert_allclose(world, centers, rtol=0, atol=.0001)

        with patch.object(batch, "canopy_processors", side_effect=AssertionError("repeated work")):
            self.assertEqual(self.run_job("--resume")["markers"], 3)
        self.arc.unlink()
        with patch.object(canopy_obj, "ObjWriter", side_effect=AssertionError("already done")):
            self.assertEqual(self.run_job("--resume")["markers"], 3)
        self.assertEqual(self.arc.read_bytes(), original)
        obj.unlink()
        with patch.object(mesh, "encode_model", side_effect=AssertionError("already done")):
            self.assertEqual(self.run_job("--resume")["markers"], 3)
        with zipfile.ZipFile(obj) as archive:
            self.assertEqual(contents, {name: archive.read(name) for name in archive.namelist()})
        self.assertEqual(self.db.read_bytes(), db_bytes)

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_both_paused_plan_collisions_and_shared_limit(self):
        self.cloud()
        opts = ("--cloud", "split", "--canopy-format", "both", "--max-zoom", "16")
        obj = canopy.companion(self.db, "obj")
        for dest in (obj, self.arc):
            dest.write_bytes(b"unrelated")
            for extra in [(), ("--plan",)]:
                with self.assertRaisesRegex(ValueError, "Companion already exists"):
                    self.run_job(*opts, *extra)
            self.assertFalse(self.db.exists())
            self.assertEqual(dest.read_bytes(), b"unrelated")
            dest.unlink()
        self.assertEqual(self.run_job(*opts, "--plan")["state"], "plan")
        self.assertFalse(any(p.exists() for p in (self.arc, self.db, obj)))
        self.assertEqual(self.run_job(*opts, "--stop-after", "1")["state"], "paused")
        obj.write_bytes(b"unrelated")
        for extra in [(), ("--plan",)]:
            with self.assertRaisesRegex(ValueError, "incomplete canopy output"):
                self.run_job("--resume", *extra)
        obj.unlink()
        with self.assertRaisesRegex(ValueError, "canopy-limit"):
            self.run_job("--resume", "--canopy-limit", "2")
        self.assertFalse(obj.exists() or self.arc.exists())
        before = self.db.read_bytes()
        result = self.run_job("--resume", "--workers", "2", "--canopy-limit", "3")
        self.assertEqual(result["markers"], 3)
        self.assertTrue(obj.exists() and self.arc.exists())
        self.assertEqual(before, self.db.read_bytes())

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_both_obj_size_failure_keeps_3tz_and_retries_only_obj(self):
        self.cloud()
        obj = canopy.companion(self.db, "obj")
        # Shrink only the OBJ byte budget. Force multiple batches to exercise continuing 3TZ.
        with patch.object(canopy_obj, "zipfile", wraps=zipfile) as objzip, patch.object(mesh, "LIMIT", 1):
            objzip.ZIP_DEFLATED = zipfile.ZIP_DEFLATED
            objzip.ZIP64_LIMIT = 128
            with self.assertRaisesRegex(ValueError, "standard ZIP size limit"):
                self.run_job("--cloud", "split", "--canopy-format", "both", "--max-zoom", "16")
        self.assertEqual(len(inspect(self.arc)), 3)
        self.assertFalse(obj.exists())
        before = self.arc.read_bytes(), self.db.read_bytes()
        with patch.object(mesh, "TileWriter", side_effect=AssertionError("already done")):
            self.assertEqual(self.run_job("--resume", "--plan")["state"], "plan")
            self.assertFalse(obj.exists())
            self.assertEqual(self.run_job("--resume")["markers"], 3)
        self.assertEqual(before, (self.arc.read_bytes(), self.db.read_bytes()))
        with zipfile.ZipFile(obj) as archive:
            self.assertEqual(json.loads(archive.read("canopy.json"))["markers"], 3)

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_both_3tz_finalization_failure_keeps_obj(self):
        self.cloud()
        obj = canopy.companion(self.db, "obj")
        with patch.object(mesh.TileWriter, "finish", side_effect=OSError("simulated index failure")):
            with self.assertRaisesRegex(ValueError, "index failure"):
                self.run_job("--cloud", "split", "--canopy-format", "both", "--max-zoom", "16")
        self.assertFalse(self.arc.exists())
        before = obj.read_bytes()
        self.assertEqual(self.run_job("--resume")["markers"], 3)
        self.assertEqual(obj.read_bytes(), before)
        self.assertEqual(len(inspect(self.arc)), 3)

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_both_empty_creates_only_terrain(self):
        self.cloud(labels=False)
        result = self.run_job("--cloud", "split", "--canopy-format", "both",
                              "--vegetation", "classified", "--max-zoom", "16")
        self.assertEqual(result["markers"], 0)
        self.assertTrue(self.db.exists())
        self.assertFalse(self.arc.exists() or canopy.companion(self.db, "obj").exists())

    @unittest.skipUnless(SPLIT, "Split dependencies required")
    def test_existing_single_format_job_can_add_both_without_changing_signature(self):
        self.cloud()
        self.run_job("--cloud", "split", "--max-zoom", "16")
        original = self.db.read_bytes(), self.arc.read_bytes()
        obj = canopy.companion(self.db, "obj")
        self.assertFalse(obj.exists())
        with patch.object(mesh, "TileWriter", side_effect=AssertionError("3TZ already exists")):
            self.assertEqual(self.run_job("--resume", "--canopy-format", "both")["markers"], 3)
        self.assertEqual(original, (self.db.read_bytes(), self.arc.read_bytes()))
        with zipfile.ZipFile(self.arc) as tiles, zipfile.ZipFile(obj) as model:
            self.assertEqual(json.loads(tiles.read("tileset.json"))["extras"],
                             json.loads(model.read("canopy.json")))

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_split_plan_resume_retry_and_protection(self):
        self.cloud()
        opts = ["--cloud", "split", "--max-zoom", "17"]
        self.run_job(*opts, "--plan")
        self.assertFalse(self.db.exists() or self.arc.exists())
        self.assertEqual(self.run_job(*opts, "--stop-after", "1")["state"], "paused")
        with self.assertRaisesRegex(ValueError, "canopy-limit"):
            self.run_job("--resume", "--canopy-limit", "1", "--workers", "2")
        self.assertFalse(self.arc.exists())
        with self.assertRaisesRegex(ValueError, "Frozen canopy"):
            self.run_job("--resume", "--canopy-radius", "0.4")
        self.assertEqual(self.run_job("--resume", "--pdal", "missing", "--workers", "2")["markers"], 3)
        self.assertEqual(len(inspect(self.arc)), 3)
        self.assertEqual(self.run_job("--resume")["markers"], 3)
        tr = Transformer.from_crs(32617, 4326, always_xy=True)
        for offset, expected in [(6, 100), (16, 120)]:
            self.assertAlmostEqual(
                native_query(self.db, *tr.transform(245000 + offset, 3980000 + offset), 17), expected
            )
        with self.assertRaisesRegex(ValueError, "rebuild"):
            self.run_job("--update")
        self.arc.write_bytes(b"unrelated")
        with self.assertRaisesRegex(ValueError, "unrelated"):
            self.run_job("--resume")
        self.assertEqual(self.arc.read_bytes(), b"unrelated")

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_obj_split_resume_and_absolute_georeferencing(self):
        self.cloud()
        path = self.db.with_name("test_vegetation_obj.zip")
        opts = ("--cloud", "split", "--canopy-format", "obj", "--max-zoom", "17")
        self.assertEqual(self.run_job(*opts, "--stop-after", "1")["state"], "paused")
        with self.assertRaisesRegex(ValueError, "canopy-limit"):
            self.run_job("--resume", "--canopy-limit", "1")
        self.assertFalse(path.exists() or self.arc.exists())

        self.assertEqual(self.run_job("--resume", "--workers", "2")["markers"], 3)
        self.assertFalse(self.arc.exists())
        self.assertEqual(self.run_job("--resume")["markers"], 3)
        with zipfile.ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(json.loads(archive.read("canopy.json"))["markers"], 3)
            placement = json.loads(archive.comment)
            self.assertEqual(placement["altitudeMode"], "Absolute")
            self.assertEqual(placement["location"]["altitudeRef"], "HAE")
            self.assertEqual(placement["projection"]["srid"], 4978)
            self.assertEqual(archive.read("canopy_texture.png"), mesh.green_texture())
            self.assertIn(b"map_Kd canopy_texture.png", archive.read("canopy.mtl"))
            lines = archive.read("canopy.obj").decode().splitlines()
        vertices = np.array([line.split()[1:] for line in lines if line.startswith("v ")], dtype=float)
        self.assertEqual(vertices.shape, (12, 3))
        faces = np.array([[int(token.split("/")[0]) - 1 for token in line.split()[1:]]
                          for line in lines if line.startswith("f ")])
        self.assertEqual(faces.shape, (12, 3))
        triangles = vertices[faces].reshape(3, 4, 3, 3)
        centers = vertices.reshape(3, 4, 3).mean(axis=1)
        normals = np.cross(triangles[:, :, 1] - triangles[:, :, 0], triangles[:, :, 2] - triangles[:, :, 0])
        self.assertTrue(np.all(np.sum(normals * (triangles[:, :, 0] - centers[:, None, :]), axis=-1) > 0))

        original = self.db.read_bytes()
        self.assertEqual(self.run_job("--resume", "--canopy-format", "3tz")["markers"], 3)
        self.assertEqual(self.db.read_bytes(), original)
        frame = np.reshape(placement["localFrame"]["matrix"], (4, 4))
        ecef = centers @ frame[:3, :3].T + frame[:3, 3]
        np.testing.assert_allclose(ecef, inspect(self.arc), atol=.0001, rtol=0)
        path.write_bytes(b"unrelated")
        with self.assertRaisesRegex(ValueError, "incomplete canopy output"):
            self.run_job("--resume")

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_split_lidar_ground_and_dem_gaps(self):
        import laspy

        self.cloud(labels=False)
        raw = self.src
        las = laspy.read(raw)
        # Leave a gap inside the LAZ footprint, wider than ground interpolation.
        gap = (las.classification == 2) & (las.x > 245020) & (las.y < 3980011)
        las.withheld[gap] = 1
        las.write(raw)
        tr = Transformer.from_crs(32617, 4326, always_xy=True)
        west, south = tr.transform(244980, 3979980)
        east, north = tr.transform(245365, 3980065)
        tiff = self.root / "fallback.tif"
        create_dem(tiff, (west, south, east, north), 109.5, 32617)
        self.src = self.root / "inputs.txt"
        self.src.write_text(tiff.name + "\n" + raw.name + "\n")
        opts = ["--cloud", "split", "--min-zoom", "17", "--max-zoom", "17", "--workers", "2"]
        # The three class 1 returns are high enough only above lidar ground.
        self.assertEqual(self.run_job(*opts)["markers"], 3)
        for x, y, elevation in [(6, 6, 100), (16, 16, 120), (26, 6, 109.5), (45, 45, 109.5)]:
            self.assertAlmostEqual(native_query(self.db, *tr.transform(245000+x, 3980000+y), 17), elevation)

        # A cloud without usable class 2 still contributes roofs above the TIFF.
        las.withheld[las.classification == 2] = 1
        las.write(raw)
        self.db = self.root / "dem_ground.sqlite"
        self.assertEqual(self.run_job(*opts)["markers"], 0)
        for offset, elevation in [(6, 109.5), (16, 120)]:
            self.assertAlmostEqual(
                native_query(self.db, *tr.transform(245000+offset, 3980000+offset), 17), elevation
            )

        # A crop entirely in the TIFF can still produce terrain from the mixed list.
        self.db = self.root / "dem_crop.sqlite"
        crop = (*tr.transform(245250, 3980000), *tr.transform(245280, 3980030))
        self.assertEqual(self.run_job("--cloud", "split", "--min-zoom", "16",
                                      "--bbox", *map(str, crop))["markers"], 0)
        self.assertAlmostEqual(native_query(self.db, *tr.transform(245265, 3980015), 16), 109.5)
        self.assertFalse(self.db.with_suffix(".3tz").exists())

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_all_withheld_cloud_falls_back_to_tiff_in_every_mode(self):
        import laspy

        self.cloud()
        las = laspy.read(self.src)
        las.withheld = np.ones(len(las.points), dtype="u1")
        las.write(self.src)
        lon, lat = Transformer.from_crs(32617, 4326, always_xy=True).transform(245015, 3980015)
        tiff = self.root / "base.tif"
        create_dem(tiff, (lon-.001, lat-.001, lon+.001, lat+.001), 85, 32617)
        self.src = self.root
        for mode in ("ground", "surface", "split"):
            with self.subTest(mode=mode):
                self.db = self.root / f"{mode}.sqlite"
                self.run_job("--cloud", mode, "--min-zoom", "16")
                self.assertAlmostEqual(native_query(self.db, lon, lat, 16), 85)
                self.assertFalse(self.db.with_suffix(".3tz").exists())

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_roof_inference_survives_resume_and_preserves_nearby_tree(self):
        import laspy

        points = [(x, y, 100, 2, 1) for x in range(36) for y in range(30)]
        points += [
            (x, y, 106 - .36*abs(x - 12), 1, 1 if 7 < y < 19 else 2)
            for x in np.arange(6, 18.5, .5) for y in np.arange(7, 19.5, .5)
        ]
        rng = np.random.default_rng(12)
        tree = rng.uniform(-1.6, 1.6, (160, 3)) + [26, 13, 106]
        points += [(x, y, z, 1, 2) for x, y, z in tree]
        points += [(26, 13, 109, 5, 1)]
        x, y, z, classification, returns = np.array(points).T
        cloud = laspy.create(point_format=6, file_version="1.4")
        cloud.header.add_crs(CRS(32617))
        cloud.x, cloud.y, cloud.z = x + 245000, y + 3980000, z
        cloud.classification = classification.astype("u1")
        cloud.number_of_returns = returns.astype("u1")
        cloud.return_number = np.ones(len(points), dtype="u1")
        self.src = self.root / "unclassified.laz"
        cloud.write(self.src)
        original = self.src.read_bytes()

        opts = ("--cloud", "split", "--vegetation", "infer", "--min-zoom", "16", "--max-zoom", "17")
        tr = Transformer.from_crs(32617, 4326, always_xy=True)
        lon, lat = tr.transform(245012, 3980013)
        self.run_job(*opts)
        self.assertAlmostEqual(native_query(self.db, lon, lat, 17), 100)
        with self.assertRaisesRegex(ValueError, "Frozen canopy"):
            self.run_job("--resume", "--infer-roofs")

        self.db = self.root / "with_roofs.sqlite"
        self.assertEqual(self.run_job(*opts, "--infer-roofs", "--stop-after", "1")["state"], "paused")
        self.assertGreater(self.run_job("--resume", "--workers", "2")["markers"], 100)
        self.assertGreater(native_query(self.db, lon, lat, 17), 105)
        markers = inspect(self.db.with_suffix(".3tz"))
        ex, _, _ = Transformer.from_crs(4978, 32617, always_xy=True).transform(*markers.T)
        self.assertTrue(np.all(ex > 245023))
        self.assertEqual(self.src.read_bytes(), original)

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_no_buildings_and_no_labels(self):
        self.cloud(roofs=False, labels=False)
        self.assertEqual(self.run_job("--cloud", "split")["markers"], 3)
        self.assertEqual(len(inspect(self.arc)), 3)
        self.db = self.root / "strict.sqlite"
        self.assertEqual(self.run_job("--cloud", "split", "--vegetation", "classified")["markers"], 0)
        self.assertFalse(self.db.with_suffix(".3tz").exists())
