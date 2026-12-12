import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jrmshare import batch_eta, execution_log, execution_progress


class ExecutionTests(unittest.TestCase):
    def test_progress_uses_phase_eta_and_comparable_history(self):
        progress = execution_progress.Progress(
            [{"elapsed": 50, "duration": 10}, {"elapsed": 120, "duration": 20}], 20)
        progress.observe("LTX 1/4 scan: 25% |###| 4/16 [00:01<00:09, 4.0it/s]")
        first = progress.snapshot(20)
        self.assertEqual(first["phase"], "LTX scan")
        self.assertEqual(first["eta"], 9)
        self.assertEqual(first["gpu_eta"], 90)
        progress.observe("LTX 2/4 restoration:")
        next_stage = progress.snapshot(24)
        self.assertEqual(next_stage["stage"], 2)
        self.assertNotIn("percent", next_stage)
        self.assertNotIn("gpu_eta", execution_progress.Progress([], None).snapshot(1))

    def test_log_cursor_keeps_streams_and_redacts(self):
        attempt = "e" * 32
        with tempfile.TemporaryDirectory() as tmp, patch.object(execution_log, "WORK", Path(tmp)):
            (Path(tmp) / ".execution-logs").mkdir()
            log = execution_log.Log(attempt)
            log.write("stdout", "step 1", True)
            log.write("stdout", "step 2", True)
            log.flush_progress()
            first = execution_log.read(attempt, 0)
            log.write("stderr", "\033[31merror\033[0m token=abc123 /home/operator/file")
            log.close()
            second = execution_log.read(attempt, first["cursor"])
            self.assertEqual([r["text"] for r in first["entries"]], ["step 2"])
            self.assertEqual([r["stream"] for r in second["entries"]], ["stderr"])
            self.assertEqual(second["entries"][0]["text"], "error token=[redacted] [path]")

    def test_batch_estimate_simulates_stage_overlap(self):
        stages = [(6, 10, 3), (6, 10, 3)]
        self.assertEqual(batch_eta.pipeline(stages, True), 29)
        self.assertEqual(batch_eta.pipeline(stages, False), 38)


if __name__ == "__main__":
    unittest.main()
