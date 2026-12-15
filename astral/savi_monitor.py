"""Durable opt-in Savi monitoring. Only the second (stable) step opens a checkout."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import time

from .edit import git
from .models import ModelSelection
from .plan_workflow import check_delivery, finish_phase
from .plans import Evidence, read_plan, save_plan
from .preferences import load_behavior
from .progression import Information
from .runner import run_codex
from .savi_evidence import compare_delivery
from .savi_repairs import record_repair
from .savi_returns import bind, contradiction, current_report, remember, report_context
from .spawn import CREDENTIAL, SpawnError
from .spawn_workspace import DevMoved, DevRef, confirm_dev, open_world, read_dev, refresh_world
from .storage import WorkspaceBusy, connect, workspace_operation
from .tasks import get_task, start_attempt, utc_now


@dataclass(frozen=True)
class Policy:
    interval: int = 90
    quiet: int = 120
    timeout: int = 6 * 3600

    @classmethod
    def configured(cls, interval=None):
        def seconds(name, default, low, high):
            try:
                return min(high, max(low, int(os.getenv("ASTRAL_SAVI_" + name, default))))
            except ValueError:
                return default
        return cls(interval if interval is not None else seconds("POLL_SECONDS", cls.interval, 30, 900),
                   seconds("STABLE_SECONDS", cls.quiet, 30, 1800),
                   seconds("TIMEOUT_SECONDS", cls.timeout, 600, 86400))


@dataclass(frozen=True)
class Probe:
    task: str
    phase: str
    message: str
    ready: DevRef | None = None
    manual: bool = False


class StaleHandoff(ValueError):
    pass


def _saved_brief(history, handoff):
    brief = next((row for row in history.attempts if row["number"] == handoff.attempt), None)
    if not brief or brief["savi_world"] != handoff.world or brief["outcome"] != "handoff_recommended":
        raise StaleHandoff("The saved brief does not match this world.")
    return brief


def _waiting(plan, phase_id):
    phase = plan.current if plan else None
    if (not phase or phase.phase_id != phase_id or phase.kind != "build" or not phase.handoff
            or plan.hold or phase.status not in ("awaiting_savi", "blocked")
            or phase.handoff.world != plan.world or any(e.kind == "interrupted" for e in phase.evidence)):
        raise StaleHandoff("This handoff is paused, interrupted or no longer active. Refresh the task.")
    if not phase.handoff.return_id:
        bind(plan, phase)
    return phase.handoff


@contextmanager
def _update(app, task, phase_id):
    """Short transactions only. Never wait for a network or model call inside one."""
    with closing(connect(app)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        plan = read_plan(db, task)
        h = _waiting(plan, phase_id)
        if db.execute("SELECT 1 FROM attempts WHERE task_id=? AND outcome='running'", (task,)).fetchone():
            raise StaleHandoff("A task attempt is already running.")
        yield plan, h
        save_plan(db, plan)


def probe_due(app, *, now=None, policy=None):
    """Claim at most one due ref read across all windows. Never perform inference."""
    behavior = load_behavior(app)
    if not behavior.monitor_savi:
        return
    now = time.time() if now is None else now
    db = connect(app)
    if db is None:
        return
    with closing(db):
        row = db.execute("""
            SELECT task_id, phase_id FROM savi_schedule
            WHERE due <= ? AND NOT EXISTS (SELECT 1 FROM attempts WHERE outcome='running')
            ORDER BY due LIMIT 1""", (now,)).fetchone()
    if row:
        try:
            return _probe(app, row[0], row[1], now, policy or Policy.configured(behavior.monitor_seconds))
        except StaleHandoff:
            return None


def _checkout(app, ref, baseline):
    checkout, _ = open_world(app, ref.world, expected=ref)
    refresh_world(app, checkout, expected=ref, baseline=baseline)
    return checkout


def _probe(app, task, phase_id, now, policy, manual=False):
    with _update(app, task, phase_id) as (_, h):
        if h.started is None or not h.baseline:
            raise StaleHandoff("Mark the handoff started before checking for a new dev revision.")
        if not manual and (h.next_poll is None or h.next_poll > now):
            return
        if not manual and now >= h.deadline:
            h.next_poll = None
            h.message = "Monitoring timed out. Choose Savi has started to resume or Check dev again."
            return Probe(task, phase_id, h.message)
        # An abandoned read becomes eligible again without replaying verification.
        if h.next_poll is not None:
            h.next_poll = now + max(policy.interval, 90)
        claim = h.next_poll
        expected = DevRef(h.world, h.provider, h.handle)
        baseline = h.baseline
    try:
        fetched = False
        ref = read_dev(app, expected.world, expected)
    except (ValueError, OSError):
        ref = None
        if manual:
            # Some integrations can fetch but cannot advertise refs reliably.
            try:
                checkout = _checkout(app, expected, baseline)
                ref = replace(expected, revision=git(checkout, "rev-parse", "HEAD").decode().strip())
                fetched = True
            except (ValueError, OSError):
                pass
    with _update(app, task, phase_id) as (_, h):
        if h.next_poll != claim:
            raise StaleHandoff("The monitoring state changed during the check.")
        h.last_check = now
        if not ref or replace(ref, revision=None) != expected or not ref.revision:
            h.failures = min(h.failures + 1, 6)
            h.since = h.candidate = h.review = None
            if h.next_poll:
                h.next_poll = now + min(1800, policy.interval * 2 ** h.failures)
            h.message = "Dev unavailable for this linked editor. Reconnect or use Check dev again for a manual fetch."
            return Probe(task, phase_id, h.message)
        h.failures = 0
        if fetched:
            h.next_poll = None
        elif h.next_poll:
            h.next_poll = now + policy.interval
        revision = ref.revision
        if revision == baseline:
            h.since = h.candidate = h.review = None
            h.message = f"No change on {h.world} dev since handoff {h.attempt}."
        elif revision != h.candidate:
            h.candidate, h.since, h.review = revision, now, None
            h.message = f"Dev changed to {revision[:12]}. Waiting for saves to settle."
            if h.next_poll:
                h.next_poll = now + max(policy.interval, policy.quiet)
        elif now - h.since < policy.quiet:
            h.message = "Waiting for a stable dev revision. Check again after the quiet interval."
        elif revision != h.checked:
            return Probe(task, phase_id, "Stable dev changes. Checking the handoff…", ref, manual)
        if fetched and "Ref polling unavailable" not in h.message:
            h.message += " Ref polling unavailable. Use Check dev again for a manual fetch."
        return Probe(task, phase_id, h.message)


def _record_local(app, history, delivery):
    """No worker needed when the complete construction is mechanically checkable."""
    task = history.plan.task_id
    plan = history.plan
    number = history.attempts[-1]["number"] + 1
    revision = delivery.ref.revision
    root = Path(app).resolve() / ".astral/worlds" / plan.world[1:]
    plan.transition(plan.current, "running")
    proof = delivery.summary(plan.current.handoff, delivery.proof)
    checked = check_delivery(plan, number, root, revision, delivery.files, proof)
    with closing(connect(app)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _waiting(read_plan(db, task), delivery.phase_id)
        start_attempt(db, task, number, ModelSelection(None, "Local Savi construction checks"))
        verification = "local verification recorded; Player Mode pending"
        db.execute("""UPDATE attempts SET objective_stage='Savi verification', finished_at=?, outcome='needs_review',
                      model_calls=0, prompt_chars=0,
                      final_answer=?, verification=?, diagnostic=?, savi_world=? WHERE task_id=? AND number=?""",
                   (utc_now(), proof, verification, "\n".join(checked), plan.world, task, number))
        finish_phase(db, plan, number, "needs_review", verification)


@workspace_operation
def verify_probe(app, probe, *, runner=run_codex, savi_writer=None, notify=lambda message: None,
                 on_started=None, confirm=None):
    """Recheck ownership and head under the same workspace exclusion used by objectives."""
    from .objectives import objective

    if not probe.manual and not load_behavior(app).monitor_savi:
        return Information("Automatic Savi monitoring is off. Use Check dev to verify manually.")
    task, phase_id, ref = probe.task, probe.phase, probe.ready
    history = get_task(app, task)
    plan = history.plan
    h = _waiting(plan, phase_id)
    if (not ref or ref != DevRef(h.world, h.provider, h.handle, h.candidate)
            or (not probe.manual and not h.next_poll) or (confirm and h.review != confirm)
            or (h.checked == ref.revision and not confirm)):
        raise StaleHandoff("This revision was already checked or is no longer awaiting verification.")
    with closing(connect(app)) as db:
        if db.execute("SELECT 1 FROM attempts WHERE outcome='running'").fetchone():
            raise WorkspaceBusy("A workspace operation is still active. Check again after it finishes.")
    brief = _saved_brief(history, h)
    try:
        root = _checkout(app, ref, h.baseline)
        simple = (brief["final_answer"].removeprefix("/lock-in ").strip() == plan.current.deliverable.strip()
                  and not brief["user_feedback"] and not brief["reference_context"]
                  and not json.loads(brief["savi_references"] or "[]"))
        delivery = compare_delivery(root, plan.current, ref, allow_simple=simple)
        delivery = replace(delivery, manual=probe.manual)
        confirm_dev(app, root, ref, manual=probe.manual)
    except (ValueError, OSError, SyntaxError, RecursionError, OverflowError) as error:
        message = (str(error) if isinstance(error, SpawnError)
                   else "Could not safely check the changed files. Review their size, type and syntax.")
        with _update(app, task, phase_id) as (_, saved):
            saved.message = CREDENTIAL.sub("[redacted]", message)[:300]
            saved.review = None
            if isinstance(error, DevMoved):
                saved.candidate = saved.since = None
            else:
                saved.next_poll = None
            return Information(saved.message)
    with _update(app, task, phase_id) as (current, saved):
        if saved.candidate != ref.revision or (not probe.manual and not saved.next_poll):
            raise StaleHandoff("Monitoring changed while checking the checkout.")
        if delivery.artifact:
            remember(saved, delivery.artifact, "project artifact", ref.revision)
        if not delivery.files:
            saved.checked = ref.revision
            saved.message = f"No relevant construction found at {ref.revision[:12]}. Waiting for matching changes."
            return Information(saved.message)
        if delivery.missing:
            saved.checked = ref.revision
            saved.message = f"Partial changes at {ref.revision[:12]}. Still missing {delivery.missing}."
            record_repair(saved, delivery)
            return Information(saved.message)
        conflict = contradiction(saved, delivery)
        if conflict and not confirm:
            saved.checked = saved.review = ref.revision
            saved.message = (f"Conflicting evidence at {ref.revision[:12]}. {conflict} "
                             "Review this revision or wait for a corrected save.")
            return Information(saved.message)
        if confirm:
            if confirm != ref.revision:
                raise StaleHandoff("The confirmation must match the reviewed dev revision.")
            proof = f"Creator confirmed construction at {confirm[:12]} after reviewing the changed files."
            current.current.evidence.append(Evidence(current.version, history.attempts[-1]["number"],
                                                     "creator_confirmation", proof))
            delivery = replace(delivery, proof=proof)
        elif (not delivery.proof or plan.direct_scope) and (
                delivery.fingerprint in saved.inspections or len(saved.inspections) >= 3):
            saved.checked = saved.review = ref.revision
            saved.message = "No new inspection available. Review the changes and confirm construction or revise the handoff."
            return Information(saved.message)
        if not delivery.proof or plan.direct_scope:
            # Persist BEFORE dispatch so a crash never reissues the model call.
            saved.inspections.append(delivery.fingerprint)
            saved.checked = ref.revision
            saved.review = None if confirm else ref.revision
            saved.message = f"Inspection reserved for {ref.revision[:12]}. Review the saved attempt before continuing."
    history = get_task(app, task)
    h = history.plan.current.handoff
    if delivery.proof and not plan.direct_scope:
        _record_local(app, history, delivery)
        if plan.mission:
            from .mission import run_pending
            return run_pending(app, task, runner=runner, notify=notify, on_started=on_started,
                               savi_writer=savi_writer)
        return task
    context = {"baseline": h.baseline, "revision": ref.revision, "changed_files": delivery.files,
               "brief": brief["final_answer"], "assignments": h.prompts, "checks": h.checks,
               "untrusted_return": report_context(h, delivery), "construction_evidence": delivery.proof}
    objective(app, root, plan.effective_objective, runner, notify, task, h.world,
              reattempt=True, expected_attempt=history.attempts[-1]["number"], handoff_return=True,
              delivery=delivery, conversation="\nHandoff evidence:\n" + json.dumps(context),
              documents=brief["reference_context"] or "", savi_writer=savi_writer, on_started=on_started)
    updated = get_task(app, task)
    if updated.plan.current and updated.plan.current.phase_id == phase_id:
        with _update(app, task, phase_id) as (_, saved):
            if saved.candidate != ref.revision:
                return Information(saved.message)
            reason = (updated.attempts[-1]["diagnostic"] or "").removeprefix(
                f"Stable dev revision {ref.revision} for {h.world}. ").strip()
            if not reason or len(reason) > 200:
                reason = "Review the inspection in Attempt details."
            saved.message = (f"Unverified at {ref.revision[:12]}. " + CREDENTIAL.sub("[redacted]", reason)
                             + (" Confirm construction or check dev again." if saved.review else
                                " Check dev again or revise the handoff."))
            return Information(saved.message)
    return task


@workspace_operation
def handoff_action(app, task, action, *, phase_id, text="", revision=None, expected_brief=None, now=None, policy=None,
                   runner=run_codex, savi_writer=None, notify=lambda message: None, on_started=None):
    """Explicit creator actions. Copying or viewing a prompt never calls this."""
    from .replay import clean_feedback, continue_task

    now = time.time() if now is None else now
    behavior = load_behavior(app)
    policy = policy or Policy.configured(behavior.monitor_seconds)
    options = dict(runner=runner, savi_writer=savi_writer, notify=notify, on_started=on_started)
    history = get_task(app, task)
    if not history:
        raise StaleHandoff("This task could not be found.")
    h = _waiting(history.plan, phase_id)
    if expected_brief is not None and h.attempt != expected_brief:
        raise StaleHandoff("The selected handoff has been replaced. Refresh before acting.")
    latest = history.attempts[-1]["number"]
    if action == "revise":
        return continue_task(app, task, clean_feedback(text), expected_attempt=latest, revise=True, **options)
    if action == "confirm":
        if not revision or h.review != revision:
            raise StaleHandoff("Choose the exact dev revision you reviewed before confirming construction.")
        ref = DevRef(h.world, h.provider, h.handle, revision)
        return verify_probe(app, Probe(task, phase_id, "", ref, True), confirm=revision, **options)
    if action not in ("start", "finish", "check", "pause", "note"):
        raise ValueError("Unknown handoff action.")
    with _update(app, task, phase_id) as (plan, h):
        if action == "note":
            if remember(h, clean_feedback(text), "note"):
                h.notes.append(current_report(h)["original"])
            return Information("Saved Savi response or notes. Construction remains unverified.")
        if action == "pause":
            h.next_poll = None
            h.message = "Monitoring paused. Choose Savi has started to resume."
            return Information(h.message)
        if action == "check" and h.started is None:
            raise ValueError("First indicate that Savi has started or finished.")
        if action == "finish":
            recorded = any(e.kind == "creator_report" for e in plan.current.evidence)
            added = text and remember(h, clean_feedback(text), "manual")
            if added:
                h.notes.append(current_report(h)["original"])
            elif recorded and (not h.repairs or h.repairs[-1].get("finished")):
                return Information(h.message or "Savi finished was already recorded. Use Check dev again.")
            if not recorded:
                plan.current.evidence.append(Evidence(plan.version, h.attempt, "creator_report",
                                                     "Creator reported Savi finished. Verification pending."))
            if h.repairs:
                h.repairs[-1]["finished"] = True
        if h.started is None:
            h.started = now
            plan.current.evidence.append(Evidence(plan.version, h.attempt, "handoff_started",
                                                 f"Creator reported handoff {h.attempt} sent or started."))
        if action in ("start", "finish") and h.baseline and not h.next_poll:
            h.next_poll = now + policy.interval
            h.deadline = now + policy.timeout
        if action == "start":
            if h.baseline and not behavior.monitor_savi:
                h.message = "Handoff started. Automatic dev monitoring is off. Use Check dev manually."
            elif h.baseline:
                h.message = f"Monitoring {h.world} dev for handoff {h.attempt}. Delivery is unverified."
            else:
                h.message = "Started. No verified dev baseline. Report the result manually to check the current files."
            return Information(h.message)
        if not h.baseline:
            h.last_check = now
    if not h.baseline:
        from .objectives import objective
        brief = _saved_brief(history, h)
        context = {"brief": brief["final_answer"], "assignments": h.prompts, "checks": h.checks,
                   "untrusted_return": report_context(h)}
        return objective(app, history.task["workspace"], history.plan.effective_objective, task_id=task,
                         connection_context=h.world, reattempt=True, handoff_return=True,
                         conversation="\nManual handoff check. No verified dev baseline.\n" + json.dumps(context),
                         documents=brief["reference_context"] or "", **options)
    probe = _probe(app, task, phase_id, now, policy, manual=True)
    return verify_probe(app, probe, **options) if probe.ready else Information(probe.message)
