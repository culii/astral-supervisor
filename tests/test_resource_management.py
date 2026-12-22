from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.__main__ import main
from astral.adaptive import Dispatch
from astral.budget import ExecutionBudget
from astral.call_history import CallContext, ModelCall, list_model_calls
from astral.codex_catalog import CatalogModel
from astral.preferences import AdaptiveOptions, BEHAVIOR_SETTINGS, Behavior, load_behavior, load_behavior_status
from astral.quota import Allowance, Quota, allowance_state
from astral.resource_management import QUOTA_SCENARIOS, dashboard_text, preview_decision, recent_call_details
from astral.decision_view import call_decision_text
from astral.runner import ProcessResult
from astral.settings import load_configuration, save_execution
from astral.storage import DATABASE, connect
from astral.tasks import CLI_DEFAULT, get_task, smoke, start_attempt


CATALOG = (CatalogModel("daily", ("low", "medium", "high")), CatalogModel("strong", ("low", "high")))


class ResourceManagementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name)
        self.now = datetime.now(timezone.utc)
        self.quota = Quota(Allowance(80, int(self.now.timestamp()) + 3600),
                           Allowance(60, int(self.now.timestamp()) + 3600), self.now)
        self.enterContext(patch("astral.adaptive.cached_catalog", return_value=CATALOG))

    def save(self, behavior):
        save_execution(self.app, "codex", "", "daily", "strong", behavior=behavior)

    def cli(self, *args):
        output = io.StringIO()
        with patch("astral.__main__.APP_ROOT", self.app), patch("sys.argv", ["astral", *args]), redirect_stdout(output):
            self.assertEqual(main(), 0, output.getvalue())
        return output.getvalue()

    def preview(self, request="Check the heading.", *, scenario=QUOTA_SCENARIOS[0], catalog=CATALOG, **kwargs):
        return preview_decision(self.app, load_configuration(self.app), catalog, self.quota,
                                now=self.now, request=request, scenario=scenario, **kwargs)

    def test_legacy_migration_preserves_fields_and_switches_profiles_across_reads(self):
        self.save(Behavior())
        path = self.app / BEHAVIOR_SETTINGS
        old = {"prefer_savi": False, "effort": "high", "conserve_usage": False, "adaptive_execution": True,
               "automatic_recovery": False, "future_setting": {"value": 42}}
        path.write_text(json.dumps(old), encoding="utf-8")
        migrated = load_behavior(self.app)
        self.assertEqual(migrated.profile, "custom")
        self.assertEqual((migrated.adaptive_options.five_hour_reserve, migrated.adaptive_options.recovery_limit), (0, 0))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), old)
        self.assertIn("Balanced", self.cli("management", "balanced"))
        saved = load_behavior(self.app)
        self.assertEqual((saved.profile, saved.effort, saved.prefer_savi, saved.conserve_usage),
                         ("balanced", "high", False, False))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["future_setting"], old["future_setting"])
        self.assertIn("Economy", self.cli("management", "economy"))
        self.assertEqual(load_behavior(self.app).adaptive_options.weekly_reserve, 10)
        self.assertIn("Performance", self.cli("management", "performance"))
        self.assertIn("Legacy", self.cli("management", "legacy"))
        self.assertFalse(load_behavior(self.app).adaptive_execution)
        self.assertEqual(load_configuration(self.app)[1], ("daily", "strong"))

    def test_custom_validation_and_invalid_settings_keep_legacy_available(self):
        options = AdaptiveOptions(0, 50, "medium", 0, "automatic", False)
        behavior = Behavior(adaptive_execution=True, adaptive_profile="custom", adaptive_custom=options)
        self.save(behavior)
        path = self.app / BEHAVIOR_SETTINGS
        original = path.read_bytes()
        self.assertEqual(load_behavior(self.app), behavior)
        for invalid in (replace(options, five_hour_reserve=-1), replace(options, weekly_reserve=51),
                        replace(options, recovery_limit=2), replace(options, max_effort="unsupported"),
                        replace(options, automatic_escalation="yes")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.save(replace(behavior, adaptive_custom=invalid))
            self.assertEqual(path.read_bytes(), original)
        data = json.loads(original)
        data.update(adaptive_profile="unknown", prefer_savi=False)
        path.write_text(json.dumps(data), encoding="utf-8")
        restored, warning = load_behavior_status(self.app)
        self.assertFalse(restored.adaptive_execution)
        self.assertFalse(restored.prefer_savi)
        self.assertIn("adaptive profile", warning)
        self.assertEqual(restored.adaptive_custom, options)

    def test_preview_has_no_io_to_providers_and_never_creates_or_changes_database(self):
        self.save(Behavior(adaptive_execution=True))
        with patch("astral.quota.read_quota", side_effect=AssertionError("Quota polling")), patch(
            "astral.codex_catalog.read_catalog", side_effect=AssertionError("Discovery")), patch(
            "astral.runner.subprocess.Popen", side_effect=AssertionError("Provider process")
        ):
            self.assertIn("No compatible model", self.preview(catalog=()))
            self.assertFalse((self.app / DATABASE).exists())
            report = self.cli("preview", "--scenario", "healthy", "--candidate", "daily:low,high", "Check the menu")
            self.assertIn("Adaptive proposal · daily /", report)
            self.assertIn("Legacy comparison", report)
            with closing(connect(self.app, create=True)):
                pass
            db = self.app / DATABASE
            before = db.read_bytes()
            result = self.preview(scenario=QUOTA_SCENARIOS[3])
            self.assertIn("stale", result)
            self.assertIn("low estimate confidence", result)
            self.assertEqual(db.read_bytes(), before)
            self.assertEqual(list_model_calls(self.app), [])
        future = replace(self.quota, checked_at=self.now + timedelta(seconds=1))
        self.assertEqual(allowance_state(future, now=self.now), (None, None, None))

    def test_reserves_unsupported_effort_and_worker_pins_are_explained(self):
        custom = AdaptiveOptions(5, 10, "low", 1, "automatic", False)
        behavior = Behavior(adaptive_execution=True, adaptive_profile="custom", adaptive_custom=custom)
        self.save(behavior)
        self.assertIn("No weekly headroom", self.preview(scenario=QUOTA_SCENARIOS[2]))
        self.assertIn("Adaptive proposal · strong / low", self.preview(catalog=(CATALOG[1],)))
        self.save(replace(behavior, effort="high"))
        self.assertIn("Adaptive proposal · daily / high", self.preview())
        self.save(replace(behavior, effort="xhigh"))
        self.assertIn("does not advertise requested effort xhigh", self.preview())
        self.save(replace(behavior, adaptive_custom=replace(custom, model_selection="configured")))
        report = self.preview(catalog=(CATALOG[1],), stage="CLI work")
        self.assertIn("Requested model daily is unavailable", report)

    def test_dispatch_decision_dashboard_and_rollback_share_one_call_ledger(self):
        options = AdaptiveOptions(max_effort="low", recovery_limit=0, model_selection="automatic")
        behavior = Behavior(adaptive_execution=True, adaptive_profile="custom", adaptive_custom=options)
        self.save(behavior)
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(kwargs)
            output.write_text("ASTRAL_OK", encoding="utf-8")
            return ProcessResult(0, actual_model=kwargs.get("model"), actual_effort="medium",
                                 usage={"input_tokens": 11, "output_tokens": 3})

        task, outcome = smoke(self.app, 2, writer)
        self.assertEqual(outcome, "success")
        self.assertEqual(calls[0]["effort"], "low")
        self.assertEqual(len(list_model_calls(self.app)), 1)
        detail = call_decision_text(recent_call_details(self.app, task, 1))
        for text in ("Requested", "Provider reported", "different effort", "Custom", "Comparable validated evidence"):
            self.assertIn(text, detail)
        report = dashboard_text(self.app, load_behavior(self.app), self.quota)
        self.assertIn("Validated calls · 1/1", report)
        self.assertIn("Provider-reported effort · medium 1", report)
        self.cli("management", "legacy")
        task, outcome = smoke(self.app, 2, writer)
        self.assertEqual(outcome, "success")
        self.assertEqual(calls[-1], {})
        self.assertEqual(get_task(self.app, task).attempts[0]["model_calls"], 1)
        rows = list_model_calls(self.app)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[1]["decision_json"])
        self.assertEqual(sum(row["input_tokens"] for row in rows), 22)
        self.assertEqual(load_behavior(self.app).adaptive_custom, options)

    def test_old_finished_hold_only_cleared_by_sufficiently_late_fresh_report(self):
        self.save(Behavior(adaptive_execution=True))
        finished = self.now - timedelta(seconds=90)
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES ('fixture', ?, 'demo')", (str(self.app),))
            start_attempt(db, "fixture", 1, CLI_DEFAULT)
        gate = Dispatch(load_behavior(self.app), ExecutionBudget("simple", 80, 60, None),
                        "CLI work", "Fixture", "daily")
        call = ModelCall(CallContext(self.app, "fixture", 1, "cli", "simple"), "cli_edit", quota=self.quota)
        gate.reserve(call, "Fixture", {})
        with closing(connect(self.app)) as db, db:
            db.execute("""UPDATE model_calls SET started_at=?, finished_at=?, execution_outcome='succeeded',
                          owner_pid=NULL WHERE call_id=?""", (finished.isoformat(), finished.isoformat(), call.call_id))
        old = replace(self.quota, checked_at=finished + timedelta(seconds=30))
        early = preview_decision(self.app, load_configuration(self.app), CATALOG, old,
                                 request="Check the heading.")
        late = self.preview()
        self.assertIn("1 pending", early)
        self.assertIn("0 pending", late)
