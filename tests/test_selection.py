"""No provider access. Synthetic tasks, isolated account deltas and disposable SQLite."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from astral import codex_catalog
from astral.allowance import WindowPlan
from astral.call_history import list_model_calls
from astral.codex_catalog import CatalogModel
from astral.estimation import Operation
from astral.preferences import Behavior
from astral.quota import Allowance, Quota
from astral.selection import BALANCED, ECONOMY, PERFORMANCE, Policy, Task, preview
from astral.storage import connect


NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
OP = Operation(None, None, "inspection", "simple", 1200)
TASK = Task(OP, request="Inspect a small change")
LUNA = "gpt-6-luna"
NEW = "future-family-v34"
CATALOG = (CatalogModel(LUNA, ("low", "high")), CatalogModel(NEW, ("low", "medium"), ("text", "image")))
REPAIR = replace(TASK, calls_left=2, correction_chars=1800)


def report(short=85, week=85, *, hours=1, days=.25, ago=0):
    return Quota(Allowance(short, int((NOW + timedelta(hours=hours)).timestamp())),
                 Allowance(week, int((NOW + timedelta(days=days)).timestamp())), NOW - timedelta(minutes=ago), True)


def history(*groups, remaining=25):
    """Each group gives model, effort, passes, tokens, points/window, recovery and sample count."""
    rows = []
    balance = remaining
    for model, effort, passes, tokens, points, retry, n in groups:
        for i in range(n):
            minutes = 3 * (len(rows) + 1)
            start = NOW - timedelta(minutes=minutes)
            row = dict(task_id=f"t{len(rows)}", attempt_number=1, execution_phase="phase",
                       provider="codex", operation_category=OP.category, complexity=OP.complexity,
                       actual_model=model, requested_model=model, actual_effort=effort, requested_effort=effort,
                       prompt_chars=1800 if retry else OP.prompt_chars, is_recovery=int(retry),
                       started_at=start.isoformat(), finished_at=(start + timedelta(seconds=20)).isoformat(),
                       execution_outcome="succeeded", validation_outcome="passed" if i < passes else "failed",
                       failure_class=None if i < passes else "missing_plan", input_tokens=tokens // 2,
                       output_tokens=tokens - tokens // 2, cached_input_tokens=None, uncached_input_tokens=None,
                       reasoning_tokens=None, quota_checked_at=None, quota_stale=None)
            if points:
                balance += points
                assert balance <= 100
                snapshot = report(balance, balance, ago=minutes)
                row.update(quota_checked_at=start.isoformat(), quota_stale=0, five_hour_remaining=balance,
                           weekly_remaining=balance, five_hour_resets_at=snapshot.five_hour.resets_at,
                           weekly_resets_at=snapshot.weekly.resets_at)
            rows.append(row)
    return rows


LOW = (LUNA, "low", 6, 100, 1, False, 10)
HIGH = (LUNA, "high", 10, 140, 2, False, 10)
RETRY = (LUNA, "high", 9, 300, 4, True, 10)


def decide(rows=(), task=TASK, catalog=CATALOG, quota=report(), **kwargs):
    return preview(task, catalog, rows, now=NOW, quota=quota, **kwargs)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        for target in ("astral.codex_catalog.read_catalog", "astral.quota.read_quota", "subprocess.Popen"):
            self.enterContext(patch(target, side_effect=AssertionError("Provider access")))

    def test_higher_initial_effort_beats_expensive_correction(self):
        result = decide(history(LOW, HIGH, RETRY), REPAIR, quota=report(25, 25))
        self.assertEqual((result.legacy.model, result.legacy.effort), (LUNA, "low"))
        self.assertEqual(result.selected.first.effort, "high")
        self.assertEqual(result.selected.tokens_per_success, 140)
        repaired, = [p for p in result.alternatives if p.recovery]
        self.assertEqual(repaired.first.evidence.mean_tokens, 100)
        self.assertEqual(repaired.recovery.effort, "high")
        self.assertAlmostEqual(repaired.expected_tokens, 220)
        self.assertAlmostEqual(repaired.probability, .96)
        self.assertAlmostEqual(repaired.tokens_per_success, 220 / .96)
        self.assertAlmostEqual(repaired.points_per_success["weekly"], 2.6 / .96)
        self.assertEqual(repaired.recovery_affordability, "affordable")
        json.dumps(asdict(result), allow_nan=False)

    def test_low_is_sufficient_then_another_family_wins(self):
        rows = history((LUNA, "low", 10, 100, 0, False, 10), HIGH)
        self.assertEqual(decide(rows).selected.first.effort, "low")
        alternate = history((NEW, "medium", 10, 70, 0, False, 10))
        result = decide(rows + alternate)
        self.assertEqual((result.selected.first.model, result.selected.first.effort), (NEW, "medium"))
        self.assertEqual(result.selected.tokens_per_success, 70)
        self.assertEqual(len(result.alternatives), 3)
        self.assertEqual(decide(rows + alternate, catalog=CATALOG[:1]).selected.first.model, LUNA)
        self.assertEqual(decide(rows + alternate, catalog=CATALOG[1:]).selected.first.model, NEW)
        self.assertIsNone(decide(catalog=()).selected)

    def test_measured_subscription_pressure_can_outweigh_tokens(self):
        rows = history((LUNA, "low", 10, 100, 3, False, 10), HIGH)
        result = decide(rows, quota=report(25, 25))
        self.assertEqual(result.selected.first.effort, "high")
        self.assertIn("headroom", result.rationale)
        self.assertEqual(result.selected.points_per_success["five_hour"], 2)

    def test_targeted_recovery_and_real_slot_limit(self):
        rows = history(LOW, RETRY)
        quota = report(25, 25)
        result = decide(rows, REPAIR, quota=quota)
        self.assertEqual(result.selected.recovery.effort, "high")
        self.assertEqual(result.selected.recovery.evidence.probability, .9)
        for options in (dict(task=replace(REPAIR, calls_left=1)), dict(task=TASK),
                        dict(task=REPAIR, policy=Policy(max_recoveries=0))):
            single = decide(rows, quota=quota, **options).selected
            self.assertIsNone(single.recovery)
            self.assertEqual(single.recovery_affordability, "restricted")
        self.assertIsNone(decide(rows, replace(TASK, calls_left=0)).selected)

    def test_switch_model_only_for_targeted_repair_when_it_improves_completion_cost(self):
        correction = (NEW, "medium", 10, 50, 1, True, 10)
        result = decide(history(LOW, HIGH, correction), REPAIR, quota=report(25, 25))
        self.assertEqual(result.selected.first.model, LUNA)
        self.assertEqual(result.selected.first.effort, "low")
        self.assertEqual(result.selected.recovery.model, NEW)
        self.assertEqual(result.selected.tokens_per_success, 120)
        self.assertEqual(result.selected.probability, 1)
        self.assertAlmostEqual(result.selected.points_per_success["five_hour"], 1.4)
        pinned = replace(REPAIR, operation=replace(OP, model=LUNA))
        result = decide(history(LOW, HIGH, correction), pinned, quota=report(25, 25))
        self.assertEqual(result.selected.first.effort, "high")
        self.assertIsNone(result.selected.recovery)

    def test_recovery_requires_its_own_quality_evidence_even_with_enough_points(self):
        rows = history(LOW, RETRY)
        for row in rows:
            row["output_tokens"] = None
        result = decide(rows, REPAIR, quota=report(25, 25))
        self.assertEqual(result.selected.recovery.effort, "high")
        self.assertIsNone(result.selected.expected_tokens)
        self.assertAlmostEqual(result.selected.points_per_success["weekly"], 2.6 / .96)
        # The combined path would reach 96%, but the correction alone only reaches 90%.
        result = decide(rows, REPAIR, quota=report(25, 25), policy=Policy(minimum_success=.95))
        self.assertIsNone(result.selected)
        self.assertIn("No targeted correction", " ".join(result.restrictions))

    def test_budget_must_cover_whole_path_in_both_windows(self):
        rows = history(LOW, RETRY)
        for name in ("weekly", "five_hour"):
            # 5.5 points left. First fits, combined upper signal is 2 + 5.
            policy = Policy(**{name: WindowPlan(reserve=19)})
            result = decide(rows, REPAIR, quota=report(25, 25), policy=policy)
            self.assertIsNone(result.selected.recovery)
            self.assertEqual(result.selected.recovery_affordability, "insufficient")
        no_cost = decide(history((LUNA, "low", 6, 100, 0, False, 10)), REPAIR)
        self.assertEqual(no_cost.selected.recovery_affordability, "unknown")
        self.assertIsNone(no_cost.selected.recovery)
        self.assertIsNone(decide(rows, REPAIR, quota=report(25, 25),
                                 policy=Policy(weekly=WindowPlan(reserve=25))).selected)

    def test_recovery_rechecks_affordability_and_avoids_repeats(self):
        rows = history(RETRY)
        retry = replace(TASK, operation=replace(OP, recovery=True, prompt_chars=1800),
                        previous_failure="missing_plan", targeted=True)
        result = decide(rows, retry, quota=report(25, 25))
        self.assertEqual(result.selected.first.effort, "high")
        self.assertIsNone(result.selected.recovery)
        self.assertIsNone(decide(rows, retry, quota=None).selected)
        self.assertIsNone(decide(rows, retry, quota=report(15, 25)).selected)
        for change in (dict(targeted=False), dict(recoveries_used=1), dict(previous_failure="tool_failure"),
                       dict(previous_failure="worker_blocked"), dict(previous_failure="interrupted")):
            self.assertIsNone(decide(rows, replace(retry, **change), quota=report(25, 25)).selected)
        poor = history((LUNA, "high", 1, 100, 1, True, 10))
        self.assertIsNone(decide(poor, retry, quota=report(25, 25)).selected)

    def test_cold_start_and_small_samples_do_not_redirect(self):
        sparse = history((NEW, "medium", 7, 10, 0, False, 7))
        for rows in ([], sparse, sparse * 10):
            result = decide(rows)
            self.assertEqual(result.confidence, "low")
            self.assertEqual(result.selected.first.model, result.legacy.model)
            self.assertIsNone(result.selected.probability)
            self.assertIsNone(result.selected.tokens_per_success)
            self.assertEqual(result.selected.first.resources.usage.overall.input_tokens.confidence, "prior")
            self.assertIn("Insufficient", result.rationale)
        self.assertIsNone(decide(sparse, policy=Policy(minimum_success=.8)).selected)

    def test_confounded_outcomes_do_not_train_success_or_cost(self):
        rows = history(LOW)
        reasons = ("verification_failed", "invalid_output", "local_validation_error", "provider_failure",
                   "dispatch_error", "model_mismatch", "worker_blocked", "missing_information", "tool_failure",
                   "budget_restriction", "interrupted", "timeout", "unclassified")
        extras = [dict(rows[0], task_id=reason, validation_outcome="failed", failure_class=reason,
                       input_tokens=10**8) for reason in reasons]
        extras += [dict(rows[0], task_id="another", actual_effort=None),
                   dict(rows[0], task_id="question", attempt_outcome="needs_clarification"),
                   dict(rows[0], task_id="future", finished_at=(NOW + timedelta(hours=1)).isoformat()),
                   dict(rows[0], task_id="mismatch", actual_model="different"),
                   dict(rows[0], task_id="large", prompt_chars=120000),
                   dict(rows[0], task_id="other", operation_category="answer"),
                   dict(rows[0], task_id="new", complexity="complex"),
                   dict(rows[0], task_id="other-provider", provider="claude")]
        evidence = decide(extras + rows).selected.first.evidence
        self.assertEqual((evidence.passes, evidence.failures, evidence.mean_tokens), (6, 4, 100))
        self.assertEqual(set(evidence.excluded), {*reasons, "unconfirmed", "needs_clarification"})

    def test_recent_tasks_and_size_matching_prevent_leakage(self):
        rows = history((LUNA, "low", 64, 100, 0, False, 80))
        small = decide(rows)
        self.assertEqual(small.selected.first.evidence.passes, 64)
        self.assertEqual(small.selected.first.evidence.failures, 0)
        large = decide(rows, replace(TASK, operation=replace(OP, prompt_chars=50000)))
        self.assertIsNone(large.selected.probability)
        self.assertGreater(large.selected.first.resources.usage.overall.input_tokens.typical, 20000)

    def test_unobserved_costs_do_not_override_stronger_success_evidence(self):
        rows = history(LOW, HIGH)
        for row in rows:
            if row["actual_effort"] == "high":
                row["output_tokens"] = None
        result = decide(rows, quota=None)
        self.assertEqual(result.selected.first.effort, "high")
        self.assertIsNone(result.selected.tokens_per_success)
        self.assertEqual(result.selected.first_affordability, "unknown")

    def test_legacy_cli_and_savi_routes_use_the_given_snapshot(self):
        catalog = (*CATALOG, CatalogModel("gpt-7-sol", ("high", "medium")))
        for category, tier, expected in (("cli_edit", "complex", ("gpt-7-sol", "high")),
                                         ("savi_brief", "simple", (LUNA, "low")),
                                         ("smoke_check", "simple", (None, None))):
            legacy = decide(task=Task(replace(OP, category=category, complexity=tier)), catalog=catalog).legacy
            self.assertEqual((legacy.model, legacy.effort), expected)

    def test_outlier_and_missing_usage_do_not_make_a_model_cheap(self):
        rows = history(LOW)
        rows[0]["output_tokens"] = 10**9
        self.assertEqual(decide(rows).selected.tokens_per_success, 100 / .6)
        for row in rows[:3]:
            row["output_tokens"] = None
        result = decide(rows)
        self.assertIsNone(result.selected.tokens_per_success)
        self.assertEqual(result.selected.probability, .6)

    def test_pressure_and_reset_change_choice_with_same_balance(self):
        rows = history((LUNA, "low", 18, 90, 0, False, 20), (LUNA, "high", 19, 140, 0, False, 20))
        near = decide(rows, quota=report(80, 50, days=.1))
        far = decide(rows, quota=report(80, 50, days=5))
        self.assertGreater(far.pressure["weekly"], near.pressure["weekly"])
        self.assertEqual(near.selected.first.effort, "high")
        self.assertEqual(far.selected.first.effort, "low")
        self.assertEqual(decide(rows, policy=ECONOMY).selected.first.effort, "low")
        self.assertEqual(decide(rows, policy=PERFORMANCE, quota=report(80, 50, days=5)).selected.first.effort, "high")
        strict = replace(TASK, strict_validation=True)
        self.assertEqual(decide(rows, strict, policy=BALANCED, quota=report(80, 50, days=5)).selected.first.effort,
                         "high")

    def test_expired_missing_stale_future_and_exhausted(self):
        for quota in (None, report(ago=2), report(ago=-1), report(hours=0), replace(report(), stale=True)):
            result = decide(quota=quota)
            self.assertIsNone(result.pressure["five_hour"])
            self.assertTrue(any("five_hour" in r for r in result.restrictions))
        for quota in (replace(report(), ordinary_usage_allowed=False),
                      replace(report(0), ordinary_usage_allowed=None), report(0)):
            self.assertIsNone(decide(quota=quota, policy=PERFORMANCE).selected)
        pending = dict(history(LOW)[0], execution_outcome="running", finished_at=None)
        self.assertIsNone(decide([pending], quota=report(6)).selected)

    def test_pins_are_exact_even_when_legacy_clamps(self):
        pinned = replace(TASK, operation=replace(OP, model=LUNA, effort="high"))
        result = decide(history(LOW), pinned, quota=report(12))
        self.assertEqual(result.legacy.effort, "low")
        self.assertEqual((result.selected.first.model, result.selected.first.effort), (LUNA, "high"))
        self.assertFalse(result.alternatives)
        self.assertEqual(decide(behavior=Behavior(effort="medium")).selected.first.model, NEW)
        for options, expected in ((dict(catalog=CATALOG[1:]), "unavailable"),
                                  (dict(policy=Policy(ceiling="medium")), "outside"),
                                  (dict(catalog=(CatalogModel(LUNA, ("low",)),)), "does not advertise")):
            blocked = decide(task=pinned, **options)
            self.assertIsNone(blocked.selected)
            self.assertIn(expected, " ".join(blocked.restrictions))

    def test_capabilities_reasoning_and_task_scope(self):
        self.assertEqual(decide(task=replace(TASK, images=True)).selected.first.model, NEW)
        self.assertIsNone(decide(task=replace(TASK, required=("custom_tool",))).selected)
        self.assertIsNone(decide(task=replace(TASK, operation=replace(OP, provider="claude"))).selected)
        for flags in (dict(technical=True), dict(dependencies=4), dict(files=3), dict(strict_validation=True),
                      dict(operation=replace(OP, complexity="complex")), dict(operation=replace(OP, category="review"))):
            self.assertEqual(decide(task=replace(TASK, **flags)).selected.first.effort, "high")
        self.assertEqual(decide(task=replace(TASK, minimum_effort="high")).selected.first.effort, "high")

    def test_expensive_and_unknown_levels_are_never_enabled_by_discovery(self):
        unusual = (CatalogModel(NEW, ("turbo", "xhigh")), CatalogModel(LUNA, ()))
        self.assertIsNone(decide(catalog=unusual).selected)
        self.assertEqual(decide(catalog=unusual, policy=Policy(automatic_xhigh=True)).selected.first.effort, "xhigh")
        for effort in ("turbo", "xhigh"):
            result = decide(task=replace(TASK, operation=replace(OP, effort=effort)), catalog=unusual)
            self.assertEqual(result.selected is None, effort == "turbo")
        for options in (dict(ceiling="turbo"), dict(max_recoveries=-1), dict(minimum_success=1.1)):
            with self.assertRaises(ValueError):
                Policy(**options)

    def test_disposable_real_ledger_no_writes_or_provider_reads(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with closing(connect(root, create=True)) as db, db:
                for row in history(LOW, HIGH, RETRY):
                    db.execute("INSERT INTO tasks (task_id,workspace,prompt) VALUES (?, 'temp', 'test')",
                               (row["task_id"],))
                    db.execute("INSERT INTO attempts (task_id,number,started_at,outcome) VALUES (?,1,'start','success')",
                               (row["task_id"],))
                    db.execute(f"INSERT INTO model_calls ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                               tuple(row.values()))
            rows = list_model_calls(root)
            expected = decide(history(LOW, HIGH, RETRY), REPAIR, quota=report(25, 25))
            self.assertEqual(decide(reversed(rows), REPAIR, quota=report(25, 25)), expected)
            self.assertEqual(list_model_calls(root), rows)


class CatalogTests(unittest.TestCase):
    def test_mock_app_server_discovery_is_preserved_and_snapshot_is_offline(self):
        response = [{"id": 1, "result": {}}, {"id": 2, "result": {"data": [
            {"model": "hidden", "hidden": True}, {"model": "audio-only", "inputModalities": ["audio"]},
            {"model": NEW, "inputModalities": ["text", "image"],
             "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}}]
        server = MagicMock()
        server.stdout = StringIO("".join(json.dumps(item) + "\n" for item in response))
        with (patch.multiple(codex_catalog, _models=(), _efforts={}, _modalities={}, _expires=0),
              patch("astral.codex_catalog.resolve_codex", return_value="fixture"),
              patch("subprocess.Popen") as launch):
            launch.return_value.__enter__.return_value = server
            self.assertEqual(codex_catalog.available_models(refresh=True), (NEW,))
            captured = codex_catalog.cached_catalog()
            self.assertEqual(captured, (CatalogModel(NEW, ("medium",), ("text", "image")),))
            self.assertEqual(decide(catalog=captured, task=replace(TASK, images=True)).selected.first.model, NEW)
            self.assertEqual(launch.call_count, 1)
            launch.side_effect = OSError
            self.assertEqual(codex_catalog.available_models(refresh=True), ())
            self.assertEqual(codex_catalog.cached_catalog(), ())
            self.assertEqual(captured[0].identifier, NEW)
