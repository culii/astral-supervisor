import unittest

from astral.presentation import task_result


def attempt(outcome, answer=None, *, diff=None, diagnostic="", references=None, stage="Edit"):
    return dict(outcome=outcome, final_answer=answer, diff=diff,
                diagnostic=diagnostic, savi_references=references, objective_stage=stage)


class PresentationTests(unittest.TestCase):
    def test_success_summarizes_json_without_code_or_file_names(self):
        saved = attempt("success", '{"findings":"Changed `const active = true` in game.js to fix the warning. '
                                   'The lane is clearer.","affected_files":["game.js"]}')
        text = task_result(saved)
        self.assertLessEqual(len(text), 180)
        for unwanted in ("{", "}", "game.js", "const active"):
            self.assertNotIn(unwanted, text)

    def test_pending_review_mentions_dev_and_next_action(self):
        saved = attempt("needs_review", '{"findings":"Edited game.js."}', diff="+change",
                        diagnostic="Spawn dev updated to abcdef123456. https://www.spawn.co/@a/b@dev")
        self.assertEqual(task_result(saved), "The change is in the dev world. Please playtest it before publishing.")

    def test_handoff_is_not_claimed_as_completed(self):
        saved = attempt("handoff_recommended", "Target world: @a/b\nSavi prompt", references='["image.png"]',
                        stage="Savi handoff")
        text = task_result(saved)
        self.assertIn("ready to copy", text)
        self.assertIn("Attach its reference images", text)
        self.assertIn("has not built", text)
        self.assertNotIn("image.png", text)

    def test_question_and_blocker_have_clear_actions(self):
        question = attempt("needs_clarification", '{"findings":"Need input","clarification_question":'
                                                  '"Which entrance should players use?"}', stage="Inspect")
        self.assertEqual(task_result(question), "Which entrance should players use?")
        blocked = attempt("blocked", diagnostic="Codex reported an approval request was denied.", stage="Inspect")
        self.assertIn("could not access the workspace", task_result(blocked))

    def test_old_plain_answer_remains_readable(self):
        saved = attempt("legacy", "First answer")
        self.assertEqual(task_result(saved), "First answer.")


if __name__ == "__main__":
    unittest.main()
