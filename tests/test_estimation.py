"""Simulated usage, account reports and a disposable milestone-one ledger."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from astral.allowance import WindowPlan, estimate_resources
from astral.call_history import list_model_calls
from astral.estimation import Operation, estimate_usage
from astral.quota import Allowance, Quota
from astral.storage import connect


NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
OP = Operation("sim-v2", "medium", "answer", "standard", 2000)


def report(short=80, week=15, *, hours=3, days=5, minutes_ago=0):
    return Quota(Allowance(short, int((NOW + timedelta(hours=hours)).timestamp())),
                 Allowance(week, int((NOW + timedelta(days=days)).timestamp())),
                 NOW - timedelta(minutes=minutes_ago), True)


def call(minutes_ago=10, quota=None, **changes):
    start = NOW - timedelta(minutes=minutes_ago)
    row = dict(operation_category="answer", complexity="standard", provider="codex", prompt_chars=2000,
               requested_model="alias", actual_model="sim-v2", requested_effort="low", actual_effort="medium",
               is_recovery=0, execution_outcome="succeeded", validation_outcome="passed",
               input_tokens=1600, cached_input_tokens=1000, uncached_input_tokens=600, output_tokens=500,
               reasoning_tokens=150, started_at=start.isoformat(),
               finished_at=(start + timedelta(seconds=30)).isoformat(),
               quota_checked_at=None, quota_stale=None)
    if quota:
        row.update(quota_checked_at=quota.checked_at.isoformat(), quota_stale=int(quota.stale),
                   five_hour_remaining=quota.five_hour.remaining, five_hour_resets_at=quota.five_hour.resets_at,
                   weekly_remaining=quota.weekly.remaining, weekly_resets_at=quota.weekly.resets_at)
    return dict(row, **changes)


def forecast(calls=(), quota=None, **options):
    return estimate_resources(OP, calls, now=NOW, quota=quota, **options)


class UsageTests(unittest.TestCase):
    def test_new_workload_eventually_replaces_older_matching_history(self):
        older = [call(minutes, output_tokens=8000) for minutes in range(300, 100, -1)]
        recent = [call(minutes) for minutes in range(65, 1, -1)]
        profile = forecast(recent + older).usage.overall
        self.assertEqual(profile.output_tokens.samples, 64)
        self.assertEqual(profile.output_tokens.typical, 500)

    def test_version_effort_category_complexity_size_and_recovery_are_distinct(self):
        rows = [call(), call(actual_model="sim-v1", requested_model=OP.model),
                call(actual_effort="high", requested_effort=OP.effort), call(operation_category="edit"),
                call(complexity="complex"), call(prompt_chars=8000), call(is_recovery=1), call(provider="claude"),
                call(execution_outcome="running"), call(actual_model=None, requested_model=OP.model)]
        self.assertEqual(estimate_usage(OP, rows).overall.calls, 2)
        self.assertEqual(estimate_usage(replace(OP, recovery=True), rows).overall.calls, 1)
        self.assertEqual(estimate_usage(replace(OP, model="alias"), rows).overall.calls, 0)

    def test_cold_start_and_missing_measurements(self):
        for op in (replace(OP, model="sim-v3"), replace(OP, category="unseen")):
            profile = estimate_usage(op, [call()]).overall
            self.assertEqual(profile.input_tokens.confidence, "prior")
            self.assertGreater(profile.output_tokens.high, profile.output_tokens.typical)
            self.assertIsNone(profile.cached_input_tokens)
            self.assertIsNone(profile.reasoning_tokens)
        single = estimate_usage(OP, [call(cached_input_tokens=None, reasoning_tokens=0)]).overall
        self.assertEqual(single.input_tokens.confidence, "low")
        self.assertIsNone(single.cached_input_tokens)
        self.assertEqual(single.reasoning_tokens.typical, 0)
        self.assertGreater(single.reasoning_tokens.high, 0)

    def test_failed_and_unvalidated_calls_keep_measured_costs(self):
        rows = [call(), call(execution_outcome="failed", validation_outcome="not_run", output_tokens=800),
                call(validation_outcome="failed", output_tokens=700),
                call(execution_outcome="interrupted", output_tokens=None), call(validation_outcome=None)]
        usage = estimate_usage(OP, rows)
        self.assertEqual((usage.successful.calls, usage.unsuccessful.calls, usage.unresolved), (1, 3, 1))
        self.assertEqual(usage.overall.output_tokens.samples, 4)
        self.assertEqual(usage.unsuccessful.output_tokens.typical, 750)
        self.assertEqual(usage.successful.output_tokens.typical, 500)

    def test_robust_centers_and_confidence_by_field(self):
        rows = [call(reasoning_tokens=None) for _ in range(12)] + [call(output_tokens=10**8)]
        profile = estimate_usage(OP, rows).overall
        self.assertEqual(profile.output_tokens.typical, 500)
        self.assertLess(profile.output_tokens.high, 1000)
        self.assertEqual(profile.output_tokens.confidence, "high")
        self.assertEqual(profile.reasoning_tokens.confidence, "low")
        self.assertEqual(profile.input_tokens.typical, 1600)
        self.assertEqual(profile.cached_input_tokens.typical, 1000)
        self.assertEqual(profile.uncached_input_tokens.typical, 600)
        sparse = estimate_usage(OP, [call(), call(output_tokens=10**8)]).overall.output_tokens
        self.assertLess(sparse.typical, 5000)
        self.assertGreaterEqual(sparse.high, 10**8)
        self.assertEqual(sparse.confidence, "low")


class WindowTests(unittest.TestCase):
    def test_same_weekly_balance_two_hours_vs_five_days(self):
        near = forecast(quota=report(days=2 / 24))
        far = forecast(quota=report())
        self.assertEqual(near.five_hour, far.five_hour)
        self.assertAlmostEqual(near.weekly.sustainable_points_per_hour, 4.75)
        self.assertAlmostEqual(far.weekly.sustainable_points_per_hour, 9.5 / 120)
        self.assertLess(near.weekly.pressure, 0.25)
        self.assertGreater(far.weekly.pressure, 0.9)
        self.assertLess(far.five_hour.pressure, far.weekly.pressure)
        opposite = forecast(quota=report(8, 90, days=0.5))
        self.assertGreater(opposite.five_hour.pressure, opposite.weekly.pressure)

    def test_missing_future_stale_and_expired_do_not_assume_a_refill(self):
        for quota, status in ((None, "missing"), (report(minutes_ago=-1), "future"),
                              (report(minutes_ago=2), "stale"), (replace(report(), stale=True), "stale")):
            result = forecast(quota=quota, snapshots=[report(minutes_ago=10)])
            self.assertEqual(result.five_hour.status, status)
            self.assertIsNone(result.weekly.pressure)
            self.assertIsNone(result.ordinary_usage_allowed)
        for short, status in ((Allowance(), "missing"), (Allowance(15), "unknown_reset"),
                              (Allowance(15, int(NOW.timestamp())), "reset_elapsed")):
            result = forecast(quota=replace(report(), five_hour=short))
            self.assertEqual(result.five_hour.status, status)
            self.assertIsNone(result.five_hour.sustainable_points_per_hour)
            self.assertEqual(result.weekly.status, "current")

    def test_zero_and_ordinary_usage_are_independent_of_dispatch(self):
        result = forecast(quota=report(0, 0))
        self.assertTrue(result.ordinary_usage_allowed)
        self.assertEqual(result.five_hour.pressure, 1)
        self.assertEqual(result.weekly.sustainable_points_per_hour, 0)
        self.assertFalse(forecast(quota=replace(report(), ordinary_usage_allowed=False)).ordinary_usage_allowed)

    def test_pressure_tracks_activity_reservations_and_concurrency(self):
        rows = [call(execution_outcome="running", finished_at=None),
                call(execution_outcome="running", finished_at=None, provider="claude"),
                call(1), call(8), call(-2)]
        plan = WindowPlan(reserve=10, points_per_pending_call=3, committed_points=2,
                          active_hours=1, points_per_active_hour=10)
        result = forecast(rows, report(), five_hour=plan)
        self.assertEqual((result.in_flight, result.awaiting_report), (1, 1))
        self.assertEqual(result.usage.overall.calls, 2)
        self.assertEqual(result.five_hour.available_points, 61.5)
        self.assertEqual(result.weekly.available_points, 7.5)
        self.assertAlmostEqual(result.five_hour.pressure, 10 / 71.5)
        self.assertGreater(forecast(rows, report(), five_hour=replace(plan, active_hours=2)).five_hour.pressure,
                           result.five_hour.pressure)
        self.assertLess(forecast(quota=report(), five_hour=plan).five_hour.pressure, result.five_hour.pressure)
        with self.assertRaises(ValueError):
            WindowPlan(reserve=-1)

    def test_historical_hours_require_distinct_recent_workdays(self):
        burst = forecast([call(1440)] * 40, report())
        regular = forecast([call(1440 * day) for day in range(1, 22)], report())
        self.assertEqual(burst.weekly.activity_source, "continuous")
        self.assertEqual(regular.weekly.activity_source, "history")
        self.assertLess(regular.weekly.pressure, burst.weekly.pressure)
        self.assertGreaterEqual(regular.five_hour.active_hours, 1)

    def test_account_trend_includes_background_but_is_not_per_call_cost(self):
        fast = forecast(quota=report(50), snapshots=[report(90, 20, minutes_ago=120)])
        slow = forecast(quota=report(50), snapshots=[report(51, 15, minutes_ago=120)])
        self.assertEqual(fast.five_hour.observed.points_per_hour, 20)
        self.assertEqual(fast.weekly.observed.points_per_hour, 2.5)
        self.assertEqual(slow.five_hour.observed.low, 0)
        self.assertGreater(fast.five_hour.pressure, slow.five_hour.pressure)
        self.assertIsNone(fast.five_hour.operation_points.typical)
        self.assertEqual(fast.five_hour.operation_points.samples, 0)

    def test_rounded_change_over_seconds_does_not_dominate_pressure(self):
        baseline = forecast(quota=report())
        brief = forecast(quota=report(), snapshots=[report(81, 16, minutes_ago=1 / 60)])
        self.assertEqual(brief.five_hour.observed.points_per_hour, 3600)
        self.assertAlmostEqual(brief.five_hour.pressure, baseline.five_hour.pressure, places=4)
        self.assertAlmostEqual(brief.weekly.pressure, baseline.weekly.pressure, places=4)


class CalibrationTests(unittest.TestCase):
    def test_interrupted_without_finish_does_not_poison_later_history(self):
        candidate = call(10, report(85, 18, minutes_ago=10))
        abandoned = call(90, execution_outcome="interrupted", finished_at=None, validation_outcome="not_run")
        later = forecast([abandoned, candidate], report())
        self.assertEqual(later.in_flight, 0)
        self.assertEqual(later.usage.unsuccessful.calls, 1)
        self.assertEqual(later.five_hour.operation_points.samples, 1)
        recent = dict(abandoned, started_at=call(20)["started_at"])
        self.assertEqual(forecast([recent, candidate], report()).five_hour.operation_points.samples, 0)

    def test_idle_drop_on_either_side_and_cached_reads(self):
        before = report(85, 18, minutes_ago=10)
        candidate = call(10, before)
        clean = forecast([candidate], report(), snapshots=[before, before])
        self.assertEqual(clean.five_hour.operation_points.samples, 1)
        earlier = forecast([candidate], report(), snapshots=[report(90, 18, minutes_ago=20)])
        later = forecast([candidate], report(), snapshots=[report(81, 15, minutes_ago=5)])
        for result in (earlier, later):
            self.assertEqual(result.five_hour.operation_points.samples, 0)
            self.assertEqual(result.weekly.operation_points.samples, 1)
            self.assertIsNotNone(result.five_hour.observed)

    def test_unfinished_at_injected_time_cannot_leak_results(self):
        rows = [call(4, finished_at=(NOW + timedelta(seconds=1)).isoformat())]
        result = forecast(rows, report())
        self.assertEqual(result.in_flight, 1)
        self.assertEqual(result.usage.overall.calls, 0)

    def test_actual_sqlite_ledger_and_rounded_deltas(self):
        with TemporaryDirectory() as folder, patch("astral.quota.read_quota", side_effect=AssertionError):
            root = Path(folder)
            with closing(connect(root, create=True)) as db, db:
                db.execute("INSERT INTO tasks (task_id, workspace, prompt) VALUES ('sim', 'fixture', 'prompt')")
                db.execute("""INSERT INTO attempts (task_id, number, started_at, outcome)
                              VALUES ('sim', 1, 'start', 'success')""")
                for i, balance in enumerate([100, 98, 96, 94, 92]):
                    minutes = 5 * (5 - i)
                    row = call(minutes, report(balance, 15, minutes_ago=minutes))
                    columns = ", ".join(row)
                    params = ", ".join("?" for _ in row)
                    db.execute(f"""INSERT INTO model_calls (task_id, attempt_number, execution_phase, {columns})
                                   VALUES ('sim', 1, 'phase', {params})""", tuple(row.values()))
            rows = list_model_calls(root)
            # The final large drop could be outside activity.
            result = forecast(reversed(rows), report(60))
            self.assertEqual(result, forecast(rows, report(60)))
            self.assertEqual(result.usage.overall.calls, 5)
            self.assertEqual(result.five_hour.operation_points.samples, 5)
            self.assertAlmostEqual(result.five_hour.operation_points.typical, 2.2)
            self.assertEqual(result.five_hour.operation_points.low, 0)
            self.assertIsNone(result.weekly.operation_points.typical)
            self.assertEqual(result.weekly.operation_points.high, 1)
            self.assertEqual(len(list_model_calls(root)), 5)

    def test_changed_or_elapsed_reset_only_invalidates_affected_window(self):
        for hours in (-0.05, 2):
            before = report(95, 19, hours=hours, minutes_ago=10)
            result = forecast([call(10, before)], report())
            self.assertIsNone(result.five_hour.observed)
            self.assertEqual(result.five_hour.operation_points.samples, 0)
            self.assertEqual(result.weekly.operation_points.samples, 1)
            self.assertIsNone(result.weekly.operation_points.typical)
        before = replace(report(95, 19, minutes_ago=10), weekly=Allowance(19))
        self.assertEqual(forecast([call(10, before)], report()).weekly.operation_points.samples, 0)
        # Even matching identifiers can't bridge the reset itself.
        before = report(95, 19, hours=-0.05, minutes_ago=10)
        result = forecast([call(10, before)], report(hours=-0.05))
        self.assertEqual(result.five_hour.status, "reset_elapsed")
        self.assertEqual(result.five_hour.operation_points.samples, 0)
        self.assertEqual(result.weekly.operation_points.samples, 1)

    def test_missing_or_stale_intermediate_read_breaks_the_series(self):
        before = report(95, 19, minutes_ago=10)
        for middle in (report(None, 17, minutes_ago=5), replace(report(minutes_ago=5), stale=True)):
            result = forecast([call(10, before)], report(), snapshots=[middle])
            self.assertIsNone(result.five_hour.observed)
            self.assertEqual(result.five_hour.operation_points.samples, 0)

    def test_non_codex_profile_never_inherits_codex_costs(self):
        rows = [call(10, report(95, 19, minutes_ago=10)), call(provider="claude")]
        result = estimate_resources(replace(OP, provider="claude"), rows, now=NOW, quota=report())
        self.assertEqual(result.usage.overall.calls, 1)
        self.assertEqual(result.five_hour.operation_points.samples, 0)
        self.assertEqual(result.weekly.operation_points.samples, 0)

    def test_ambiguous_delayed_or_missing_reports_never_become_training_pairs(self):
        before = report(90, 16, minutes_ago=10)
        base = call(10, before)
        for rows in ([base, call(9)], [base, call(10, before)], [base, call(10.5)],
                     [call(10)], [call(10, replace(before, stale=True))], [call(7, before)],
                     [call(1, report(90, 16, minutes_ago=1))], [call(60, report(90, 16, minutes_ago=60))],
                     [call(10, before, actual_model="other")], [call(10, before, actual_effort=None)],
                     [call(10, before, execution_outcome="running", finished_at=None)]):
            with self.subTest(rows=rows):
                result = forecast(rows, report())
                self.assertEqual(result.five_hour.operation_points.samples, 0)
                self.assertEqual(result.weekly.operation_points.samples, 0)
        result = forecast([base], report(), snapshots=[report(91, 17, minutes_ago=10)])
        self.assertIsNone(result.five_hour.observed)
        self.assertEqual(result.five_hour.operation_points.samples, 0)
        self.assertIsNone(forecast([base], report(95)).five_hour.observed)


if __name__ == "__main__":
    unittest.main()
