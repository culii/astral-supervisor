"""Outcome attribution and bounded completion forecasts for offline selection."""

from collections import Counter
from dataclasses import dataclass
from math import sqrt
from statistics import mean

from .allowance import ResourceEstimate, ResourceScenario
from .estimation import Operation


# Conservative allowlist. In particular 'invalid_output' and 'verification_failed'
# in objectives.py can also mean a changed checkout or a local validator error.
MODEL_FAILURES = frozenset({"unexpected_answer", "missing_plan", "invalid_brief", "unexpected_changes"})
MIN_TASKS = 8
WINDOWS = ("five_hour", "weekly")


@dataclass(frozen=True)
class Evidence:
    passes: int
    failures: int
    excluded: dict[str, int]
    paired_measurements: int
    probability: float | None
    reliability: float | None
    mean_tokens: float | None


def evidence(operation, ledger):
    """One recent, resolved, confirmed observation per task for this operation."""
    excluded = Counter()
    outcomes = {}
    for call in reversed(ledger):
        row = call.row
        if call.finish is None or not operation.matches(row):
            continue
        reason = row["failure_class"]
        if not row["actual_model"] or not row["actual_effort"]:
            excluded["unconfirmed"] += 1
            continue
        # A valid request for more information is neither success at the
        # requested work nor evidence against this model.
        if "attempt_outcome" in row.keys() and row["attempt_outcome"] == "needs_clarification" and not reason:
            excluded["needs_clarification"] += 1
            continue
        passed = row["validation_outcome"] == "passed" and not reason
        failed = row["validation_outcome"] == "failed" and reason in MODEL_FAILURES
        if row["execution_outcome"] != "succeeded" or not (passed or failed):
            excluded[reason or "unresolved"] += 1
            continue
        task = row["task_id"]
        if task in outcomes:
            continue
        tokens = None
        if row["input_tokens"] is not None and row["output_tokens"] is not None:
            tokens = row["input_tokens"] + row["output_tokens"]
        outcomes[task] = (passed, tokens)
        if len(outcomes) == 64:
            break

    n = len(outcomes)
    wins = sum(ok for ok, _ in outcomes.values())
    totals = sorted(value for _, value in outcomes.values() if value is not None)
    p = bound = cost = None
    if n >= MIN_TASKS:
        p = wins / n
        # One-standard-error Wilson lower score for the quality comparison.
        bound = (wins + .5 - sqrt(wins * (1 - p) + .25)) / (n + 1)
        if len(totals) >= max(MIN_TASKS, .75 * n):
            # Limit the influence of a single unusual measurement at either end.
            totals[0], totals[-1] = totals[1], totals[-2]
            cost = mean(totals)
    return Evidence(wins, n - wins, dict(excluded), len(totals), p, bound, cost)


@dataclass(frozen=True)
class Candidate:
    model: str
    effort: str
    resources: ResourceEstimate
    evidence: Evidence


def evaluate(operation: Operation, scenario: ResourceScenario):
    return Candidate(operation.model, operation.effort, scenario.estimate(operation),
                     evidence(operation, scenario.ledger))


def affordability(first, recovery=None):
    """Check the entire path against each window, even for unlikely retries."""
    unknown = False
    for name in WINDOWS:
        window = getattr(first.resources, name)
        costs = [window.operation_points]
        if recovery:
            costs.append(getattr(recovery.resources, name).operation_points)
        if window.available_points == 0:
            return "insufficient"
        known = [c.high for c in costs if c.typical is not None]
        if window.available_points is not None and sum(known) > window.available_points:
            return "insufficient"
        if window.status != "current" or len(known) < len(costs):
            unknown = True
    return "unknown" if unknown else "affordable"


@dataclass(frozen=True)
class Plan:
    first: Candidate
    recovery: Candidate | None
    first_affordability: str
    recovery_affordability: str
    probability: float | None
    reliability: float | None
    expected_tokens: float | None
    tokens_per_success: float | None
    points_per_success: dict[str, float | None]


def completion(first, recovery=None, *, affordability_status):
    """One dispatch, optionally followed by one targeted correction on failure."""
    p = first.evidence.probability
    reliability = first.evidence.reliability
    tokens = first.evidence.mean_tokens
    points = {name: getattr(first.resources, name).operation_points.typical for name in WINDOWS}
    if recovery:
        # Both account signals must be available. Token reporting is independent.
        correction = recovery.evidence
        if tokens is not None and correction.mean_tokens is not None:
            tokens += (1 - p) * correction.mean_tokens
        else:
            tokens = None
        for name in WINDOWS:
            points[name] += (1 - p) * getattr(recovery.resources, name).operation_points.typical
        p += (1 - p) * correction.probability
        reliability += (1 - reliability) * correction.reliability
    return Plan(first, recovery, affordability(first), affordability_status, p, reliability, tokens,
                tokens / p if p and tokens is not None else None,
                {name: value / p if p and value is not None else None for name, value in points.items()})
