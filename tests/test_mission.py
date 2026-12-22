"""Document-led autonomous production, with disposable repositories and fake workers."""

import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import PropertyMock, patch

from astral.edit import git
from astral.mission import new_mission, pause_requested
from astral.objectives import objective
from astral.presentation import task_result
from astral.references import Reference, reference_context
from astral.replay import continue_task, replay_block_reason, replay_task
from astral.routing import WorkRoute
from astral.runner import ProcessResult
from astral.tasks import get_task


REQUEST = ("Undertake an end-to-end production cycle using the attached Game Design Document. "
           "You have creative and technical autonomy. Keep it private. Begin development.")
DOCS = reference_context([Reference("mission.md", "# Production mission\n## 01 | Core economy\n"
                                   "Ensure a recovery path.\n## 02 | Final regression\nCheck both routes."),
                          Reference("GDD.md", "Keep shields intact.")])


def answer(output, **fields):
    report = dict(findings="Checked the current implementation", affected_files=["game.py"],
                  remaining_work=[], proposed_checks=[])
    output.write_text(json.dumps(dict(report, **fields)))
    return ProcessResult(0)


class MissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Path(temp.name).resolve()
        self.repo = self.app / "project"
        self.repo.mkdir()
        git(self.repo, "init")
        (self.repo / "game.py").write_text("score = 0\n")
        self.commit()
        self.calls = []

    def commit(self):
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Private fixture")

    def audit(self, root, prompt, output, timeout, **kw):
        self.assertIn("Keep shields intact.", prompt)
        self.assertIn("Ensure a recovery path.", prompt)
        self.assertIn("Keep it private.", prompt)
        self.assertEqual(kw["sandbox"], "read-only")
        self.calls.append(prompt)
        step = 1 if '"focus": "Pass 1/2' in prompt else 2
        return answer(output, milestone_complete=True, pass_number=step,
                      findings=f"Checked pass {step} against game.py", proposed_checks=["Playtest on touch"])

    def test_checks_continue_automatically_and_no_false_signoff(self):
        task = objective(self.app, self.repo, REQUEST, self.audit, documents=DOCS)
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 2)
        self.assertTrue(saved.plan.mission.done)
        self.assertEqual(saved.plan.current.kind, "review")
        self.assertEqual(saved.plan.current.checks, ["Playtest on touch"])
        self.assertIn("Checked pass 1", self.calls[1])
        continue_task(self.app, task, "continue", expected_attempt=2, runner=self.fail)
        self.assertFalse(get_task(self.app, task).plan.signed_off)

    def test_disabled_progression_starts_one_authorized_pass_per_continue(self):
        from astral.preferences import Behavior
        from astral.settings import save_execution

        save_execution(self.app, "codex", "", "", "", behavior=Behavior(advance_phases=False))
        task = objective(self.app, self.repo, REQUEST, self.audit, documents=DOCS)
        history = get_task(self.app, task)
        self.assertEqual(len(history.attempts), 1)
        self.assertEqual((history.plan.current.kind, history.plan.current.status), ("work", "ready"))
        continue_task(self.app, task, "Continue", expected_attempt=1, runner=self.audit)
        history = get_task(self.app, task)
        self.assertEqual(len(history.attempts), 2)
        self.assertEqual(history.plan.current.kind, "review")
        self.assertFalse(history.plan.signed_off)

    def test_production_call_limit_resumes_in_bounded_batches(self):
        docs = reference_context([Reference("plan.md", "# Production plan\n" + "\n".join(
            f"## {i:02} | Stage {i}" for i in range(1, 6)))])

        def inspect(root, prompt, output, timeout, **kwargs):
            step = len(self.calls) + 1
            self.assertIn(f'"focus": "Pass {step}/5', prompt)
            self.calls.append(step)
            return answer(output, pass_number=step, milestone_complete=True)

        with patch("astral.budget.ExecutionBudget.task_limit", new_callable=PropertyMock, return_value=2):
            task = objective(self.app, self.repo, REQUEST, inspect, documents=docs)
            saved = get_task(self.app, task)
            self.assertEqual(self.calls, [1, 2])
            self.assertIn("Reply Continue", saved.attempts[-1]["diagnostic"])
            self.assertEqual(saved.attempts[-1]["model_calls"], 0)
            continue_task(self.app, task, "Continue", expected_attempt=3, runner=inspect)
            self.assertEqual(self.calls, [1, 2, 3, 4])
            self.assertEqual(get_task(self.app, task).plan.mission.batch_start, 4)
            replay_task(self.app, task, objective_runner=inspect)
        saved = get_task(self.app, task)
        self.assertTrue(saved.plan.mission.done)
        self.assertEqual(self.calls, [1, 2, 3, 4, 5])
        self.assertEqual([row["model_calls"] for row in saved.attempts], [1, 1, 0, 1, 1, 0, 1])

    def test_ten_pass_schedule_wins_over_numbered_design_chapters(self):
        schedule = "# Production plan\n" + "\n".join(f"## {i:02} | Stage {i}" for i in range(1, 11))
        docs = reference_context([Reference("design.md", "## 1. Genre\n## 2. Characters"),
                                  Reference("plan.md", schedule)])
        def inspect(root, prompt, output, timeout, **kwargs):
            step = len(self.calls) + 1
            self.assertIn(f'"focus": "Pass {step}/10', prompt)
            self.assertIn("Characters", prompt)
            self.calls.append(step)
            return answer(output, pass_number=step, milestone_complete=True)
        task = objective(self.app, self.repo, REQUEST, inspect, documents=docs)
        saved = get_task(self.app, task)
        self.assertEqual(self.calls, list(range(1, 11)))
        self.assertTrue(saved.plan.mission.done)
        self.assertIn("Stage 10", saved.plan.mission.summary())

    def test_old_stalled_task_resumes_original_mission(self):
        with patch("astral.objectives.new_mission", return_value=None), patch(
                "astral.objectives.project_work_route", return_value=WorkRoute("direct", "Legacy", REQUEST)):
            task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(o), documents=DOCS)
        old = get_task(self.app, task)
        self.assertEqual(old.attempts[0]["outcome"], "needs_clarification")
        continue_task(self.app, task, "continue with the workflow", expected_attempt=1, runner=self.audit)
        saved = get_task(self.app, task)
        self.assertEqual(dict(old.attempts[0]), dict(saved.attempts[0]))
        self.assertTrue(saved.plan.mission.done)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("Address only the latest instruction", self.calls[0])

    def test_pause_between_steps_and_continue_from_saved_progress(self):
        pause = Event()
        token = pause_requested.set(pause)
        def worker(*args, **kwargs):
            pause.set()
            return self.audit(*args, **kwargs)
        try:
            task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        finally:
            pause_requested.reset(token)
        plan = get_task(self.app, task).plan
        self.assertEqual(len(plan.mission.reports), 1)
        self.assertIn("Continue", plan.next_action[1])
        continue_task(self.app, task, "pause", expected_attempt=1, runner=self.fail)
        continue_task(self.app, task, "continue with the workflow", expected_attempt=1, runner=self.fail)
        self.assertTrue(get_task(self.app, task).plan.hold)
        continue_task(self.app, task, "resume task", expected_attempt=1, runner=self.fail)
        continue_task(self.app, task, "continue", expected_attempt=1, runner=self.audit)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(get_task(self.app, task).plan.mission.done)

    def test_dirty_checkout_blocks_without_worker_then_saved_retry(self):
        (self.repo / "game.py").write_text("score = 23\n")
        task = objective(self.app, self.repo, REQUEST, self.fail, documents=DOCS)
        self.assertEqual(get_task(self.app, task).plan.current.status, "blocked")
        self.assertEqual((self.repo / "game.py").read_text(), "score = 23\n")
        self.commit()
        replay_task(self.app, task, objective_runner=self.audit)
        self.assertTrue(get_task(self.app, task).plan.mission.done)

    def test_exhausted_planning_recovery_stops_without_chaining(self):
        task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(o), documents=DOCS)
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 2)
        self.assertEqual(saved.plan.current.status, "blocked")
        self.assertFalse(saved.plan.mission.reports)

    def test_codex_inspection_requires_the_current_pass_and_action(self):
        def worker(root, prompt, output, timeout, **options):
            step = len(self.calls) + 1
            self.calls.append(step)
            schema = json.loads(options["output_schema"].read_text())
            self.assertEqual(schema["properties"]["pass_number"]["enum"], [step])
            self.assertIn("action", schema["required"])
            self.assertIn("complete", schema["properties"]["action"]["enum"])
            self.assertIn(f"Final JSON for pass_number {step}", prompt)
            return answer(output, pass_number=step, action="complete", edit_plan=None,
                          savi_followup=None, blocker=None, clarification_question=None)
        with patch("astral.objectives.run_codex", worker):
            task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        self.assertTrue(get_task(self.app, task).plan.mission.done)
        self.assertEqual(self.calls, [1, 2])

    def test_unstructured_baseline_then_five_file_issue_gets_focused_inspection(self):
        def worker(root, prompt, output, timeout, **kw):
            self.assertEqual(kw["sandbox"], "read-only")
            if '"focus": "Pass 2/2' in prompt:
                return answer(output, action="complete", pass_number=2)
            if "Focused investigation" in prompt:
                self.assertIn("Trace tier selection", prompt)
                self.assertIn("picker.py", prompt)
                return answer(output, action="complete", pass_number=1,
                              findings="Checked the empty offer fallback in game.py.")
            if "previous inspection did not advance" in prompt:
                return answer(output, affected_files=["game.py", "catalog.py", "picker.py", "checks.py", "notes.txt"],
                              remaining_work=["Trace tier selection and ensure all offers are usable."])
            return answer(output, findings="Pass 1 looks complete from source.")
        task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        saved = get_task(self.app, task)
        self.assertEqual([row["outcome"] for row in saved.attempts],
                         ["stage_complete", "stage_complete", "milestone_checked", "milestone_checked"])
        self.assertIn("empty offer fallback", saved.plan.mission.reports[0])

    def test_saved_inconclusive_pass_retries_the_issue_without_editing(self):
        def worker(root, prompt, output, timeout, **kw):
            self.assertEqual(kw["sandbox"], "read-only")
            return answer(output, action="investigate", pass_number=1, affected_files=["game.py", "picker.py"],
                          remaining_work=["Check whether to change upgrade selection."])
        task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 3)
        self.assertEqual(saved.plan.current.status, "blocked")
        self.assertFalse(saved.plan.mission.reports)
        self.assertIn("upgrade selection", task_result(saved.attempts[-1]))
        self.assertIsNone(replay_block_reason(saved))
        continue_task(self.app, task, "Continue", expected_attempt=3, runner=self.audit)
        self.assertIn("upgrade selection", self.calls[0])
        self.assertNotIn("Focused investigation", self.calls[1])
        self.assertTrue(get_task(self.app, task).plan.mission.done)

    def test_structured_completion_cannot_skip_unfinished_work(self):
        task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(
            o, pass_number=1, action="complete", remaining_work=["Fix the picker"]), documents=DOCS)
        self.assertFalse(get_task(self.app, task).plan.mission.reports)

    def test_recover_once_from_unhelpful_inspection(self):
        def worker(root, prompt, output, timeout, **kw):
            if "previous inspection did not advance" not in prompt and "Pass 1/2" in prompt.split('"all_passes"')[0]:
                return answer(output, work_route={"requirements": []}, affected_files=[])
            return self.audit(root, prompt, output, timeout, **kw)
        task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        history = get_task(self.app, task)
        self.assertEqual(len(history.attempts), 3)
        self.assertTrue(history.plan.mission.done)

    def test_approval_cannot_resolve_decision(self):
        task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(
            o, requires_decision=True, clarification_question="Which save format is authorised?"), documents=DOCS)
        continue_task(self.app, task, "continue", expected_attempt=1, runner=self.fail)
        self.assertEqual(len(get_task(self.app, task).attempts), 1)
        continue_task(self.app, task, "Keep the old format", expected_attempt=1, runner=self.audit)
        self.assertIn("Keep the old format", self.calls[0])

    def test_failed_evidence_and_explicit_restrictions(self):
        for request in ("Only inspect. " + REQUEST, "Build a garden", "Plan only. " + REQUEST,
                        "Use your own judgement to adjust the score label based on the GDD.",
                        REQUEST + " Don't work autonomously.", REQUEST + " Wait for my approval."):
            self.assertIsNone(new_mission(request, DOCS))
        task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(
            o, milestone_complete=True, pass_number=1, affected_files=["unknown.py"]), documents=DOCS)
        history = get_task(self.app, task)
        self.assertFalse(history.plan.mission.reports)
        self.assertEqual(len(history.attempts), 2)

    def test_invalid_patch_can_be_replanned_without_writing(self):
        def worker(root, prompt, output, timeout, **kw):
            if '"focus": "Pass 1/2' in prompt and "failed validation" not in prompt:
                return answer(output, edit_plan={"path": "game.py", "replacements": [
                    {"before": "missing", "after": "replacement"}]})
            return self.audit(root, prompt, output, timeout, **kw)
        task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        self.assertTrue(get_task(self.app, task).plan.mission.done)
        self.assertIn("does not match", self.calls[0])
        self.assertEqual((self.repo / "game.py").read_text(), "score = 0\n")

    def spawn_repo(self):
        path = self.app / ".astral/worlds/fixture/test"
        path.parent.mkdir(parents=True)
        self.repo.rename(path)
        self.repo = path
        git(path, "remote", "add", "origin", "https://git.spawn.co/@fixture/test.git")
        return path

    def test_prefixed_signoff_preserves_checks_and_legacy_retry_rechecks_current_dev(self):
        self.spawn_repo()
        with patch("astral.objectives.refresh_world", return_value="Fake dev verified"):
            task = objective(self.app, self.repo, REQUEST, self.audit, documents=DOCS)
            original = get_task(self.app, task).plan
            message = f"all good continue Sign off checks at {original.playtest_revision}"
            with self.assertRaisesRegex(ValueError, "sign-off line"):
                continue_task(self.app, task, message, expected_attempt=2, runner=self.fail)
            self.assertEqual(get_task(self.app, task).plan.version, original.version)

            # Reproduce the prior direct-work route after a new dev save.
            (self.repo / "game.py").write_text("score = 2\n")
            self.commit()
            with patch("astral.budget.ExecutionBudget.task_limit", new_callable=PropertyMock, return_value=2):
                objective(self.app, self.repo, REQUEST, self.fail, task_id=task,
                          review_feedback=message, expected_attempt=2, documents=DOCS)
                blocked = get_task(self.app, task)
                self.assertIsNone(blocked.plan.mission)
                self.assertEqual(blocked.attempts[-1]["model_calls"], 0)
                with self.assertRaisesRegex(ValueError, "revision changed"):
                    continue_task(self.app, task, "all good", expected_attempt=3, runner=self.fail)
                replay_task(self.app, task, objective_runner=self.audit)
        restored = get_task(self.app, task).plan
        self.assertTrue(restored.mission.done)
        self.assertEqual(restored.current.kind, "playtest")
        self.assertEqual(restored.current.checks, original.current.checks)
        self.assertEqual(restored.playtest_revision, git(self.repo, "rev-parse", "HEAD").decode().strip())
        self.assertNotEqual(restored.playtest_revision, original.playtest_revision)
        self.assertEqual(len(self.calls), 3)
        self.assertIn('"focus": "Pass 2/2', self.calls[-1])

    def test_all_good_recovers_misrouted_confirmation_on_same_revision(self):
        self.spawn_repo()
        with patch("astral.objectives.refresh_world", return_value="Fake dev verified"):
            task = objective(self.app, self.repo, REQUEST, self.audit, documents=DOCS)
            prior = get_task(self.app, task).plan
            with patch("astral.budget.ExecutionBudget.task_limit", new_callable=PropertyMock, return_value=2):
                objective(self.app, self.repo, REQUEST, self.fail, task_id=task,
                          review_feedback="all good continue", expected_attempt=2, documents=DOCS)
        self.assertIsNone(get_task(self.app, task).plan.mission)
        continue_task(self.app, task, "its all good", expected_attempt=3, runner=self.fail)
        saved = get_task(self.app, task)
        self.assertTrue(saved.plan.signed_off)
        self.assertEqual(saved.plan.mission.reports, prior.mission.reports)
        self.assertEqual(saved.plan.phases[-1].checks, prior.current.checks)
        self.assertEqual(saved.plan.phases[-1].dev_revision, prior.playtest_revision)
        self.assertEqual(saved.attempts[-1]["model_calls"], 0)
        self.assertEqual(saved.attempts[-1]["user_feedback"], "its all good")

    def test_single_confirmation_covers_all_checks_and_is_idempotent(self):
        def audit(root, prompt, output, timeout, **kwargs):
            self.calls.append(prompt)
            return answer(output, pass_number=len(self.calls), milestone_complete=True,
                          proposed_checks=["Walk the route", "Check touch controls"])

        task = objective(self.app, self.repo, REQUEST, audit, documents=DOCS)
        continue_task(self.app, task, "All good continue", expected_attempt=2, runner=self.fail)
        saved = get_task(self.app, task)
        self.assertTrue(saved.plan.signed_off)
        self.assertIn("all 2 checks together", saved.attempts[-1]["final_answer"])
        continue_task(self.app, task, "It’s all good!", expected_attempt=3, runner=self.fail)
        self.assertEqual(len(get_task(self.app, task).attempts), 3)

    def test_expired_connection_during_second_pass_resumes_same_pass(self):
        path = self.spawn_repo()
        with patch("astral.objectives.refresh_world", side_effect=[
                "Fake dev verified", ValueError("Expired"), "Refreshed"]):
            task = objective(self.app, path, REQUEST, self.audit, documents=DOCS)
            saved = get_task(self.app, task)
            self.assertEqual(len(saved.plan.mission.reports), 1)
            self.assertEqual(saved.plan.current.status, "blocked")
            continue_task(self.app, task, "continue", expected_attempt=2, runner=self.audit)
            self.assertTrue(get_task(self.app, task).plan.mission.done)
        self.assertEqual(len(self.calls), 2)

    def test_spawn_edit_rechecked_before_next_pass_then_one_final_playtest(self):
        path = self.spawn_repo()
        def worker(root, prompt, output, timeout, **kw):
            if kw["sandbox"] == "workspace-write":
                (root / "game.py").write_text("score = 1\n")
                return answer(output, proposed_checks=["Check movement in Player Mode"])
            if "score = 0" in (root / "game.py").read_text():
                return answer(output, edit_plan={"path":"game.py", "replacements":[{"before":"0","after":"1"}]})
            return self.audit(root, prompt, output, timeout, **kw)
        def push(*args):
            self.commit()
            return "Spawn dev updated to abcdef123456."
        with patch("astral.objectives.refresh_world", return_value="Fake dev verified"), patch(
                "astral.objectives.send_to_dev", side_effect=push) as sent:
            task = objective(self.app, self.repo, REQUEST, worker, documents=DOCS)
        history = get_task(self.app, task)
        sent.assert_called_once()
        self.assertTrue(history.plan.mission.done)
        self.assertEqual(history.plan.current.kind, "playtest")
        self.assertIn("Check movement in Player Mode", history.plan.current.checks)
        self.assertEqual(history.plan.playtest_revision, git(path, "rev-parse", "HEAD").decode().strip())
        self.assertEqual(len(history.attempts), 4)
        continue_task(self.app, task, f"Sign off checks at {history.plan.playtest_revision}\n"
                      "Movement passed\nTouch passed", expected_attempt=4, runner=self.fail)
        signed = get_task(self.app, task).plan
        self.assertTrue(signed.signed_off)
        self.assertFalse(signed.mission.pending)

    def test_handoff_report_and_verified_return_resume_the_design(self):
        def writer(root, prompt, output, timeout, **kw):
            output.write_text(json.dumps({"prompts":["Build the bridge."]}))
            return ProcessResult(0)
        task = objective(self.app, self.repo, REQUEST, lambda r,p,o,t,**kw: answer(
            o, savi_followup="Build a bridge"), documents=DOCS, savi_writer=writer)
        history = get_task(self.app, task)
        self.assertEqual(history.plan.current.kind, "build")
        continue_task(self.app, task, "Savi response: bridge ready", expected_attempt=2, runner=self.fail)
        self.assertEqual(get_task(self.app, task).plan.current.kind, "build")
        (self.repo / "bridge.py").write_text("bridge = True\n")
        self.commit()
        def inspector(root, prompt, output, timeout, **kw):
            if "delivery_files" in prompt:
                return answer(output, delivery_files=["bridge.py"], delivery_ready=True)
            return self.audit(root, prompt, output, timeout, **kw)
        continue_task(self.app, task, "Savi finished", expected_attempt=2, runner=inspector)
        final = get_task(self.app, task)
        self.assertTrue(final.plan.mission.done)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len([p for p in final.plan.phases if p.kind == "build"]), 1)
