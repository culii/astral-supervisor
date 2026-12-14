import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.savi import PROMPT_SEPARATOR, handoff_image_paths, record_handoff
from astral.savi_assets import image_assignment, validate_assignments
from astral.savi_image import ImageResult, write_flower_reference
from astral.tasks import get_task


class SaviAssetTests(unittest.TestCase):
    def test_saved_revision_lists_only_current_concepts_without_regeneration_keywords(self):
        root = Path("references") / "task"
        older = [root / f"savi-reference-{index}.png" for index in (1, 2)]
        current = [root / "attempt-2" / path.name for path in older]
        screenshot = Path("game.png")
        paths = [str(path) for path in (*older, screenshot, *current)]
        saved = {
            "task_id": "task",
            "number": 2,
            "user_feedback": "I’ll attach how the game currently looks so you can refine your reference images for Savi.",
            "savi_references": json.dumps(paths),
            "savi_attachments": json.dumps([{"path": path, "prompt_numbers": [1]} for path in paths]),
        }
        self.assertEqual(handoff_image_paths(saved), tuple(map(str, current)))

    def test_exactly_three_new_references_replace_the_previous_attachment_set(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            screenshot = app / "game.png"
            screenshot.touch()
            feedback = "Revise the Savi handoff. Generate exactly three new references."

            def writer(root, prompt, output, timeout, **kwargs):
                names = ("Workshop", "picker", "icons") if feedback in prompt else ("old Workshop",)
                output.write_text(json.dumps({
                    "prompts": ["Target world: @example/art\n\nUpdate the UI.\n\nAttach old.png with prompt 1. Old reference."],
                    "image_prompts": [{"prompt": name, "prompt_numbers": [1], "purpose": f"Guide the {name}."}
                                      for name in names],
                    "input_images": [{"image_index": index, "prompt_numbers": [1], "purpose": "Prior reference."}
                                     for index in range(1, len(kwargs["images"]) + 1)],
                }), encoding="utf-8")
                return ProcessResult(0)

            with patch("astral.savi.generate_reference", return_value=True):
                task = record_handoff(app, None, "Redesign the Workshop", "Fixture", "@example/art",
                                      lambda _: None, writer=writer, images=(screenshot,))
                # The image generator normally persists the PNG before returning success.
                first = get_task(app, task).attempts[0]
                for path in map(Path, handoff_image_paths(first)):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                continue_task(app, task, feedback, expected_attempt=1, savi_writer=writer)

            revised = get_task(app, task).attempts[-1]
            self.assertEqual(revised["final_answer"], "Update the UI.")
            self.assertEqual([Path(path).name for path in handoff_image_paths(revised)],
                             [f"savi-revised-2-{n}.png" for n in (1, 2, 3)])
            self.assertEqual(image_assignment(revised["savi_attachments"], screenshot), "Context only")

    def test_visual_revision_generates_from_screenshot_and_keeps_approved_icon(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            screenshot = app / "game.png"
            screenshot.touch()
            feedback = ("Using the previously attached images of the current game, revise the handoff "
                        "because the concepts do not match the game’s theme. Keep the power icons.")

            def writer(root, prompt, output, timeout, **kwargs):
                plans = [{"prompt": name, "prompt_numbers": [1], "purpose": f"Guide the {name}."}
                         for name in ("Workshop", "icons")]
                response = {"prompts": ["Update the Workshop."], "image_prompts": plans}
                if feedback in prompt:
                    self.assertIn("This is a visual revision", prompt)
                    response["image_prompts"] = plans[:1]
                    response["input_images"] = [
                        {"image_index": 2, "prompt_numbers": [1], "purpose": "Keep the approved power icons."},
                        {"image_index": 3, "prompt_numbers": [1], "purpose": "Use the current game screenshot."},
                    ]
                output.write_text(json.dumps(response), encoding="utf-8")
                return ProcessResult(0)

            def generate(path, prompt, *, images=(), **_):
                if feedback in prompt:
                    self.assertEqual(images, (screenshot.resolve(),))
                write_flower_reference(path)
                return True

            with patch("astral.savi.generate_reference", side_effect=generate) as generator:
                task = record_handoff(app, None, "Redesign the Workshop", "Fixture", "@example/mutant",
                                      lambda _: None, writer=writer)
                continue_task(app, task, feedback, images=(screenshot,), expected_attempt=1, savi_writer=writer)
                self.assertEqual(generator.call_count, 3)
            first, revised = get_task(app, task).attempts
            self.assertEqual(revised["outcome"], "handoff_recommended")
            self.assertEqual(revised["final_answer"], "Update the Workshop.")
            self.assertEqual([Path(path).name for path in handoff_image_paths(revised)],
                             ["savi-reference-2.png", "savi-revised-2-1.png"])
            self.assertIn(str(screenshot.resolve()), json.loads(revised["savi_references"]))
            self.assertEqual(image_assignment(revised["savi_attachments"], screenshot), "Context only")
            self.assertTrue(all(Path(path).is_file() for path in json.loads(first["savi_references"])))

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

        def generate(path, prompt, **_):
            write_flower_reference(path)
            return True

        with tempfile.TemporaryDirectory() as folder, patch("astral.savi.generate_reference", side_effect=generate):
            app = Path(folder)
            task = record_handoff(app, None, "Redesign the Workshop and create a visual reference.",
                                  "Fixture", "@example/mutant", lambda _: None,
                                  writer=writer, images=(app / "missing.png",))
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "handoff_recommended")
            self.assertEqual(saved["final_answer"], "Redesign the Workshop using the concept.")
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
            def generate(path, prompt, *, images, **_):
                self.assertEqual(images, (screenshot.resolve(),))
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
            self.assertEqual(prompts[2:], ["Build the persistent Stage 2 body.", "Upgrade Claw and Venom attacks."])
            assignments = json.loads(saved["savi_attachments"])
            self.assertEqual([item["prompt_numbers"] for item in assignments], [[3, 4], [3], [4]])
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

    def test_single_prompt_recovers_stale_image_numbers_without_retry(self):
        calls = []
        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            output.write_text(json.dumps({"prompts": ["Build the workshop."],
                                          "image_prompts": [{"prompt": "Workshop", "purpose": "Guide layout.",
                                                             "prompt_numbers": [4]}]}))
            return ProcessResult(0)
        with tempfile.TemporaryDirectory() as folder, patch("astral.savi.generate_reference", return_value=True):
            app = Path(folder)
            task = record_handoff(app, None, "Make a workshop", "Fixture", "@example/art",
                                  lambda _: None, writer=writer)
            saved = get_task(app, task).attempts[-1]
            self.assertEqual(saved["outcome"], "handoff_recommended")
            self.assertEqual(json.loads(saved["savi_attachments"])[0]["prompt_numbers"], [1])
            self.assertEqual(len(calls), 1)

    def test_multiple_prompts_preserve_destinations_and_reject_ambiguous_numbers(self):
        plan = dict(prompt_numbers="2", purpose="Guide layout.")
        data = {"references": [plan]}
        validate_assignments(data, 2, 0)
        self.assertEqual(plan["prompt_numbers"], [2])
        for invalid in ([], [True], [0], [1, 3], None):
            plan["prompt_numbers"] = invalid
            with self.assertRaisesRegex(ValueError, "references entry 1.*1 to 2"):
                validate_assignments(data, 2, 0)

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
