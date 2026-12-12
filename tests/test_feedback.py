from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.presentation import final_answer_text
from astral.replay import continue_task
from astral.routing import feedback_question
from astral.runner import ProcessResult
from astral.savi import saved_handoffs
from astral.storage import connect
from astral.tasks import get_task


def seed_review(app, repo):
    with closing(connect(app, create=True)) as db, db:
        db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('review',?,'Improve the README.')", (str(repo),))
        db.execute("""INSERT INTO attempts(task_id,number,started_at,finished_at,outcome,objective_stage,
                       final_answer,diagnostic,reference_context,conversation_context,savi_world)
                       VALUES ('review',1,'2026-01-01','2026-01-01','needs_review','Inspect',
                               'The title needs changing. No files changed.','Which title should be used?',
                               'Saved design requirements','Earlier saved game context','@example/game')""")


class FeedbackTests(unittest.TestCase):
    def test_feedback_questions_accept_natural_followups_without_treating_edits_as_questions(self):
        for feedback in ("What next?", "Now what", "Looks good, what do I do now?",
                         "I tried it. Can I playtest now?", "Did it reach dev?", "Anything else?",
                         "Could you explain why it stopped?"):
            with self.subTest(feedback=feedback):
                self.assertTrue(feedback_question(feedback))
        for feedback in ("Could you fix the gate?", "Fix both gates, then please tell me what changed.",
                         "Go ahead", "I tried it. The gate is still broken. Please change the timing."):
            with self.subTest(feedback=feedback):
                self.assertFalse(feedback_question(feedback))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("# Example\n")
        git(self.repo, "init")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
        seed_review(self.app, self.repo)

    def test_mixed_planning_saves_the_first_handoff_for_spawn_and_savi(self):
        request = ("I want you to decide which parts of this to work on yourself and which to give Savi handoffs for.\n\n"
                   "Expand the arena and integrate enemy pursuit.")
        (self.repo / "notes.txt").write_text("Starting yard\n")
        git(self.repo, "add", "notes.txt")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Add arena notes")

        def inspector(root, prompt, output, timeout, **options):
            self.assertEqual(options["sandbox"], "read-only")
            output.write_text(json.dumps(dict(findings="The lane layout comes first.",
                affected_files=[], remaining_work=[], proposed_checks=[], preparation_ready=True,
                post_build_checks=["Check enemy pursuit after the lane exists."],
                work_split=dict(direct_scope="Integrate pursuit after the layout is ready.",
                                savi_scope="Build the lane and gate.", reason="The layout comes first."))))
            return ProcessResult(0)

        def writer(root, prompt, output, timeout, **options):
            self.assertIn("Build the lane and gate", prompt)
            output.write_text(json.dumps(dict(prompts=["Build the lane and gate."], image_prompts=[])))
            return ProcessResult(0)

        task = objective(self.app, self.repo, request, inspector, connection_context="@example/game",
                         savi_writer=writer)
        self.assertEqual([row["outcome"] for row in get_task(self.app, task).attempts],
                         ["preparation_complete", "handoff_recommended"])
        handoff = saved_handoffs(self.app)["@example/game"]
        self.assertEqual((handoff["task_id"], handoff["number"]), (task, 2))

        def integration(root, prompt, output, timeout, **options):
            data = dict(findings="Checked the lane.", affected_files=["README.md", "notes.txt"],
                        remaining_work=["Implement pursuit."], proposed_checks=[])
            if options["sandbox"] == "workspace-write":
                self.assertNotIn("Edit only None", prompt)
                (root / "README.md").write_text("# Pursuit\n")
                (root / "notes.txt").write_text("Pursuit enabled\n")
                data.update(remaining_work=["Savi handoff 2 – Add the landmark.",
                                            "Player Mode review – Check whether the gates change state."])
            output.write_text(json.dumps(data))
            return ProcessResult(0)

        def followup_writer(root, prompt, output, timeout, **options):
            self.assertIn("Add the landmark", prompt)
            self.assertIn("Player Mode", prompt)
            output.write_text(json.dumps(dict(prompts=["Add the landmark."], image_prompts=[])))
            return ProcessResult(0)

        with patch("astral.objectives.spawn_layout.is_spawn_workspace", return_value=True), patch(
                "astral.objectives.dev_world", return_value="@example/game"), patch(
                "astral.objectives.refresh_world", return_value="Fixture dev refreshed") as refresh, patch(
                "astral.objectives.send_to_dev", return_value="Spawn dev updated to fixture.") as deploy:
            continue_task(self.app, task, "Savi finished handoff 1.", expected_attempt=2,
                          runner=integration, savi_writer=followup_writer)
        refresh.assert_called_once()
        attempts = get_task(self.app, task).attempts
        self.assertEqual([row["outcome"] for row in attempts[-3:]],
                         ["stage_complete", "needs_review", "handoff_recommended"],
                         [row["diagnostic"] for row in attempts[-3:]])
        deploy.assert_called_once()
        self.assertIn("Spawn dev updated", attempts[-2]["diagnostic"])
        self.assertEqual(saved_handoffs(self.app)["@example/game"]["number"], 5)

    def test_blocked_task_can_answer_next_steps_without_refreshing_dirty_dev(self):
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET outcome='blocked', diagnostic='Working tree has local changes.'")
        source = self.repo / "README.md"
        source.write_text("# Local draft\n")

        def answer(root, prompt, output, timeout, **options):
            self.assertTrue(prompt.startswith("Answer stage."))
            self.assertIn("unpublished changes", prompt)
            self.assertEqual(options["sandbox"], "read-only")
            output.write_text(json.dumps(dict(findings="Inspect the unpublished draft first.",
                affected_files=[], remaining_work=[], proposed_checks=[])))
            return ProcessResult(0)

        with patch("astral.objectives.spawn_layout.is_spawn_workspace", return_value=True), patch(
                "astral.objectives.refresh_world") as refresh:
            continue_task(self.app, "review", "What next?",
                          expected_attempt=1, runner=answer)
        refresh.assert_not_called()
        self.assertEqual(source.read_text(), "# Local draft\n")
        self.assertEqual(get_task(self.app, "review").attempts[-1]["outcome"], "answered")

    def test_question_after_manual_dev_push_uses_saved_deployment(self):
        with closing(connect(self.app)) as db, db:
            db.execute("""UPDATE attempts SET objective_stage='Spawn dev', diff='+Test',
                          diagnostic='Spawn dev updated to 0123456789ab.' WHERE task_id='review'""")

        def answer(root, prompt, output, timeout, **options):
            self.assertEqual(options["sandbox"], "read-only")
            self.assertIn("Can I playtest now?", prompt)
            self.assertIn("Spawn dev deployment was confirmed in attempt 1 at 0123456789ab", prompt)
            output.write_text(json.dumps(dict(findings="The change reached dev.",
                affected_files=[], remaining_work=["Playtest the gate in Player Mode."], proposed_checks=[])))
            return ProcessResult(0)

        continue_task(self.app, "review", "Can I playtest now?", expected_attempt=1, runner=answer)
        latest = get_task(self.app, "review").attempts[-1]
        self.assertEqual(latest["outcome"], "answered")
        self.assertTrue(final_answer_text(latest).startswith("Next steps"))

    def test_feedback_continues_exact_task_and_preserves_original_and_history(self):
        original = dict(get_task(self.app, "review").attempts[0])
        calls = []
        feedback = 'Change "Example" to "Ready" in README.md.'
        def worker(root, prompt, output, timeout, *, sandbox, model):
            stage = prompt.split()[0]
            calls.append(stage)
            for value in ("Improve the README", feedback, "title needs changing", "Saved design requirements", "Earlier saved game context"):
                self.assertIn(value, prompt)
            if stage == "Edit":
                (root / "README.md").write_text("# Ready\n")
            output.write_text(json.dumps(dict(findings="Updated title", affected_files=["README.md"],
                                              remaining_work=[], proposed_checks=[])))
            return ProcessResult(0, usage={"output_tokens": 0})
        self.assertEqual(continue_task(self.app, "review", feedback, expected_attempt=1, runner=worker), "review")
        reopened = get_task(Path(self.app), "review")
        self.assertEqual(reopened.task["prompt"], "Improve the README.")
        self.assertEqual(dict(reopened.attempts[0]), original)
        self.assertEqual(calls, ["Inspect", "Edit"])
        self.assertEqual(reopened.attempts[1]["user_feedback"], feedback)
        self.assertEqual(reopened.attempts[-1]["outcome"], "success")
        self.assertIn("+# Ready", reopened.attempts[-1]["diff"])
        self.assertEqual(reopened.attempts[1]["savi_world"], "@example/game")

    def test_blank_stale_active_and_completed_submissions_do_not_start(self):
        with self.assertRaisesRegex(ValueError, "Enter your feedback"):
            continue_task(self.app, "review", " ", expected_attempt=1, runner=self.fail)
        with self.assertRaisesRegex(ValueError, "newer attempt"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=0, runner=self.fail)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET outcome='running' WHERE task_id='review'")
        with self.assertRaisesRegex(ValueError, "already running"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=1, runner=self.fail)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET outcome='success' WHERE task_id='review'")
        with self.assertRaisesRegex(ValueError, "not awaiting"):
            continue_task(self.app, "review", "Go ahead", expected_attempt=1, runner=self.fail)
        self.assertEqual(len(get_task(self.app, "review").attempts), 1)

    def test_duplicate_feedback_is_rejected_and_credentials_are_redacted(self):
        def worker(root, prompt, output, timeout, **kwargs):
            self.assertNotIn("sbk_secret", prompt)
            output.write_text(json.dumps(dict(findings="Need more detail", affected_files=[], remaining_work=[], proposed_checks=[])))
            return ProcessResult(0)
        continue_task(self.app, "review", "Use a clearer title sbk_secret", expected_attempt=1, runner=worker)
        saved = get_task(self.app, "review")
        self.assertIn("[redacted]", saved.attempts[-1]["user_feedback"])
        with self.assertRaisesRegex(ValueError, "newer attempt"):
            continue_task(self.app, "review", "Use a clearer title", expected_attempt=1, runner=self.fail)
        self.assertEqual(len(get_task(self.app, "review").attempts), 2)
class SaviCorrectionTests(unittest.TestCase):
    def test_corrected_handoff_rejects_check_before_boss_and_saves_feedback(self):
        from astral.runner import ProcessResult
        from astral.replay import continue_task
        from astral.savi import PROMPT_SEPARATOR, record_handoff, save_lock_in_balance
        from astral.recall import select_evidence

        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder).resolve()
            world = "@creator/arena"
            original_image = app / "original.png"
            feedback_image = app / "feedback.webp"
            original_image.touch()
            feedback_image.touch()
            save_lock_in_balance(app, "creator", 0)
            task_id = record_handoff(app, None, "Overhaul boss progression and distinct mutation stages", "Test",
                                     world, lambda _: None, images=(original_image,))
            original = get_task(app, task_id).attempts[0]["final_answer"]
            correction = "Build the boss before testing boss pacing or lift unlock."
            calls = []

            def writer(root, prompt, output, timeout, **kwargs):
                self.assertEqual(kwargs["images"], (original_image, feedback_image))
                self.assertIn(correction, prompt)
                self.assertIn("Current Spawn dev state is unconfirmed", prompt)
                calls.append(prompt)
                if len(calls) == 1:
                    prompts = ["Test boss pacing before the lift.", "Build the boss."]
                    phases = [{"requires": ["boss"]}, {"provides": ["boss"]}]
                else:
                    self.assertIn("requires boss before it is built", prompt)
                    prompts = ["Tune mutation progression up to the final room.",
                               "Build the boss, then test pacing and the lift unlock."]
                    phases = [{"provides": ["progression"]}, {"requires": ["progression", "boss"], "provides": ["boss"]}]
                output.write_text(json.dumps({"prompts": prompts, "phases": phases}), encoding="utf-8")
                return ProcessResult(0)

            self.assertEqual(continue_task(app, task_id, correction, expected_attempt=1,
                                           images=(original_image, feedback_image), runner=self.fail,
                                           savi_writer=writer), task_id)
            first, updated = get_task(app, task_id).attempts
            self.assertEqual(first["final_answer"], original)
            self.assertEqual(updated["user_feedback"], correction)
            self.assertEqual(updated["outcome"], "handoff_recommended")
            self.assertEqual(json.loads(updated["savi_references"]), [str(original_image), str(feedback_image)])
            self.assertEqual(len(calls), 2)
            self.assertIn("Build the boss, then test pacing", updated["final_answer"].split(PROMPT_SEPARATOR)[1])
            self.assertIn(correction, select_evidence(app, None, world, "Tune boss progression",
                                                     follow_up=False, reuse_reference=False)[2])
