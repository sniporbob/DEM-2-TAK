"""Convergence failure diagnostics, worker transport and checkpoint rollback."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import pickle
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from pyproj import Transformer
from pyproj.enums import TransformDirection

import dem_to_atak as batch
import terrain_core as core
from test_batch import create_dem, tile_rows
from test_numerics import plane_dem
from test_updates import LEFT


class InconsistentInverse:
    """Deliberately introduce a 0.09 m horizontal round-trip error."""
    definition = "test-only inconsistent inverse"

    def transform(self, x, y, z, direction=TransformDirection.FORWARD, errcheck=True):
        x, y, z = [np.asarray(v) for v in (x,y,z)]
        if direction == TransformDirection.INVERSE:
            return x+1e-6, y, z
        return x,y,z


def transported_failure():
    # The real multiprocessing boundary must preserve the custom exception.
    core.sample_hae(plane_dem(), InconsistentInverse(), np.array([-83.9955]), np.array([35.9955]))


class SamplingReportTests(unittest.TestCase):
    def failure(self):
        try:
            transported_failure()
        except core.SamplingConvergenceError as error:
            return error
        self.fail("Expected the 2 cm guard to reject the deliberately bad inverse")

    def test_numerical_failure_contains_bounded_replay_inputs_and_real_error(self):
        error = self.failure()
        self.assertIn("measured", str(error))
        details = json.loads(json.dumps(error.details))
        self.assertAlmostEqual(details["maximum_residual_m"], .0900663, places=5)
        self.assertEqual(details["passes"], 2)
        self.assertEqual(len(details["samples"]), 1)
        self.assertEqual(len(details["iterations"]), 2)
        self.assertEqual(details["samples"][0]["longitude"], -83.9955)
        self.assertAlmostEqual(details["samples"][0]["source_height_m"],120.002)

    def test_exception_survives_pickle_and_actual_spawned_worker(self):
        error = self.failure()
        rebuilt = pickle.loads(pickle.dumps(error))
        self.assertEqual(rebuilt.details, error.details)
        with batch.ProcessPoolExecutor(max_workers=1, mp_context=batch.multiprocessing.get_context("spawn")) as pool:
            with self.assertRaises(core.SamplingConvergenceError) as result:
                pool.submit(transported_failure).result(timeout=30)
        self.assertEqual(result.exception.details, error.details)

    def test_tile_source_context_and_report_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/"dem.tif"
            create_dem(source,LEFT,100)
            args=batch.parse_args([str(source),str(root/"terrain.sqlite"),"--vertical-crs","HAE"])
            batch.resolve_settings(args)
            sources=batch.catalog(source)
            index,cache=batch.SourceIndex(sources),batch.DatasetCache(1)
            z=16; span=180/(1<<z)
            x=int((-83.9997+180)/span); y=int((90-36.0005)/span)
            try:
                with patch.object(core,"sample_hae",side_effect=self.failure()):
                    with self.assertRaises(core.SamplingConvergenceError) as caught:
                        batch.assemble_tile(z,x,y,sources[0].bounds,index,{sources[0].crs.to_wkt(): None},cache,1)
            finally:
                cache.close(); index.close()
            report=batch.write_sampling_report(args,caught.exception)
            data=json.loads(report.read_text())
            self.assertEqual(data["details"]["context"]["source_path"],str(source))
            self.assertEqual(data["details"]["context"]["tile"],{"z":z,"x":x,"y":y})
            self.assertEqual(data["proj_version"],batch.proj_version_str)
            self.assertFalse(args.output.exists())

    def test_failure_rolls_back_to_checkpoint_then_resume_matches_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); source=root/"dem.tif"; create_dem(source,LEFT,100)
            argv=[str(source),str(root/"terrain.sqlite"),"--vertical-crs","HAE",
                  "--min-zoom","14","--max-zoom","16","--workers","1","--title","rollback test","--commit-every","2"]
            args=batch.parse_args(argv)
            original=core.sample_hae
            failure=self.failure()
            calls=0
            def fail_later(*a,**kw):
                nonlocal calls
                calls+=1
                if calls==4: raise failure
                return original(*a,**kw)
            with patch.object(core,"sample_hae",side_effect=fail_later), redirect_stdout(io.StringIO()):
                with self.assertRaises(core.SamplingConvergenceError) as caught:
                    batch.run(args)
            snapshot=batch.read_snapshot(args.output)
            self.assertGreater(snapshot["job"]["completed"],0)
            self.assertEqual(snapshot["job"]["completed"],caught.exception.details["checkpoint"]["completed"])
            with redirect_stdout(io.StringIO()):
                batch.run(batch.parse_args(argv+["--resume"]))
                reference=argv.copy(); reference[1]=str(root/"reference.sqlite")
                batch.run(batch.parse_args(reference))
            self.assertEqual(tile_rows(args.output),tile_rows(root/"reference.sqlite"))

    def test_cli_saves_report_and_returns_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            args=batch.parse_args([str(root/"inputs"),str(root/"terrain.sqlite")])
            messages=io.StringIO()
            with patch.object(batch,"parse_args",return_value=args),patch.object(batch,"run",side_effect=self.failure()),redirect_stderr(messages):
                self.assertEqual(batch.main(),1)
            reports=list(root.glob("*.sampling-error-*.json"))
            self.assertEqual(len(reports),1)
            self.assertIn(str(reports[0]),messages.getvalue())
            self.assertFalse(args.output.exists())

    def test_cli_prints_report_if_destination_cannot_be_written(self):
        args=batch.parse_args(["unused","unused.sqlite"])
        messages=io.StringIO()
        with patch.object(batch,"parse_args",return_value=args),patch.object(batch,"run",side_effect=self.failure()),patch.object(batch,"write_sampling_report",side_effect=OSError("read only")),redirect_stderr(messages):
            self.assertEqual(batch.main(),1)
        self.assertIn('"samples"',messages.getvalue())
        self.assertIn("Could not save sampling report",messages.getvalue())


if __name__ == "__main__":
    unittest.main()
