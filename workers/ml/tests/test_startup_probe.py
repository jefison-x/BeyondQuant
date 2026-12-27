"""Run with unittest in the ML image, without network access or business volumes."""

import importlib.util
import sys
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("lightgbm") and importlib.util.find_spec("worker"),
                     "requires the isolated ML worker image")
class StartupProbeTests(unittest.TestCase):
    def test_cli_probe_exercises_learners_without_opening_training_store(self):
        import worker

        with patch.object(sys, "argv", ["worker.py", "--probe"]), \
                patch.object(worker.MLTrainingRunStore, "from_env", side_effect=AssertionError):
            self.assertEqual(worker.main(), 0)

    def test_bad_runtime_blocks_worker_before_store_access(self):
        import worker

        with patch.object(sys, "argv", ["worker.py"]), \
                patch.object(worker, "READY_PATH"), \
                patch("startup_probe.RUNTIME_LOCK", "unexpected"), \
                patch.object(worker.MLTrainingRunStore, "from_env", side_effect=AssertionError):
            with self.assertRaisesRegex(RuntimeError, "runtime lock mismatch"):
                worker.main()

    def test_invalid_output_fails_qualification(self):
        import worker

        with patch.object(worker.LightGBMPredictor, "predict", return_value=[float("nan")] * 3):
            with self.assertRaisesRegex(RuntimeError, "prediction probe failed"):
                worker.probe()
