import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.conversation import converse, prior_context
from astral.references import Reference
from astral.runner import ProcessResult
from astral.savi import lock_in_choice, save_lock_in_balance
from astral.tasks import get_task, utc_now


class ConversationTests(unittest.TestCase):
    def test_supplied_reference_is_retrieved_beyond_recent_history_after_reopening(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            prompts = []
            def writer(root, prompt, output, timeout, **kwargs):
                prompts.append(prompt)
                output.write_text(json.dumps({"prompts": ["Savi, build the next playable encounter."],
                                              "image_prompts": []}))
                return ProcessResult(0)
            converse(app, None, "Ask Savi to build the initial game", self.fail, lambda _: None,
                     connection_context="@example/mutant", savi_writer=writer,
                     references=(Reference("mutant.md", "Mutations are selected at a laboratory terminal."),))
            for index in range(5):
                converse(app, None, f"Ask Savi to polish prop number {index}", self.fail, lambda _: None,
                         connection_context="@example/mutant", savi_writer=writer)
            task = converse(Path(folder), None, "Using supplied reference, give me the next prompts for Savi",
                            self.fail, lambda _: None, connection_context="@example/mutant", savi_writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertIn("Mutations are selected at a laboratory terminal", prompts[-1])
            self.assertIn("mutant.md", saved["reference_context"])
            self.assertEqual(saved["outcome"], "handoff_recommended")
            with self.assertRaisesRegex(ValueError, "No saved reference"):
                converse(app, None, "Using supplied reference, give me prompts for Savi",
                         self.fail, lambda _: None, connection_context="@example/other", savi_writer=writer)

    def test_small_task_uses_its_current_scope_for_lock_in(self):
        from astral.savi import LockInBalance
        balance = LockInBalance("example", 2, utc_now())
        self.assertEqual(lock_in_choice("Make a small cat prop", "", balance)[0], False)
        self.assertTrue(lock_in_choice("Initial game foundation", "", balance)[0])
        self.assertFalse(lock_in_choice("Overhaul terrain without lock-in", "", balance)[0])

    def test_lock_in_follow_up_reuses_saved_design_and_brief_after_reopening(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            calls = []
            save_lock_in_balance(app, "example", 2)

            def writer(root, prompt, output, timeout, **kwargs):
                calls.append(prompt)
                self.assertIn("Mutant abilities combine with biomes", prompt)
                if len(calls) == 2:
                    self.assertIn("forgot", prompt)
                    self.assertIn("Build the mutation laboratory", prompt)
                output.write_text(json.dumps({
                    "prompts": ["Build the mutation laboratory and a test arena. Verify the initial spawn loop."],
                    "image_prompts": [],
                    "lock_in": {"recommended": True, "reason": "Initial game foundations"},
                }))
                return ProcessResult(0)

            first = converse(app, None, "Prepare a Savi brief to begin this new game", self.fail, lambda _: None,
                             connection_context="@example/mutant", savi_writer=writer,
                             references=(Reference("mutant.md", "Mutant abilities combine with biomes"),))
            original = get_task(app, first)
            self.assertTrue(original.attempts[0]["final_answer"].startswith("/lock-in "))
            second = converse(Path(folder), None, "I forgot to say it needs to be a lock-in for Savi",
                              self.fail, lambda _: None, connection_context="@example/mutant", savi_writer=writer)
            self.assertEqual(second, first)
            saved = get_task(Path(folder), first)
            self.assertEqual(len(saved.attempts), 2)
            self.assertEqual(saved.task["prompt"], original.task["prompt"])
            self.assertEqual(saved.attempts[1]["reference_context"], saved.attempts[0]["reference_context"])
            self.assertIn("I forgot", saved.attempts[1]["request_text"])
            self.assertIn("Build the mutation laboratory", saved.attempts[1]["conversation_context"])
            self.assertTrue(saved.attempts[1]["final_answer"].startswith("/lock-in "))
            self.assertEqual(len(calls), 2)
            self.assertEqual(prior_context(app, None, "continue", "@example/another"), ([], ""))
            self.assertEqual(prior_context(app, None, "new task: make a cat", "@example/mutant"), ([], ""))

    def test_follow_up_inherits_images_without_regenerating_them(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            image = app / "concept.png"
            image.touch()
            def writer(root, prompt, output, timeout, **kwargs):
                output.write_text(json.dumps({"prompts": ["Build the garden"], "image_prompts": []}))
                return ProcessResult(0)
            first = converse(app, None, "Ask Savi to build a garden", self.fail, lambda _: None,
                             connection_context="@example/garden", savi_writer=writer, images=(image,))
            with patch("astral.savi.generate_reference", side_effect=AssertionError("Images regenerated")):
                second = converse(app, None, "Make it a lockin", self.fail, lambda _: None,
                                  connection_context="@example/garden", savi_writer=writer)
            self.assertEqual(first, second)
            self.assertEqual(list(map(Path, json.loads(get_task(app, first).attempts[1]["savi_references"]))), [image])

    def test_regenerated_image_does_not_replace_earlier_attempt_image(self):
        from astral.savi import record_handoff
        from astral.savi_image import write_flower_reference
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            def writer(root, prompt, output, timeout, **kwargs):
                output.write_text(json.dumps({"prompts": ["Build the scene"], "image_prompts": [
                    {"prompt": "A garden scene", "prompt_numbers": [1], "purpose": "place the garden path."}]}))
                return ProcessResult(0)
            def generate(path, prompt, **_):
                write_flower_reference(path)
                return True
            with patch("astral.savi.generate_reference", side_effect=generate):
                task_id = record_handoff(app, None, "A garden", "Test", "@example/art", lambda _: None, writer=writer)
                first = Path(json.loads(get_task(app, task_id).attempts[0]["savi_references"])[0])
                before = first.read_bytes()
                record_handoff(app, None, "Change the garden", "Test", "@example/art", lambda _: None,
                               writer=writer, task_id=task_id)
            second = Path(json.loads(get_task(app, task_id).attempts[1]["savi_references"])[0])
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), before)
            self.assertTrue(second.is_file())
