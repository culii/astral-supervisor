import json
from pathlib import Path
import tempfile
import unittest

from astral.references import Reference
from astral.runner import ProcessResult
from astral.savi import draft_handoff, record_handoff
from astral.tasks import get_task


class SelfContainedBriefTests(unittest.TestCase):
    def test_drafting_launch_failure_is_saved_as_failure_without_echoing_request(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            def writer(*args, **kwargs):
                raise OSError("simulated launch failure")
            task = record_handoff(app, None, "Build the next biome with my reference", "Test", "@example/mutant",
                                  lambda _: None, writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "brief_failed")
            self.assertNotIn("Build the next biome", saved["final_answer"])
            self.assertIn("could not be started", saved["diagnostic"])

    def test_file_dependency_gets_one_rewrite_with_inline_requirements(self):
        calls = []
        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            brief = "Savi, use design.md to set health." if len(calls) == 1 else (
                "Savi, set the Blob to 90 HP and the Larva to 60 HP. Play a full encounter in dev.")
            output.write_text(json.dumps({"prompts": [brief], "image_prompts": []}))
            return ProcessResult(0, usage={"output_tokens": 10})
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            task = record_handoff(app, None, "Make the next Savi prompts", "Test", "@example/mutant",
                                  lambda _: None, writer=writer,
                                  references=(Reference("design.md", "Blob health is 90 HP; Larva health is 60 HP."),))
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(len(calls), 2)
            self.assertIn("Blob health is 90 HP", calls[1])
            self.assertIn("90 HP", saved["final_answer"])
            self.assertNotIn("design.md", saved["final_answer"])
            self.assertIn("design.md", saved["reference_context"])
            self.assertEqual(json.loads(saved["token_usage"])["output_tokens"], 20)

    def test_repeated_dependencies_end_after_two_drafting_calls(self):
        calls = []
        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            output.write_text(json.dumps({"prompts": ["Read the attached document and follow design.md."]}))
            return ProcessResult(0)
        with tempfile.TemporaryDirectory() as folder:
            result, _ = draft_handoff(writer, Path(folder), "Build the arena", "@example/mutant", (), None, None)
            self.assertIsNone(result)
            self.assertEqual(len(calls), 2)

    def test_local_draft_includes_notes_without_json_file_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            task = record_handoff(app, None, "Build the arena from the attached file", "Test", "@example/mutant",
                                  lambda _: None,
                                  references=(Reference("design.md", "Use two enemies and a safe spawn."),),
                                  conversation="Internal task history containing design.md")
            saved = get_task(app, task).attempts[0]
            self.assertIn("Use two enemies and a safe spawn.", saved["final_answer"])
            self.assertNotIn("design.md", saved["final_answer"])
            self.assertNotIn('"file":', saved["final_answer"])
            self.assertNotIn("Internal task history", saved["final_answer"])
