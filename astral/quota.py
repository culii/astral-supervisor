"""Read signed-in Codex allowance without model calls or credential storage."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from queue import Empty, Queue
import subprocess
from threading import Lock, Thread
from time import monotonic

from .runner import resolve_codex


@dataclass(frozen=True)
class Allowance:
    remaining: int | None = None
    resets_at: int | None = None


@dataclass(frozen=True)
class Quota:
    five_hour: Allowance
    weekly: Allowance
    checked_at: datetime
    ordinary_usage_allowed: bool | None = None
    stale: bool = False


MAX_SNAPSHOT_AGE = timedelta(minutes=2)


def allowance_state(quota, *, now=None):
    """Return usable window values independently, retaining the original snapshot."""
    now = now or datetime.now(timezone.utc)
    if quota is None or quota.stale or not 0 <= (now - quota.checked_at).total_seconds() < MAX_SNAPSHOT_AGE.total_seconds():
        return None, None, None
    windows = (quota.five_hour, quota.weekly)
    values = tuple(window.remaining if window.resets_at is None or window.resets_at > now.timestamp()
                   else None for window in windows)
    # A reset that should already have happened needs a fresh provider read.
    expired = any(window.resets_at is not None and window.resets_at <= now.timestamp() for window in windows)
    return *values, None if expired else quota.ordinary_usage_allowed


_lock = Lock()
_cached = None
_expires = 0.0


def cached_quota():
    """Return the immutable last reading without starting or waiting for provider I/O."""
    return _cached


def _window(value):
    if not isinstance(value, dict):
        return Allowance()
    used = value.get("usedPercent")
    duration = value.get("windowDurationMins")
    if type(duration) is not int:
        return Allowance()
    reset = value.get("resetsAt")
    remaining = 100 - used if type(used) is int and 0 <= used <= 100 else None
    return Allowance(remaining, reset if type(reset) is int and reset > 0 else None)


def parse_quota(result):
    if not isinstance(result, dict):
        raise ValueError("Codex did not report an account allowance.")
    buckets = result.get("rateLimitsByLimitId")
    snapshot = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(snapshot, dict):
        snapshot = result.get("rateLimits")
    if not isinstance(snapshot, dict):
        raise ValueError("Codex did not report a rate-limit snapshot.")
    windows = [snapshot.get("primary"), snapshot.get("secondary")]
    five = weekly = Allowance()
    for window in windows:
        if not isinstance(window, dict):
            continue
        duration = window.get("windowDurationMins")
        if duration == 300:
            five = _window(window)
        elif type(duration) is int and duration >= 10080:
            weekly = _window(window)
    allowed = result.get("ordinaryUsageAllowed")
    return Quota(five, weekly, datetime.now(timezone.utc), allowed if type(allowed) is bool else None)


def read_quota():
    """Ask the official local app-server for account/rateLimits/read."""
    queue = Queue()

    def consume(stream):
        try:
            for line in stream:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and "id" in message:
                    queue.put(message)
        finally:
            queue.put(None)

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("SPAWN_")}
    with subprocess.Popen([resolve_codex(), "app-server", "--listen", "stdio://"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", errors="replace", env=env) as process:
        reader = Thread(target=consume, args=(process.stdout,), daemon=True)
        reader.start()
        deadline = monotonic() + 12

        def request(identifier, method, params):
            process.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            while True:
                message = queue.get(timeout=max(0, deadline - monotonic()))
                if message is None:
                    raise ValueError("Codex closed before reporting its allowance.")
                if message.get("id") == identifier:
                    if "error" in message:
                        raise ValueError("Codex did not make account allowance available.")
                    return message.get("result")

        try:
            request(1, "initialize", {"clientInfo": {"name": "astral", "title": "Astral", "version": "1"}})
            process.stdin.write(json.dumps({"method": "initialized", "params": {}}) + "\n")
            process.stdin.flush()
            return parse_quota(request(2, "account/rateLimits/read", {"excludeResetCreditDetails": True}))
        finally:
            process.kill()
            process.wait()
            reader.join(timeout=1)


def current_quota(*, refresh=False):
    """Keep the last reported windows, even when a subsequent read fails."""
    global _cached, _expires
    with _lock:
        if refresh or monotonic() >= _expires:
            try:
                _cached = read_quota()
            except (OSError, ValueError, TypeError, Empty, RuntimeError):
                if _cached:
                    _cached = replace(_cached, stale=True)
                _expires = monotonic() + 20
                return _cached
            _expires = monotonic() + 60
        return _cached


def format_allowance(label, window):
    if window.remaining is None:
        if not window.resets_at:
            return f"{label}: Unknown"
        remaining = "Unknown"
    else:
        remaining = f"{window.remaining}% remaining"
    reset = (datetime.fromtimestamp(window.resets_at, timezone.utc).strftime("%d %b %H:%M UTC")
             if window.resets_at else "Unknown")
    return f"{label}: {remaining} · resets {reset}"


def quota_text(quota, *, now=None):
    if quota is None:
        return "5-hour: Unknown\nWeekly: Unknown\nSource: signed-in Codex account · unavailable"
    now = now or datetime.now(timezone.utc)
    return (format_allowance("5-hour", quota.five_hour) + "\n" +
            format_allowance("Weekly", quota.weekly) + "\n" +
            "Source: signed-in Codex account · " +
            ("clock mismatch · " if quota.checked_at > now else
             "stale · " if quota.stale or now - quota.checked_at >= MAX_SNAPSHOT_AGE else "") +
            ("reset elapsed · " if any(w.resets_at and w.resets_at <= now.timestamp()
                                       for w in (quota.five_hour, quota.weekly)) else "") + "updated " +
            quota.checked_at.strftime("%d %b %H:%M UTC"))
