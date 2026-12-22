import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from astral.budget import ExecutionBudget
from astral.conversation import converse
from astral.edit import git
from astral.objectives import objective
from astral.providers import save_supervisor
from astral.preferences import Behavior
from astral.quota import Allowance, Quota, allowance_state, current_quota, quota_text
from astral.references import Reference
from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.savi import record_handoff
from astral.settings import save_execution
from astral.tasks import get_task


class ExecutionBudgetTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Path(folder.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        self.source = self.repo / "button.py"
        self.source.write_text("label = 'Ready'\n", encoding="utf-8")
        (self.repo / "README.md").write_bytes(b"# Ready\r\n\r\nKeep this line.\r\n")
        git(self.repo, "init", "--quiet")
        self.commit()
        self.calls = []

    def commit(self, repo=None):
        repo = repo or self.repo
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture")

    def worker(self, root, prompt, output, timeout, **options):
        self.calls.append((prompt, options))
        output.write_text(json.dumps({
            "findings": "Display label evidence. " * 70, "affected_files": ["button.py"],
            "remaining_work": [], "proposed_checks": [],
        }), encoding="utf-8")
        return ProcessResult(0, usage={"input_tokens": 11, "output_tokens": 0})

    def latest(self, task):
        return get_task(self.app, task).attempts[-1]

    def test_syntax_status_plan_and_exact_text_use_zero_calls(self):
        task = objective(self.app, self.repo, "Check Python syntax in button.py.", self.worker)
        self.assertEqual(self.latest(task)["verification"], "requested syntax check passed")
        notices = []
        for question in ("What next?", "Show me the saved plan.", "Go ahead."):
            continue_task(self.app, task, question, expected_attempt=1, runner=self.worker, notify=notices.append)
        self.assertIn("Saved plan", notices[1])
        self.assertEqual(len(get_task(self.app, task).attempts), 1)
        self.source.write_text("label = (\n", encoding="utf-8")
        failed = objective(self.app, self.repo, "Check Python syntax in button.py.", self.worker)
        self.assertEqual(self.latest(failed)["verification"], "failed")
        self.source.write_text("label = 'Ready'\n", encoding="utf-8")
        worker = self.live_fixture(None)
        edited = objective(self.app, self.repo, 'Change "Ready" to "Set" in README.md.', worker)
        self.assertEqual(self.latest(edited)["outcome"], "success")
        self.assertIn("exact-text workflow", self.latest(edited)["model_reason"])
        self.assertEqual((self.repo / "README.md").read_bytes(), b"# Set\r\n\r\nKeep this line.\r\n")
        self.assertEqual(self.calls, [])

    def test_local_inspection_reuses_from_overview_and_invalidates_on_change(self):
        request = "Inspect button.py for display behavior."

        def submit(text=request, project=self.repo):
            return converse(self.app, project, text, self.worker, lambda _: None)

        first = submit()
        again = submit()
        third = submit()
        self.assertEqual(len(self.calls), 1)
        for task in (again, third):
            saved = self.latest(task)
            self.assertIn(first, saved["model_reason"])
            self.assertEqual(saved["model_calls"], 0)
            self.assertIsNone(saved["token_usage"])
        self.source.write_text("label = 'Changed'\n", encoding="utf-8")
        dirty = submit()
        self.assertEqual(self.latest(dirty)["model_calls"], 1)
        self.assertIn('Changed paths since the earlier inspection: ["button.py"]', self.calls[-1][0])
        self.commit()
        changed = submit()
        self.assertNotEqual(self.latest(first)["inspection_tree"], self.latest(changed)["inspection_tree"])
        self.assertIn('Changed paths since the earlier inspection: ["button.py"]', self.calls[-1][0])
        self.assertEqual(self.latest(submit())["model_calls"], 0)
        self.assertEqual(self.latest(submit("Start fresh: " + request))["model_calls"], 1)

        other = self.app / "other"
        other.mkdir()
        (other / self.source.name).write_bytes(self.source.read_bytes())
        git(other, "init", "--quiet")
        self.commit(other)
        self.assertEqual(self.latest(submit(project=other))["model_calls"], 1)

    def test_continuation_does_not_reembed_handover_or_duplicate_documents(self):
        requirements = "Use a green outline. " * 100
        refs = (Reference("design.md", requirements), Reference("copy.md", requirements))
        task = objective(self.app, self.repo, "Improve the display label.", self.worker, references=refs)
        for feedback in ("Use a clear label.", "Use a concise label.", "Use an accessible label."):
            continue_task(self.app, task, feedback, expected_attempt=self.latest(task)["number"], runner=self.worker)
        for prompt, _ in self.calls:
            self.assertEqual(prompt.count(requirements.strip()), 1)
            self.assertIn("copy.md", prompt)
        continuations = [prompt for prompt, _ in self.calls[1:]]
        self.assertTrue(all(prompt.count("Saved results of this same task") == 1 for prompt in continuations))
        self.assertLess(len(continuations[-1]), len(continuations[0]) + 300)
        calls = len(self.calls)
        continue_task(self.app, task, "Use an accessible label.", expected_attempt=self.latest(task)["number"],
                      runner=self.worker)
        self.assertEqual(len(self.calls), calls)

    def live_fixture(self, quota):
        worker = self.worker
        for target, value in (
                ("astral.objectives.run_codex", worker),
                ("astral.objectives.current_quota", lambda: quota),
                ("astral.objectives.available_models", lambda: ("fixture-light", "fixture-supervisor")),
                ("astral.effort.supported_efforts", lambda model: ("low", "medium", "high"))):
            override = patch(target, value)
            override.start()
            self.addCleanup(override.stop)
        return worker

    def test_simple_and_complex_choose_supported_effort_and_preserve_supervisor(self):
        worker = self.live_fixture(Quota(Allowance(90), Allowance(85), datetime.now(timezone.utc)))
        save_supervisor(self.app, "codex", "fixture-supervisor")
        objective(self.app, self.repo, "What does the display label do?", worker)
        complex_task = objective(self.app, self.repo, "Inspect the architecture migration for the display.", worker)
        self.assertEqual(self.calls[0][1], {"model": "fixture-light", "sandbox": "read-only", "effort": "low"})
        self.assertEqual(self.calls[1][1]["model"], "fixture-supervisor")
        self.assertEqual(self.calls[1][1]["effort"], "high")
        self.assertEqual(self.latest(complex_task)["model_calls"], 1)
        self.assertEqual(self.latest(complex_task)["prompt_chars"], len(self.calls[-1][0]))

    def test_fixed_effort_conservation_and_snapshot_with_live_worker_fake(self):
        worker = self.live_fixture(Quota(Allowance(12), Allowance(78), datetime.now(timezone.utc)))
        save_execution(self.app, "codex", "fixture-supervisor", "", "", behavior=Behavior(effort="high"))
        request = "Inspect the cross-system architecture migration."
        original = objective(self.app, self.repo, request, worker)
        self.assertEqual(self.calls[-1][1]["effort"], "low")
        before = dict(self.latest(original))

        def change_preferences(task):
            save_execution(self.app, "codex", "fixture-light", "", "",
                           behavior=Behavior(effort="medium"))

        save_execution(self.app, "codex", "fixture-supervisor", "", "",
                       behavior=Behavior(effort="high", conserve_usage=False))
        task = objective(self.app, self.repo, request, worker, on_started=change_preferences, start_fresh=True)
        self.assertEqual(self.calls[-1][1]["effort"], "high")
        self.assertEqual(self.latest(task)["requested_model"], "fixture-supervisor")
        self.assertIn("Standard call limits", self.latest(task)["model_reason"])
        continue_task(self.app, task, "Inspect the new evidence without changing anything.",
                      expected_attempt=1, runner=worker)
        self.assertEqual(self.calls[-1][1]["effort"], "low")
        self.assertEqual(self.latest(task)["requested_model"], "fixture-light")
        self.assertEqual(dict(self.latest(original)), before)

    def test_allowance_windows_staleness_and_exhaustion(self):
        now = datetime.now(timezone.utc)
        reset = int((now + timedelta(hours=1)).timestamp())
        for five, week, reason in ((10, 90, "5-hour 10%"), (90, 10, "weekly 10%")):
            budget = ExecutionBudget.for_scope("Inspect", "Inspect architecture migration.",
                                               Quota(Allowance(five, reset), Allowance(week, reset), now))
            self.assertTrue(budget.tight)
            self.assertIn(reason, budget.allowance_reason)
            self.assertFalse(budget.exhausted)
        exhausted = Quota(Allowance(0, reset), Allowance(90, reset), now)
        self.assertTrue(ExecutionBudget.for_scope("Inspect", "Inspect it.", exhausted).exhausted)
        stale = Quota(exhausted.five_hour, exhausted.weekly, now - timedelta(minutes=5), False)
        self.assertEqual(allowance_state(stale), (None, None, None))
        self.assertIn("5-hour: 0% remaining", quota_text(stale))
        self.assertIn("stale", quota_text(stale))
        self.assertFalse(ExecutionBudget.for_scope("Inspect", "Inspect it.", stale).exhausted)
        self.assertEqual(allowance_state(Quota(Allowance(None, reset), Allowance(80), now)), (None, 80, None))
        self.assertEqual(allowance_state(Quota(Allowance(0, reset - 7200), Allowance(80), now)), (None, 80, None))
        with patch("astral.quota._cached", exhausted), patch("astral.quota._expires", 0), patch(
                "astral.quota.read_quota", side_effect=OSError):
            failed = current_quota(refresh=True)
        self.assertTrue(failed.stale)
        self.assertEqual(failed.five_hour, exhausted.five_hour)

    def test_exhausted_live_worker_is_never_invoked(self):
        worker = self.live_fixture(Quota(Allowance(95), Allowance(0), datetime.now(timezone.utc)))
        task = objective(self.app, self.repo, "Inspect the architecture migration for display.", worker)
        self.assertEqual(self.calls, [])
        saved = self.latest(task)
        self.assertEqual(saved["outcome"], "blocked")
        self.assertIn("subscription usage is unavailable", saved["diagnostic"])
        self.assertIn("weekly 0%", saved["model_reason"])

    def test_unavailable_supervisor_preserves_selection_and_explains_stop(self):
        save_supervisor(self.app, "claude", "fixture-claude")
        with patch("astral.objectives.provider_availability", return_value="Unavailable · CLI not found"):
            task = objective(self.app, self.repo, "Inspect the architecture migration.", self.worker)
        saved = self.latest(task)
        self.assertEqual(self.calls, [])
        self.assertEqual(saved["model_calls"], 0)
        self.assertEqual(saved["requested_model"], "fixture-claude")
        self.assertIn("Restore the configured provider", saved["diagnostic"])

    def test_new_feedback_cannot_reset_task_call_limit(self):
        task = objective(self.app, self.repo, "Improve the display label.", self.worker)
        for index in range(1, 10):
            continue_task(self.app, task, f"Use display label option {index}.", expected_attempt=self.latest(task)["number"],
                          runner=self.worker)
        self.assertEqual(len(self.calls), 7)
        saved = self.latest(task)
        self.assertEqual(saved["model_calls"], 0)
        self.assertIn("task model-call limit (7)", saved["diagnostic"])
        self.assertIn("start a separately scoped task", saved["diagnostic"])

    def test_one_automatic_recovery_with_ample_allowance_and_none_when_tight(self):
        for five, week, expected in ((90, 90, 2), (10, 90, 1), (90, 10, 1)):
            with self.subTest(five=five, week=week):
                quota = Quota(Allowance(five), Allowance(week), datetime.now(timezone.utc))
                calls = []

                def worker(root, prompt, output, timeout, **options):
                    calls.append(prompt)
                    output.write_text(json.dumps(dict(findings="Missing patch.", affected_files=["button.py"],
                                                      remaining_work=["Implement the exact change."],
                                                      proposed_checks=[])), encoding="utf-8")
                    return ProcessResult(0)

                with patch("astral.objectives.run_codex", worker), patch(
                        "astral.objectives.current_quota", return_value=quota), patch(
                        "astral.objectives.available_models", return_value=()):
                    task = objective(self.app, self.repo, "Fix display label with Codex.", worker)
                self.assertEqual(len(calls), expected)
                attempts = get_task(self.app, task).attempts
                self.assertEqual(sum(row["model_calls"] for row in attempts), expected)
                self.assertEqual(attempts[-1]["outcome"], "blocked")
                if expected == 1:
                    self.assertIn("too low for an automatic recovery call", attempts[-1]["diagnostic"])

    def test_savi_repair_resends_only_a_bounded_excerpt_and_counts_invocations(self):
        def writer(root, prompt, output, timeout, **options):
            self.calls.append((prompt, options))
            if len(self.calls) == 1:
                output.write_text("INVALID " + "unused " * 8000, encoding="utf-8")
            else:
                output.write_text('{"prompts":["Adjust the label and check its readability."],"image_prompts":[]}',
                                  encoding="utf-8")
            return ProcessResult(0)

        with patch("astral.savi._baseline", return_value=None):
            task = record_handoff(self.app, self.repo, "Adjust the label and check readability.", "Fixture",
                                  None, lambda _: None, writer=writer)
        self.assertEqual(self.latest(task)["outcome"], "handoff_recommended")
        self.assertEqual(self.latest(task)["model_calls"], 2)
        self.assertLess(len(self.calls[1][0]) - len(self.calls[0][0]), 5000)
