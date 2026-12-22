"""Bound model dispatch independently of provider token and subscription reporting."""

from dataclasses import dataclass
import re

from .models import objective_route
from .quota import allowance_state


@dataclass(frozen=True)
class ExecutionBudget:
    tier: str
    five_hour: int | None
    weekly: int | None
    allowed: bool | None
    conserve: bool = True
    adaptive: bool = False

    @classmethod
    def for_scope(cls, stage, request, quota=None, *, files=0, risk=False, conserve=True, adaptive=False):
        route = objective_route(stage, request, files)
        if route == "deep" or files >= 3 or (risk and len(request) >= 550):
            tier = "complex"
        elif (route != "focused" or files > 1 or risk or len(request) >= 550
              or re.search(r"\b(?:refactor|migration|cross-system|architecture)\b", request, re.I)):
            tier = "standard"
        else:
            tier = "simple"
        return cls(tier, *allowance_state(quota), conserve=conserve, adaptive=adaptive)

    @property
    def limited(self):
        return not self.adaptive and self.conserve and any(
            value is not None and value <= 40 for value in (self.five_hour, self.weekly))

    @property
    def tight(self):
        return not self.adaptive and self.conserve and any(
            value is not None and value <= 15 for value in (self.five_hour, self.weekly))

    @property
    def exhausted(self):
        return self.allowed is False or (self.allowed is not True and 0 in (self.five_hour, self.weekly))

    @property
    def allowance_reason(self):
        if self.adaptive:
            return ""
        windows = (("5-hour", self.five_hour), ("weekly", self.weekly))
        low = [f"{label} {value}%" for label, value in windows if value is not None and value <= 40]
        unknown = [label for label, value in windows if value is None]
        note = f" Reported allowance is low ({', '.join(low)})." if low else ""
        return (note + (f" Current {' and '.join(unknown)} allowance unknown." if unknown else "")
                + (" Standard call limits selected." if not self.conserve else ""))

    def desired_effort(self, stage, *, images=False):
        if self.tier == "complex":
            return "medium" if stage == "Answer" else "high"
        if self.tier == "standard" or images:
            return "medium"
        return "low"

    @property
    def task_limit(self):
        index = ("simple", "standard", "complex").index(self.tier)
        if self.adaptive:
            return (7, 12, 22)[index] if None in (self.five_hour, self.weekly) else (9, 16, 32)[index]
        if self.tight:
            return (4, 7, 12)[index]
        if self.limited or (self.conserve and None in (self.five_hour, self.weekly)):
            return (7, 12, 22)[index]
        return (9, 16, 32)[index]


def remaining_slots(db, task, number, phase, stage, budget, *, retry=False, mission=None):
    """Read under the same write lock that records the dispatch."""
    rows = db.execute("""SELECT number,execution_phase,objective_stage,outcome,
                         COALESCE(model_calls, CASE WHEN exit_code IS NOT NULL AND model_provider IS NOT NULL
                                                 THEN 1 ELSE 0 END) AS calls
                         FROM attempts WHERE task_id=? ORDER BY number DESC""", (task,)).fetchall()
    start = mission.batch_start if mission else 1
    total = sum(row["calls"] for row in rows if row["number"] >= start)
    stage_calls = sum(row["calls"] for row in rows if row["execution_phase"] == phase
                      and (row["objective_stage"] or "CLI work") == stage)
    phase_limit = {"Inspect": 4 if budget.tier == "complex" else 2, "Edit": 3,
                   "Savi handoff": 5, "CLI work": 4}.get(stage, 2)
    # The first required review directly after a completed edit has a reserved slot.
    safety_review = stage == "Review" and stage_calls == 0 and any(
        row["number"] == number - 1 and row["objective_stage"] == "Edit"
        and row["outcome"] == "stage_complete" for row in rows)
    if mission and total >= budget.task_limit and not safety_review:
        return 0, (f"Stopped before {stage.lower()}: production batch model-call limit ({budget.task_limit}). "
                "Reply Continue to resume from the saved production checkpoint with a new call budget.")
    limit = (f"task model-call limit ({budget.task_limit})" if total >= budget.task_limit and not safety_review else
             f"phase limit for {stage} ({phase_limit})" if stage_calls >= phase_limit else
             "allowance is too low for an automatic recovery call" if retry and budget.tight else "")
    if limit:
        return 0, (f"Stopped before {stage.lower()}: {limit}. Review the saved findings, edits and pending checks. "
                "Provide the missing evidence or start a separately scoped task for the remaining work. "
                "If allowance is low, wait for its reported reset.")
    return min(phase_limit - stage_calls, max(int(safety_review), budget.task_limit - total)), ""


def count_call(db, task, number, phase, prompt):
    db.execute("""UPDATE attempts SET execution_phase=?,model_calls=COALESCE(model_calls,0)+1,
                  prompt_chars=COALESCE(prompt_chars,0)+? WHERE task_id=? AND number=?""",
               (phase, len(prompt), task, number))


def reserve_call(db, task, number, phase, stage, budget, prompt, *, retry=False, mission=None):
    """Count an actual dispatch before launching it, including failed/interrupted calls."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        _, problem = remaining_slots(db, task, number, phase, stage, budget, retry=retry, mission=mission)
        if problem:
            return problem
        count_call(db, task, number, phase, prompt)
    return ""
