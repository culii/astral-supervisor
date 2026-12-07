import json
from pathlib import Path
import tempfile
import unittest

from astral.objectives import objective
from astral.replay import replay_task
from astral.runner import ProcessResult
from astral.tasks import get_task, smoke


class ReplayTests(unittest.TestCase):
    def test_answer_can_be_reattempted_as_a_new_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            def worker(root, prompt, output, timeout, **kwargs):
                output.write_text(json.dumps({"findings": "An answer", "affected_files": [],
                                              "remaining_work": [], "proposed_checks": []}))
                return ProcessResult(0)
            task = objective(app, None, "Explain a game loop", runner=worker)
            self.assertEqual(replay_task(app, task, objective_runner=worker), task)
            saved = get_task(app, task)
            self.assertEqual([a["number"] for a in saved.attempts], [1, 2])
            self.assertEqual([a["outcome"] for a in saved.attempts], ["answered", "answered"])

    def test_smoke_uses_the_existing_runner_and_same_task(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            def worker(root, prompt, output, timeout, **kwargs):
                output.write_text("ASTRAL_OK")
                return ProcessResult(0)
            task, _ = smoke(app, 10, worker)
            replay_task(app, task, objective_runner=worker)
            self.assertEqual([a["outcome"] for a in get_task(app, task).attempts], ["success", "success"])
