import json
import unittest

from astral.presentation import final_answer_text, task_result
from astral.mission import Mission
from astral.plans import Evidence, Phase, TaskPlan


def attempt(outcome, answer=None, *, diff=None, diagnostic="", references=None, stage="Edit",
            verification=None, request=None):
    return dict(outcome=outcome, final_answer=answer, diff=diff,
                diagnostic=diagnostic, savi_references=references, objective_stage=stage,
                verification=verification, request_text=request)


class PresentationTests(unittest.TestCase):
    def test_only_latest_answer_has_live_mission_recovery_instructions(self):
        reason = "Planning stopped after one recovery attempt. No bounded patch was supplied."
        phase = Phase("work", "astral", "Baseline", [], status="blocked",
                      evidence=[Evidence(1, 11, "review_required", reason)])
        plan = TaskPlan("fixture", "Build", "Build", ".", None, "direct", "Test",
                        phases=[phase], mission=Mission(["Baseline", "Economy"]))
        saved = attempt("blocked", json.dumps(dict(findings="The offer may be empty.",
                        remaining_work=["Trace all offers."])), diagnostic=reason, stage="Inspect")
        result = final_answer_text(saved, plan)
        self.assertTrue(result.startswith("How to resume"))
        self.assertIn("Continue task", result)
        self.assertIn("Pass 1/2", result)
        self.assertIn("Trace all offers.", result)
        self.assertNotIn("How to resume", final_answer_text(saved, plan, historical=True))

    def test_full_answer_preserves_long_findings_questions_and_all_items(self):
        question = "Which save format should survive? " + ("Context. " * 60) + "Keep both?"
        details = "First. Second. Third. " * 50 + "\nLast line with picker.js and [tier]."
        saved = attempt("needs_clarification", json.dumps(dict(
            findings=details, clarification_question=question, remaining_work=["Check A", "Check B"],
            proposed_checks=["Touch", "Keyboard"], user_summary="Choose a format.")))
        result = final_answer_text(saved)
        self.assertTrue(result.startswith("Your input is needed\n" + question))
        self.assertIn(details, result)
        self.assertIn("1. Check A\n2. Check B", result)
        self.assertIn("1. Touch\n2. Keyboard", result)
        self.assertLess(len(task_result(saved)), len(result))

    def test_full_answer_reports_blocker_without_leaking_credentials(self):
        saved = attempt("blocked", json.dumps(dict(blocker="Connection expired.", findings="No changes.")),
                        diagnostic="Could not refresh sbk_sensitive123.")
        result = final_answer_text(saved)
        self.assertIn("Connection expired.", result)
        self.assertIn("Could not refresh [redacted]", result)
        self.assertNotIn("sensitive123", result)
        self.assertTrue(final_answer_text(saved, historical=True).startswith("Earlier attempt"))

    def test_plain_text_and_savi_prompts_preserve_line_breaks_and_endings(self):
        text = "One. Two. Three.\n" * 50 + "Final instruction."
        for outcome in ("answered", "handoff_recommended"):
            self.assertIn(text, final_answer_text(attempt(outcome, text)))

    def test_local_spawn_edit_does_not_offer_player_mode_before_dev_push(self):
        saved = attempt("needs_review", json.dumps({
            "findings": "Changed both gates.", "proposed_checks": ["Playtest both gates in Player Mode."],
        }), diff="+change", verification="local checks passed",
            diagnostic="Spawn dev verified for @example/game: 1234567. Working copy was already current.")
        text = task_result(saved)
        self.assertIn("deployment is unconfirmed", text)
        self.assertIn("Confirm the changes are on Spawn dev", text)
        self.assertNotIn("Playtest both gates", text)

    def test_saved_spawn_guidance_requires_dev_even_with_savi_handoff(self):
        saved = attempt("answered", json.dumps({
            "user_summary": "Finish the crusher, then playtest both gates.",
            "findings": "The local edit passed syntax checks.",
            "remaining_work": ["Have Savi add the crusher.", "Playtest both gates in Player Mode."],
        }), stage="Answer")
        saved["savi_world"] = "@example/game"
        answer = final_answer_text(saved)
        self.assertTrue(answer.startswith("Confirm the changes are on Spawn dev"))
        self.assertIn("Playtest both gates", answer)
        self.assertIn("Next: Confirm the changes are on Spawn dev", task_result(saved))
        saved["diagnostic"] = "Spawn dev updated to abcdef123456. https://www.spawn.co/@example/game@dev"
        self.assertTrue(final_answer_text(saved).startswith("Next steps"))

    def test_guidance_puts_next_actions_before_long_findings(self):
        saved = attempt("answered", json.dumps({
            "user_summary": "Have Savi finish the crusher before the Player Mode test.",
            "findings": "The gates now connect the two areas. " * 30,
            "remaining_work": ["Add the stationary crusher.", "Playtest both gate routes and the boss encounter."],
        }), stage="Answer")
        self.assertTrue(task_result(saved).startswith("Next: Have Savi finish the crusher"))
        answer = final_answer_text(saved)
        self.assertTrue(answer.startswith("Next steps\n1. Add the stationary crusher."))
        self.assertLess(answer.index("Playtest both gate routes"), answer.index("What Astral found"))

    def test_success_summarizes_json_without_code_or_file_names(self):
        saved = attempt("success", '{"findings":"Changed `const active = true` in game.js to fix the warning. '
                                   'The lane is clearer.","affected_files":["game.js"]}',
                        diff="+change", verification="passed")
        text = task_result(saved)
        self.assertIn("The lane is clearer", text)
        self.assertIn("Local verification passed", text)
        for unwanted in ("{", "}", "game.js", "const active"):
            self.assertNotIn(unwanted, text)

    def test_pending_review_mentions_dev_and_next_action(self):
        saved = attempt("needs_review", '{"findings":"Adjusted the spacing so the parkour has a short-long rhythm. '
                         'Seven jump pads remain in place.","proposed_checks":["Playtest the route in Player Mode '
                         'without sprinting or double-jumping."]}', diff="+change", verification="local checks passed",
                        diagnostic="Spawn dev updated to abcdef123456. https://www.spawn.co/@a/b@dev")
        text = task_result(saved)
        self.assertIn("short-long rhythm", text)
        self.assertIn("Seven jump pads remain", text)
        self.assertIn("Local checks passed", text)
        self.assertIn("reached Spawn dev", text)
        self.assertIn("Playtest the route in Player Mode", text)
        self.assertNotIn("worker output", text.lower())

    def test_incomplete_work_explains_what_remains(self):
        saved = attempt("needs_review", '{"findings":"The threshold can trigger both effects. '
                        'No edit was made because the workspace was read-only.","remaining_work":'
                        '["Apply the effect change and run the targeted check."]}')
        text = task_result(saved)
        self.assertIn("threshold can trigger both effects", text)
        self.assertIn("Apply the effect change", text)
        self.assertIn("no completed edit", text)

    def test_handoff_is_not_claimed_as_completed(self):
        saved = attempt("handoff_recommended", "Target world: @a/b\nSavi prompt", references='["image.png"]',
                        stage="Savi handoff", request="Create a zen garden beside the waiting area")
        text = task_result(saved)
        self.assertIn("ready to copy", text)
        self.assertIn("Attach its reference images", text)
        self.assertIn("has not built", text)
        self.assertIn("zen garden", text)
        self.assertNotIn("image.png", text)

    def test_question_and_blocker_have_clear_actions(self):
        question = attempt("needs_clarification", '{"findings":"Need input","clarification_question":'
                                                  '"Which entrance should players use?"}', stage="Inspect")
        self.assertIn("Which entrance should players use?", task_result(question))
        self.assertIn("Reply in Your feedback", task_result(question))
        blocked = attempt("blocked", diagnostic="Codex reported an approval request was denied.", stage="Inspect")
        self.assertIn("execution or approval was blocked", task_result(blocked))
        self.assertIn("retry", task_result(blocked))

    def test_old_plain_answer_remains_readable(self):
        saved = attempt("legacy", "First answer")
        self.assertEqual(task_result(saved), "First answer.")


if __name__ == "__main__":
    unittest.main()
