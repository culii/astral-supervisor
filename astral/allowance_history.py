"""Extract account trends and weak per-call signals from existing observations."""

from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from sqlite3 import Row
from statistics import median

from .quota import MAX_SNAPSHOT_AGE


# Guard against delayed reports on both sides of a dispatch. These are
# attribution heuristics, not claims about the provider's update cadence.
REPORT_GUARD = 60
MAX_PAIR_SECONDS = 30 * 60


@dataclass(frozen=True)
class Call:
    row: Row | dict
    start: float
    finish: float | None
    checked: float | None
    in_flight: bool


def _timestamp(value):
    if value:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return None


def history(calls, now):
    """Keep ledger order irrelevant and avoid using outcomes from the future."""
    result = []
    for row in calls:
        start = _timestamp(row["started_at"])
        if start is None or start > now:
            continue
        finish = _timestamp(row["finished_at"])
        in_flight = row["execution_outcome"] == "running" or (finish is not None and finish > now)
        if in_flight or finish is None or finish < start:
            finish = None
        checked = _timestamp(row["quota_checked_at"])
        # Ledger start times are truncated to milliseconds.
        if (row["quota_stale"] != 0 or checked is None
                or not -0.001 <= start - checked < MAX_SNAPSHOT_AGE.total_seconds()):
            checked = None
        result.append(Call(row, start, finish, checked, in_flight))
    return sorted(result, key=lambda call: call.start)


@dataclass(frozen=True)
class Reading:
    time: float
    remaining: int | None
    reset: int | None

    def compatible(self, later):
        return (
            self.reset is not None and self.reset == later.reset and self.reset > later.time
            and self.remaining is not None and later.remaining is not None
            and 0 <= later.remaining <= self.remaining <= 100
        )


def readings(calls, snapshots, name, now):
    """Deduplicate cached reports. Conflicting or incomplete reads break a series."""
    by_time = {}

    def add(at, remaining, reset):
        item = Reading(at, remaining, reset)
        if at in by_time and by_time[at] != item:
            item = Reading(at, None, None)
        by_time[at] = item

    for call in calls:
        if call.checked is not None and call.checked <= now:
            add(call.checked, call.row[name + "_remaining"], call.row[name + "_resets_at"])
    for quota in snapshots:
        if quota.checked_at.utcoffset() is None or quota.checked_at.timestamp() > now:
            continue
        window = getattr(quota, name)
        add(quota.checked_at.timestamp(), None if quota.stale else window.remaining, window.resets_at)
    return sorted(by_time.values(), key=lambda item: item.time)


@dataclass(frozen=True)
class AccountRate:
    hours: float
    points_per_hour: float
    low: float
    high: float


def account_rate(series, checked, lookback_hours):
    """Use only the uninterrupted compatible suffix ending at the current report."""
    if not series or series[-1].time != checked:
        return None
    last = first = series[-1]
    for earlier in reversed(series[:-1]):
        if not earlier.compatible(first) or last.time - earlier.time > lookback_hours * 3600:
            break
        first = earlier
    if first == last:
        return None
    hours = (last.time - first.time) / 3600
    drop = first.remaining - last.remaining
    # Rounding each endpoint to whole percentages obscures up to one point of change.
    return AccountRate(hours, drop / hours, max(0, drop - 1) / hours, (drop + 1) / hours)


@dataclass(frozen=True)
class AllowanceSignal:
    """Account percentage points associated with similar calls, never a charge."""

    typical: float | None
    low: float
    high: float | None
    samples: int
    confidence: str


def _isolated_drops(operation, calls, series):
    # Sweep both sorted lists once. Include *every* Codex call in the overlap
    # check, even if it lacks quota, usage, or a matching operation category.
    index = 0
    busy_until = float("-inf")
    idle_changes = set()
    candidates = []
    for before, after in pairwise(series):
        while index < len(calls) and calls[index].start < before.time - 0.001:
            previous = calls[index]
            # Recovery can leave a terminal interruption without a finish
            # timestamp. Quarantine a full pairing interval for it, but don't
            # let one abandoned row disable all future calibration.
            end = previous.finish if previous.finish is not None else previous.start + MAX_PAIR_SECONDS
            busy_until = float("inf") if previous.in_flight else max(busy_until, end)
            index += 1
        if (not before.compatible(after) or after.time - before.time > MAX_PAIR_SECONDS
                or busy_until + REPORT_GUARD > before.time):
            continue
        if index == len(calls) or calls[index].start >= after.time - 0.001:
            # A nearby drop while Astral was idle suggests background traffic
            # or a delayed report. Don't attribute either adjacent interval.
            if before.remaining != after.remaining:
                idle_changes.update((before.time, after.time))
            continue
        call = calls[index]
        if (call.checked != before.time or call.finish is None or call.finish + REPORT_GUARD > after.time
                or (index + 1 < len(calls) and calls[index + 1].start < after.time - 0.001)):
            continue
        if (after.remaining > 0 and call.row["actual_model"] and call.row["actual_effort"]
                and operation.matches(call.row)):
            candidates.append((before, after))
    for before, after in candidates:
        if before.time not in idle_changes and after.time not in idle_changes:
            yield before.remaining - after.remaining


def calibrate(operation, calls, series):
    """Do not transfer account deltas across models, providers or window types."""
    drops = list(_isolated_drops(operation, calls, series))[-32:]
    n = len(drops)
    if not n:
        return AllowanceSignal(None, 0, None, 0, "unknown")
    center = median(drops)
    mad = median(abs(drop - center) for drop in drops)
    # A large isolated drop might be unrelated account traffic. Keep rounded
    # zeros in the denominator, but never treat them as proof of a free call.
    ceiling = center + max(1, 3 * mad)
    typical = None
    if n >= 3 and sum(drop > 0 for drop in drops) >= 2:
        typical = sum(min(drop, ceiling) for drop in drops) / n
    high = min(100, min(max(drops), ceiling) + 1)
    # Background traffic is unobservable, so zero always remains plausible.
    confidence = "medium" if n >= 10 and center >= 2 and mad <= center / 2 else "low"
    return AllowanceSignal(typical, 0, high, n, confidence)
