"""Advisory resource estimates. No provider reads, dispatches or policy decisions."""

from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from .allowance_history import (
    REPORT_GUARD, AccountRate, AllowanceSignal, account_rate, calibrate, history, readings,
)
from .estimation import Operation, UsageEstimate, estimate_usage
from .quota import MAX_SNAPSHOT_AGE, Quota, allowance_state


@dataclass(frozen=True)
class WindowPlan:
    """Scenario inputs in hours and percentage points of this window alone."""

    reserve: float = 5
    active_hours: float | None = None
    points_per_active_hour: float | None = None
    points_per_pending_call: float = 1
    committed_points: float = 0

    def __post_init__(self):
        for value in (self.reserve, self.points_per_pending_call, self.committed_points):
            if not 0 <= value <= 100:
                raise ValueError("Allowance reservations must be between 0 and 100 points")
        for value in (self.active_hours, self.points_per_active_hour):
            if value is not None and (not isfinite(value) or value < 0):
                raise ValueError("Expected activity and consumption must be finite and nonnegative")


@dataclass(frozen=True)
class WindowEstimate:
    status: str
    operation_points: AllowanceSignal
    pressure: float | None = None
    remaining: int | None = None
    hours_to_reset: float | None = None
    available_points: float | None = None
    sustainable_points_per_hour: float | None = None
    observed: AccountRate | None = None
    active_hours: float | None = None
    activity_source: str | None = None
    expected_points: float | None = None
    confidence: str = "unknown"


@dataclass(frozen=True)
class ResourceEstimate:
    usage: UsageEstimate
    five_hour: WindowEstimate
    weekly: WindowEstimate
    ordinary_usage_allowed: bool | None
    snapshot_age_seconds: float | None
    in_flight: int
    awaiting_report: int


def _activity(calls, now, hours, planned):
    if planned is not None:
        return min(hours, planned), "planned"

    # Count distinct UTC hours with a start, not raw calls (bursts are common).
    # Require a spread of work across multiple weeks before inferring idle time.
    today = int(now // 86400)
    occupied = {int(call.start // 3600) for call in calls if today - 28 <= call.start // 86400 < today}
    days = {hour // 24 for hour in occupied}
    if len(days) < 8 or max(days) - min(days) < 14 or max(days) < today - 7:
        return hours, "continuous"

    # Smooth each hour of day with one busy pseudo-day. Assume work is
    # starting now, then integrate the profile over the remaining horizon.
    count = [1] * 24
    for hour in occupied:
        count[hour % 24] += 1
    span = today - min(days) + 1
    active = min(1, hours)
    full_days, tail = divmod(hours - active, 24)
    active += full_days * sum(count) / span
    cursor = now / 3600 + 1
    while tail > 0:
        part = min(tail, int(cursor) + 1 - cursor)
        active += part * count[int(cursor) % 24] / span
        cursor += part
        tail -= part
    return min(hours, active), "history"


def _window(name, plan, operation, calls, snapshots, quota, now, age, pending):
    series = readings(calls, snapshots, name, now)
    signal = calibrate(operation, calls, series)
    if quota is None:
        return WindowEstimate("missing", signal)
    if age < 0:
        return WindowEstimate("future", signal)
    if quota.stale or age >= MAX_SNAPSHOT_AGE.total_seconds():
        return WindowEstimate("stale", signal)
    window = getattr(quota, name)
    if window.resets_at is not None and window.resets_at <= now:
        return WindowEstimate("reset_elapsed", signal)
    if window.remaining is None or not 0 <= window.remaining <= 100:
        return WindowEstimate("missing", signal)
    checked = quota.checked_at.timestamp()
    if series[-1].time != checked or series[-1].remaining is None:
        return WindowEstimate("conflict", signal)

    # Hold back half a point for display rounding and allow for calls not yet
    # reflected in the latest report. Nothing here reserves real allowance.
    available = max(0, window.remaining - 0.5 - plan.reserve - plan.committed_points
                    - pending * plan.points_per_pending_call)
    if window.resets_at is None:
        return WindowEstimate("unknown_reset", signal, pressure=1.0 if not available else None,
                              remaining=window.remaining, available_points=available)

    hours = (window.resets_at - now) / 3600
    active, source = _activity(calls, now, hours, plan.active_hours)
    lookback, prior_rate, prior_hours = (5, 12, 1) if name == "five_hour" else (168, 1, 12)
    rate = account_rate(series, checked, lookback)
    baseline = prior_rate if plan.points_per_active_hour is None else plan.points_per_active_hour
    expected = active * baseline
    confidence = "low"
    if rate:
        # Account-wide wall-clock trends include outside usage. Shrink brief
        # observations toward the activity scenario. A one-point change can
        # be entirely due to rounding and mustn't imply an enormous burn rate.
        weight = rate.hours / (rate.hours + prior_hours) * min(1, rate.hours / prior_hours)
        trend = rate.points_per_hour * hours
        expected = (1 - weight) * expected + weight * trend
        if rate.hours >= prior_hours and rate.low > 0:
            confidence = "medium"
    # At projected break-even pressure is 0.5. Never offset one window with
    # unused points from the other, nor infer a refill after a reset.
    pressure = expected / (expected + available) if available else 1.0
    return WindowEstimate(
        "current", signal, pressure=pressure, remaining=window.remaining, hours_to_reset=hours,
        available_points=available, sustainable_points_per_hour=available / hours,
        observed=rate, active_hours=active, activity_source=source, expected_points=expected,
        confidence=confidence,
    )


def estimate_resources(operation: Operation, calls, *, now: datetime, quota: Quota | None = None,
                       snapshots=(), five_hour=WindowPlan(), weekly=WindowPlan()) -> ResourceEstimate:
    """Query a complete model_calls ledger and optional historical Codex reports.

    Supply an aware clock and the current Quota explicitly. Historical snapshots
    alone never imply a current balance. Allowance fields always concern Codex.
    """
    if now.utcoffset() is None or (quota and quota.checked_at.utcoffset() is None):
        raise ValueError("Use timezone-aware timestamps")
    timestamp = now.timestamp()
    age = timestamp - quota.checked_at.timestamp() if quota else None
    ledger = history(calls, timestamp)
    usage = estimate_usage(operation, (call.row for call in ledger if not call.in_flight))
    codex = [call for call in ledger if call.row["provider"] == "codex"]
    running = sum(call.in_flight for call in codex)
    awaiting = sum(call.finish is not None and call.finish + REPORT_GUARD > quota.checked_at.timestamp()
                   for call in codex) if quota else 0
    reports = list(snapshots)
    allowed = None
    if quota:
        reports.append(quota)
        if age >= 0:
            allowed = allowance_state(quota, now=now)[2]

    def forecast(name, plan):
        return _window(name, plan, operation, codex, reports, quota, timestamp, age, running + awaiting)

    return ResourceEstimate(usage, forecast("five_hour", five_hour), forecast("weekly", weekly),
                            allowed, age, running, awaiting)
