from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from astral.call_history import CallContext, ModelCall, list_model_calls
from astral.edit import git, prepare_edit
from astral.objectives import objective
from astral.plan_recovery import recover_interrupted
from astral.quota import Allowance, Quota
from astral.runner import ProcessResult
from astral.savi import record_handoff
from astral.savi_image import generate_reference
from astral.storage import DATABASE, connect, list_attempts
from astral.tasks import get_task, retry, run_edit, smoke
from astral.usage import attempt_tokens


class ModelCallHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Path(folder.name).resolve()

    def calls(self, task):
        return list_model_calls(self.app, task_id=task)

    def test_legacy_migration_preserves_aggregate_without_inventing_calls(self):
        path = self.app / DATABASE
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE tasks (task_id TEXT PRIMARY KEY, workspace TEXT, prompt TEXT,
                       started_at TEXT, finished_at TEXT, outcome TEXT, exit_code INTEGER,
                       final_answer TEXT, diagnostic TEXT, token_usage TEXT)""")
            db.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ("legacy", str(self.app), "prompt", "start", "finish", "success", 0, "answer", "",
                        '{"input_tokens": 23, "output_tokens": 3}'))
        for _ in range(2):
            rows = list_attempts(self.app)
            self.assertEqual(attempt_tokens(rows[0]), {"input_tokens": 23, "output_tokens": 3})
            self.assertEqual(self.calls("legacy"), [])
        # Upgrade an already migrated attempt/plan schema as well.
        with closing(connect(self.app)) as db, db:
            db.execute("DROP TABLE model_calls")
        self.assertEqual(self.calls("legacy"), [])
        self.assertEqual(len(list_attempts(self.app)), 1)

    def test_exit_zero_with_invalid_smoke_result_and_incomplete_usage(self):
        def worker(root, prompt, output, timeout, **options):
            output.write_text("private response", encoding="utf-8")
            return ProcessResult(0, usage={"input_tokens": 0, "reasoning_output_tokens": 3})

        task, outcome = smoke(self.app, 1, worker)
        self.assertEqual(outcome, "unexpected_answer")
        call, = self.calls(task)
        self.assertEqual((call["execution_outcome"], call["validation_outcome"], call["failure_class"]),
                         ("succeeded", "failed", "unexpected_answer"))
        self.assertEqual(call["input_tokens"], 0)
        self.assertEqual(call["reasoning_tokens"], 3)
        for missing in ("cached_input_tokens", "uncached_input_tokens", "output_tokens", "actual_effort",
                        "actual_model", "quota_checked_at", "total_tokens"):
            self.assertIsNone(call[missing])
        self.assertNotIn("private response", tuple(call))
        self.assertEqual(call["task_outcome"], outcome)

    def test_savi_validation_recovery_and_reference_use_individual_usage(self):
        attempt_prompts = []

        def draft(root, prompt, output, timeout, **options):
            attempt_prompts.append(prompt)
            if len(attempt_prompts) == 1:
                output.write_text("invalid JSON", encoding="utf-8")
                return ProcessResult(0, usage={"input_tokens": 10, "cached_input_tokens": 3})
            output.write_text(json.dumps({
                "prompts": ["Build the gate."],
                "image_prompts": [{"prompt": "Castle gate", "viewpoint": "front", "orientation": "",
                                   "prompt_numbers": [1], "purpose": "Guide silhouette."}],
            }), encoding="utf-8")
            return ProcessResult(0, usage={"input_tokens": 20, "output_tokens": 5}, actual_model="actual-codex")

        def image(root, prompt, output, timeout, **options):
            output.write_text('{"error":"invalid image"}', encoding="utf-8")
            return ProcessResult(0, usage={"output_tokens": 7})

        def generate(path, prompt, **options):
            return generate_reference(path, prompt, runner=image, **options)

        with patch("astral.savi.generate_reference", side_effect=generate):
            task = record_handoff(self.app, None, "Build a gate with a reference image.", "test", None,
                                  lambda _: None, writer=draft)
        first, second, reference = self.calls(task)
        self.assertEqual([row["attempt_number"] for row in (first, second, reference)], [1, 1, 1])
        self.assertEqual([row["operation_category"] for row in (first, second, reference)],
                         ["savi_brief", "savi_brief", "savi_reference_image"])
        self.assertEqual([row["is_recovery"] for row in (first, second, reference)], [0, 1, 0])
        self.assertEqual([row["validation_outcome"] for row in (first, second, reference)],
                         ["failed", "passed", "failed"])
        self.assertEqual([row["prompt_chars"] for row in (first, second)], list(map(len, attempt_prompts)))
        self.assertEqual([row["input_tokens"] for row in (first, second, reference)], [10, 20, None])
        self.assertEqual([row["output_tokens"] for row in (first, second, reference)], [None, 5, 7])
        self.assertEqual(first["uncached_input_tokens"], 7)
        self.assertIsNone(second["uncached_input_tokens"])
        saved = list_attempts(self.app)[0]
        self.assertEqual(saved["model_calls"], 2)
        self.assertEqual(attempt_tokens(saved), {"input_tokens": 30, "cached_input_tokens": 3, "output_tokens": 12})
        self.assertEqual(first["task_outcome"], "handoff_recommended")
        self.assertNotEqual(first["task_state"], "completed")
        with closing(connect(self.app)) as db:
            self.assertEqual(len(list_model_calls(self.app, task_id=task, attempt_number=1)), 3)
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT call_id) FROM model_calls").fetchone()[0], 3)

    def test_failed_dispatch_and_interruption_do_not_retry_automatically(self):
        for exception, attempt_outcome, execution, failure in (
            (FileNotFoundError, "launch_failure", "failed", "dispatch_error"),
            (KeyboardInterrupt, "interrupted", "interrupted", "interrupted"),
        ):
            with self.subTest(exception=exception):
                def worker(*args, **kwargs):
                    raise exception("private error")

                task, result = smoke(self.app, 1, worker)
                call, = self.calls(task)
                self.assertEqual(result, attempt_outcome)
                self.assertEqual((call["execution_outcome"], call["failure_class"], call["validation_outcome"]),
                                 (execution, failure, "not_run"))
                self.assertIsNone(call["exit_code"])
                self.assertIsNone(call["input_tokens"])
                self.assertGreaterEqual(call["duration_ms"], 0)
                self.assertNotIn("private error", tuple(call))

    def test_saved_quota_and_requested_vs_reported_effort(self):
        now = datetime.now(timezone.utc)
        quota = Quota(Allowance(35, 1970000000), Allowance(None, 1971000000), now, True)

        def worker(root, prompt, output, timeout, **options):
            output.write_text("ASTRAL_OK", encoding="utf-8")
            return ProcessResult(0, usage={"output_tokens": 6}, actual_model="provider-model", actual_effort="medium")

        with (
            patch("astral.tasks.run_codex", worker),
            patch("astral.tasks.available_models"),
            patch("astral.tasks.current_quota", return_value=quota) as read_quota,
            patch("astral.tasks.configured_effort", return_value="low"),
        ):
            task, _ = smoke(self.app, 1, worker)
        read_quota.assert_called_once_with()
        call, = self.calls(task)
        self.assertIsNone(call["requested_model"])
        self.assertEqual((call["actual_model"], call["requested_effort"], call["actual_effort"]),
                         ("provider-model", "low", "medium"))
        self.assertEqual(call["quota_checked_at"], now.isoformat())
        self.assertEqual((call["five_hour_remaining"], call["five_hour_resets_at"]), (35, 1970000000))
        self.assertEqual((call["weekly_remaining"], call["weekly_resets_at"]), (None, 1971000000))

    def test_quota_block_before_dispatch_does_not_create_a_call(self):
        quota = Quota(Allowance(0), Allowance(90), datetime.now(timezone.utc), False)

        def blocked_worker(*args, **options):
            self.fail("A quota-blocked task dispatched a worker")

        with (
            patch("astral.tasks.run_codex", blocked_worker),
            patch("astral.tasks.available_models"),
            patch("astral.tasks.current_quota", return_value=quota),
        ):
            task, outcome = smoke(self.app, 1, blocked_worker)
        self.assertEqual(outcome, "tool_failure")
        self.assertEqual(self.calls(task), [])

    def test_edit_retry_updates_task_outcome_for_earlier_calls(self):
        repo = self.app / "repo"
        repo.mkdir()
        path = repo / "edit.txt"
        path.write_text("old\n", encoding="utf-8")
        git(repo, "init", "--quiet")
        git(repo, "add", "edit.txt")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture")
        target = prepare_edit(repo, "edit.txt", "new")

        def invalid(root, prompt, output, timeout, **options):
            output.write_text("claimed edit", encoding="utf-8")
            return ProcessResult(0)

        def valid(root, prompt, output, timeout, **options):
            path.write_text("new\n", encoding="utf-8")
            return invalid(root, prompt, output, timeout, **options)

        task, failed = run_edit(self.app, target, "Apply the edit.", 1, invalid)
        self.assertNotEqual(failed, "success")
        self.assertEqual(retry(self.app, task, 1, valid), (2, "success"))
        first, second = self.calls(task)
        self.assertEqual((first["attempt_outcome"], first["task_outcome"]), (failed, "success"))
        self.assertEqual([row["validation_outcome"] for row in (first, second)], ["failed", "passed"])
        self.assertEqual([row["is_recovery"] for row in (first, second)], [0, 1])

    def test_objective_with_invalid_json_records_stage_validation(self):
        def worker(root, prompt, output, timeout, **options):
            output.write_text("not a structured answer", encoding="utf-8")
            return ProcessResult(0)

        task = objective(self.app, None, "What is the purpose of version control?", worker)
        call, = self.calls(task)
        self.assertEqual((call["execution_outcome"], call["validation_outcome"], call["failure_class"]),
                         ("succeeded", "failed", "invalid_output"))
        self.assertIsNotNone(call["execution_phase"])
        self.assertEqual(call["attempt_outcome"], get_task(self.app, task).attempts[-1]["outcome"])

    def test_abandoned_calls_are_reconciled_idempotently(self):
        task, _ = smoke(self.app, 1, lambda *args: ProcessResult(1))
        with closing(connect(self.app)) as db, db:
            db.executemany("""INSERT INTO model_calls (task_id, attempt_number, execution_phase,
                           operation_category, complexity, provider, is_recovery, started_at, prompt_chars,
                           execution_outcome, owner_pid) VALUES (?, 1, 'cli', 'smoke_check', 'simple', 'codex',
                           0, 'start', 3, ?, ?)""", [
                               (task, "running", 123),
                               (task, "succeeded", 123),
                               (task, "running", 456),
                           ])
        with patch("astral.plan_recovery._exited", side_effect=lambda pid: pid == 123):
            recover_interrupted(self.app)
            before = [dict(call) for call in self.calls(task)]
            recover_interrupted(self.app)
        self.assertEqual([dict(call) for call in self.calls(task)], before)
        _, interrupted, unvalidated, live = before
        self.assertEqual((interrupted["execution_outcome"], interrupted["validation_outcome"]),
                         ("interrupted", "not_run"))
        self.assertIsNone(interrupted["duration_ms"])
        self.assertEqual((unvalidated["execution_outcome"], unvalidated["validation_outcome"]),
                         ("succeeded", "interrupted"))
        self.assertEqual(live["execution_outcome"], "running")

    def test_claude_usage_preserves_cache_semantics_and_validation_is_idempotent(self):
        task, _ = smoke(self.app, 1, lambda *args: ProcessResult(1))
        call = ModelCall(CallContext(self.app, task, 1, "answer", "simple"), "answer", provider="claude")
        def worker(*args):
            return ProcessResult(0, usage={
                "input_tokens": 2, "cached_input_tokens": 9, "cache_write_input_tokens": 4,
            })
        call.run(worker, self.app, "prompt", self.app / "unused", 1)
        call.validate("passed")
        call.validate("failed", "invalid_output")
        _, saved = self.calls(task)
        self.assertEqual((saved["reported_input_tokens"], saved["input_tokens"],
                          saved["uncached_input_tokens"], saved["cached_input_tokens"]), (2, 15, 6, 9))
        self.assertEqual(saved["validation_outcome"], "passed")
        self.assertIsNone(saved["failure_class"])
        self.assertIsNone(saved["total_tokens"])


if __name__ == "__main__":
    unittest.main()
