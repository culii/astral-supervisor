"""Manually re-attempt saved requests through their existing execution paths."""

from contextlib import closing
import json
from pathlib import Path

from .models import retry_model
from .objectives import can_resume_spawn, objective
from .runner import run_codex
from .savi import record_handoff, savi_route
from .storage import connect, read_history
from .tasks import EDIT_RUNNER, PROMPT, execute_attempt, get_task, retry, retry_block_reason, start_attempt
from .spawn import CREDENTIAL
from .routing import WorkRoute


def continue_block_reason(history):
    if history is None:
        return "Select a task awaiting your input."
    if any(attempt["outcome"] == "running" for attempt in history.attempts):
        return "Another attempt for this task is already running."
    latest = history.attempts[-1]
    if (history.task["expect_file"] is not None
            or latest["objective_stage"] not in ("Inspect", "Edit", "Review", "Answer", "Trail spacing")):
        return "This saved workflow supports re-attempting, but cannot continue with review feedback."
    if latest["outcome"] not in ("needs_review", "needs_clarification"):
        return "This task is not awaiting review or clarification."
    return None


def continue_task(app, task_id, feedback, *, expected_attempt, runner=run_codex,
                  notify=lambda message: None, on_started=None, savi_writer=None):
    """Resume the selected saved objective with explicit feedback, never new-task routing."""
    history = get_task(app, task_id)
    blocked = continue_block_reason(history)
    if blocked:
        raise ValueError(blocked)
    latest = history.attempts[-1]
    if latest["number"] != expected_attempt:
        raise ValueError("This task has a newer attempt. Refresh it before continuing.")
    if not isinstance(feedback, str) or not feedback.strip():
        raise ValueError("Enter your feedback before continuing this task.")
    if len(feedback) > 12000:
        raise ValueError("Keep review feedback within 12,000 characters.")
    feedback = CREDENTIAL.sub("[redacted]", feedback.strip())
    evidence = [{"attempt": row["number"], "stage": row["objective_stage"], "outcome": row["outcome"],
                 "result": (row["final_answer"] or row["diagnostic"] or "")[:10000],
                 "verification": row["verification"], "diff": (row["diff"] or "")[:10000]}
                for row in history.attempts[-3:]]
    context = ((latest["conversation_context"] or "")[:8000] +
               "\n\nSaved results of this same task for review continuation:\n" + json.dumps(evidence))
    try:
        paths = json.loads(latest["savi_references"] or "[]")
        images = tuple(Path(path) for path in paths if isinstance(path, str) and Path(path).is_file())
    except (ValueError, TypeError):
        images = ()
    return objective(app, history.task["workspace"], history.task["prompt"], runner, notify,
                     task_id, latest["savi_world"], images=images, on_started=on_started,
                     documents=latest["reference_context"] or "", conversation=CREDENTIAL.sub("[redacted]", context),
                     review_feedback=feedback, expected_attempt=expected_attempt, savi_writer=savi_writer)


def replay_block_reason(history):
    if history is None:
        return "Select a saved task."
    running = next((attempt for attempt in history.attempts if attempt["outcome"] == "running"), None)
    if running:
        return f"Attempt {running['number']} is already marked as running."
    if history.task["expect_file"] is not None:
        return retry_block_reason(history)
    latest = history.attempts[-1]
    if latest["objective_stage"] in ("Savi handoff", "Inspect", "Edit", "Review", "Answer", "Trail spacing"):
        return None
    if history.task["prompt"] == PROMPT:
        return None
    return "This older record lacks the workflow information needed to re-attempt it."


def replay_task(app, task_id, *, edit_runner=EDIT_RUNNER, objective_runner=run_codex, savi_writer=None,
                override=None, notify=lambda message: None, on_started=None):
    history = get_task(app, task_id)
    reason = replay_block_reason(history)
    if reason:
        raise ValueError(reason)
    task, latest = history.task, history.attempts[-1]
    if task["expect_file"] is not None:
        retry(app, task_id, timeout=600, runner=edit_runner, model=override, on_started=on_started)
        return task_id
    selection = retry_model(override, latest["requested_model"], latest["number"])
    context = latest["savi_world"]
    recover_handoff = (latest["objective_stage"] == "Inspect" and latest["outcome"] == "blocked"
                       and not latest["diff"]
                       and savi_route(task["prompt"], context) == "You asked for a Savi handoff.")
    if latest["objective_stage"] == "Savi handoff" or recover_handoff:
        saved_route = None
        try:
            if latest["work_route"]:
                saved_route = WorkRoute(**json.loads(latest["work_route"]))
        except (ValueError, TypeError):
            pass
        try:
            images = tuple(json.loads(latest["savi_references"] or "[]"))
        except (ValueError, TypeError):
            images = ()
        return record_handoff(
            app, task["workspace"], saved_route.savi_scope if saved_route and saved_route.savi_scope else task["prompt"],
            "Manual re-attempt of the original Savi request.", context, notify,
            images=images, writer=savi_writer, task_id=task_id, documents=latest["reference_context"] or "",
            conversation=latest["conversation_context"] or "", on_started=on_started, selection=selection,
            work_route=saved_route,
        )
    if task["prompt"] == PROMPT:
        with closing(connect(app)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                current = read_history(db, task_id)
                blocked = replay_block_reason(current)
                if blocked:
                    raise ValueError(blocked)
                number = current.attempts[-1]["number"] + 1
                start_attempt(db, task_id, number, selection)
            if on_started:
                on_started(task_id)
            execute_attempt(db, task_id, number, Path(task["workspace"]), task["prompt"], 120,
                            objective_runner, None, selection, app_root=app)
        return task_id
    resume = can_resume_spawn(app, history)
    return objective(
        app, task["workspace"], task["prompt"], objective_runner, notify, task_id, context,
        resume=resume, reattempt=not resume, on_started=on_started,
        documents=latest["reference_context"] or "", conversation=latest["conversation_context"] or "",
    )
