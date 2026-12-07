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
        try:
            images = tuple(json.loads(latest["savi_references"] or "[]"))
        except (ValueError, TypeError):
            images = ()
        return record_handoff(
            app, None, task["prompt"], "Manual re-attempt of the original Savi request.", context, notify,
            images=images, writer=savi_writer, task_id=task_id, documents=latest["reference_context"] or "",
            conversation=latest["conversation_context"] or "", on_started=on_started, selection=selection,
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
