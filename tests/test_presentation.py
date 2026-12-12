import json
import unittest

from astral.presentation import final_answer_text, task_result


def attempt(outcome, answer=None, *, diff=None, diagnostic="", references=None, stage="Edit",
            verification=None, request=None):
    return dict(outcome=outcome, final_answer=answer, diff=diff,
                diagnostic=diagnostic, savi_references=references, objective_stage=stage,
                verification=verification, request_text=request)


class PresentationTests(unittest.TestCase):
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
