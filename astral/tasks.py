"""Run Codex tasks and record each attempt with its verification result."""

from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Protocol
from uuid import uuid4

from .edit import EditError, EditTarget, git, prepare_edit, verify_edit
from .spawn_workspace import NO_PUSH, dev_world, send_to_dev
from .models import CLI_DEFAULT, ModelSelection, new_edit_model, retry_model
from .runner import ProcessResult, run_codex
from .codex_catalog import available_models
from .effort import configured_effort, effort_reason
from .preferences import load_behavior
from .budget import ExecutionBudget, reserve_call
from .adaptive import Dispatch, DispatchBlocked
from .call_history import CallContext, ModelCall
from .quota import current_quota
from .storage import TaskHistory, connect, read_history, workspace_operation


PROMPT = "Reply with exactly ASTRAL_OK."
EXPECTED_ANSWER = "ASTRAL_OK"
APP_ROOT = Path(__file__).resolve().parent.parent
EDIT_RUNNER = partial(run_codex, sandbox="workspace-write")


class Runner(Protocol):
    def __call__(
        self, workspace: Path, prompt: str, last_message: Path, timeout: float,
        /, *, model: str | None = None,
    ) -> ProcessResult: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def smoke(
    workspace: Path, timeout: float, runner: Runner = run_codex, *, settings_app: Path | None = None
) -> tuple[str, str]:
    workspace = workspace.resolve()
    behavior = load_behavior(settings_app or workspace)
    ledger = settings_app if settings_app is not None and behavior.adaptive_execution else workspace
    return new_task(ledger, workspace, PROMPT, timeout, runner, behavior=behavior)


def run_edit(
    app_root: Path,
    target: EditTarget,
    request: str,
    timeout: float,
    runner: Runner = EDIT_RUNNER,
    *,
    model: str | None = None,
    complex_edit: bool = False,
    selection: ModelSelection | None = None,
    on_started: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    behavior = load_behavior(app_root)
    pinned = selection is not None or model is not None
    if selection is None:
        selection = new_edit_model(app_root, model, complex_edit=complex_edit)
        pinned = pinned or (selection.model_id is not None and behavior.adaptive_options.model_selection == "configured")
        if selection.model_id is None and runner is EDIT_RUNNER:
            selection = new_edit_model(app_root, model, complex_edit=complex_edit, catalog=available_models())
    return new_task(
        app_root, target.root, request, timeout, runner, target, selection,
        on_started=on_started, desired_effort="high" if complex_edit else "low", pinned=pinned, behavior=behavior,
    )


@workspace_operation
def new_task(
    app_root: Path,
    workspace: Path,
    request: str,
    timeout: float,
    runner: Runner,
    target: EditTarget | None = None,
    selection: ModelSelection = CLI_DEFAULT,
    *,
    on_started: Callable[[str], None] | None = None,
    desired_effort: str = "low",
    pinned: bool = False,
    behavior=None,
) -> tuple[str, str]:
    behavior = behavior or load_behavior(app_root)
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
            start_attempt(connection, task_id, 1, selection)
        if on_started is not None:
            on_started(task_id)
        outcome = execute_attempt(
            connection, task_id, 1, workspace, request, timeout, runner, target, selection,
            app_root=app_root, desired_effort=desired_effort, behavior=behavior, pinned=pinned,
        )
    return task_id, outcome


@workspace_operation
def retry(
    app_root: Path, task_id: str, timeout: float = 120, runner: Runner = EDIT_RUNNER,
    *, model: str | None = None,
    on_started: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    behavior = load_behavior(app_root)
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
            blocked = retry_block_reason(history)
            if blocked:
                raise EditError(blocked)
            task, latest = history.task, history.attempts[-1]
            project = Path(task["workspace"])
            try:
                target = prepare_edit(project, task["expect_file"], task["expect_line"])
                if target.root != project:
                    raise EditError("The saved project path no longer identifies the same Git worktree.")
            except EditError as error:
                raise EditError(f"Retry blocked. {error}") from error
            number = latest["number"] + 1
            selection = retry_model(model, latest["requested_model"], latest["number"])
            pinned = True
            if behavior.adaptive_execution and model is None:
                previous = connection.execute("""SELECT decision_json FROM model_calls
                    WHERE task_id=? AND attempt_number=? ORDER BY call_id DESC LIMIT 1""",
                                              (task_id, latest["number"])).fetchone()
                if previous and previous["decision_json"]:
                    try:
                        pinned = bool(json.loads(previous["decision_json"]).get("pinned_model"))
                    except (ValueError, AttributeError):
                        pinned = False
            start_attempt(connection, task_id, number, selection)
            feedback = latest["creator_note"] or latest["user_feedback"]
            if feedback:
                connection.execute("UPDATE attempts SET user_feedback=? WHERE task_id=? AND number=?",
                                   (feedback, task_id, number))
        if on_started is not None:
            on_started(task_id)
        request = task["prompt"]
        if feedback:
            request += "\n\nCreator feedback for this retry (the saved verification rule still applies):\n" + feedback
        outcome = execute_attempt(
            connection, task_id, number, project, request, timeout, runner, target, selection,
            app_root=app_root, desired_effort="medium" if feedback else "low", behavior=behavior, pinned=pinned,
        )
    return number, outcome


def retry_block_reason(history: TaskHistory) -> str | None:
    task, latest = history.task, history.attempts[-1]
    if latest["outcome"] == "success":
        return "This task already completed successfully."
    if latest["outcome"] == "dev_push_failed":
        return "Reconcile the local edit and unconfirmed Spawn dev deployment before requesting further work."
    if latest["outcome"] == "running":
        return f"Attempt {latest['number']} is already marked as running."
    if not Path(task["workspace"]).is_absolute() or not task["expect_file"] or task["expect_line"] is None:
        return "This task lacks the original project path or edit verification rule needed to retry."
    return None


def start_attempt(
    connection: sqlite3.Connection, task_id: str, number: int, selection: ModelSelection
) -> None:
    connection.execute(
        """
        INSERT INTO attempts (task_id, number, started_at, outcome, requested_model, model_reason)
        VALUES (?, ?, ?, 'running', ?, ?)
        """,
        (task_id, number, utc_now(), selection.model_id, selection.reason),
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
    selection: ModelSelection,
    *,
    app_root: Path,
    behavior,
    desired_effort: str = "low",
    pinned: bool = True,
) -> str:
    effort = None
    quota_blocked = False
    quota = None
    if behavior.adaptive_execution:
        with connection:
            connection.execute("UPDATE attempts SET model_calls=0,prompt_chars=0 WHERE task_id=? AND number=? "
                               "AND model_calls IS NULL", (task_id, number))
    if runner is EDIT_RUNNER or runner is run_codex:
        available_models()
        if not behavior.adaptive_execution:
            quota = current_quota()
            quota_blocked = ExecutionBudget.for_scope("Edit", request, quota).exhausted
        if not behavior.adaptive_execution and not quota_blocked:
            effort = configured_effort(selection.model_id, desired_effort, quota, behavior)
            allowance_reason = ExecutionBudget.for_scope("Edit", request, quota,
                                                        conserve=behavior.conserve_usage).allowance_reason
            selection = ModelSelection(selection.model_id, selection.reason
                                       + effort_reason(effort, preference=behavior.effort) + allowance_reason)
            with connection:
                connection.execute("UPDATE attempts SET model_reason=? WHERE task_id=? AND number=?",
                                   (selection.reason, task_id, number))
    prompt = request
    base = None
    if target and not behavior.adaptive_execution:
        print(
            f"Requested model: {selection.label}\nModel selection reason: {selection.reason}",
            flush=True,
        )
    if target:
        prompt += (
            f"\n\nEdit only {target.relative!r}. The file must contain this exact line "
            f"after the edit: {target.line!r}. Leave the change in the working tree "
            "and reply with a brief summary."
        )
    result = call = None
    answer = None
    missing_diagnostic = "Codex did not write a final answer."
    try:
        if target and dev_world(app_root, workspace):
            base = git(workspace, "rev-parse", "HEAD").decode().strip()
            prompt += "\nLeave the edit in the working copy for Astral to verify and deploy."
        with tempfile.TemporaryDirectory(prefix="astral-") as directory:
            last_message = Path(directory) / "last-message.txt"
            kwargs = {} if selection.model_id is None else {"model": selection.model_id}
            if effort:
                kwargs["effort"] = effort
            if quota_blocked:
                result = ProcessResult(1, tool_failure="Codex reports that ordinary subscription usage is unavailable.")
            else:
                budget = ExecutionBudget.for_scope("Edit", request, quota, files=3 if desired_effort == "high" else 0,
                                                   conserve=behavior.conserve_usage, adaptive=behavior.adaptive_execution)
                dispatch = None
                if behavior.adaptive_execution:
                    dispatch = Dispatch(behavior, budget, "CLI work", request, selection.model_id if pinned else None,
                                        read_quota=current_quota if runner is EDIT_RUNNER or runner is run_codex else None,
                                        desired_effort=desired_effort)
                problem = "" if dispatch else reserve_call(connection, task_id, number, "cli", "CLI work", budget, prompt)
                if problem:
                    result = ProcessResult(1, tool_failure=problem)
                else:
                    context = CallContext(connection, task_id, number, "cli", budget.tier)
                    call = ModelCall(context, "cli_edit" if target else "smoke_check",
                                     recovery=number > 1, quota=quota)
                    try:
                        result = call.run(runner, workspace, prompt, last_message, timeout, dispatch=dispatch, **kwargs)
                    except DispatchBlocked as error:
                        result = ProcessResult(1, tool_failure=str(error))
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
        elif result.model_rejected:
            outcome = "model_unavailable"
            diagnostic = "Codex rejected the model or it is unavailable to the signed-in account."
        elif result.tool_failure:
            outcome = "tool_failure"
            diagnostic = result.tool_failure
        elif result.exit_code != 0:
            outcome = "nonzero_exit"
            diagnostic = f"Codex exited with code {result.exit_code}."
        elif call and call.requested_model and result.actual_model and result.actual_model != call.requested_model:
            outcome = "model_mismatch"
            diagnostic = "Codex reported a different model from the requested model."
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

    if result is not None and result.tool_failure and outcome != "tool_failure":
        diagnostic += f" {result.tool_failure}"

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
    if call:
        if outcome == "success":
            call.validate("passed")
        elif outcome == "interrupted":
            call.validate("interrupted", "interrupted")
        elif outcome == "cleanup_failure":
            call.validate("not_run", "output_cleanup_failed")
        else:
            call.validate("failed", outcome)
    if outcome == "success" and base and NO_PUSH.search(request.replace("’", "'")):
        diagnostic += " Local-only request. No dev deployment attempted."
    elif outcome == "success" and base and target:
        try:
            diagnostic += f" {send_to_dev(app_root, workspace, target.relative, diff, base)}"
        except (ValueError, OSError) as error:
            outcome = "dev_push_failed"
            diagnostic += f" {error}"

    with connection:
        connection.execute(
            """
            UPDATE attempts
            SET finished_at = ?, outcome = ?, exit_code = ?, final_answer = ?,
                diagnostic = ?, token_usage = ?, verification = ?, diff = ?, actual_model = ?, model_provider = ?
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
                result.actual_model if result is not None else None,
                "Codex",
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
        connection.execute("BEGIN")
        return read_history(connection, task_id)
