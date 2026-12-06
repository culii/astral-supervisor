"""Run Codex tasks and record each attempt with its verification result."""

from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

from .edit import EditError, EditTarget, prepare_edit, verify_edit
from .runner import ProcessResult, run_codex
from .storage import TaskHistory, connect, read_history


PROMPT = "Reply with exactly ASTRAL_OK."
EXPECTED_ANSWER = "ASTRAL_OK"
APP_ROOT = Path(__file__).resolve().parent.parent
Runner = Callable[[Path, str, Path, float], ProcessResult]
EDIT_RUNNER = partial(run_codex, sandbox="workspace-write")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def smoke(
    workspace: Path, timeout: float, runner: Runner = run_codex
) -> tuple[str, str]:
    workspace = workspace.resolve()
    return new_task(workspace, workspace, PROMPT, timeout, runner)


def run_edit(
    app_root: Path,
    target: EditTarget,
    request: str,
    timeout: float,
    runner: Runner = EDIT_RUNNER,
) -> tuple[str, str]:
    return new_task(app_root, target.root, request, timeout, runner, target)


def new_task(
    app_root: Path,
    workspace: Path,
    request: str,
    timeout: float,
    runner: Runner,
    target: EditTarget | None = None,
) -> tuple[str, str]:
    task_id = uuid4().hex
    with closing(connect(app_root, create=True)) as connection:
        with connection:
            connection.execute(
                """
                INSERT INTO tasks (task_id, workspace, prompt, expect_file, expect_line)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    task_id, str(workspace), request,
                    target.relative if target else None,
                    target.line if target else None,
                ),
            )
            start_attempt(connection, task_id, 1)
        outcome = execute_attempt(
            connection, task_id, 1, workspace, request, timeout, runner, target
        )
    return task_id, outcome


def retry(
    app_root: Path, task_id: str, timeout: float = 120, runner: Runner = EDIT_RUNNER
) -> tuple[int, str]:
    connection = connect(app_root)
    if connection is None:
        raise EditError(f"Task {task_id} was not found.")
    with closing(connection):
        with connection:
            # Claim the next attempt before releasing the write lock or launching Codex.
            connection.execute("BEGIN IMMEDIATE")
            history = read_history(connection, task_id)
            if history is None:
                raise EditError(f"Task {task_id} was not found.")
            task, latest = history.task, history.attempts[-1]
            if latest["outcome"] == "success":
                raise EditError("This task already completed successfully.")
            if latest["outcome"] == "running":
                raise EditError(f"Attempt {latest['number']} is already marked as running.")
            project = Path(task["workspace"])
            if not project.is_absolute() or not task["expect_file"] or task["expect_line"] is None:
                raise EditError(
                    "This task lacks the original project path or edit verification rule needed to retry."
                )
            try:
                target = prepare_edit(project, task["expect_file"], task["expect_line"])
                if target.root != project:
                    raise EditError("The saved project path no longer identifies the same Git worktree.")
            except EditError as error:
                raise EditError(f"Retry blocked. {error}") from error
            number = latest["number"] + 1
            start_attempt(connection, task_id, number)
        outcome = execute_attempt(
            connection, task_id, number, project, task["prompt"], timeout, runner, target
        )
    return number, outcome


def start_attempt(connection: sqlite3.Connection, task_id: str, number: int) -> None:
    connection.execute(
        "INSERT INTO attempts (task_id, number, started_at, outcome) VALUES (?, ?, ?, 'running')",
        (task_id, number, utc_now()),
    )


def execute_attempt(
    connection: sqlite3.Connection,
    task_id: str,
    number: int,
    workspace: Path,
    request: str,
    timeout: float,
    runner: Runner,
    target: EditTarget | None,
) -> str:
    prompt = request
    if target:
        prompt += (
            f"\n\nEdit only {target.relative!r}. The file must contain this exact line "
            f"after the edit: {target.line!r}. Leave the change in the working tree "
            "and reply with a brief summary."
        )
    result = None
    answer = None
    missing_diagnostic = "Codex did not write a final answer."
    try:
        with tempfile.TemporaryDirectory(prefix="astral-") as directory:
            last_message = Path(directory) / "last-message.txt"
            result = runner(workspace, prompt, last_message, timeout)
            try:
                answer = last_message.read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError):
                missing_diagnostic = "The final answer could not be read as UTF-8."
    except KeyboardInterrupt:
        outcome = "interrupted"
        diagnostic = "The attempt was interrupted."
    except OSError as error:
        if result is not None:
            outcome = "cleanup_failure"
            diagnostic = "Could not clean up the temporary Codex output."
        else:
            outcome = "launch_failure"
            if isinstance(error, FileNotFoundError):
                diagnostic = "Codex executable or launch path was not found."
            else:
                code = getattr(error, "winerror", None) or error.errno
                diagnostic = f"Could not start Codex (OS error {code})."
    else:
        if result.timed_out:
            outcome = "timeout"
            diagnostic = f"Codex exceeded the {timeout:g}-second timeout."
        elif result.exit_code != 0:
            outcome = "nonzero_exit"
            diagnostic = f"Codex exited with code {result.exit_code}."
        elif answer is None or not answer.strip():
            outcome = "missing_result"
            diagnostic = missing_diagnostic
        elif target:
            outcome = "success"
            diagnostic = "Codex exited successfully and wrote a final answer."
        elif answer.strip() != EXPECTED_ANSWER:
            outcome = "unexpected_answer"
            diagnostic = f"The final answer did not match {EXPECTED_ANSWER}."
        else:
            outcome = "success"
            diagnostic = f"The final answer matched {EXPECTED_ANSWER}."

    diff = None
    verification = "passed" if outcome == "success" else "failed"
    if target:
        verification = "not run"
    if target and (result is not None or outcome == "interrupted"):
        try:
            checked = verify_edit(target)
        except EditError as error:
            verification = "verification_error"
            if outcome == "success":
                outcome = verification
                diagnostic = str(error)
        else:
            diff = checked.diff
            verification = "passed" if checked.outcome == "success" else checked.outcome
            if outcome == "success":
                outcome = checked.outcome
                diagnostic = checked.diagnostic
            else:
                diagnostic += f" {checked.diagnostic}"

    with connection:
        connection.execute(
            """
            UPDATE attempts
            SET finished_at = ?, outcome = ?, exit_code = ?, final_answer = ?,
                diagnostic = ?, token_usage = ?, verification = ?, diff = ?
            WHERE task_id = ? AND number = ?
            """,
            (
                utc_now(),
                outcome,
                result.exit_code if result is not None else None,
                answer,
                diagnostic,
                json.dumps(result.usage) if result and result.usage else None,
                verification,
                diff,
                task_id,
                number,
            ),
        )
    return outcome


def get_task(workspace: Path, task_id: str) -> TaskHistory | None:
    connection = connect(workspace)
    if connection is None:
        return None
    with closing(connection):
        return read_history(connection, task_id)
