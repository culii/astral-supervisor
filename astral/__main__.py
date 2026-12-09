"""Command-line entry point for Astral."""

import argparse
import math
from pathlib import Path
import sqlite3
import sys

from .edit import EditError, prepare_edit
from .models import ModelSettingsError, model_id
from .storage import attempt_verification, requested_model_label
from .tasks import APP_ROOT, get_task, retry, run_edit, smoke


def positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    return seconds


def model_argument(value: str) -> str:
    try:
        return model_id(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m astral")
    commands = parser.add_subparsers(dest="command", required=True)
    smoke_command = commands.add_parser("smoke", help="Run and record a Codex smoke test")
    smoke_command.add_argument(
        "--timeout", type=positive_seconds, default=120, metavar="SECONDS",
        help="Seconds to wait for Codex (default: %(default)s)",
    )
    run_command = commands.add_parser("run", help="Run and verify a single-file edit")
    run_command.add_argument("--project", type=Path, required=True)
    run_command.add_argument("--expect-file", required=True)
    run_command.add_argument("--expect-line", required=True)
    run_command.add_argument("--model", type=model_argument, metavar="ID")
    run_command.add_argument("--complex", action="store_true", help="Request the stronger model route")
    run_command.add_argument(
        "--timeout", type=positive_seconds, default=120, metavar="SECONDS",
        help="Seconds to wait for Codex (default: %(default)s)",
    )
    run_command.add_argument("request")
    retry_command = commands.add_parser("retry", help="Retry a failed edit task")
    retry_command.add_argument("task_id")
    retry_command.add_argument("--model", type=model_argument, metavar="ID")
    show_command = commands.add_parser("show", help="Display a recorded task")
    show_command.add_argument("task_id")
    commands.add_parser("ui", help="Open Astral's Command Centre")
    args = parser.parse_args()
    workspace = Path.cwd()

    try:
        if args.command == "ui":
            try:
                from .ui import launch
            except ImportError as error:
                raise OSError("Tkinter is required to open the Astral desktop screen.") from error

            launch(APP_ROOT)
            return 0
        if args.command == "retry":
            number, outcome = retry(APP_ROOT, args.task_id, model=args.model)
            print(f"Task ID: {args.task_id}")
            print(f"Attempt: {number}")
            print(f"Status: {outcome}")
            return 0 if outcome == "success" else 1
        if args.command in ("smoke", "run"):
            if args.command == "smoke":
                task_id, outcome = smoke(workspace, args.timeout)
            else:
                target = prepare_edit(args.project, args.expect_file, args.expect_line)
                print(f"Project: {target.root}")
                print(f"Request: {args.request}")
                print(
                    f"Verification rule: Only {target.relative} may change and it must "
                    f"contain the exact line {target.line!r}.",
                    flush=True,
                )
                task_id, outcome = run_edit(
                    APP_ROOT, target, args.request, args.timeout,
                    model=args.model, complex_edit=args.complex,
                )
            print(f"Task ID: {task_id}")
            print(f"Status: {outcome}")
            return 0 if outcome == "success" else 1

        history = get_task(workspace, args.task_id)
        if history is None and workspace.resolve() != APP_ROOT:
            history = get_task(APP_ROOT, args.task_id)
    except (EditError, ModelSettingsError, OSError, sqlite3.Error) as error:
        print(f"Astral: {error}", file=sys.stderr)
        return 1
    if history is None:
        print(f"Astral: task {args.task_id} was not found.", file=sys.stderr)
        return 1

    task = history.task
    is_edit = task["expect_file"] is not None
    print(f"Task ID: {task['task_id']}")
    print(f"Workspace: {task['workspace']}")
    print(f"Prompt: {task['prompt']}")
    if is_edit:
        print(f"Expected file: {task['expect_file']}")
        print(f"Expected line: {task['expect_line']!r}")
    print(f"Status: {history.attempts[-1]['outcome']}")
    for attempt in history.attempts:
        print_attempt(attempt, is_edit)
    return 0


def print_attempt(attempt: sqlite3.Row, is_edit: bool) -> None:
    outcome = attempt["outcome"]
    print(f"\nAttempt {attempt['number']}")
    label = "missing_change (incomplete)" if outcome == "missing_change" else outcome
    print(f"Outcome: {label}")
    if attempt["objective_stage"]:
        print(f"Stage: {attempt['objective_stage']}")
    print(f"Started (UTC): {attempt['started_at']}")
    print(f"Finished (UTC): {attempt['finished_at'] or '(pending)'}")
    exit_code = attempt["exit_code"]
    print(f"Exit code: {exit_code if exit_code is not None else '(unavailable)'}")
    print("Final answer:")
    answer = attempt["final_answer"]
    print(answer if answer is not None else "(unavailable)")
    print(f"Verification: {attempt_verification(attempt, is_edit)}")
    if attempt["diagnostic"]:
        print(f"Diagnostic: {attempt['diagnostic']}")
    if attempt["work_route"]:
        from .routing import work_route_label
        print(f"Work route: {work_route_label(attempt['work_route'])}")
    print(f"Requested model: {requested_model_label(attempt)}")
    print(f"Model selection reason: {attempt['model_reason'] or 'unknown'}")
    print(f"Actual model: {attempt['actual_model'] or 'unknown'}")
    print(f"Token usage: {attempt['token_usage'] or 'unknown'}")
    if attempt["request_text"]:
        print(f"Attempt request: {attempt['request_text']}")
    if attempt["user_feedback"]:
        print(f"Your feedback: {attempt['user_feedback']}")
    if attempt["creator_note"]:
        print(f"Saved creator note: {attempt['creator_note']}")
    if attempt["image_details"]:
        print(f"Image generation: {attempt['image_details']}")
    if is_edit or attempt["diff"] is not None:
        print("Diff:")
        diff = attempt["diff"]
        print("(unavailable)" if diff is None else diff.rstrip("\n") or "(no changes)")


if __name__ == "__main__":
    raise SystemExit(main())
