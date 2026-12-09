from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from astral.conversation import converse
from astral.edit import git
from astral.recall import RECALL_LIMIT
from astral.references import Reference
from astral.runner import ProcessResult
from astral.storage import connect
from astral.tasks import get_task


class RecallTests(unittest.TestCase):
    def test_older_evidence_in_actual_prompt_and_saved_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder).resolve()
            project = app / "fixture"
            project.mkdir()
            git(project, "init", "--quiet")
            world = "@example/park"
            old_id, foreign_id = "a" * 32, "b" * 32

            def seed(task, number, day, objective, findings, *, scope=world, feedback=None):
                with closing(connect(app, create=True)) as db, db:
                    db.execute("INSERT OR IGNORE INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                               (task, str(project), objective))
                    db.execute("""INSERT INTO attempts(task_id, number, started_at, outcome, savi_world,
                                  objective_stage, final_answer, user_feedback, verification)
                                  VALUES (?, ?, ?, 'success', ?, 'Inspect', ?, ?, 'passed')""",
                               (task, number, f"2026-12-{day:02}T10:00:00+00:00", scope,
                                json.dumps({"findings": findings}), feedback))

            seed(old_id, 1, 1, "Calibrate the parkour", "Keep every jump reachable at normal walking speed. " + "Long notes. " * 700)
            seed(foreign_id, 1, 2, "Calibrate the parkour", "Foreign constraint: use teleporters.", scope="@example/other")
            for day in range(3, 9):
                seed(f"unrelated-{day}", 1, day, "Adjust the menu", "Unrelated interface notes.")

            prompts = []

            def fake_runner(root, prompt, output, timeout, **kwargs):
                prompts.append(prompt)
                output.write_text(json.dumps({"findings": "Answered the question.", "affected_files": [],
                                              "remaining_work": [], "proposed_checks": []}), encoding="utf-8")
                return ProcessResult(0)

            def submit(request, pending=None):
                calls = len(prompts)
                task = converse(app, project, request, fake_runner, lambda _: None, connection_context=world, task_id=pending)
                self.assertEqual(len(prompts), calls + 1)
                saved = get_task(app, task).attempts[0]["conversation_context"]
                if saved:
                    self.assertLessEqual(len(saved), RECALL_LIMIT)
                    self.assertIn(saved, prompts[-1])
                self.assertNotIn("Foreign constraint", prompts[-1])
                return saved

            context = submit("How should we tune the parkour jumps?")
            self.assertIn("Keep every jump reachable at normal walking speed", context)
            self.assertIn(f"Task {old_id} · attempt 1", context)
            self.assertIn("matched", context)
            self.assertNotIn("Unrelated interface notes", context)
            self.assertNotIn("Long notes. " * 40, context)

            seed(old_id, 2, 9, "Calibrate the parkour", "Creator corrected the requirement.",
                 feedback="Correction: sprinting is allowed on the final island.")
            context = submit("How should we tune the parkour?")
            self.assertIn("prefer the newer user correction", context)
            self.assertIn("sprinting is allowed on the final island", context)
            self.assertLess(context.index(f"Task {old_id} · attempt 2"), context.index(f"Task {old_id} · attempt 1"))

            context = submit(f"Explain the decision in task {old_id}.")
            self.assertIn("explicit task ID", context)
            self.assertIn("normal walking speed", context)
            with self.assertRaisesRegex(ValueError, "not in the selected"):
                submit(f"Explain the decision in task {foreign_id}.")
            self.assertIsNone(submit(f"Start fresh: explain the parkour task {old_id}.", pending=old_id))
            self.assertNotIn("normal walking speed", prompts[-1])
            self.assertNotIn("Saved project evidence", prompts[-1])

    def test_savi_follow_up_keeps_reference_and_prompt_image_assignment(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder).resolve()
            image = app / "concept.png"
            image.touch()
            prompts = []

            def writer(root, prompt, output, timeout, **kwargs):
                self.assertIn("Keep the river bank intact", prompt)
                self.assertEqual(kwargs["images"], (image,))
                response = {"prompts": ["Build the garden"], "image_prompts": []}
                if prompts:
                    self.assertIn('"previous_prompt_numbers": [1]', prompt)
                else:
                    response["input_images"] = [{"image_index": 1, "prompt_numbers": [1], "purpose": "Place the bridge"}]
                prompts.append(prompt)
                output.write_text(json.dumps(response), encoding="utf-8")
                return ProcessResult(0)

            first = converse(app, None, "Ask Savi to build a garden", self.fail, lambda _: None,
                             connection_context="@example/garden", savi_writer=writer, images=(image,),
                             references=(Reference("garden.md", "Keep the river bank intact"),))
            second = converse(app, None, "Change that for Savi so the bridge is wider", self.fail, lambda _: None,
                              connection_context="@example/garden", savi_writer=writer)
            self.assertEqual(first, second)
            self.assertEqual(len(prompts), 2)
            original, updated = get_task(app, first).attempts
            self.assertEqual(updated["reference_context"], original["reference_context"])
            self.assertIn(f"Saved reference source: task {first} · attempt 1", updated["conversation_context"])
            self.assertEqual(updated["savi_references"], original["savi_references"])
            self.assertEqual(updated["savi_attachments"], original["savi_attachments"])
