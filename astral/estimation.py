"""Offline, per-dispatch token forecasts from call_history.list_model_calls rows."""

from collections import deque
from dataclasses import dataclass
from statistics import median, quantiles


@dataclass(frozen=True)
class Operation:
    model: str | None
    effort: str | None
    category: str
    complexity: str
    prompt_chars: int
    recovery: bool = False
    provider: str = "codex"

    def __post_init__(self):
        if type(self.prompt_chars) is not int or self.prompt_chars < 0:
            raise ValueError("prompt_chars must be a nonnegative integer")

    def matches(self, row):
        # The full identifier includes any version. Never strip a version suffix
        # or let a requested alias override a different reported model.
        size = (row["prompt_chars"] + 256) / (self.prompt_chars + 256)
        return (
            row["provider"] == self.provider
            and (row["actual_model"] or row["requested_model"]) == self.model
            and (row["actual_effort"] or row["requested_effort"]) == self.effort
            and row["operation_category"] == self.category
            and row["complexity"] == self.complexity
            and bool(row["is_recovery"]) == self.recovery
            and 0.5 <= size <= 2
        )


@dataclass(frozen=True)
class TokenEstimate:
    typical: int
    low: int
    high: int
    samples: int
    confidence: str


@dataclass(frozen=True)
class TokenProfile:
    calls: int
    input_tokens: TokenEstimate | None
    cached_input_tokens: TokenEstimate | None
    uncached_input_tokens: TokenEstimate | None
    output_tokens: TokenEstimate | None
    reasoning_tokens: TokenEstimate | None


@dataclass(frozen=True)
class UsageEstimate:
    overall: TokenProfile
    successful: TokenProfile
    unsuccessful: TokenProfile
    unresolved: int


def _estimate(rows, field, prior=None):
    measured = [row for row in rows if row[field] is not None]
    values = [row[field] for row in measured]
    n = len(values)
    if not n:
        return None if prior is None else TokenEstimate(prior, 0, 4 * prior, 0, "prior")

    center = median(values)
    # Marginal planning ranges, not confidence intervals for the mean.
    # Keep a spread even when every observation is identical or zero.
    if n < 3:
        if prior is not None:
            # With only two observations a single extreme value would
            # dominate their midpoint. Use the prior as a third observation.
            center = median([*values, prior]) if n == 2 else (2 * prior + min(center, prior * 4)) / 3
        high = max(64, 2 * max(values), 3 * center, prior or 0)
        return TokenEstimate(round(center), 0, round(high), n, "low")

    q1, _, q3 = quantiles(values, n=4, method="inclusive")
    spread = q3 - q1
    confirmed = all(row["actual_model"] and row["actual_effort"] for row in measured)
    confidence = "low"
    if n >= 5 and n >= 0.75 * len(rows) and spread <= max(center, 1):
        confidence = "high" if confirmed and n >= 12 and spread <= 0.5 * center else "medium"
    margin = {"low": 0.75, "medium": 0.4, "high": 0.2}[confidence]
    width = max(32, center * margin, 1.5 * spread)
    return TokenEstimate(round(center), max(0, round(center - width)), round(center + width), n, confidence)


def _profile(rows, input_prior=None, output_prior=None):
    return TokenProfile(
        len(rows),
        _estimate(rows, "input_tokens", input_prior),
        _estimate(rows, "cached_input_tokens"),
        _estimate(rows, "uncached_input_tokens"),
        _estimate(rows, "output_tokens", output_prior),
        _estimate(rows, "reasoning_tokens"),
    )


def estimate_usage(operation: Operation, calls) -> UsageEstimate:
    """Use the last 64 matching completions from an oldest-first ledger."""
    rows = deque((row for row in calls if row["execution_outcome"] != "running" and operation.matches(row)),
                 maxlen=64)
    passed, failed = [], []
    for row in rows:
        if row["execution_outcome"] != "succeeded" or row["validation_outcome"] in (
            "failed", "interrupted", "inconclusive"
        ):
            failed.append(row)
        elif row["validation_outcome"] == "passed":
            passed.append(row)

    # Deliberately broad planning assumptions for unobserved workloads. Cache
    # hits and reasoning breakdowns cannot be inferred from prompt length.
    input_prior = 1024 + (operation.prompt_chars + 1) // 2
    output_prior = {"simple": 1024, "standard": 2048, "complex": 4096}.get(operation.complexity, 4096)
    if operation.effort in ("high", "xhigh"):
        output_prior *= 2
    return UsageEstimate(
        _profile(rows, input_prior, output_prior), _profile(passed), _profile(failed),
        len(rows) - len(passed) - len(failed),
    )
