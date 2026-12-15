"""Manually re-attempt saved requests through their existing execution paths."""

from contextlib import closing
import json
from pathlib import Path
import re

from .models import retry_model
from .execution_context import continuation_context
from .objectives import can_resume_spawn, objective
from .runner import run_codex
from .savi import record_handoff
from .storage import connect, read_history
from .tasks import EDIT_RUNNER, PROMPT, execute_attempt, get_task, retry, retry_block_reason, start_attempt
from .spawn import CREDENTIAL
from .mission import CONTINUE, resume_mission
from .planned_edit import implementation_paused
from .routing import WorkRoute, choose_work_route, delegated_split, feedback_question
from .plan_workflow import record_checks
from .plans import get_plan, read_plan, save_plan
from .progression import (ALL_CHECKS_PASSED, APPROVAL, HANDOFF_ACTION, READ_PLAN, STOP, Information, continuation_notice, delivery_report,
                          replay_barrier, report, saved_plan, saved_status, status_question)


def continue_block_reason(history):
    if history is None:
        return "Select a task awaiting your input."
    if any(attempt["outcome"] == "running" for attempt in history.attempts):
        return "Another attempt for this task is already running."
    latest = history.attempts[-1]
    if history.plan:
        return None
    if latest["objective_stage"] == "Savi handoff":
        return None
    if (history.task["expect_file"] is not None
            or latest["objective_stage"] not in ("Inspect", "Edit", "Review", "Answer", "Trail spacing", "Spawn dev")):
        return "This saved workflow supports re-attempting, but cannot continue with review feedback."
    if latest["outcome"] not in ("needs_review", "needs_clarification", "blocked", "answered", "dev_push_failed"):
        return "This task is not awaiting review or clarification."
    return None


def clean_feedback(feedback):
    if not isinstance(feedback, str) or not feedback.strip():
        raise ValueError("Enter your feedback before continuing this task.")
    if len(feedback) > 12000:
        raise ValueError("Keep review feedback within 12,000 characters.")
    return CREDENTIAL.sub("[redacted]", feedback.strip())


def save_task_feedback(app, task_id, number, feedback):
    """Save a correction on a finished attempt without running its workflow."""
    feedback = clean_feedback(feedback)
    db = connect(app)
    if db is None:
        raise ValueError("This task could not be found.")
    with closing(db), db:
        updated = db.execute("""UPDATE attempts SET creator_note=? WHERE task_id=? AND number=?
                                AND outcome<>'running'""", (feedback, task_id, number)).rowcount
        if not updated:
            raise ValueError("Select a finished attempt before saving feedback.")


def _set_hold(app, task_id, expected_attempt, reason):
    with closing(connect(app)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        latest = db.execute("SELECT number,outcome FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1",
                            (task_id,)).fetchone()
        if latest["number"] != expected_attempt or latest["outcome"] == "running":
            raise ValueError("Refresh this task before changing its pause state.")
        plan = read_plan(db, task_id)
        if plan and plan.current:
            plan.hold = reason
            save_plan(db, plan)


SIGN_OFF = re.compile(r"\bsign off checks\b", re.I)


def _interrupted_signoff(app, history):
    """Recover a completed mission displaced by a misrouted sign-off before dispatch."""
    plan = history.plan
    latest = history.attempts[-1]
    if (not plan or plan.mission or plan.version < 2 or not plan.current
            or plan.current.kind != "work" or plan.current.status != "blocked"
            or latest["objective_stage"] != "Inspect" or latest["outcome"] != "blocked"
            or latest["model_calls"] != 0 or latest["diff"] or replay_barrier(history)
            or not (SIGN_OFF.search(latest["user_feedback"] or "")
                    or ALL_CHECKS_PASSED.fullmatch(latest["user_feedback"] or ""))):
        return None
    prior = get_plan(app, plan.task_id, plan.version - 1)
    if (not prior or not prior.mission or not prior.mission.done or not prior.mission.reports
            or prior.world != plan.world or not prior.current or prior.current.kind != "playtest"
            or prior.current.status != "awaiting_creator_input"):
        return None
    return prior


def continue_task(app, task_id, feedback, *, expected_attempt, images=(), runner=run_codex,
                  notify=lambda message: None, on_started=None, savi_writer=None, documents="", revise=False):
    """Resume the selected saved objective with explicit feedback, never new-task routing."""
    history = get_task(app, task_id)
    if not history:
        raise ValueError(continue_block_reason(history))
    latest = history.attempts[-1]
    if latest["number"] != expected_attempt:
        raise ValueError("This task has a newer attempt. Refresh it before continuing.")
    feedback = clean_feedback(feedback)
    plan = history.plan
    phase = plan.current if plan else None
    if not revise and status_question(feedback):
        notify(saved_status(history))
        return task_id
    if not revise and READ_PLAN.fullmatch(feedback):
        notify(saved_plan(history))
        return task_id
    blocked = continue_block_reason(history)
    if blocked:
        raise ValueError(blocked)
    if STOP.fullmatch(feedback) or re.fullmatch(r"resume task[.! ]*", feedback, re.I):
        pause = bool(STOP.fullmatch(feedback))
        _set_hold(app, task_id, expected_attempt, feedback if pause else "")
        notify(Information("Paused. Reply with Resume task when ready." if pause and phase else
                           saved_status(get_task(app, task_id))))
        return task_id
    question = feedback_question(feedback)
    approval = APPROVAL.fullmatch(feedback)
    waiting = phase and phase.kind == "build"
    delivery = delivery_report(feedback) and not question and not revise
    barrier = replay_barrier(history)
    if not revise and ALL_CHECKS_PASSED.fullmatch(feedback):
        if images or documents:
            raise ValueError("Send the confirmation on its own, or describe what needs reviewing in the attachments.")
        prior = _interrupted_signoff(app, history)
        checks = prior.current if prior else phase
        if not checks or checks.worker != "creator" or checks.kind not in ("review", "playtest"):
            notify(saved_status(history))
            return task_id
        record_checks(app, task_id, checks.phase_id, None, expected_attempt=expected_attempt,
                      dev_revision=(prior or plan).playtest_revision if checks.kind == "playtest" else None,
                      confirmation=feedback, recover_version=prior.version if prior else None)
        if on_started:
            on_started(task_id)
        notify(f"Creator confirmed all {len(checks.checks)} checks. Plan complete.")
        return task_id
    if phase and phase.worker == "creator" and SIGN_OFF.search(feedback) and not SIGN_OFF.match(feedback):
        raise ValueError("Start with the sign-off line from Attempt details on its own line, "
                         f"then supply {len(phase.checks)} passing observations, one per check in order.")
    if revise and (not waiting or plan.hold or any(e.kind == "interrupted" for e in phase.evidence)):
        raise ValueError("Select an active handoff before revising.")
    if not revise and not question and not delivery and not (images or documents):
        continuing = CONTINUE.fullmatch(feedback)
        if continuing and phase and phase.kind == "brief" and phase.status == "ready" and not barrier:
            return replay_task(app, task_id, objective_runner=runner, savi_writer=savi_writer,
                               notify=notify, on_started=on_started)
        if (continuing or (phase and phase.kind == "work" and plan.mission and not approval
                           and phase.status in ("awaiting_creator_input", "blocked")
                           and choose_work_route(feedback).mode != "read_only")):
            mission = resume_mission(history, feedback)
            if not mission and continuing and (prior := _interrupted_signoff(app, history)):
                mission = prior.mission
                mission.reports.pop()
            if mission and not implementation_paused(feedback):
                decision = next((e for e in reversed(phase.evidence) if e.kind == "decision"), None)
                if continuing and decision:
                    data = report(next(row for row in history.attempts if row["number"] == decision.attempt))
                    if data.get("action") == "decision" or any(data.get(key) for key in (
                            "requires_decision", "scope_expansion", "out_of_scope", "clarification_question")):
                        notify(saved_status(history))
                        return task_id
                if not continuing or "tested" in feedback.lower():
                    mission.instructions.append(feedback)
                # Only a creator-initiated resume opens a new production batch.
                # Automatic continuations reuse the boundary saved in the plan.
                if continuing:
                    mission.batch_start = expected_attempt + 1
                return objective(app, history.task["workspace"], history.task["prompt"], runner, notify, task_id,
                                 plan.world, reattempt=True, expected_attempt=expected_attempt, mission=mission,
                                 mission_feedback=feedback,
                                 documents=history.attempts[0]["reference_context"], savi_writer=savi_writer,
                                 on_started=on_started)
            if continuing and plan and (plan.mission or waiting):
                notify(saved_status(history))
                return task_id
    if (not revise and waiting and phase.handoff and not plan.hold and
            re.match(r"^savi(?:'s|’s)? (?:response|reply)\s*:", feedback, re.I)):
        from .savi_monitor import handoff_action
        result = handoff_action(app, task_id, "note", phase_id=phase.phase_id, text=feedback)
        notify(result)
        return task_id
    if not revise and (notice := continuation_notice(history, feedback)):
        notify(notice)
        return task_id
    simple_finish = re.fullmatch(r"savi (?:is |has )?(?:done|finished|complete)[.! ]*", feedback, re.I)
    if not revise and waiting and phase.handoff and (
            HANDOFF_ACTION.fullmatch(feedback) or (delivery and (phase.handoff.baseline or simple_finish))):
        from .savi_monitor import handoff_action
        command = feedback.lower()
        action = ("finish" if delivery else "pause" if command.startswith("pause") else
                  "check" if command.startswith("check") else "start")
        result = handoff_action(app, task_id, action, phase_id=phase.phase_id,
                                text=feedback if delivery and not simple_finish else "",
                                expected_brief=phase.handoff.attempt, runner=runner, savi_writer=savi_writer,
                                notify=notify, on_started=on_started)
        if isinstance(result, Information):
            notify(result)
        return task_id
    if approval and phase and phase.kind == "brief" and phase.status == "ready":
        return replay_task(app, task_id, objective_runner=runner, savi_writer=savi_writer,
                           notify=notify, on_started=on_started)
    if delivery and not waiting and not (not plan and latest["outcome"] == "handoff_recommended"):
        notify(saved_status(history))
        return task_id
    if (not images and not documents and not question and not delivery
            and latest["user_feedback"] == feedback and not approval):
        notify(saved_status(history))
        return task_id
    new_images = tuple(Path(path).resolve() for path in images)
    if any(not path.is_file() for path in new_images):
        raise ValueError("One or more feedback images are no longer available. Reattach the image files.")
    if re.match(r"sign off checks\b", feedback, re.I):
        if new_images:
            raise ValueError("Check sign-off records text observations. To have Astral review images, submit regular feedback.")
        header, *notes = feedback.splitlines()
        match = re.fullmatch(r"sign off checks(?: at ([a-f0-9]{7,64}))?", header.strip(), re.I)
        phase = history.plan.current if history.plan else None
        if not match or not phase or len(notes) != len(phase.checks):
            raise ValueError("Use the sign-off line in Attempt details and one passing observation per check.")
        record_checks(app, task_id, phase.phase_id, dict(zip(phase.checks, notes)),
                      expected_attempt=expected_attempt, dev_revision=match[1])
        if on_started:
            on_started(task_id)
        notify("Creator sign-off saved with the checked result.")
        return task_id
    context = continuation_context(history)
    image_source = next((row for row in reversed(history.attempts) if row["savi_references"]), latest)
    try:
        paths = json.loads(image_source["savi_references"] or "[]")
        saved_images = tuple(Path(path).resolve() for path in paths if isinstance(path, str) and Path(path).is_file())
    except (ValueError, TypeError):
        saved_images = ()
    images = tuple(dict.fromkeys((*saved_images, *new_images)))
    route = read_work_route(latest)
    correction = choose_work_route(feedback)
    handoff_return = ((waiting or (latest["objective_stage"] == "Savi handoff"
                                   and latest["outcome"] == "handoff_recommended"))
                      and delivery and correction.mode != "read_only")
    if handoff_return and barrier:
        notify(Information(barrier))
        return task_id
    # Local verification and sign-off rows need not carry a duplicate document.
    documents = documents or next((row["reference_context"] for row in reversed(history.attempts)
                                   if row["reference_context"]), "")
    if revise or ((latest["objective_stage"] == "Savi handoff" or waiting) and not handoff_return
            and not question and not delegated_split(feedback)
            and correction.mode != "read_only" and not (
                correction.policy == "explicit" and correction.mode in ("direct", "mixed"))):
        source = latest
        if waiting:
            source = next((row for row in reversed(history.attempts)
                           if row["objective_stage"] == "Savi handoff"), latest)
            route = read_work_route(source)
            if source != latest and not saved_images:
                try:
                    earlier = json.loads(source["savi_references"] or "[]")
                    images = tuple(dict.fromkeys([*(Path(p) for p in earlier if Path(p).is_file()), *images]))
                except (ValueError, TypeError):
                    pass
        scope = source["request_text"] or (route.savi_scope if route else None) or history.task["prompt"]
        if correction.mode == "savi" and correction.policy == "explicit" and route and route.mode == "mixed":
            route = correction
            scope = history.task["prompt"]
        brief_context = ("\n\nOriginal creator request for context on this revision:\n"
                         + json.dumps(history.task["prompt"]) + context)
        return record_handoff(
            app, history.task["workspace"], scope, "Revising a Savi handoff with creator feedback.",
            latest["savi_world"], notify, images=images, writer=savi_writer, task_id=task_id,
            documents=documents, conversation=CREDENTIAL.sub("[redacted]", brief_context),
            on_started=on_started, work_route=route, continuation_attempt=expected_attempt,
            user_feedback=feedback, inherit_image_assignments=True,
        )
    use_saved_images = handoff_return or approval or re.search(
        r"\b(?:images?|screenshots?|references?|visuals?|pictures?)\b", feedback, re.I)
    return objective(app, history.task["workspace"], history.task["prompt"], runner, notify,
                     task_id, latest["savi_world"], images=images if use_saved_images else new_images, on_started=on_started,
                     documents=documents, conversation=CREDENTIAL.sub("[redacted]", context),
                     review_feedback=feedback, expected_attempt=expected_attempt, savi_writer=savi_writer,
                     handoff_return=handoff_return)


def replay_block_reason(history):
    if history is None:
        return "Select a saved task."
    running = next((attempt for attempt in history.attempts if attempt["outcome"] == "running"), None)
    if running:
        return f"Attempt {running['number']} is already marked as running."
    if history.task["expect_file"] is not None:
        return retry_block_reason(history)
    if barrier := replay_barrier(history):
        return barrier
    latest = history.attempts[-1]
    if latest["objective_stage"] in ("Savi handoff", "Inspect", "Edit", "Review", "Answer", "Trail spacing"):
        return None
    if history.task["prompt"] == PROMPT:
        return None
    return "This older record lacks the workflow information needed to re-attempt it."


def read_work_route(attempt):
    try:
        return WorkRoute(**json.loads(attempt["work_route"])) if attempt["work_route"] else None
    except (ValueError, TypeError):
        return None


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
    plan = history.plan
    if (plan and plan.mission and plan.current and plan.current.kind == "work") or _interrupted_signoff(app, history):
        return continue_task(app, task_id, latest["creator_note"] or "continue",
                             expected_attempt=latest["number"], runner=objective_runner,
                             notify=notify, on_started=on_started, savi_writer=savi_writer)
    if plan and plan.current and plan.current.kind == "brief" and plan.current.status == "ready":
        # Interruption between successful preparation and the separate drafting attempt.
        try:
            images = tuple(json.loads(latest["savi_references"] or "[]"))
        except (ValueError, TypeError):
            images = ()
        return record_handoff(app, task["workspace"], plan.savi_scope, plan.routing_reason, plan.world, notify, images=images,
                              writer=savi_writer, task_id=task_id, documents=latest["reference_context"] or "",
                              conversation=(latest["conversation_context"] or "") + "\nVerified preparation:\n"
                              + json.dumps([latest["final_answer"], latest["verification"], latest["diagnostic"]]),
                              on_started=on_started,
                              work_route=WorkRoute.from_plan(plan),
                              preparation_attempt=latest["number"])
    recover_handoff = False
    if not plan and latest["objective_stage"] == "Inspect" and latest["outcome"] == "blocked" and not latest["diff"]:
        original = choose_work_route(task["prompt"], context)
        recover_handoff = original.mode == "savi" and original.policy == "explicit"
    if latest["objective_stage"] == "Savi handoff" or recover_handoff:
        saved_route = read_work_route(latest)
        try:
            images = tuple(json.loads(latest["savi_references"] or "[]"))
        except (ValueError, TypeError):
            images = ()
        return record_handoff(
            app, task["workspace"], latest["request_text"] if latest["objective_stage"] == "Savi handoff" and latest["request_text"]
            else saved_route.savi_scope if saved_route and saved_route.savi_scope else task["prompt"],
            "Manual re-attempt of the original Savi request.", context, notify,
            images=images, writer=savi_writer, task_id=task_id, documents=latest["reference_context"] or "",
            conversation=latest["conversation_context"] or "", on_started=on_started, selection=selection,
            work_route=saved_route, user_feedback=latest["creator_note"] or latest["user_feedback"],
            inherit_image_assignments=True,
        )
    if task["prompt"] == PROMPT:
        from .preferences import load_behavior

        behavior = load_behavior(app)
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
                            objective_runner, None, selection, app_root=app, behavior=behavior)
        return task_id
    note = latest["creator_note"]
    resume = can_resume_spawn(app, history) and not note
    return objective(
        app, task["workspace"], task["prompt"], objective_runner, notify, task_id, context,
        resume=resume, reattempt=not resume, on_started=on_started,
        documents=latest["reference_context"] or "", conversation=latest["conversation_context"] or "",
        review_feedback=note, expected_attempt=latest["number"] if note else None, savi_writer=savi_writer,
    )
