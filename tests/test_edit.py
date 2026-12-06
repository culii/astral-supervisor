from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from astral.__main__ import main
from astral.edit import EditError, git, prepare_edit, status
from astral.models import MODEL_SETTINGS
from astral.runner import ProcessResult
from astral.storage import DATABASE, TASK_SCHEMA, migrate
from astral.tasks import get_task, retry, run_edit


LEGACY_SCHEMA = """
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, prompt TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, outcome TEXT NOT NULL,
    exit_code INTEGER, final_answer TEXT, diagnostic TEXT, token_usage TEXT
)
"""


class EditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.app = root / "astral"
        self.app.mkdir()
        self.repo = root / "project with spaces"
        self.repo.mkdir()
        self.file = self.repo / "notes.txt"
        self.file.write_text("Original\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("*.local\n", encoding="utf-8")
        git(self.repo, "init", "--quiet")
        git(self.repo, "add", "--", "notes.txt", ".gitignore")
        git(
            self.repo, "-c", "user.name=Astral test", "-c", "user.email=astral@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Initial content",
        )

    def execute(self, edit=None, final_answer=True, relative="notes.txt"):
        target = prepare_edit(self.repo, relative, "New line")

        def fake_runner(root, prompt, last_message, timeout):
            self.assertEqual(root, self.repo)
            self.assertIn("Apply the requested edit.", prompt)
            self.assertIn(repr(relative), prompt)
            self.assertIn(repr("New line"), prompt)
            self.assertEqual(timeout, 15)
            self.assertFalse(last_message.is_relative_to(self.repo))
            self.assertFalse(last_message.exists())
            self.last_message = last_message
            with closing(sqlite3.connect(self.app / DATABASE)) as connection:
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT outcome, expect_file FROM attempts JOIN tasks USING (task_id)
                        WHERE outcome = 'running' AND number = 1
                        """
                    ).fetchone(),
                    ("running", relative),
                )
            if edit:
                edit()
            if final_answer:
                last_message.write_text("Finished.", encoding="utf-8")
            return ProcessResult(0)

        task_id, outcome = run_edit(self.app, target, "Apply the requested edit.", 15, fake_runner)
        self.assertFalse(self.last_message.parent.exists())
        self.assertFalse((self.repo / DATABASE).exists())
        task = get_task(self.app, task_id).attempts[0]
        self.assertEqual(outcome, task["outcome"])
        return task

    def edit_notes(self):
        self.file.write_text("Original\nNew line\n", encoding="utf-8")

    def configure_models(self, **models):
        path = self.app / MODEL_SETTINGS
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(models), encoding="utf-8-sig")

    def test_success_with_existing_smoke_record_and_show(self):
        database = self.app / DATABASE
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(LEGACY_SCHEMA)
            connection.execute(
                """
                INSERT INTO tasks (task_id, workspace, prompt, started_at, outcome, final_answer)
                VALUES ('old', 'original', 'original prompt', 'original time', 'success', 'ASTRAL_OK')
                """
            )
            connection.execute(
                """
                INSERT INTO tasks (task_id, workspace, prompt, started_at, outcome, diagnostic)
                VALUES ('old-failed', ?, 'original request', 'original time',
                        'missing_change', 'original failure')
                """,
                (str(self.repo),),
            )
        old = get_task(self.app, "old")
        self.assertEqual(old.task["prompt"], "original prompt")
        self.assertEqual(old.attempts[0]["final_answer"], "ASTRAL_OK")
        self.assertEqual(old.attempts[0]["number"], 1)
        self.assertEqual(old.attempts[0]["started_at"], "original time")
        with self.assertRaisesRegex(EditError, "lacks .* verification rule"):
            retry(self.app, "old-failed")
        self.assertEqual(get_task(self.app, "old-failed").attempts[0]["diagnostic"], "original failure")
        task = self.execute(self.edit_notes)
        self.assertEqual(get_task(self.app, "old").attempts, old.attempts)
        self.assertEqual(task["outcome"], "success")
        self.assertEqual(task["verification"], "passed")
        self.assertIn("+New line\n", task["diff"])

        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "show", task["task_id"]]),
            patch("astral.__main__.Path.cwd", return_value=self.repo),
            patch("astral.__main__.APP_ROOT", self.app),
            patch("astral.__main__.run_edit") as new_edit,
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        new_edit.assert_not_called()
        self.assertIn("Verification: passed", output.getvalue())
        self.assertIn("Expected file: notes.txt", output.getvalue())
        self.assertIn("+New line", output.getvalue())

    def test_zero_exit_with_no_edit_fails(self):
        task = self.execute()
        self.assertEqual(task["outcome"], "missing_change")
        self.assertEqual(task["verification"], "missing_change")
        self.assertEqual(task["exit_code"], 0)
        self.assertEqual(task["diff"], "")

    def test_retry_same_task_and_reopen_both_attempts(self):
        first = self.execute()
        task_id = first["task_id"]
        self.assertEqual((first["number"], first["outcome"]), (1, "missing_change"))
        self.assertFalse(status(self.repo))
        self.configure_models(everyday_model="gpt-new-default", stronger_model="gpt-stronger")

        def second_runner(root, prompt, last_message, timeout):
            self.assertEqual(root, self.repo)
            self.assertEqual(
                prompt,
                "Apply the requested edit.\n\nEdit only 'notes.txt'. The file must contain this "
                "exact line after the edit: 'New line'. Leave the change in the working tree "
                "and reply with a brief summary.",
            )
            running = get_task(self.app, task_id).attempts[1]
            self.assertEqual((running["number"], running["outcome"]), (2, "running"))
            with self.assertRaisesRegex(EditError, "Attempt 2 is already marked as running"):
                retry(self.app, task_id, runner=self.fail)
            self.edit_notes()
            last_message.write_text("Edit completed.", encoding="utf-8")
            return ProcessResult(0)

        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "retry", task_id]),
            patch("astral.__main__.APP_ROOT", self.app),
            patch(
                "astral.__main__.retry",
                side_effect=lambda app, task, **kwargs: retry(app, task, runner=second_runner, **kwargs),
            ),
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        self.assertIn(f"Task ID: {task_id}", output.getvalue())
        self.assertIn("Attempt: 2", output.getvalue())

        with closing(sqlite3.connect(self.app / DATABASE)) as connection:
            migrate(connection)
        history = get_task(self.app, task_id)
        self.assertEqual(history.task["workspace"], str(self.repo))
        self.assertEqual(history.task["expect_line"], "New line")
        self.assertEqual([row["number"] for row in history.attempts], [1, 2])
        self.assertEqual(history.attempts[0], first)
        second = history.attempts[1]
        self.assertEqual(second["outcome"], "success")
        self.assertIsNone(second["requested_model"])
        self.assertIn("delegating again", second["model_reason"])
        self.assertEqual(second["exit_code"], 0)
        self.assertEqual(second["verification"], "passed")
        self.assertEqual(second["final_answer"], "Edit completed.")
        self.assertIsNotNone(second["finished_at"])
        self.assertIn("+New line\n", second["diff"])
        with self.assertRaisesRegex(EditError, "already completed successfully"):
            retry(self.app, task_id, runner=self.fail)

        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "show", task_id]),
            patch("astral.__main__.Path.cwd", return_value=self.app),
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        text = output.getvalue()
        self.assertIn("Status: success", text)
        self.assertLess(text.index("Attempt 1"), text.index("Attempt 2"))
        self.assertIn("missing_change (incomplete)", text)
        self.assertIn("The expected file change or exact line is missing.", text)
        self.assertIn("Only the expected file changed and it contains the exact line.", text)
        self.assertIn("+New line", text)

    def test_manual_model_rejection_and_retry_override(self):
        self.configure_models(everyday_model="gpt-everyday", stronger_model="gpt-stronger")
        target = prepare_edit(self.repo, "notes.txt", "New line")
        received = []

        def rejected(root, prompt, last_message, timeout, *, model=None):
            received.append(model)
            return ProcessResult(1, model_rejected=True)

        task_id, outcome = run_edit(
            self.app, target, "Apply the requested edit.", 15, rejected, model="gpt-unavailable"
        )
        self.assertEqual(outcome, "model_unavailable")
        self.assertEqual(retry(self.app, task_id, runner=rejected), (2, "model_unavailable"))

        def accepted(root, prompt, last_message, timeout, *, model=None):
            received.append(model)
            self.edit_notes()
            last_message.write_text("Finished.", encoding="utf-8")
            return ProcessResult(0, usage={"output_tokens": 5}, actual_model=model)

        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "retry", task_id, "--model", "gpt-available"]),
            patch("astral.__main__.APP_ROOT", self.app),
            patch(
                "astral.__main__.retry",
                side_effect=lambda app, task, **kwargs: retry(app, task, runner=accepted, **kwargs),
            ),
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        self.assertIn("Requested model: gpt-available", output.getvalue())
        self.assertIn("Model selection reason: Explicit retry --model override", output.getvalue())
        self.assertEqual(received, ["gpt-unavailable", "gpt-unavailable", "gpt-available"])
        first, second, third = get_task(self.app, task_id).attempts
        self.assertEqual(first["requested_model"], "gpt-unavailable")
        self.assertIn("signed-in account", first["diagnostic"])
        self.assertIsNone(first["actual_model"])
        self.assertIn("Reusing", second["model_reason"])
        self.assertEqual(third["requested_model"], "gpt-available")
        self.assertEqual(third["actual_model"], "gpt-available")
        self.assertIn('"output_tokens": 5', third["token_usage"])

    def test_configured_routing_matrix(self):
        cases = (
            ({}, False, None, None, "CLI default"),
            ({}, True, None, None, "stronger_model is unset"),
            ({"stronger_model": "gpt-strong"}, False, None, None, "CLI default"),
            ({"everyday_model": "gpt-everyday"}, True, None, "gpt-everyday", "stronger_model is unset"),
            (
                {"everyday_model": "gpt-everyday", "stronger_model": "gpt-strong"},
                False, None, "gpt-everyday", "everyday route",
            ),
            (
                {"everyday_model": "gpt-everyday", "stronger_model": "gpt-strong"},
                True, None, "gpt-strong", "Stronger route",
            ),
            (
                {"everyday_model": "gpt-everyday", "stronger_model": "gpt-strong"},
                True, "gpt-manual", "gpt-manual", "Explicit run --model override",
            ),
        )
        for settings, complex_edit, override, expected, reason in cases:
            with self.subTest(settings=settings, complex_edit=complex_edit, override=override):
                if settings:
                    self.configure_models(**settings)
                else:
                    (self.app / MODEL_SETTINGS).unlink(missing_ok=True)
                target = prepare_edit(self.repo, "notes.txt", "New line")

                def fake_runner(root, prompt, last_message, timeout, *, model=None):
                    self.assertEqual(model, expected)
                    last_message.write_text("Finished.", encoding="utf-8")
                    return ProcessResult(0)

                task_id, outcome = run_edit(
                    self.app, target, "Apply the requested edit.", 15, fake_runner,
                    model=override, complex_edit=complex_edit,
                )
                self.assertEqual(outcome, "missing_change")
                attempt = get_task(self.app, task_id).attempts[0]
                self.assertEqual(attempt["requested_model"], expected)
                self.assertIn(reason, attempt["model_reason"])

    def test_cli_passes_complex_and_manual_override(self):
        self.configure_models(stronger_model="gpt-strong")
        args = [
            "astral", "run", "--project", str(self.repo), "--expect-file", "notes.txt",
            "--expect-line", "New line", "--complex", "--model", "gpt-manual",
            "Apply the requested edit.",
        ]

        def fake_runner(root, prompt, last_message, timeout, *, model=None):
            self.assertIn("Requested model: gpt-manual", output.getvalue())
            self.assertEqual(model, "gpt-manual")
            return ProcessResult(1, model_rejected=True)

        output = io.StringIO()
        with (
            patch("sys.argv", args),
            patch("astral.__main__.APP_ROOT", self.app),
            patch(
                "astral.__main__.run_edit",
                side_effect=lambda *args, **kwargs: run_edit(*args, runner=fake_runner, **kwargs),
            ) as launch,
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 1)
        self.assertTrue(launch.call_args.kwargs["complex_edit"])
        self.assertIn("Status: model_unavailable", output.getvalue())

    def test_reopens_attempts_from_before_model_selection(self):
        database = self.app / DATABASE
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(TASK_SCHEMA)
            connection.execute(
                """
                CREATE TABLE attempts (
                    task_id TEXT, number INTEGER, started_at TEXT, finished_at TEXT, outcome TEXT,
                    exit_code INTEGER, final_answer TEXT, diagnostic TEXT, token_usage TEXT,
                    verification TEXT, diff TEXT, PRIMARY KEY (task_id, number)
                )
                """
            )
            connection.execute(
                "INSERT INTO tasks VALUES ('old-edit', ?, 'Saved request', 'notes.txt', 'New line')",
                (str(self.repo),),
            )
            connection.execute(
                """
                INSERT INTO attempts VALUES ('old-edit', 1, 'start', 'finish', 'success', 0,
                    'Saved answer', 'Saved diagnostic', NULL, 'passed', 'Saved diff')
                """
            )
        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "show", "old-edit"]),
            patch("astral.__main__.Path.cwd", return_value=self.app),
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        text = output.getvalue()
        self.assertIn("Saved answer", text)
        self.assertIn("Requested model: unknown", text)
        self.assertIn("Actual model: unknown", text)
        self.assertIn("Token usage: unknown", text)
        self.assertIn("Saved diff", text)
        attempts = get_task(self.app, "old-edit").attempts
        self.assertEqual([attempt["number"] for attempt in attempts], [1])
        self.assertIsNone(attempts[0]["model_reason"])

    def test_reported_model_mismatch_is_not_silent(self):
        target = prepare_edit(self.repo, "notes.txt", "New line")

        def fake_runner(root, prompt, last_message, timeout, *, model=None):
            self.edit_notes()
            last_message.write_text("Finished.", encoding="utf-8")
            return ProcessResult(0, actual_model="gpt-different")

        task_id, outcome = run_edit(
            self.app, target, "Apply the requested edit.", 15, fake_runner, model="gpt-requested"
        )
        attempt = get_task(self.app, task_id).attempts[0]
        self.assertEqual(outcome, "model_mismatch")
        self.assertEqual(attempt["requested_model"], "gpt-requested")
        self.assertEqual(attempt["actual_model"], "gpt-different")
        self.assertEqual(attempt["verification"], "passed")

    def test_retry_dirty_repo_preserves_edits_and_history(self):
        first = self.execute()
        task_id = first["task_id"]
        self.file.write_text("Unsaved local work\n", encoding="utf-8")
        before = self.file.read_bytes()

        errors = io.StringIO()
        with (
            patch("sys.argv", ["astral", "retry", task_id]),
            patch("astral.__main__.APP_ROOT", self.app),
            redirect_stderr(errors),
        ):
            self.assertEqual(main(), 1)
        self.assertIn("Retry blocked. The Git working tree must be clean", errors.getvalue())
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(status(self.repo), {"notes.txt"})
        self.assertEqual(get_task(self.app, task_id).attempts, [first])

    def test_retry_blocks_when_expected_line_is_already_committed(self):
        first = self.execute()
        task_id = first["task_id"]
        self.edit_notes()
        git(self.repo, "add", "--", "notes.txt")
        git(
            self.repo, "-c", "user.name=Astral test", "-c", "user.email=astral@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Record manual edit",
        )
        before = self.file.read_bytes()
        self.assertFalse(status(self.repo))
        with self.assertRaisesRegex(EditError, "Retry blocked.*expected line already exists"):
            retry(self.app, task_id, runner=self.fail)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(get_task(self.app, task_id).attempts, [first])

    def test_missing_answer_fails_and_preserves_diff(self):
        task = self.execute(self.edit_notes, final_answer=False)
        self.assertEqual(task["outcome"], "missing_result")
        self.assertEqual(task["verification"], "passed")
        self.assertIn("+New line", task["diff"])

    def test_unexpected_untracked_file_fails_and_preserves_files(self):
        unexpected = self.repo / "extra.local"

        def edit():
            self.edit_notes()
            unexpected.write_text("Untracked\n", encoding="utf-8")

        task = self.execute(edit)
        self.assertEqual(task["outcome"], "unexpected_changes")
        self.assertIn("extra.local", task["diagnostic"])
        self.assertTrue(unexpected.is_file())
        self.assertIn("New line", self.file.read_text(encoding="utf-8"))

    def test_new_target_file_has_a_saved_diff(self):
        created = self.repo / "new notes.txt"
        task = self.execute(
            lambda: created.write_text("New line\n", encoding="utf-8"),
            relative=created.name,
        )
        self.assertEqual(task["outcome"], "success")
        self.assertIn("+New line", task["diff"])

    def test_preflight_rejects_escape_existing_line_and_dirty_worktree(self):
        with self.assertRaisesRegex(EditError, "relative path"):
            prepare_edit(self.repo, "../escape.txt", "New line")
        with self.assertRaisesRegex(EditError, "already exists"):
            prepare_edit(self.repo, "notes.txt", "Original")
        self.edit_notes()
        with self.assertRaisesRegex(EditError, "must be clean"):
            prepare_edit(self.repo, "notes.txt", "Other line")
        self.assertFalse((self.app / DATABASE).exists())
