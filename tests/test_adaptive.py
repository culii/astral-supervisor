"""Adaptive execution with isolated SQLite, simulated balances and fake runners."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from astral.adaptive import Dispatch, DispatchBlocked
from astral.budget import ExecutionBudget
from astral.call_history import CallContext, ModelCall, list_model_calls
from astral.codex_catalog import CatalogModel
from astral.edit import git
from astral.mission import pause_requested
from astral.models import CLI_DEFAULT
from astral.objectives import objective
from astral.preferences import Behavior
from astral.quota import Allowance, Quota
from astral.replay import replay_task
from astral.runner import ProcessResult
from astral.savi import record_handoff
from astral.settings import save_execution
from astral.storage import connect
from astral.tasks import get_task, smoke, start_attempt


CATALOG = (CatalogModel("small", ("low", "medium"), ("text", "image")),
           CatalogModel("large", ("high",), ("text", "image")))
ADAPTIVE = Behavior(adaptive_execution=True)


def invalid():
    return dict(prompts=[dict(text="Build a pond.", phase=dict(provides=["pond"])),
                         dict(text="Test the pond.", phase=dict(requires=["pond"]))],
                stage_reason="Construction precedes testing.",
                references=[dict(label="Water", prompt_numbers=[9], purpose="Show the pond for construction.")])


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.now = datetime.now(timezone.utc)
        self.quota = Quota(Allowance(35, int(self.now.timestamp()) + 3600),
                           Allowance(15, int(self.now.timestamp()) + 60000), self.now, True)
        self.enterContext(patch("astral.adaptive.cached_catalog", return_value=CATALOG))
        self.enterContext(patch("astral.codex_catalog.available_models", return_value=("small", "large")))
        self.enterContext(patch("astral.savi._baseline", return_value=None))
        self.enterContext(patch("astral.savi.generate_reference", side_effect=AssertionError("Unexpected image")))
        self.read = self.enterContext(patch("astral.quota.current_quota", side_effect=lambda **kw: self.quota))
        self.calls = []
        self.answers = []
        self.writer = self.write
        self.enterContext(patch("astral.runner.run_codex", self.writer))
        self.configure()

    def configure(self, behavior=ADAPTIVE, model=""):
        save_execution(self.app, "codex", "", model, "", behavior=behavior)

    def write(self, root, prompt, output, timeout, **options):
        self.calls.append((prompt, options))
        answer = self.answers.pop(0)
        if isinstance(answer, ProcessResult):
            return answer
        output.write_text(json.dumps(answer) if not isinstance(answer, str) else answer, encoding="utf-8")
        return ProcessResult(0, usage={"input_tokens": 11, "output_tokens": 3},
                             actual_model=options.get("model"), actual_effort=options.get("effort"))

    def brief(self, *answers, **kwargs):
        self.answers.extend(answers)
        task = record_handoff(self.app, None, "Build and test a pond", "Fixture", "@fixture/garden",
                              lambda _: None, writer=self.writer, **kwargs)
        return get_task(self.app, task)

    def seed(self, *, points=1, wins=8, model="small", effort="low", category="savi_brief",
             tier="standard", size=500, recovery=True):
        with closing(connect(self.app, create=True)) as db, db:
            offset = db.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0]
            for index in range(8):
                n = offset + index + 1
                key = f"history{n}"
                start = self.now - timedelta(minutes=n * 3)
                db.execute("INSERT INTO tasks VALUES (?,?,?,NULL,NULL)", (key, str(self.app), "fixture"))
                start_attempt(db, key, 1, CLI_DEFAULT)
                db.execute("UPDATE attempts SET outcome='success' WHERE task_id=?", (key,))
                db.execute("""INSERT INTO model_calls(task_id,attempt_number,execution_phase,operation_category,
                         complexity,provider,actual_model,actual_effort,is_recovery,started_at,finished_at,prompt_chars,
                         quota_checked_at,quota_stale,five_hour_remaining,five_hour_resets_at,
                         weekly_remaining,weekly_resets_at,execution_outcome,validation_outcome,failure_class,
                         input_tokens,output_tokens)
                         VALUES (?,1,'phase',?,?,'codex',?,?,?,?,?,?,?,0,?,?,?,?,'succeeded',?,?,100,10)""",
                           (key, category, tier, model, effort, recovery, start.isoformat(),
                            (start + timedelta(seconds=10)).isoformat(), size, start.isoformat(),
                            self.quota.five_hour.remaining + n * points, self.quota.five_hour.resets_at,
                            self.quota.weekly.remaining + n * points, self.quota.weekly.resets_at,
                            "passed" if index < wins else "failed", None if index < wins else "invalid_brief"))

    def test_targeted_repair_at_35_and_15_and_no_double_count(self):
        self.seed()
        result = self.brief(invalid(), {"prompt_numbers": [1]})
        row = result.attempts[-1]
        self.assertEqual(row["outcome"], "handoff_recommended", row["diagnostic"])
        self.assertIn("Build a pond.", row["final_answer"])
        self.assertEqual(row["model_calls"], 2)
        self.assertLess(len(self.calls[1][0]), len(self.calls[0][0]) / 4)
        self.assertNotIn("previous response", self.calls[1][0])
        self.assertEqual(json.loads(row["token_usage"])["input_tokens"], 22)
        calls = list_model_calls(self.app, task_id=row["task_id"])
        self.assertEqual([(c["is_recovery"], c["validation_outcome"]) for c in calls],
                         [(0, "failed"), (1, "passed")])
        self.assertEqual(sum(c["input_tokens"] for c in calls), 22)
        self.assertEqual(sum(c["prompt_chars"] for c in calls), row["prompt_chars"])

    def test_unaffordable_and_resume_only_failed_section(self):
        self.seed(points=3)
        self.quota = replace(self.quota, weekly=replace(self.quota.weekly, remaining=10))
        row = self.brief(invalid()).attempts[-1]
        self.assertEqual(row["outcome"], "brief_failed")
        self.assertEqual(row["model_calls"], 1)
        for phrase in ("invalid prompt_numbers", "Local normalization", "insufficient", "checkpoint"):
            self.assertIn(phrase, row["diagnostic"])
        self.quota = replace(self.quota, weekly=replace(self.quota.weekly, remaining=15),
                             checked_at=datetime.now(timezone.utc))
        self.answers.append({"prompt_numbers": [1]})
        replay_task(self.app, row["task_id"], savi_writer=self.writer)
        latest = get_task(self.app, row["task_id"]).attempts[-1]
        self.assertEqual(latest["outcome"], "handoff_recommended", latest["diagnostic"])
        self.assertEqual(latest["model_calls"], 1)
        self.assertIn("Correct only", self.calls[-1][0])

    def test_no_quality_evidence_or_disabled_correction(self):
        self.seed(wins=2)
        row = self.brief(invalid()).attempts[-1]
        self.assertIn("minimum measured", row["diagnostic"])
        self.configure(replace(ADAPTIVE, automatic_recovery=False))
        self.assertIn("disabled", self.brief(invalid()).attempts[-1]["diagnostic"])
        self.assertEqual(len(self.calls), 2)

    def test_failed_patch_cannot_change_other_fields_or_repeat(self):
        self.seed()
        row = self.brief(invalid(), {"prompt_numbers": [1], "prompts": []}).attempts[-1]
        self.assertIn("change only", row["diagnostic"])
        replay_task(self.app, row["task_id"], savi_writer=self.writer)
        latest = get_task(self.app, row["task_id"]).attempts[-1]
        self.assertEqual(latest["model_calls"], 0)
        self.assertIn("already attempted", latest["diagnostic"])
        with self.assertRaisesRegex(ValueError, "persisted"):
            replay_task(self.app, row["task_id"], savi_writer=self.writer)
        self.assertEqual(len(self.calls), 2)

    def test_changed_reference_invalidates_checkpoint(self):
        image = self.app / "input.png"
        image.write_bytes(b"old")
        row = self.brief(invalid(), images=(image,)).attempts[-1]
        image.write_bytes(b"new")
        self.answers.append(dict(prompts=[dict(text="Build a pond.", phase={})]))
        replay_task(self.app, row["task_id"], savi_writer=self.writer)
        self.assertIn("Write a ready-to-paste", self.calls[-1][0])
        self.assertEqual(len(self.calls), 2)

    def test_local_guards_and_unambiguous_assignment_before_retry(self):
        feature = "starter_specialist_combat_interactions"
        draft = dict(prompts=[dict(text="Tune the runner.", phase=dict(
            requires=["runner", feature], verified_existing=["runner"], check_in_dev=[feature],
            existing_evidence={"runner": {"path": "scene.json", "anchor": "runner"}}))],
            references=invalid()["references"])
        result = self.brief(draft)
        row = result.attempts[-1]
        self.assertEqual(row["outcome"], "handoff_recommended", row["diagnostic"])
        self.assertEqual(row["model_calls"], 1)
        self.assertIn("starter specialist combat interactions", row["final_answer"])
        self.assertIn("pause the steps", row["final_answer"])
        phase = result.plan.current.handoff.prompts[0]
        self.assertNotIn("verified_existing", phase)
        self.assertEqual(set(phase["check_in_dev"]), {"runner", feature})

    def test_preserve_validation_and_secrets(self):
        draft = invalid()
        draft["prompts"].reverse()
        row = self.brief(draft).attempts[-1]
        self.assertIn("before it is built", row["diagnostic"])
        draft = invalid()
        draft["references"][0]["purpose"] = "sbk_fixture_secret"
        row = self.brief(draft).attempts[-1]
        with closing(connect(self.app)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM brief_checkpoints").fetchone()[0], 0)
        self.assertNotIn("sbk_fixture", row["diagnostic"])

    def test_disabled_preserves_legacy_tight_stop(self):
        self.configure(Behavior())
        row = self.brief(invalid()).attempts[-1]
        self.assertIn("too low for an automatic recovery", row["diagnostic"])
        self.assertEqual(row["model_calls"], 1)

    def test_recheck_exhaustion_between_draft_and_repair(self):
        self.seed()
        exhausted = replace(self.quota, ordinary_usage_allowed=False)
        self.read.side_effect = [self.quota, self.quota, exhausted]
        row = self.brief(invalid()).attempts[-1]
        self.assertIn("invalid prompt_numbers", row["diagnostic"])
        self.assertIn("unavailable", row["diagnostic"])
        self.assertEqual(len(self.calls), 1)

    def test_pins_and_infrastructure_failure(self):
        self.configure(replace(ADAPTIVE, effort="high"), "large")
        row = self.brief(ProcessResult(1, tool_failure="Offline")).attempts[-1]
        self.assertIn("Offline", row["diagnostic"])
        self.assertEqual(self.calls[0][1]["effort"], "high")
        self.assertEqual(row["requested_model"], "large")
        self.configure(replace(ADAPTIVE, effort="high"), "small")
        row = self.brief().attempts[-1]
        self.assertIn("does not advertise", row["diagnostic"])
        self.assertEqual(len(self.calls), 1)

    def test_cancelled_and_exhausted_do_not_reserve(self):
        pause = Event()
        pause.set()
        token = pause_requested.set(pause)
        try:
            row = self.brief().attempts[-1]
            self.assertIn("paused", row["diagnostic"])
        finally:
            pause_requested.reset(token)
        self.quota = replace(self.quota, weekly=Allowance(0))
        row = self.brief().attempts[-1]
        self.assertEqual(row["model_calls"], 0)
        self.assertEqual(list_model_calls(self.app), [])

    def context(self, key):
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks VALUES (?,?,?,NULL,NULL)", (key, str(self.app), "fixture"))
            start_attempt(db, key, 1, CLI_DEFAULT)
        return CallContext(self.app, key, 1, "cli", "standard")

    def test_concurrent_point_holds_and_atomic_rollback(self):
        self.quota = replace(self.quota, weekly=replace(self.quota.weekly, remaining=9))
        self.seed(category="cli_edit", recovery=False)
        contexts = [self.context(key) for key in ("one", "two")]
        gate = Dispatch(ADAPTIVE, ExecutionBudget("standard", 35, 9, True), "CLI work", "", "small")
        barrier = Barrier(2)

        def reserve(context):
            call = ModelCall(context, "cli_edit", quota=self.quota)
            barrier.wait()
            try:
                gate.reserve(call, "x" * 500, {})
            except DispatchBlocked:
                return False
            return True

        # 3.5 points of headroom can cover only one two-point reservation.
        self.configure(replace(ADAPTIVE, effort="low"))
        gate = replace(gate, behavior=replace(ADAPTIVE, effort="low"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(reserve, contexts)), 1)
        with closing(connect(self.app)) as db:
            self.assertEqual(db.execute("SELECT sum(model_calls) FROM attempts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT sum(weekly) FROM call_reservations").fetchone()[0], 2)
        context = self.context("broken")
        with patch.object(ModelCall, "_start", side_effect=sqlite3.OperationalError("offline")):
            call = ModelCall(context, "inspection", provider="claude")
            with self.assertRaises(sqlite3.OperationalError):
                gate.reserve(call, "x", {})
        self.assertIsNone(get_task(self.app, "broken").attempts[-1]["model_calls"])

    def test_real_selection_escalates_and_deescalates_between_operations(self):
        for category, model, effort in (("inspection", "large", "high"), ("implementation", "small", "low")):
            self.seed(model=model, effort=effort, category=category, recovery=False)
        ctx = self.context("dynamic")
        for operation, stage, default in (("inspection", "Inspect", "small"), ("implementation", "Edit", "large")):
            call = ModelCall(ctx, operation, quota=self.quota)
            gate = Dispatch(ADAPTIVE, ExecutionBudget("standard", 35, 15, True), stage, "")
            self.answers.append("ok")
            call.run(self.writer, self.app, "x" * 500, self.app / "out", 10, model=default, dispatch=gate)
            call.validate("passed")
        self.assertEqual([(o["model"], o["effort"]) for _, o in self.calls], [("large", "high"), ("small", "low")])

    def test_smoke_replay_override_and_limits(self):
        self.answers.append("wrong")
        key, outcome = smoke(self.app, 10, self.writer)
        self.assertEqual(outcome, "unexpected_answer")
        for _ in range(3):
            self.answers.append("wrong")
            replay_task(self.app, key, objective_runner=self.writer, override="large")
            self.assertEqual(self.calls[-1][1]["model"], "large")
        replay_task(self.app, key, objective_runner=self.writer)
        self.assertIn("phase limit", get_task(self.app, key).attempts[-1]["diagnostic"])
        self.assertEqual(len(self.calls), 4)

    def repo(self):
        root = self.app / "repo"
        root.mkdir()
        git(root, "init")
        for name in ("game.py", "hud.py", "score.py"):
            (root / name).write_text("score = 0\n")
        git(root, "add", ".")
        git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Fixture")
        return root

    def test_planning_stop_retains_findings_and_restriction(self):
        self.answers.append(dict(findings="Missing patch.", affected_files=["game.py"],
                                 remaining_work=["Implement the change."], proposed_checks=[]))
        task = objective(self.app, self.repo(), "Fix display label with Codex.", self.writer)
        first, last = get_task(self.app, task).attempts
        self.assertIn("Missing patch", first["final_answer"])
        self.assertIn("Original failure", last["diagnostic"])
        self.assertIn("unknown allowance", last["diagnostic"])
        self.assertEqual(last["model_calls"], 0)
        self.assertEqual(len(self.calls), 1)

    def test_multifile_routing_and_validation(self):
        save_execution(self.app, "codex", "small", "", "large", behavior=ADAPTIVE)
        files = ["game.py", "hud.py", "score.py"]
        report = dict(findings="Coordinated score update.", affected_files=files, proposed_checks=[])
        self.answers.extend([dict(report, remaining_work=["Implement score update."]), dict(report, remaining_work=[])])

        def worker(root, prompt, output, timeout, **options):
            if options["sandbox"] == "workspace-write":
                for path in files:
                    (root / path).write_text("score = 1\n")
            return self.write(root, prompt, output, timeout, **options)

        task = objective(self.app, self.repo(), "Update the score across the game using Codex.", worker)
        latest = get_task(self.app, task).attempts[-1]
        self.assertEqual(latest["outcome"], "success", latest["diagnostic"])
        self.assertEqual([(o["model"], o["sandbox"]) for _, o in self.calls],
                         [("small", "read-only"), ("large", "workspace-write")])
        for name in files:
            self.assertIn(name, latest["diff"])

    def test_mission_pass_does_not_retry_invalid_local_evidence(self):
        from astral.mission import Mission
        self.answers.append(dict(findings="Claim", affected_files=["missing.py"], remaining_work=[],
                                 proposed_checks=[], milestone_complete=True, pass_number=1))
        task = objective(self.app, self.repo(), "Inspect the implementation with Codex.", self.writer,
                         mission=Mission(["Check the score"]))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(get_task(self.app, task).plan.mission.done)

    def test_replay_skips_completed_inspection_only_on_same_clean_revision(self):
        repo = self.repo()
        files = ["game.py", "hud.py"]
        report = dict(findings="Update both files.", affected_files=files, proposed_checks=[])
        proposal = dict(report, remaining_work=["Implement the new score."])
        self.answers.append(proposal)
        pause = Event()

        def worker(root, prompt, output, timeout, **options):
            response = self.write(root, prompt, output, timeout, **options)
            if options["sandbox"] == "read-only":
                pause.set()
            else:
                for path in files:
                    (root / path).write_text("score = 1\n")
            return response

        token = pause_requested.set(pause)
        try:
            task = objective(self.app, repo, "Update the score across the game using Codex.", worker)
        finally:
            pause_requested.reset(token)
        latest = get_task(self.app, task).attempts[-1]
        self.assertEqual((latest["outcome"], latest["model_calls"]), ("blocked", 0))
        self.answers.append(dict(report, remaining_work=[]))
        replay_task(self.app, task, objective_runner=worker)
        latest = get_task(self.app, task).attempts[-1]
        self.assertEqual(latest["outcome"], "success", latest["diagnostic"])
        self.assertEqual([o["sandbox"] for _, o in self.calls], ["read-only", "workspace-write"])

    def test_stale_project_and_new_scope_cannot_resume_old_draft(self):
        repo = self.repo()
        for change in ("revision", "instructions"):
            self.answers.append(invalid())
            task = record_handoff(self.app, repo, "Build a pond", "Fixture", None, lambda _: None,
                                  writer=self.writer)
            if change == "revision":
                (repo / "hud.py").write_text("score = 3\n")
                git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-am", "Changed")
            else:
                from astral.replay import save_task_feedback
                save_task_feedback(self.app, task, 1, "Use a different shape.")
            self.answers.append(dict(prompts=[dict(text="Build a pond.", phase={})]))
            replay_task(self.app, task, savi_writer=self.writer)
            self.assertIn("Write a ready-to-paste", self.calls[-1][0])
            self.assertEqual(get_task(self.app, task).attempts[-1]["outcome"], "handoff_recommended")

    def test_no_paid_repair_when_other_protections_would_fail(self):
        self.seed()
        draft = invalid()
        draft["references"].append(dict(purpose="Use the style in design.md", prompt_numbers=[1]))
        row = self.brief(draft, {"prompt_numbers": [1]}).attempts[-1]
        self.assertEqual(row["outcome"], "brief_failed")
        self.assertIn("source-document", row["diagnostic"])
        self.assertEqual(row["model_calls"], 1)

    def test_complete_validation_after_merge(self):
        from astral.savi_construction import validate_phase_order
        self.seed()
        with patch("astral.savi.validate_phase_order", wraps=validate_phase_order) as check:
            row = self.brief(invalid(), {"prompt_numbers": [1]}).attempts[-1]
        self.assertEqual(check.call_count, 2)
        self.assertEqual(row["outcome"], "handoff_recommended")

    def test_image_tool_uses_its_own_selection_and_same_phase_budget(self):
        from astral.savi_image import generate_reference, write_flower_reference

        def render(root, prompt, output, timeout, **options):
            source = root / "concept.png"
            write_flower_reference(source)
            self.answers.append({"image_path": str(source)})
            return self.write(root, prompt, output, timeout, **options)

        def generate(path, prompt, **kwargs):
            return generate_reference(path, prompt, runner=render, **kwargs)

        with patch("astral.savi.generate_reference", generate), patch("astral.adaptive.cached_catalog",
                return_value=(CatalogModel("small", ("low",)), CATALOG[1])):
            row = self.brief(dict(prompts=[dict(text="Build the pond.", phase={})],
                                  image_prompts=[dict(prompt="A pond", prompt_numbers=[1],
                                                      purpose="Guide placement.")])).attempts[-1]
        self.assertEqual(row["model_calls"], 2)
        self.assertEqual([o["model"] for _, o in self.calls], ["small", "large"])
        self.assertEqual([c["operation_category"] for c in list_model_calls(self.app)],
                         ["savi_brief", "savi_reference_image"])

    def test_missing_plan_can_escalate_read_only_once_with_evidence(self):
        self.seed(model="large", effort="high", category="inspection", tier="simple", size=3800)
        self.answers.extend([dict(findings="Missing patch.", affected_files=["game.py"],
                                  remaining_work=["Implement the change."], proposed_checks=[]),
                             dict(findings="Need the label.", affected_files=["game.py"], remaining_work=[],
                                  proposed_checks=[], blocker="The label is missing.")])
        with patch("astral.objectives.run_codex", self.writer), patch(
                "astral.objectives.available_models", return_value=("small", "large")), patch(
                "astral.objectives.current_quota", return_value=self.quota):
            task = objective(self.app, self.repo(), "Fix display label with Codex.", self.writer)
        latest = get_task(self.app, task).attempts[-1]
        self.assertEqual([o["model"] for _, o in self.calls], ["small", "large"], latest["diagnostic"])
        self.assertEqual([o["sandbox"] for _, o in self.calls], ["read-only", "read-only"])
        self.assertEqual(latest["outcome"], "blocked")
        self.assertIn("label is missing", latest["diagnostic"])

    def test_edit_and_mandatory_review_use_independent_pins(self):
        save_execution(self.app, "codex", "large", "small", "", behavior=ADAPTIVE)
        report = dict(findings="Checked", affected_files=["game.py", "hud.py"],
                      remaining_work=[], proposed_checks=[])
        self.answers.extend([report, report])

        def worker(root, prompt, output, timeout, **options):
            if options["sandbox"] == "workspace-write":
                (root / "game.py").write_text("score = 2\n")
            return self.write(root, prompt, output, timeout, **options)

        task = objective(self.app, self.repo(), 'Replace "score = 0" with "score = 2" in game.py', worker)
        latest = get_task(self.app, task).attempts[-1]
        self.assertEqual(latest["outcome"], "success", latest["diagnostic"])
        self.assertEqual([(o["model"], o["sandbox"]) for _, o in self.calls],
                         [("small", "workspace-write"), ("large", "read-only")])
        self.assertEqual(latest["objective_stage"], "Review")

    def test_formatting_and_missing_evidence_do_not_escalate(self):
        text = json.dumps({"prompts": [{"text": "Build a pond.", "phase": {}}]})
        row = self.brief("```json\n" + text + "\n```").attempts[-1]
        self.assertEqual(row["outcome"], "handoff_recommended")
        row = self.brief("{broken").attempts[-1]
        self.assertIn("Invalid JSON", row["diagnostic"])
        self.assertEqual(list_model_calls(self.app)[-1]["failure_class"], "invalid_format")
        self.answers.append(dict(findings="No runtime capture.", affected_files=["game.py"],
                                 remaining_work=["Implement changes."], proposed_checks=[],
                                 needs_external_evidence=True))
        task = objective(self.app, self.repo(), "Fix display label with Codex.", self.writer)
        call, = list_model_calls(self.app, task_id=task)
        self.assertEqual(call["failure_class"], "unavailable_evidence")
        self.assertEqual(call["validation_outcome"], "inconclusive")
        self.assertEqual(len(self.calls), 3)
