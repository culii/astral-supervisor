"""Opt-in dispatch gate. No provider I/O while holding the SQLite write lock."""

from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
import sqlite3

from .allowance import WindowPlan
from .allowance_history import MAX_PAIR_SECONDS, REPORT_GUARD, history
from .budget import ExecutionBudget, count_call, remaining_slots
from .codex_catalog import cached_catalog
from .completion import WINDOWS
from .estimation import Operation
from .mission import Mission, pause_requested
from .preferences import Behavior
from .quota import Quota, allowance_state
from .selection import BALANCED, ECONOMY, PERFORMANCE, Route, Task, preview
from .storage import connect
from .decision_view import decision_record


class DispatchBlocked(ValueError):
    """A decision made before launch. No usage or attempt slot was consumed."""


def routing_history(db, now):
    """Bound learning to 90 days while retaining all live dispatches for safety."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "model_calls" not in tables:
        return []
    reservations = "LEFT JOIN call_reservations r USING(call_id)" if "call_reservations" in tables else ""
    five, week, measured = ("r.five_hour", "r.weekly", "r.measured") if reservations else ("NULL",) * 3
    return db.execute(f"""SELECT c.*, {five} AS held_five_hour, {week} AS held_weekly,
                          {measured} AS measured, a.outcome AS attempt_outcome
                          FROM model_calls c JOIN attempts a
                          ON a.task_id=c.task_id AND a.number=c.attempt_number {reservations}
                          WHERE c.started_at >= ? OR (c.owner_pid IS NOT NULL AND c.execution_outcome='running')
                          ORDER BY c.call_id""",
                      ((now - timedelta(days=90)).isoformat(),)).fetchall()


def policy_for(rows, quota, now, behavior):
    # Replace the estimator's generic pending unit with our actual holds.
    # A finished call still counts until a sufficiently late provider reading.
    pending = {name: 0 for name in WINDOWS}
    states = allowance_state(quota, now=now)
    checked = quota.checked_at.timestamp() if quota and any(value is not None for value in states[:2]) else 0
    blocked = ""
    for call in history(rows, now.timestamp()):
        row = call.row
        if row["provider"] != "codex":
            continue
        if call.in_flight:
            # Unknown costs cannot safely share an allowance concurrently.
            if not row["measured"] or None in states[:2]:
                blocked = "Wait for the outstanding Codex call and a fresh allowance report."
        end = call.finish if call.finish is not None else call.start + MAX_PAIR_SECONDS
        for index, name in enumerate(WINDOWS):
            if call.in_flight or states[index] is None or end + REPORT_GUARD > checked:
                pending[name] += row["held_" + name] or 1
    options = behavior.adaptive_options
    plans = {name: WindowPlan(reserve=getattr(options, name + "_reserve"),
                              committed_points=min(100, points), points_per_pending_call=0)
             for name, points in pending.items()}
    base = {"economy": ECONOMY, "performance": PERFORMANCE}.get(behavior.profile, BALANCED)
    policy = replace(base, name=behavior.profile.title(), **plans, automatic_ceiling=options.max_effort,
                     automatic_xhigh=options.max_effort == "xhigh", max_recoveries=options.recovery_limit,
                     automatic_escalation=options.automatic_escalation, cautious_fallback=behavior.profile != "performance")
    return policy, blocked


@dataclass(frozen=True)
class Dispatch:
    behavior: Behavior
    budget: ExecutionBudget
    stage: str
    request: str
    pin: str | None = None
    files: int = 0
    dependencies: int = 0
    mission: Mission | None = None
    failure: str | None = None
    correction_scope: str = ""
    read_quota: Callable[..., Quota | None] | None = None
    desired_effort: str | None = None

    def reserve(self, call, prompt, options):
        context = call.context
        task, number, phase = context.task_id, context.attempt_number, context.phase
        codex = call.provider == "codex"
        if codex and self.read_quota:
            call.quota = self.read_quota(refresh=True) if self.failure else self.read_quota()
        catalog = cached_catalog() if codex else ()
        source = context.database
        manager = nullcontext(source) if isinstance(source, sqlite3.Connection) else closing(connect(source))
        with manager as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(timezone.utc)
            budget = replace(self.budget, adaptive=True)
            if codex:
                budget = ExecutionBudget(budget.tier, *allowance_state(call.quota, now=now),
                                         conserve=self.behavior.conserve_usage, adaptive=True)
            current = db.execute("""SELECT number,outcome FROM attempts WHERE task_id=?
                                  ORDER BY number DESC LIMIT 1""", (task,)).fetchone()
            hold = db.execute("""SELECT json_extract(metadata, '$.hold') FROM task_plans
                               WHERE task_id=? ORDER BY version DESC LIMIT 1""", (task,)).fetchone()
            if not current or tuple(current) != (number, "running") or (hold and hold[0]):
                raise DispatchBlocked("The task was paused, cancelled or superseded.")
            slots, problem = remaining_slots(db, task, number, phase, self.stage, budget, mission=self.mission)
            if problem:
                raise DispatchBlocked(problem)
            key = None
            if self.failure:
                if not call.recovery or self.stage not in ("Inspect", "Savi handoff") or options.get("sandbox") != "read-only":
                    raise DispatchBlocked("Automatic correction requires a read-only recovery operation.")
                if not self.behavior.adaptive_options.recovery_limit:
                    raise DispatchBlocked("Automatic correction is disabled.")
                key = sha256(f"{task}/{phase}/{call.category}/{self.correction_scope}".encode()).hexdigest()
                if db.execute("SELECT 1 FROM call_reservations WHERE correction_key=?", (key,)).fetchone():
                    raise DispatchBlocked("Correction already attempted for this failure. Provide new evidence or instructions.")
            if codex:
                choice, details = self._select(db, call, prompt, options, catalog, now, slots)
                options.update(model=choice.model, effort=choice.effort)
                amounts = [getattr(choice.resources, name).operation_points for name in WINDOWS]
                holds = [max(1, cost.high or 1) for cost in amounts]
                measured = all(cost.typical is not None for cost in amounts)
                note = f" Adaptive {details['profile']} · {choice.model}/{choice.effort}. {details['rationale']}"
                if self.failure:
                    note += (f" Targeted correction for {self.failure}. Comparable pass rate "
                             f"{choice.evidence.probability:.0%}. Reserved {holds[0]:g} five-hour and "
                             f"{holds[1]:g} weekly points.")
                db.execute("""UPDATE attempts SET model_reason=COALESCE(model_reason,'') || ?,
                           requested_model=CASE WHEN COALESCE(model_calls,0)=0 THEN ? ELSE requested_model END
                           WHERE task_id=? AND number=?""", (note, choice.model, task, number))
            else:
                holds, measured = (0, 0), False
            pause = pause_requested.get()
            if pause and pause.is_set():
                raise DispatchBlocked("Execution paused before dispatch. Review the saved phase before continuing.")
            count_call(db, task, number, phase, prompt)
            call._start(db, context, call.quota, prompt, options)
            if codex:
                db.execute("UPDATE model_calls SET decision_json=? WHERE call_id=?",
                           (json.dumps(details, allow_nan=False), call.call_id))
            db.execute("""INSERT INTO call_reservations(call_id,five_hour,weekly,measured,correction_key)
                       VALUES (?,?,?,?,?)""", (call.call_id, *holds, measured, key))

    def _select(self, db, call, prompt, options, catalog, now, slots):
        rows = routing_history(db, now)
        policy, blocked = policy_for(rows, call.quota, now, self.behavior)
        if blocked:
            raise DispatchBlocked(blocked)
        images = bool(options.get("images")) or call.category == "savi_reference_image"
        fixed = self.behavior.effort if self.behavior.effort != "auto" else None
        op = Operation(self.pin, fixed, call.category, self.budget.tier, len(prompt), call.recovery)
        task = Task(op, request=self.request, files=self.files, dependencies=self.dependencies,
                    images=images, calls_left=slots, strict_validation=self.stage == "Review",
                    previous_failure=self.failure, targeted=bool(self.failure),
                    manual_retry=call.recovery and not self.failure)
        baseline = Route(options.get("model"), self.desired_effort or self.budget.desired_effort(self.stage, images=images),
                         "Scope-based route")
        result = preview(task, catalog, rows, now=now, quota=call.quota, policy=policy,
                         behavior=self.behavior, scope=baseline)
        if not result.selected:
            details = list(dict.fromkeys(result.restrictions))
            details.sort(key=lambda line: not any(token in line for token in (
                "allowance headroom", "minimum measured", "enough validated", "requested effort", "unavailable")))
            raise DispatchBlocked(" ".join([result.rationale, *details[:4]]))
        first = result.selected.first
        if first.resources.in_flight and result.selected.first_affordability != "affordable":
            raise DispatchBlocked("Wait for outstanding usage before starting an unmeasured call.")
        return first, decision_record(result, task, policy)


def unwrap_json(text):
    """Only strip an enclosing code fence. Never guess missing fields or delimiters."""
    match = re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n([\s\S]+?)\r?\n```\s*", text, re.I)
    return match[1] if match else text
