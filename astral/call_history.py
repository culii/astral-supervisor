"""Record provider dispatches and their later validation in task history."""

from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import sqlite3
from time import monotonic

from .models import model_id
from .runner import reported_effort
from .storage import connect


LOGGER = logging.getLogger(__name__)


def _model(value):
    try:
        return model_id(value)
    except ValueError:
        return None


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _tokens(usage, provider):
    usage = usage if isinstance(usage, dict) else {}
    reported_input = _count(usage.get("input_tokens"))
    cached = _count(usage.get("cached_input_tokens"))
    written = _count(usage.get("cache_write_input_tokens"))
    uncached = _count(usage.get("uncached_input_tokens"))
    total_input = reported_input
    if provider == "claude":
        # The Claude adapter exposes fresh, cache-read and cache-write input separately.
        uncached = _count(reported_input + written) if None not in (reported_input, written) else None
        total_input = _count(uncached + cached) if None not in (uncached, cached) else None
    elif uncached is None and None not in (total_input, cached) and cached <= total_input:
        uncached = total_input - cached
    reasoning = _count(usage.get("reasoning_output_tokens"))
    if reasoning is None:
        reasoning = _count(usage.get("reasoning_tokens"))
    return (reported_input, total_input, cached, uncached, written, _count(usage.get("output_tokens")),
            reasoning, _count(usage.get("total_tokens")))


@dataclass(frozen=True)
class CallContext:
    database: sqlite3.Connection | Path
    task_id: str
    attempt_number: int
    phase: str
    complexity: str


class ModelCall:
    """One dispatch with a durable start and independent execution and validation."""

    def __init__(self, context, category, *, provider="codex", recovery=False, quota=None):
        self.context = context
        self.category = category
        self.provider = provider
        self.recovery = recovery
        self.quota = quota if provider == "codex" else None
        self.call_id = None
        self.requested_model = None
        self.requested_effort = None

    @contextmanager
    def _write(self):
        source = self.context.database
        try:
            db = source if isinstance(source, sqlite3.Connection) else connect(source)
        except sqlite3.Error:
            db = None
        if db is None:
            LOGGER.warning("Could not open model-call history.")
            yield None
            return
        manager = nullcontext(db) if db is source else closing(db)
        try:
            with manager as db, db:
                yield db
        except sqlite3.Error:
            # Usage history is observational. Keep the existing dispatch path available.
            LOGGER.warning("Could not write model-call history.")

    def run(self, runner, workspace, prompt, output, timeout, *, dispatch=None, **options):
        context, quota = self.context, self.quota
        if dispatch:
            dispatch.reserve(self, prompt, options)
        else:
            with self._write() as db:
                if db is not None:
                    self._start(db, context, quota, prompt, options)
        self.requested_model = options.get("model")
        self.requested_effort = options.get("effort")
        started = monotonic()
        try:
            result = runner(workspace, prompt, output, timeout, **options)
        except (KeyboardInterrupt, SystemExit):
            self._finish(started, "interrupted", "interrupted")
            raise
        except BaseException:
            self._finish(started, "failed", "dispatch_error")
            raise
        failure = (
            "timeout" if result.timed_out else
            "dispatch_error" if result.dispatch_failed else
            "model_unavailable" if result.model_rejected else
            "tool_failure" if result.tool_failure else
            "nonzero_exit" if result.exit_code else None
        )
        self._finish(started, "failed" if failure else "succeeded", failure, result)
        return result

    def _start(self, db, context, quota, prompt, options):
        row = db.execute("""
                INSERT INTO model_calls (
                    task_id, attempt_number, execution_phase, operation_category, complexity, provider,
                    requested_model, requested_effort, is_recovery, started_at, prompt_chars, execution_outcome,
                    quota_checked_at, quota_stale, five_hour_remaining, five_hour_resets_at,
                    weekly_remaining, weekly_resets_at, ordinary_usage_allowed, owner_pid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
                """, (context.task_id, context.attempt_number, context.phase, self.category, context.complexity,
                      self.provider, _model(options.get("model")), reported_effort(options.get("effort")),
                      self.recovery, _now(), len(prompt), quota.checked_at.isoformat() if quota else None,
                      quota.stale if quota else None, quota.five_hour.remaining if quota else None,
                      quota.five_hour.resets_at if quota else None, quota.weekly.remaining if quota else None,
                      quota.weekly.resets_at if quota else None, quota.ordinary_usage_allowed if quota else None,
                      os.getpid()))
        self.call_id = row.lastrowid

    def _finish(self, started, outcome, failure, result=None):
        if self.call_id is None:
            return
        duration_ms = round((monotonic() - started) * 1000)
        with self._write() as db:
            if db is None:
                return
            db.execute("""
                UPDATE model_calls SET finished_at=?, duration_ms=?, execution_outcome=?, failure_class=?,
                    actual_model=?, actual_effort=?, exit_code=?, validation_outcome=?,
                    owner_pid=CASE WHEN ? IS NULL THEN owner_pid ELSE NULL END,
                    prompt_chars=COALESCE(?, prompt_chars), reported_input_tokens=?, input_tokens=?, cached_input_tokens=?,
                    uncached_input_tokens=?, cache_write_input_tokens=?, output_tokens=?, reasoning_tokens=?,
                    total_tokens=?
                WHERE call_id=? AND execution_outcome='running'
                """, (_now(), duration_ms, outcome, failure, _model(result.actual_model) if result else None,
                      reported_effort(result.actual_effort) if result else None,
                      result.exit_code if result else None, "not_run" if failure else None, failure,
                      _count(result.prompt_chars) if result else None,
                      *_tokens((result.observed_usage or result.usage) if result else None, self.provider),
                      self.call_id))

    def validate(self, outcome, failure=None):
        if self.call_id is None:
            return
        with self._write() as db:
            if db is None:
                return
            db.execute("""
                UPDATE model_calls SET validation_outcome=?, failure_class=?, owner_pid=NULL
                WHERE call_id=? AND execution_outcome='succeeded' AND validation_outcome IS NULL
                """, (outcome, failure, self.call_id))


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def recover_model_calls(db, exited, failed=None):
    """Reconcile abandoned observations without changing attempt or retry state."""
    if failed is None:
        owners = db.execute("SELECT DISTINCT owner_pid FROM model_calls WHERE owner_pid IS NOT NULL")
        filters = [(pid,) for (pid,) in owners if exited(pid)]
        where = "owner_pid=?"
    else:
        filters = [failed]
        where = "task_id=? AND attempt_number=?"
    db.executemany(f"""
        UPDATE model_calls
        SET execution_outcome=CASE WHEN execution_outcome='running' THEN 'interrupted' ELSE execution_outcome END,
            validation_outcome=CASE WHEN execution_outcome='running' THEN 'not_run' ELSE 'interrupted' END,
            failure_class='interrupted', owner_pid=NULL
        WHERE owner_pid IS NOT NULL AND {where}
        """, filters)


def list_model_calls(workspace: Path, *, task_id: str | None = None, attempt_number: int | None = None):
    """Read dispatches with their owning attempt and current task-level outcome.

    Task state follows the latest plan when present. An in-flight task can acquire
    a new outcome later, including through a local-only attempt or creator sign-off.
    """
    connection = connect(workspace)
    if connection is None:
        return []
    conditions, params = [], []
    for column, value in (("task_id", task_id), ("attempt_number", attempt_number)):
        if value is not None:
            conditions.append(f"c.{column}=?")
            params.append(value)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    with closing(connection) as db:
        return db.execute(f"""
            SELECT c.*, a.outcome AS attempt_outcome, latest.outcome AS task_outcome,
                CASE
                    WHEN latest.outcome='running' THEN 'running'
                    WHEN p.version IS NULL THEN latest.outcome
                    WHEN json_extract(p.metadata, '$.hold') <> '' THEN 'paused'
                    ELSE COALESCE((
                        SELECT json_extract(ph.definition, '$.status') FROM plan_phases ph
                        WHERE ph.task_id=p.task_id AND ph.version=p.version
                            AND json_extract(ph.definition, '$.status') NOT IN ('completed', 'superseded')
                        ORDER BY ph.position LIMIT 1
                    ), 'completed')
                END AS task_state
            FROM model_calls c
            JOIN attempts a ON a.task_id=c.task_id AND a.number=c.attempt_number
            JOIN attempts latest ON latest.task_id=c.task_id AND latest.number=(
                SELECT MAX(number) FROM attempts WHERE task_id=c.task_id)
            LEFT JOIN task_plans p ON p.task_id=c.task_id AND p.version=(
                SELECT MAX(version) FROM task_plans WHERE task_id=c.task_id)
            {where}
            ORDER BY c.call_id
            """, params).fetchall()
