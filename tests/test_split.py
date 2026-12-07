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
import zipfile

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer

import canopy
import canopy_mesh as mesh
import dem_to_atak as batch
from test_batch import native_query

SCI = importlib.util.find_spec("scipy") is not None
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
        n = mesh.write_archive(self.arc, chunks, 0.54, "hash", 0)
        self.assertEqual(n, 16020)
        self.assertEqual(len(inspect(self.arc)), n)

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
        buckets = {}
        for i in (0, 1):
            path = self.root / str(i)
            rows[(rows["xyz"][:, 0] // 100) == i].tofile(path)
            buckets[i, 0] = path
        points = []
        for k in buckets:
            b, owned = canopy.neighbors(buckets, k, True)
            p, _, _ = canopy.select(b, owned, (89, -1, 100, 1), True, lambda xyz: np.zeros(len(xyz)), 28)
            points.extend(p[:, 0])
        self.assertEqual(sorted(points), [90, 99, 100])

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
                    [str(self.src), str(self.db), "--vertical-crs", "HAE", "--workers", "1", *opts]
                )
            )

    @unittest.skipUnless(SPLIT, "Optional split dependencies and PDAL required")
    def test_split_plan_resume_retry_and_protection(self):
        self.cloud()
        opts = ["--cloud", "split", "--max-zoom", "17"]
        self.run_job(*opts, "--plan")
        self.assertFalse(self.db.exists() or self.arc.exists())
        self.assertEqual(self.run_job(*opts, "--stop-after", "1")["state"], "paused")
        with self.assertRaisesRegex(ValueError, "canopy-limit"):
            self.run_job("--resume", "--canopy-limit", "1")
        self.assertFalse(self.arc.exists())
        with self.assertRaisesRegex(ValueError, "Frozen canopy"):
            self.run_job("--resume", "--canopy-radius", "0.4")
        self.assertEqual(self.run_job("--resume", "--pdal", "missing")["markers"], 3)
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
    def test_no_buildings_and_no_labels(self):
        self.cloud(roofs=False, labels=False)
        self.assertEqual(self.run_job("--cloud", "split")["markers"], 3)
        self.assertEqual(len(inspect(self.arc)), 3)
        self.db = self.root / "strict.sqlite"
        self.assertEqual(self.run_job("--cloud", "split", "--vegetation", "classified")["markers"], 0)
        self.assertFalse(self.db.with_suffix(".3tz").exists())
