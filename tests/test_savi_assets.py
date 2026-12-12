import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.runner import ProcessResult
from astral.savi import PROMPT_SEPARATOR, record_handoff
from astral.savi_assets import image_assignment
from astral.savi_image import ImageResult, write_flower_reference
from astral.tasks import get_task


class SaviAssetTests(unittest.TestCase):
    def test_missing_screenshot_does_not_block_generated_reference(self):
        def writer(root, prompt, output, timeout, **kwargs):
            self.assertEqual(kwargs["images"], ())
            self.assertIn('"input_image_manifest": []', prompt)
            self.assertIn("Astral generates them before the handoff", prompt)
            output.write_text(json.dumps({
                "prompts": ["Redesign the Workshop using the concept."],
                "image_prompts": [{"prompt": "Workshop layout", "prompt_numbers": [1],
                                   "purpose": "Use the layout to group the controls."}],
                "input_images": [{"image_index": 1, "prompt_numbers": [1],
                                  "purpose": "Use the original screenshot."}],
            }))
            return ProcessResult(0)

        def generate(path, prompt):
            write_flower_reference(path)
            return True

        with tempfile.TemporaryDirectory() as folder, patch("astral.savi.generate_reference", side_effect=generate):
            app = Path(folder)
            task = record_handoff(app, None, "Redesign the Workshop and create a visual reference.",
                                  "Fixture", "@example/mutant", lambda _: None,
                                  writer=writer, images=(app / "missing.png",))
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "handoff_recommended")
            self.assertIn("Attach savi-reference-1.png", saved["final_answer"])
            self.assertEqual(len(json.loads(saved["savi_attachments"])), 1)

    def test_four_stage_brief_assigns_each_image_only_to_the_steps_using_it(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            screenshot = app / "current-game.png"
            screenshot.touch()
            def writer(root, prompt, output, timeout, **kwargs):
                output.write_text(json.dumps({
                    "prompts": ["Restore instant absorption.", "Add a run-wide combat meter.",
                                "Build the persistent Stage 2 body.", "Upgrade Claw and Venom attacks."],
                    "image_prompts": [
                        {"prompt": "Stage 2 body silhouette", "prompt_numbers": [3],
                         "purpose": "Match the wider body and brighter persistent core."},
                        {"prompt": "Stage 2 mutation comparison", "prompt_numbers": [4],
                         "purpose": "Keep the Claw and Venom body parts visually distinct."},
                    ],
                    "input_images": [{"image_index": 1, "prompt_numbers": [3, 4],
                                      "purpose": "Preserve M-01's existing eyes and palette."}],
                }))
                return ProcessResult(0)
            def generate(path, prompt):
                write_flower_reference(path)
                return True
            with patch("astral.savi.generate_reference", side_effect=generate):
                task = record_handoff(app, None, "Restore evolution, then meter, body, and attacks.",
                                      "Fixture", "@example/mutant", lambda _: None,
                                      writer=writer, images=(screenshot,))
            saved = get_task(Path(folder), task).attempts[-1]
            prompts = saved["final_answer"].split(PROMPT_SEPARATOR)
            self.assertEqual(len(prompts), 4)
            self.assertNotIn("Attach", prompts[0])
            self.assertNotIn("Attach", prompts[1])
            self.assertIn("savi-reference-1.png with prompt 3", prompts[2])
            self.assertNotIn("savi-reference-2.png", prompts[2])
            self.assertIn("wider body", prompts[2])
            self.assertIn("savi-reference-2.png with prompt 4", prompts[3])
            self.assertNotIn("savi-reference-1.png", prompts[3])
            self.assertIn("current-game.png with prompt 3", prompts[2])
            self.assertIn("current-game.png with prompt 4", prompts[3])
            self.assertEqual(image_assignment(saved["savi_attachments"], screenshot), "Prompt 3, 4")
            self.assertEqual(len(json.loads(saved["savi_attachments"])), 3)

    def test_trailing_comma_is_repaired_once_instead_of_losing_the_brief(self):
        calls = []
        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                output.write_text('{"prompts": ["Restore absorption.",], "image_prompts": []}')
            else:
                self.assertIn("Invalid JSON", prompt)
                output.write_text(json.dumps({"prompts": ["Restore absorption.", "Add meter.", "Add body.", "Add attacks."]}))
            return ProcessResult(0, usage={"output_tokens": 7})
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            task = record_handoff(app, None, "Prepare four steps", "Fixture", "@example/mutant",
                                  lambda _: None, writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "handoff_recommended")
            self.assertEqual(len(calls), 2)
            self.assertEqual(json.loads(saved["token_usage"])["output_tokens"], 14)

    def test_unassigned_image_is_rejected_before_generation(self):
        def writer(root, prompt, output, timeout, **kwargs):
            output.write_text(json.dumps({"prompts": ["Build the character."],
                                          "image_prompts": [{"prompt": "A cool character"}]}))
            return ProcessResult(0)
        with tempfile.TemporaryDirectory() as folder, patch("astral.savi.generate_reference") as generate:
            app = Path(folder)
            task = record_handoff(app, None, "Make a character", "Fixture", "@example/mutant",
                                  lambda _: None, writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "brief_failed")
            self.assertIn("prompt_numbers", saved["diagnostic"])
            generate.assert_not_called()

    def test_older_image_assignments_are_unreported(self):
        self.assertEqual(image_assignment(None, Path("old.png")), "Assignment unreported")
        self.assertEqual(image_assignment("[]", Path("context.png")), "Context only")

    def test_failed_generation_does_not_add_attachment_instructions(self):
        def writer(root, prompt, output, timeout, **kwargs):
            output.write_text(json.dumps({"prompts": ["Build the character."],
                "image_prompts": [{"prompt": "Character proportions", "prompt_numbers": [1],
                                   "purpose": "Guide the character silhouette."}]}))
            return ProcessResult(0)
        with tempfile.TemporaryDirectory() as folder, patch("astral.savi.generate_reference", return_value=
                ImageResult(False, "Image tool unavailable.")):
            app = Path(folder)
            task = record_handoff(app, None, "Make a character reference", "Fixture", "@example/mutant",
                                  lambda _: None, writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertNotIn("Attach", saved["final_answer"])
            self.assertEqual(json.loads(saved["savi_attachments"]), [])
            self.assertEqual(json.loads(saved["savi_references"]), [])
            self.assertIn("Image tool unavailable", saved["diagnostic"])
