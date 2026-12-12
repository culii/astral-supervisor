"""No-network allowance parsing and resource-aware routing checks."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.quota import Allowance, Quota, parse_quota, quota_text
from astral.effort import codex_effort
from astral.providers import Supervisor
from astral.runner import ProcessResult, run_codex
from astral.savi import draft_handoff, record_handoff
from astral.tasks import get_task


class QuotaTests(unittest.TestCase):
    def test_preferred_supervisor_respects_discovery_and_explicit_choices(self):
        catalog = ("gpt-6.2-astra", "gpt-6.3-astra", "gpt-6.2-sol")
        self.assertEqual(Supervisor().selected_model(catalog), "gpt-6.3-astra")
        self.assertEqual(Supervisor().selected_model(catalog[:1]), "gpt-6.2-astra")
        self.assertEqual(Supervisor(model="gpt-6.2-astra").selected_model(catalog), "gpt-6.2-astra")

    def test_effort_uses_the_tightest_window_and_model_capabilities(self):
        now = datetime.now(timezone.utc)
        with patch("astral.effort.supported_efforts", return_value=("low", "medium", "high", "xhigh")):
            self.assertEqual(codex_effort("model", "low", Quota(Allowance(90), Allowance(80), now)), "low")
            self.assertEqual(codex_effort("model", "xhigh", Quota(Allowance(90), Allowance(80), now)), "xhigh")
            self.assertEqual(codex_effort("model", "high", Quota(Allowance(20), Allowance(80), now)), "medium")
            self.assertEqual(codex_effort("model", "high", Quota(Allowance(80), Allowance(0), now)), "low")
            self.assertEqual(codex_effort("model", "high", None), "medium")
        with patch("astral.effort.supported_efforts", return_value=("medium", "high")):
            self.assertEqual(codex_effort("model", "low", None), "medium")
            self.assertEqual(codex_effort("model", "xhigh", Quota(Allowance(90), Allowance(80), now)), "high")
        self.assertIsNone(codex_effort(None, "low", None))

    def test_focused_savi_brief_consolidates_related_model_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            def writer(project, prompt, output, timeout, **options):
                output.write_text(json.dumps({"prompts": ["Fix A1 readability.", "Fix A2 readability."],
                                              "image_prompts": [], "lock_in": {"recommended": False}}))
                return ProcessResult(0)

            draft, _ = draft_handoff(writer, Path(folder), "Improve A1 and A2 readability",
                                     "@fixture/game", (), None, "gpt-6-luna")
            self.assertEqual(len(draft[0]), 1)
            self.assertIn("Fix A1 readability", draft[0][0])
            self.assertIn("Fix A2 readability", draft[0][0])

    def test_low_reported_allowance_uses_focused_inspection(self):
        from astral.edit import git
        from astral.objectives import objective
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            repo.mkdir()
            (repo / "README.md").write_text("# Fixture\n")
            git(repo, "init")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            selected = []

            def worker(project, prompt, output, timeout, **options):
                selected.append((options["model"], options.get("effort")))
                output.write_text(json.dumps({"findings": "No bounded edit", "affected_files": [],
                                              "remaining_work": [], "proposed_checks": []}))
                return ProcessResult(0)

            allowance = Quota(Allowance(70), Allowance(35), datetime.now(timezone.utc), True)
            with patch("astral.objectives.run_codex", worker), patch(
                    "astral.objectives.current_quota", return_value=allowance), patch(
                    "astral.objectives.available_models", return_value=("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna")), patch(
                    "astral.effort.supported_efforts", return_value=("low", "medium", "high", "xhigh")):
                task = objective(root, repo, "Inspect the project and improve its behavior. " + "details " * 90,
                                 runner=worker)
            self.assertEqual(selected, [("gpt-6-luna", "medium")])
            self.assertIn("Reasoning effort: Medium", get_task(root, task).attempts[0]["model_reason"])
            self.assertIn("allowance is low", get_task(root, task).attempts[0]["model_reason"])
            self.assertIn("Model allowance remaining 35%", get_task(root, task).plan.routing_evidence)

    def test_official_windows_keep_zero_and_reset_time(self):
        result = parse_quota({
            "rateLimits": {"primary": {"usedPercent": 90, "windowDurationMins": 300}},
            "rateLimitsByLimitId": {"codex": {
                "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1800000000},
                "secondary": {"usedPercent": 35, "windowDurationMins": 10080, "resetsAt": 1800600000}}},
            "ordinaryUsageAllowed": False,
        })
        self.assertEqual(result.five_hour.remaining, 0)
        self.assertEqual(result.weekly.remaining, 65)
        self.assertEqual(result.five_hour.resets_at, 1800000000)
        self.assertFalse(result.ordinary_usage_allowed)
        self.assertIn("5-hour: 0% remaining", quota_text(result))

    def test_missing_windows_and_missing_snapshot_remain_unknown(self):
        result = parse_quota({"rateLimits": {"primary": {"usedPercent": 15, "windowDurationMins": None}}})
        self.assertIsNone(result.five_hour.remaining)
        self.assertIsNone(result.weekly.remaining)
        self.assertIn("Weekly: Unknown", quota_text(result))
        with self.assertRaises(ValueError):
            parse_quota({})

    def test_zero_allowance_stops_live_brief_writer_without_a_model_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exhausted = Quota(Allowance(0), Allowance(30), datetime.now(timezone.utc), False)
            with patch("astral.quota.current_quota", return_value=exhausted), patch(
                    "astral.codex_catalog.available_models", return_value=("gpt-6-luna",)):
                task = record_handoff(root, None, "Ask Savi to build a garden", "Test", "@fixture/garden",
                                      lambda _: None, writer=run_codex)
            attempt = get_task(root, task).attempts[0]
            self.assertEqual(attempt["outcome"], "brief_failed")
            self.assertIn("subscription usage is unavailable", attempt["diagnostic"])
            self.assertEqual(attempt["requested_model"], "gpt-6-luna")

    def test_follow_up_handoff_briefs_only_the_new_assignment(self):
        from astral.edit import git
        from astral.objectives import objective
        from astral.replay import continue_task
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            repo.mkdir()
            (repo / "README.md").write_text("# Game\n")
            git(repo, "init")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            prompts = []

            def worker(project, prompt, output, timeout, **kwargs):
                output.write_text(json.dumps({"findings": "A3 checked", "affected_files": [],
                                              "remaining_work": [], "proposed_checks": ["Player Mode"]}))
                return ProcessResult(0)

            def writer(project, prompt, output, timeout, **kwargs):
                prompts.append(prompt)
                output.write_text(json.dumps({"prompts": ["Savi, fix A1 and A2 in dev and report your checks."],
                                              "image_prompts": [], "lock_in": {"recommended": False}}))
                return ProcessResult(0)

            task = objective(root, repo, "Verify A3", runner=worker)
            continue_task(root, task, "Use Savi to fix A1 and A2", expected_attempt=1,
                          runner=worker, savi_writer=writer)
            saved = get_task(root, task)
            self.assertEqual(saved.task["prompt"], "Verify A3")
            self.assertEqual(saved.attempts[-1]["request_text"], "Use Savi to fix A1 and A2")
            self.assertIn('"brief_size": "one focused prompt"', prompts[0])
            self.assertIn("Savi is the builder, not an orchestrator", prompts[0])
            self.assertIn("A1 and A2", prompts[0])


if __name__ == "__main__":
    unittest.main()
