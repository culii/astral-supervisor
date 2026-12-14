"""Opt-in dispatch gate. No provider I/O while holding the SQLite write lock."""

from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import re
import sqlite3

from .allowance import WindowPlan
from .allowance_history import REPORT_GUARD, history
from .budget import ExecutionBudget, count_call, remaining_slots
from .codex_catalog import cached_catalog
from .completion import WINDOWS
from .estimation import Operation
from .mission import Mission, pause_requested
from .preferences import Behavior
from .quota import Quota, allowance_state
from .selection import Policy, Route, Task, preview
from .storage import connect


class DispatchBlocked(ValueError):
    """A decision made before launch. No usage or attempt slot was consumed."""


def _policy(rows, quota, now, behavior):
    # Replace the estimator's generic pending unit with our actual holds.
    # A finished call still counts until a sufficiently late provider reading.
    pending = {name: 0 for name in WINDOWS}
    checked = quota.checked_at.timestamp() if quota else 0
    for call in history(rows, now.timestamp()):
        row = call.row
        if row["provider"] != "codex":
            continue
        if call.in_flight:
            # Unknown costs cannot safely share an allowance concurrently.
            if not row["measured"] or None in allowance_state(quota, now=now)[:2]:
                raise DispatchBlocked("Wait for the outstanding Codex call and a fresh allowance report.")
        elif (call.finish or call.start) + REPORT_GUARD <= checked:
            continue
        for name in WINDOWS:
            pending[name] += row["held_" + name] or 1
    plans = {name: WindowPlan(reserve=5 if behavior.conserve_usage else 0,
                              committed_points=min(100, points), points_per_pending_call=0)
             for name, points in pending.items()}
    return Policy("Adaptive", **plans, max_recoveries=int(behavior.automatic_recovery))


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
                if not self.behavior.automatic_recovery:
                    raise DispatchBlocked("Automatic correction is disabled.")
                key = sha256(f"{task}/{phase}/{call.category}/{self.correction_scope}".encode()).hexdigest()
                if db.execute("SELECT 1 FROM call_reservations WHERE correction_key=?", (key,)).fetchone():
                    raise DispatchBlocked("Correction already attempted for this failure. Provide new evidence or instructions.")
            if codex:
                choice, reason = self._select(db, call, prompt, options, catalog, now, slots)
                options.update(model=choice.model, effort=choice.effort)
                amounts = [getattr(choice.resources, name).operation_points for name in WINDOWS]
                holds = [max(1, cost.high or 1) for cost in amounts]
                measured = all(cost.typical is not None for cost in amounts)
                note = f" Adaptive {call.category} · {choice.model}/{choice.effort}. {reason}"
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
            db.execute("""INSERT INTO call_reservations(call_id,five_hour,weekly,measured,correction_key)
                       VALUES (?,?,?,?,?)""", (call.call_id, *holds, measured, key))

    def _select(self, db, call, prompt, options, catalog, now, slots):
        rows = db.execute("""SELECT c.*, a.outcome AS attempt_outcome, r.five_hour AS held_five_hour,
                           r.weekly AS held_weekly, r.measured FROM model_calls c
                           JOIN attempts a ON c.task_id=a.task_id AND c.attempt_number=a.number
                           LEFT JOIN call_reservations r USING(call_id) ORDER BY c.call_id""").fetchall()
        policy = _policy(rows, call.quota, now, self.behavior)
        images = bool(options.get("images")) or call.category == "savi_reference_image"
        op = Operation(self.pin, None, call.category, self.budget.tier, len(prompt), call.recovery)
        task = Task(op, request=self.request, files=self.files, dependencies=self.dependencies,
                    images=images, calls_left=slots, strict_validation=self.stage == "Review",
                    previous_failure=self.failure, targeted=bool(self.failure),
                    manual_retry=call.recovery and not self.failure)
        baseline = Route(options.get("model"), self.budget.desired_effort(self.stage, images=images),
                         "Scope-based route")
        result = preview(task, catalog, rows, now=now, quota=call.quota, policy=policy,
                         behavior=self.behavior, legacy=baseline)
        if not result.selected:
            details = list(dict.fromkeys(result.restrictions))
            details.sort(key=lambda line: not any(token in line for token in (
                "allowance headroom", "minimum measured", "enough validated", "requested effort", "unavailable")))
            raise DispatchBlocked(" ".join([result.rationale, *details[:4]]))
        first = result.selected.first
        if first.resources.in_flight and result.selected.first_affordability != "affordable":
            raise DispatchBlocked("Wait for outstanding usage before starting an unmeasured call.")
        return first, result.rationale


def unwrap_json(text):
    """Only strip an enclosing code fence. Never guess missing fields or delimiters."""
    match = re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n([\s\S]+?)\r?\n```\s*", text, re.I)
    return match[1] if match else text
