from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from astral.edit import git
from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.storage import connect
from astral.tasks import get_task


def seed_review(app, repo):
    with closing(connect(app, create=True)) as db, db:
        db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('review',?,'Improve the README.')", (str(repo),))
        db.execute("""INSERT INTO attempts(task_id,number,started_at,finished_at,outcome,objective_stage,
                       final_answer,diagnostic,reference_context,conversation_context,savi_world)
                       VALUES ('review',1,'2026-01-01','2026-01-01','needs_review','Inspect',
                               'The title needs changing. No files changed.','Which title should be used?',
                               'Saved design requirements','Earlier saved game context','@example/game')""")


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("# Example\n")
        git(self.repo, "init")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
        seed_review(self.app, self.repo)

    def test_feedback_continues_exact_task_and_preserves_original_and_history(self):
        original = dict(get_task(self.app, "review").attempts[0])
        calls = []
        feedback = 'Change "Example" to "Ready" in README.md.'
        def worker(root, prompt, output, timeout, *, sandbox, model):
            stage = prompt.split()[0]
            calls.append(stage)
            for value in ("Improve the README", feedback, "title needs changing", "Saved design requirements", "Earlier saved game context"):
                self.assertIn(value, prompt)
            if stage == "Edit":
                (root / "README.md").write_text("# Ready\n")
            output.write_text(json.dumps(dict(findings="Updated title", affected_files=["README.md"],
                                              remaining_work=[], proposed_checks=[])))
            return ProcessResult(0, usage={"output_tokens": 0})
        self.assertEqual(continue_task(self.app, "review", feedback, expected_attempt=1, runner=worker), "review")
        reopened = get_task(Path(self.app), "review")
        self.assertEqual(reopened.task["prompt"], "Improve the README.")
        self.assertEqual(dict(reopened.attempts[0]), original)
        self.assertEqual(calls, ["Inspect", "Edit"])
        self.assertEqual(reopened.attempts[1]["user_feedback"], feedback)
        self.assertEqual(reopened.attempts[-1]["outcome"], "success")
        self.assertIn("+# Ready", reopened.attempts[-1]["diff"])
        self.assertEqual(reopened.attempts[1]["savi_world"], "@example/game")

    def test_blank_stale_active_and_completed_submissions_do_not_start(self):
        with self.assertRaisesRegex(ValueError, "Enter your feedback"):
            continue_task(self.app, "review", " ", expected_attempt=1, runner=self.fail)
        with self.assertRaisesRegex(ValueError, "newer attempt"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=0, runner=self.fail)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET outcome='running' WHERE task_id='review'")
        with self.assertRaisesRegex(ValueError, "already running"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=1, runner=self.fail)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET outcome='success' WHERE task_id='review'")
        with self.assertRaisesRegex(ValueError, "not awaiting"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=1, runner=self.fail)
        self.assertEqual(len(get_task(self.app, "review").attempts), 1)

    def test_duplicate_feedback_is_rejected_and_credentials_are_redacted(self):
        def worker(root, prompt, output, timeout, **kwargs):
            self.assertNotIn("sbk_secret", prompt)
            output.write_text(json.dumps(dict(findings="Need more detail", affected_files=[], remaining_work=[], proposed_checks=[])))
            return ProcessResult(0)
        continue_task(self.app, "review", "Use a clearer title sbk_secret", expected_attempt=1, runner=worker)
        saved = get_task(self.app, "review")
        self.assertIn("[redacted]", saved.attempts[-1]["user_feedback"])
        with self.assertRaisesRegex(ValueError, "newer attempt"):
            continue_task(self.app, "review", "Use a clearer title", expected_attempt=1, runner=self.fail)
        self.assertEqual(len(get_task(self.app, "review").attempts), 2)
class SaviCorrectionTests(unittest.TestCase):
    def test_corrected_handoff_rejects_check_before_boss_and_saves_feedback(self):
        from astral.runner import ProcessResult
        from astral.replay import continue_task
        from astral.savi import PROMPT_SEPARATOR, record_handoff, save_lock_in_balance
        from astral.recall import select_evidence

        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder).resolve()
            world = "@creator/arena"
            save_lock_in_balance(app, "creator", 0)
            task_id = record_handoff(app, None, "Overhaul boss progression and distinct mutation stages", "Test",
                                     world, lambda _: None)
            original = get_task(app, task_id).attempts[0]["final_answer"]
            correction = "Build the boss before testing boss pacing or lift unlock."
            calls = []

            def writer(root, prompt, output, timeout, **kwargs):
                self.assertIn(correction, prompt)
                self.assertIn("Current Spawn dev state is unconfirmed", prompt)
                calls.append(prompt)
                if len(calls) == 1:
                    prompts = ["Test boss pacing before the lift.", "Build the boss."]
                    phases = [{"requires": ["boss"]}, {"provides": ["boss"]}]
                else:
                    self.assertIn("requires boss before it is built", prompt)
                    prompts = ["Tune mutation progression up to the final room.",
                               "Build the boss, then test pacing and the lift unlock."]
                    phases = [{"provides": ["progression"]}, {"requires": ["progression", "boss"], "provides": ["boss"]}]
                output.write_text(json.dumps({"prompts": prompts, "phases": phases}), encoding="utf-8")
                return ProcessResult(0)

            self.assertEqual(continue_task(app, task_id, correction, expected_attempt=1,
                                           runner=self.fail, savi_writer=writer), task_id)
            first, updated = get_task(app, task_id).attempts
            self.assertEqual(first["final_answer"], original)
            self.assertEqual(updated["user_feedback"], correction)
            self.assertEqual(updated["outcome"], "handoff_recommended")
            self.assertEqual(len(calls), 2)
            self.assertIn("Build the boss, then test pacing", updated["final_answer"].split(PROMPT_SEPARATOR)[1])
            self.assertIn(correction, select_evidence(app, None, world, "Tune boss progression",
                                                     follow_up=False, reuse_reference=False)[2])
