"""Continuation of a saved, expanded scope through one bounded writable stage."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.storage import connect
from astral.tasks import get_task


class MultiEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        for name in ("game.js", "foe.js", "warn.js", "hud.js"):
            (self.repo / name).write_text("export const ready = false;\n")
        git(self.repo, "init")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Initial")

    def seed(self, *, revised=True):
        original = "Improve the current encounter."
        scope = "Keep the warning, add a charging animation, and let it track modestly before firing."
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('expanded',?,?)", (str(self.repo), original))
            count = 2 if revised else 1
            for number in range(1, count + 1):
                db.execute("""INSERT INTO attempts(task_id,number,started_at,finished_at,outcome,objective_stage,
                           final_answer,request_text,user_feedback,verification)
                           VALUES ('expanded',?,?,?,'needs_review','Inspect',?,?,?,'not run')""",
                           (number, f"2026-01-0{number}", f"2026-01-0{number}", json.dumps({
                               "findings": "The warning needs coordinated work.",
                               "affected_files": ["game.js", "foe.js", "warn.js"],
                               "remaining_work": ["Implement the charging warning and tracking."],
                               "proposed_checks": ["Playtest the warning in Player Mode."]}),
                            original + ("\nUpdated scope: " + scope if number == 2 else ""),
                            scope if number == 2 else None))

    def test_continue_uses_latest_scope_and_edits_named_files_once(self):
        self.seed()
        calls = []

        def worker(root, prompt, output, timeout, *, sandbox, model):
            calls.append((prompt, sandbox))
            self.assertTrue(prompt.startswith("Edit stage"))
            self.assertIn("Updated scope: Keep the warning", prompt)
            self.assertEqual(prompt.count("Updated scope: Keep the warning"), 1)
            self.assertEqual(sandbox, "workspace-write")
            for name in ("game.js", "foe.js", "warn.js"):
                (root / name).write_text("export const ready = true;\n")
            output.write_text(json.dumps({"findings": "Updated the warning", "affected_files":
                                          ["game.js", "foe.js", "warn.js"], "remaining_work": [],
                                          "proposed_checks": ["Playtest the warning in Player Mode."]}))
            return ProcessResult(0)

        continue_task(self.app, "expanded", "continue", expected_attempt=2, runner=worker)
        saved = get_task(self.app, "expanded")
        self.assertEqual(len(calls), 1)
        self.assertEqual(saved.task["prompt"], "Improve the current encounter.")
        self.assertEqual([a["objective_stage"] for a in saved.attempts], ["Inspect", "Inspect", "Edit"])
        self.assertEqual(saved.attempts[-1]["outcome"], "needs_review")
        self.assertIn("JavaScript syntax", saved.attempts[-1]["diagnostic"])
        for name in ("game.js", "foe.js", "warn.js"):
            self.assertIn(name, saved.attempts[-1]["diff"])
        self.assertIn("Updated scope", json.loads(saved.attempts[-1]["work_route"])["direct_scope"])
        self.assertEqual(len(get_task(Path(self.app), "expanded").attempts), 3)

    def test_new_scope_reinspects_instead_of_reusing_old_file_set(self):
        self.seed()
        calls = []

        def worker(root, prompt, output, timeout, *, sandbox, model):
            calls.append((prompt.split()[0], sandbox))
            self.assertIn("Updated scope: Also add a HUD cue", prompt)
            if sandbox == "workspace-write":
                for name in ("game.js", "foe.js", "warn.js", "hud.js"):
                    (root / name).write_text("export const ready = true;\n")
            output.write_text(json.dumps({"findings": "The expanded scope is ready.",
                                          "affected_files": ["game.js", "foe.js", "warn.js", "hud.js"],
                                          "remaining_work": ["Implement the expanded warning and HUD cue."]
                                          if sandbox == "read-only" else [], "proposed_checks": []}))
            return ProcessResult(0)

        continue_task(self.app, "expanded", "Also add a HUD cue", expected_attempt=2, runner=worker)
        self.assertEqual(calls, [("Inspect", "read-only"), ("Edit", "workspace-write")])
        saved = get_task(self.app, "expanded")
        self.assertEqual(saved.attempts[-1]["outcome"], "success")
        self.assertIn("hud.js", saved.attempts[-1]["diff"])
        self.assertIn("Also add a HUD cue", json.loads(saved.attempts[-1]["work_route"])["direct_scope"])

    def test_unexpected_file_blocks_and_preserves_the_workspace(self):
        self.seed(revised=False)

        def worker(root, prompt, output, timeout, *, sandbox, model):
            if sandbox == "read-only":
                output.write_text(json.dumps({"findings": "Three source files need changes.",
                                              "affected_files": ["game.js", "foe.js", "warn.js"],
                                              "remaining_work": ["Implement the warning."], "proposed_checks": []}))
            else:
                (root / "game.js").write_text("export const ready = true;\n")
                (root / "unexpected.txt").write_text("keep for diagnosis\n")
                output.write_text(json.dumps({"findings": "Changed the warning", "affected_files": ["game.js"],
                                              "remaining_work": [], "proposed_checks": []}))
            return ProcessResult(0)

        continue_task(self.app, "expanded", "Please implement the warning", expected_attempt=1, runner=worker)
        saved = get_task(self.app, "expanded")
        self.assertEqual([a["objective_stage"] for a in saved.attempts], ["Inspect", "Inspect", "Edit"])
        self.assertNotEqual(saved.attempts[-1]["outcome"], "success")
        self.assertIn("Unexpected changed paths", saved.attempts[-1]["diagnostic"])
        self.assertTrue((self.repo / "unexpected.txt").is_file())

    def test_dirty_workspace_stops_before_worker_and_keeps_edits(self):
        self.seed()
        (self.repo / "game.js").write_text("export const ready = 'creator edit';\n")

        def forbidden(*args, **kwargs):
            self.fail("The worker must not start in a dirty workspace.")

        continue_task(self.app, "expanded", "continue", expected_attempt=2, runner=forbidden)
        latest = get_task(self.app, "expanded").attempts[-1]
        self.assertNotEqual(latest["outcome"], "success")
        self.assertIn("working tree must be clean", latest["diagnostic"])
        self.assertIn("creator edit", (self.repo / "game.js").read_text())

    def test_mixed_task_feedback_updates_only_its_relevant_scope(self):
        self.seed(revised=False)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET work_route=? WHERE task_id='expanded'", (json.dumps({
                "mode": "mixed", "reason": "Fixture split", "direct_scope": "Fix the current warning",
                "savi_scope": "Build the next arena"}),))

        def worker(root, prompt, output, timeout, *, sandbox, model):
            self.assertIn("Also fix the HUD cue", prompt)
            self.assertNotIn("Build the next arena. Implement", prompt)
            output.write_text(json.dumps({"findings": "More detail needed", "affected_files": [],
                                          "remaining_work": [], "proposed_checks": []}))
            return ProcessResult(0)

        continue_task(self.app, "expanded", "Also fix the HUD cue", expected_attempt=1, runner=worker)
        route = json.loads(get_task(self.app, "expanded").attempts[-1]["work_route"])
        self.assertEqual(route["mode"], "mixed")
        self.assertIn("Also fix the HUD cue", route["direct_scope"])
        self.assertEqual(route["savi_scope"], "Build the next arena")


if __name__ == "__main__":
    unittest.main()
