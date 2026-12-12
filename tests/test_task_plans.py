"""All execution is against private databases, disposable Git repositories and fake workers."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.memory import search_memory
from astral.objectives import objective
from astral.plan_recovery import recover_interrupted
from astral.plan_workflow import record_checks
from astral.plans import Evidence, get_plan
from astral.replay import continue_task, replay_task, save_task_feedback
from astral.runner import ProcessResult
from astral.storage import ATTEMPT_SCHEMA, DATABASE, TASK_SCHEMA, connect
from astral.tasks import get_task


def result(output, **fields):
    data = dict(findings="Fixture inspection", affected_files=["game.py"], remaining_work=[], proposed_checks=[])
    output.write_text(json.dumps(dict(data, **fields)))
    return ProcessResult(0)


class PlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Path(temp.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        git(self.repo, "init")
        (self.repo / "game.py").write_text("score = 0\n")
        self.commit("Initial")
        self.calls = []
        self.request = 'Change "score = 0" to "score = 1" in game.py'
        self.mixed = "Inspect the project then Savi build a forest level"

    def commit(self, message):
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def worker(self, root, prompt, output, timeout, **options):
        self.calls.append(prompt.split()[0])
        if options["sandbox"] == "workspace-write":
            (root / "game.py").write_text("score = 1\n")
        return result(output, preparation_ready=True, post_build_checks=["Check the gate in Player Mode"])

    def writer(self, root, prompt, output, timeout, **options):
        self.calls.append("draft")
        output.write_text(json.dumps({"prompts": ["Build the forest and check the gate."]}))
        return ProcessResult(0)

    def managed(self):
        path = self.app / ".astral/worlds/owner/game"
        path.parent.mkdir(parents=True)
        self.repo.rename(path)
        self.repo = path
        git(path, "remote", "add", "origin", "https://git.spawn.co/@owner/game.git")
        self.enterContext(patch("astral.objectives.refresh_world", return_value="Fixture dev verified"))
        self.deploy = self.enterContext(patch("astral.objectives.send_to_dev",
                                              return_value="Spawn dev updated to abcdef123456."))

    def test_direct_reopen_and_reads_are_local(self):
        task = objective(self.app, self.repo, self.request, runner=self.worker)
        with patch("astral.objectives.objective_model", side_effect=AssertionError), patch(
                "astral.objectives.refresh_world", side_effect=AssertionError), patch(
                "astral.runner.run_codex", side_effect=AssertionError):
            plan = get_plan(self.app, task)
            self.assertEqual(plan, get_task(self.app, task).plan)
            self.assertEqual(get_plan(self.app, task, 1), plan)
            self.assertEqual(search_memory(self.app, self.repo, None, "score")[0].number, 1)
        self.assertEqual(self.calls, ["Edit"])
        self.assertEqual((plan.original_objective, plan.effective_objective), (self.request, self.request))
        self.assertEqual(plan.workspace, str(self.repo))
        self.assertEqual(plan.route, "direct")
        self.assertEqual(len(plan.phases), 1)
        phase, = plan.phases
        self.assertEqual((phase.attempts, phase.status), ([1], "completed"))
        self.assertEqual(phase.evidence[-1].kind, "local_checks")
        self.assertIsNone(plan.current)
        self.assertEqual(plan.outstanding_checks, [])

    def test_mixed_reopen_block_unchanged_delivery_resume_and_sign_off(self):
        self.managed()

        def prepare(root, prompt, output, timeout, **options):
            return result(output, preparation_ready=True, post_build_checks=["Walk the gate"],
                          work_split=dict(direct_scope="Integrate scoring after construction",
                                          savi_scope="Build the forest", reason="The gate must exist first"))

        task = objective(self.app, self.repo, self.mixed, runner=prepare, savi_writer=self.writer)
        plan = get_plan(self.app, task)
        self.assertEqual(plan.world, "@owner/game")
        self.assertEqual(plan.route, "mixed")
        self.assertEqual([p.kind for p in plan.phases], ["prepare", "brief", "build", "verify", "deploy", "playtest"])
        self.assertEqual([p.status for p in plan.phases], ["completed", "completed", "awaiting_savi",
                                                            "pending", "pending", "pending"])
        self.assertEqual(plan.phases[1].handoffs, [2])
        self.assertEqual(plan.phases[2].dependencies, [plan.phases[1].phase_id])
        self.assertIn("Walk the gate", plan.outstanding_checks)
        self.assertEqual(plan, get_task(self.app, task).plan)

        def integration(root, prompt, output, timeout, **options):
            if options["sandbox"] == "workspace-write":
                return self.worker(root, prompt, output, timeout, **options)
            return result(output, delivery_files=["gate.py"], edit_plan={
                "path": "game.py", "replacements": [{"before": "score = 0", "after": "score = 1"}]})

        continue_task(self.app, task, "Savi finished.", expected_attempt=2, runner=integration)
        blocked = get_plan(self.app, task)
        self.assertEqual(blocked.current.status, "blocked")
        self.assertEqual(blocked.current.phase_id, plan.current.phase_id)
        self.assertIn("creator_report", [e.kind for e in blocked.current.evidence])
        self.assertNotIn("delivery_checked", [e.kind for e in blocked.current.evidence])
        self.deploy.assert_not_called()
        (self.repo / "gate.py").write_text("gate = True\n")
        revision = self.commit("Fixture construction")
        replay_task(self.app, task, objective_runner=integration)
        reopened = get_task(self.app, task)
        after = reopened.plan
        self.assertEqual([p.phase_id for p in after.phases], [p.phase_id for p in plan.phases])
        self.assertEqual(after.phases[2].dev_revision, revision)
        self.assertEqual(after.phases[3].attempts, [4, 5])
        self.assertEqual(after.phases[4].dev_revision, "abcdef123456")
        self.assertEqual(after.current.status, "awaiting_creator_input")
        self.assertEqual(after.next_action[0], "creator")
        self.deploy.assert_called_once()
        checks = {"Walk the gate": "Scoring changed once when passing the gate."}
        for wrong in (None, "deadbeef"):
            with self.assertRaises(ValueError):
                record_checks(self.app, task, after.current.phase_id, checks, expected_attempt=5, dev_revision=wrong)
        with self.assertRaises(ValueError):
            continue_task(self.app, task, "Sign off checks at abcdef123456", expected_attempt=5, runner=self.fail)
        continue_task(self.app, task, "Sign off checks at abcdef123456\n" + checks["Walk the gate"],
                      expected_attempt=5, runner=self.fail)
        done = get_plan(self.app, task)
        self.assertIsNone(done.current)
        self.assertEqual(len(get_task(self.app, task).attempts), 5)
        self.assertEqual(get_plan(self.app, task).phases[-1].evidence[-1].kind, "gameplay_checked")

    def test_savi_only_after_question_and_return_checks_local_changes(self):
        task = objective(self.app, self.repo, "Use Savi to build a forest", runner=self.fail, savi_writer=self.writer)
        before = get_plan(self.app, task)
        continue_task(self.app, task, "What next?", expected_attempt=1, runner=self.worker)
        self.assertEqual(get_plan(self.app, task).current.phase_id, before.current.phase_id)
        (self.repo / "game.py").write_text("score = 2\n")
        self.commit("Forest")
        continue_task(self.app, task, "Savi finished.", expected_attempt=2, runner=self.worker, savi_writer=self.fail)
        plan = get_plan(self.app, task)
        self.assertEqual(plan.current.kind, "playtest")
        self.assertEqual(self.calls, ["draft", "Answer", "Inspect"])
        self.assertEqual(plan.phases[2].evidence[-1].kind, "inspection")
        self.assertIsNone(plan.phases[1].dev_revision)

    def test_integration_can_add_a_dependent_second_construction_pass(self):
        task = objective(self.app, self.repo, self.mixed, runner=self.worker, savi_writer=self.writer)
        (self.repo / "forest.py").write_text("gate = True\n")
        self.commit("Build the forest")

        def integration(root, prompt, output, timeout, **options):
            if options["sandbox"] == "read-only":
                return result(output, delivery_files=["forest.py"], edit_plan={
                    "path": "game.py", "replacements": [{"before": "score = 0", "after": "score = 1"}]})
            (root / "game.py").write_text("score = 1\n")
            return result(output, savi_followup="Build signs using the integrated score.")

        continue_task(self.app, task, "Savi finished the forest.", expected_attempt=2,
                      runner=integration, savi_writer=self.writer)
        plan = get_plan(self.app, task)
        self.assertEqual(plan.version, 2)
        self.assertEqual([p.handoffs for p in plan.phases if p.kind == "brief"], [[2], [5]])
        self.assertEqual(plan.current.status, "awaiting_savi")
        self.assertIn("signs", plan.current.deliverable)
        self.assertIn("Check the gate in Player Mode", plan.outstanding_checks)
        self.assertEqual(get_plan(self.app, task, 1).phases[3].status, "completed")
        self.assertEqual(plan.phases[5].dependencies, [plan.phases[3].phase_id])
        (self.repo / "signs.py").write_text("display = True\n")
        self.commit("Add signs")
        def verify(root, prompt, output, timeout, **options):
            self.assertEqual(options["sandbox"], "read-only")
            return result(output, delivery_files=["signs.py"])
        continue_task(self.app, task, "Savi finished the signs.", expected_attempt=5, runner=verify,
                      savi_writer=self.fail)
        self.assertEqual(get_plan(self.app, task).current.kind, "playtest")

    def test_circular_missing_and_unmet_dependencies_and_invalid_evidence(self):
        task = objective(self.app, self.repo, self.mixed, runner=self.worker)
        plan = get_plan(self.app, task)
        phase = plan.current
        other = plan.phases[-1]
        with self.assertRaises(ValueError):
            plan.transition(other, "completed", Evidence(1, 1, "gameplay_checked"))
        plan.transition(phase, "running")
        with self.assertRaises(ValueError):
            plan.transition(phase, "completed", Evidence(1, 2, "handoff_prepared"))
        for dep in [other.phase_id, phase.phase_id, "unknown"]:
            phase.dependencies = [dep]
            with self.assertRaises(ValueError):
                plan.validate()
            with self.assertRaises(ValueError):
                plan.transition(phase, "completed", Evidence(1, 2, "delivery_checked"))
        with closing(connect(self.app)) as db, db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO phase_evidence VALUES (?,1,?,99,'answer','',NULL)", (task, phase.phase_id))

    def test_feedback_replaces_future_preserves_completed_and_original_attempts(self):
        task = objective(self.app, self.repo, self.mixed, runner=self.worker, savi_writer=self.writer)
        first = get_task(self.app, task)
        feedback = "Instead put a lake beside the forest."
        save_task_feedback(self.app, task, 2, "Preserve the gate.")
        self.assertEqual(first.plan, get_plan(self.app, task))
        saved = [dict(row) for row in get_task(self.app, task).attempts]
        continue_task(self.app, task, feedback, expected_attempt=2, runner=self.fail, savi_writer=self.writer)
        history = get_task(self.app, task)
        plan = history.plan
        self.assertEqual([dict(row) for row in history.attempts[:2]], saved)
        self.assertEqual(first.plan, get_plan(self.app, task, 1))
        self.assertEqual((plan.version, plan.reason), (2, feedback))
        self.assertEqual(plan.original_objective, self.mixed)
        self.assertIn(feedback, plan.effective_objective)
        self.assertEqual(plan.phases[:2], first.plan.phases[:2])
        self.assertEqual(plan.phases[2].status, "superseded")
        self.assertNotEqual(plan.current.phase_id, first.plan.current.phase_id)
        self.assertEqual(plan.current.status, "awaiting_savi")
        self.assertEqual([p.handoffs for p in plan.phases if p.kind == "brief"], [[2], [3]])

    def test_interrupt_during_deployment_retains_local_proof_and_never_repeats(self):
        self.managed()
        self.deploy.side_effect = KeyboardInterrupt
        ids = []
        with self.assertRaises(KeyboardInterrupt):
            objective(self.app, self.repo, self.request, runner=self.worker, on_started=ids.append)
        self.assertEqual(recover_interrupted(self.app), [])
        history = get_task(self.app, ids[0])
        self.assertEqual(history.attempts[0]["outcome"], "blocked")
        self.assertIn("+score = 1", history.attempts[0]["diff"])
        self.assertEqual(history.plan.phases[0].status, "completed")
        self.assertEqual((history.plan.current.kind, history.plan.current.status), ("deploy", "blocked"))
        self.deploy.assert_called_once()

    def test_direct_feedback_expands_to_mixed_without_rewriting_prior_attempt(self):
        task = objective(self.app, self.repo, "Improve scoring code", runner=self.worker)
        first = get_task(self.app, task)
        self.assertEqual(first.plan.route, "direct")
        continue_task(self.app, task, self.mixed, expected_attempt=1, runner=self.worker, savi_writer=self.writer)
        second = get_task(self.app, task)
        self.assertEqual(first.plan, get_plan(self.app, task, 1))
        self.assertEqual(dict(second.attempts[0]), dict(first.attempts[0]))
        self.assertEqual(second.plan.route, "mixed")
        self.assertEqual(second.plan.current.status, "awaiting_savi")
        self.assertEqual(second.plan.phases[0].status, "superseded")
        self.assertEqual(second.plan.reason, self.mixed)

    def test_stop_after_preparation_replay_only_drafts_brief(self):
        ids = []
        def stop(message):
            if ids and get_task(self.app, ids[0]).attempts[-1]["outcome"] == "preparation_complete":
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            objective(self.app, self.repo, self.mixed, runner=self.worker, savi_writer=self.fail,
                      on_started=ids.append, notify=stop)
        task = ids[0]
        saved = get_plan(self.app, task)
        self.assertEqual((saved.current.kind, saved.current.status), ("brief", "ready"))
        replay_task(self.app, task, objective_runner=self.fail, savi_writer=self.writer)
        self.assertEqual(get_plan(self.app, task).current.status, "awaiting_savi")
        self.assertEqual(self.calls, ["Inspect", "draft"])

    def test_failed_brief_cannot_release_construction(self):
        def failure(*args, **kwargs):
            return ProcessResult(1)
        task = objective(self.app, self.repo, self.mixed, runner=self.worker, savi_writer=failure)
        plan = get_plan(self.app, task)
        self.assertEqual((plan.current.kind, plan.current.status), ("brief", "failed"))
        self.assertEqual(plan.current.handoffs, [])
        self.assertEqual(plan.phases[2].status, "pending")

    def test_reattempt_after_savi_only_inspection_blocker_never_redrafts(self):
        task = objective(self.app, self.repo, "Use Savi to build the forest", runner=self.fail,
                         savi_writer=self.writer)
        continue_task(self.app, task, "Savi finished.", expected_attempt=1,
                      runner=lambda *a, **kw: ProcessResult(1))
        self.assertEqual(get_plan(self.app, task).current.status, "blocked")
        (self.repo / "game.py").write_text("score = 10\n")
        self.commit("Forest")
        replay_task(self.app, task, objective_runner=self.worker, savi_writer=self.fail)
        self.assertEqual(get_plan(self.app, task).current.kind, "playtest")
        self.assertEqual(self.calls, ["draft", "Inspect"])

    def test_dead_process_reconciled_once_live_process_untouched(self):
        code = """
import os, sys
from pathlib import Path
from astral.objectives import objective
from astral.plan_recovery import recover_interrupted
app = Path(sys.argv[1])
def stop(task):
    assert not recover_interrupted(app)
    print(task, flush=True)
    os._exit(0)
objective(app, app / 'repo', 'Inspect the project', runner=lambda *a: None, on_started=stop)
"""
        task = subprocess.check_output([sys.executable, "-c", code, str(self.app)], text=True, timeout=20).strip()
        self.assertEqual(get_plan(self.app, task).current.status, "running")
        self.assertEqual(recover_interrupted(self.app), [(task, 1)])
        self.assertEqual(recover_interrupted(self.app), [])
        self.assertEqual(get_plan(self.app, task).current.status, "blocked")
        self.assertEqual(len(get_task(self.app, task).attempts), 1)

    def test_pre_plan_database_migrates_without_synthetic_records(self):
        path = self.app / DATABASE
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(TASK_SCHEMA)
            db.execute(ATTEMPT_SCHEMA)
            db.execute("INSERT INTO tasks VALUES('legacy',?,'Old request',NULL,NULL)", (str(self.repo),))
            db.execute("INSERT INTO attempts(task_id,number,started_at,outcome) VALUES('legacy',1,'2020','success')")
        history = get_task(self.app, "legacy")
        self.assertIsNone(history.plan)
        self.assertIsNone(history.attempts[0]["verification"])
        with closing(connect(self.app)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM phase_evidence").fetchone()[0], 0)
