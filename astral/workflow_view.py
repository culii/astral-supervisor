"""Read-only presentation of saved workflows and their evidence."""

from .plans import ACCEPTANCE
from .presentation import DEV_CONFIRMATION, dev_confirmed, playtest_pending, task_result
from .replay import continue_block_reason
from .spawn import WORLD


PHASE_NAMES = {
    "work": "Direct work", "prepare": "Preparation", "brief": "Savi brief",
    "build": "Savi construction", "verify": "Delivery inspection", "integrate": "Integration",
    "deploy": "Dev deployment", "playtest": "Player Mode", "review": "Creator review",
}
STATES = {
    "running": "Running", "completed": "Completed", "pending": "Pending",
    "ready": "Ready", "awaiting_savi": "Waiting for Savi",
    "awaiting_creator_input": "Waiting for creator", "blocked": "Blocked",
    "failed": "Failed", "superseded": "Revised", "paused": "Paused",
    "success": "Success", "needs_review": "Needs review", "needs_clarification": "Needs input",
    "dev_push_failed": "Deployment blocked", "handoff_recommended": "Brief ready",
}
STATE_COLORS = {
    "running": "#89d5ff", "completed": "#87e4b5", "success": "#87e4b5",
    "awaiting_savi": "#f1cc86", "awaiting_creator_input": "#f1cc86", "paused": "#f1cc86",
    "blocked": "#ffa6af", "failed": "#ffa6af", "superseded": "#b1a6ca",
    "dev_push_failed": "#ffa6af", "needs_review": "#f1cc86", "needs_clarification": "#f1cc86",
}


def state_label(state):
    return STATES.get(state, state.replace("_", " ").capitalize())


def worker_label(worker):
    return {"astral": "Astral", "savi": "Savi", "creator": "Creator"}.get(worker, worker)


def workflow_state(plan, attempt):
    if not plan or attempt["outcome"] == "running":
        return attempt["outcome"]
    if plan.hold:
        return "paused"
    return plan.current.status if plan.current else "completed"


def progress(plan):
    completed = sum(phase.status == "completed" for phase in plan.phases)
    remaining = sum(phase.status not in ("completed", "superseded") for phase in plan.phases)
    return completed, remaining


def next_step(history):
    latest = history.attempts[-1]
    if latest["outcome"] == "running":
        return "astral", "Wait for the running attempt."
    if history.plan:
        return history.plan.next_action
    if latest["outcome"] == "handoff_recommended":
        return "creator", "Open the saved Savi brief and share it with Savi."
    if playtest_pending(latest) and dev_confirmed(latest):
        return "creator", "Playtest the confirmed Spawn dev revision and record your observations."
    if latest["outcome"] == "dev_push_failed":
        return "creator", "Reconcile deployment before opening Player Mode."
    if continue_block_reason(history) is None and latest["outcome"] != "answered":
        return "creator", "Review the saved result and reply in Your feedback."
    if latest["outcome"] in ("failed", "blocked", "incomplete", "launch_failure", "timeout", "brief_failed"):
        return "creator", "Review the saved attempt before re-attempting the task."
    return None, "No next action recorded."


def available_handoff(history):
    plan = history.plan
    phase = plan.current if plan else None
    if (phase and phase.kind == "build" and phase.handoff and not plan.hold
            and phase.status in ("awaiting_savi", "blocked") and phase.handoff.world == plan.world
            and not any(event.kind == "interrupted" for event in phase.evidence)):
        return phase.handoff


def phase_outcome(phase):
    evidence = reversed(phase.evidence)
    if phase.status == "completed":
        evidence = (event for event in evidence if event.kind in ACCEPTANCE[phase.kind])
    elif phase.status in ("blocked", "failed", "awaiting_creator_input"):
        evidence = (event for event in evidence if event.kind in (
            "review_required", "deployment_unconfirmed", "decision", "restriction", "interrupted", "draft_failed"))
    else:
        return ""
    event = next(evidence, None)
    if event:
        return event.detail or state_label(event.kind)
    return ""


def phase_sections(plan):
    if not plan:
        return [("", "No persistent plan was saved. Read the attempt timeline for recorded activity.")]
    labels = {phase.phase_id: f"{index}. {PHASE_NAMES[phase.kind]}"
              for index, phase in enumerate(plan.phases, 1)}
    sections = []
    if plan.version > 1:
        sections.append((f"Plan revision {plan.version}", plan.reason))
    for phase in plan.phases:
        dependencies = ", ".join(labels[key] for key in phase.dependencies) or "None"
        assignment = f"Depends on {dependencies}" if phase.dependencies else "No dependencies"
        detail = f"{worker_label(phase.worker)} · {assignment}\n{phase_outcome(phase) or phase.deliverable}"
        sections.append((f"{labels[phase.phase_id]} · {state_label(phase.status)}", detail))
    return sections


def activity_sections(history):
    """Attempts supply timestamps. Phase evidence has recorded order within each attempt."""
    by_attempt = {}
    if history.plan:
        for phase in history.plan.phases:
            for event in phase.evidence:
                by_attempt.setdefault(event.attempt, []).append((phase, event))
    sections = []
    for attempt in history.attempts:
        number = attempt["number"]
        started = attempt["started_at"].partition("T")
        date, _, timestamp = started
        title = f"Attempt {number} · {state_label(attempt['outcome'])}"
        when = f"{date} {timestamp[:8]}" if timestamp else date
        stage = attempt["objective_stage"]
        body = when + (f" · {stage}" if stage else "")
        for phase, event in by_attempt.get(number, ()):
            if event.kind in ("started", "dev_snapshot"):
                continue
            body += f"\n{PHASE_NAMES[phase.kind]} · {state_label(event.kind)}"
            if event.detail:
                body += "\n" + event.detail
            if event.dev_revision:
                body += f"\nDev revision {event.dev_revision}"
        if not by_attempt.get(number):
            body += "\n" + task_result(attempt)
        sections.append((title, body))
    return sections


def confirmed_dev(history):
    """Return the attempt, revision and link from confirmed deployment or checked delivery."""
    plan = history.plan
    proofs = {}
    if plan:
        for phase in plan.phases:
            if phase.status != "superseded":
                for event in phase.evidence:
                    if event.dev_revision and event.kind in ("dev_deployed", "delivery_checked"):
                        proofs[event.attempt] = event
    for attempt in reversed(history.attempts):
        if event := proofs.get(attempt["number"]):
            match = DEV_CONFIRMATION.search(event.detail)
            url = match[2] if match else None
            if not url and plan.world and WORLD.fullmatch(plan.world):
                url = f"https://www.spawn.co/{plan.world}@dev"
            return event.attempt, event.dev_revision, url
        if dev_confirmed(attempt):
            match = DEV_CONFIRMATION.search(attempt["diagnostic"] or "")
            return attempt["number"], *match.groups()
    return None
