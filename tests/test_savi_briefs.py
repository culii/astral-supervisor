import json
from pathlib import Path
import tempfile
import unittest

from astral.references import Reference
from astral.runner import ProcessResult
from astral.savi import LockInBalance, available_prompt, draft_handoff, lock_in_choice, record_handoff, save_lock_in_balance
from astral.tasks import get_task
from astral.tasks import utc_now


class SelfContainedBriefTests(unittest.TestCase):
    def test_first_phase_cannot_rely_on_or_name_a_later_feature(self):
        for feature, early, feedback, first, second in (
            ("boss", "Test the pre-boss route.",
             "again you are mentioning boss in the first savi handoff prompt when boss does not exist in the game",
             "Tune Stage 4 so a normal run reaches it by the last combat room. Playtest those rooms.",
             "Create the boss, then check full run pacing and the lift unlock."),
            ("signal_relay", "Check signal-relay coverage.", None,
             "Lay out the rooms and verify players can reach the final hallway.",
             "Create the signal relay, then check coverage throughout the rooms."),
        ):
            with self.subTest(feature=feature), tempfile.TemporaryDirectory() as folder:
                calls = []

                def writer(root, prompt, output, timeout, **kwargs):
                    self.assertIn("Move an end-to-end check to the phase that finishes its last prerequisite", prompt)
                    calls.append(prompt)
                    if len(calls) == 2:
                        self.assertIn(f"'{feature}'", prompt)
                    output.write_text(json.dumps({"prompts": [
                        {"text": early if len(calls) == 1 else first, "phase": {}},
                        {"text": second, "phase": {"provides": [feature]}},
                    ], "stage_reason": "Establish the playable rooms before adding the final encounter."}), encoding="utf-8")
                    return ProcessResult(0)

                draft, result = draft_handoff(writer, Path(folder), f"Overhaul progression and add {feature}",
                                              "@example/arena", (), None, None, feedback=feedback, enforce_phases=True)
                self.assertIsNone(result.tool_failure)
                self.assertEqual(draft[0], [first, second])
                self.assertEqual(len(calls), 2)

    def test_mismatched_multipart_phases_can_recover_to_one_ordered_prompt(self):
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            self.assertIn("Every entry in a multipart brief must include a phase object", prompt)
            if len(calls) == 1:
                response = {"prompts": ["Test boss pacing.", "Build the boss."], "phases": [{}]}
            else:
                self.assertIn("Return one phase dependency record per prompt", prompt)
                self.assertIn("Received 1 records for 2 prompts.", prompt)
                self.assertIn("use a single ordered prompt", prompt)
                response = {"prompts": [{"text": "Build the boss, then test boss pacing and the lift unlock.",
                                          "phase": {"provides": ["boss"], "requires": ["boss"]}}]}
            output.write_text(json.dumps(response), encoding="utf-8")
            return ProcessResult(0)

        with tempfile.TemporaryDirectory() as folder:
            draft, result = draft_handoff(writer, Path(folder), "Overhaul the boss progression", "@example/arena",
                                          (), None, None, enforce_phases=True)
        self.assertIsNone(result.tool_failure)
        self.assertEqual(len(calls), 2)
        self.assertEqual(draft[0], ["Build the boss, then test boss pacing and the lift unlock."])

    def test_zero_balance_overrides_explicit_requests_history_and_model_recommendation(self):
        balance = LockInBalance("example", 0, "2026-01-01")
        for request in ("Use a lockin", "I dont have any lockins left but you gave me a lockin prompt",
                        "I don't have any lockins left", "I don’t have any lockins left",
                        "I only used the first Lock In", "Prepare the next milestone"):
            with self.subTest(request=request):
                use, diagnostic = lock_in_choice(request, "An important first build", balance,
                                                 {"recommended": True, "reason": "Complex task"})
                self.assertFalse(use)
                self.assertIn("0 Lock-ins", diagnostic)
        positive = LockInBalance("example", 1, utc_now())
        self.assertFalse(lock_in_choice("Savi finished her first lockin", "", positive)[0])
        self.assertTrue(lock_in_choice("Use a lockin", "", positive)[0])

    def test_copying_old_prompt_uses_current_account_balance(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            prompt = "/lock-in Target world: @example/mutant\nSavi, build the encounter."
            save_lock_in_balance(app, "example", 1)
            self.assertEqual(available_prompt(app, prompt), "/lock-in Savi, build the encounter.")
            save_lock_in_balance(app, "example", 0)
            self.assertEqual(available_prompt(app, prompt), "Savi, build the encounter.")
            other = prompt.replace("@example/mutant", "@other/world")
            self.assertEqual(available_prompt(app, other), "Savi, build the encounter.")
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
