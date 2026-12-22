"""Store task metadata and numbered attempts in the local SQLite database."""

from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .plans import TaskPlan


DATABASE = Path(".astral") / "tasks.sqlite3"
_operation = ContextVar("workspace_operation", default=None)


class WorkspaceBusy(ValueError):
    pass


def workspace_operation(function):
    """Serialise checkout work across windows/processes without locking task history.

    A separate SQLite reservation dies with the process. Nested stages on the
    same worker can reuse it. Ref-only background probes never take this lock.
    """
    @wraps(function)
    def run(*args, **kwargs):
        app = (args[0] if args else kwargs.get("app", kwargs.get("app_root"))).resolve()
        if _operation.get() == app:
            return function(*args, **kwargs)
        directory = app / ".astral"
        directory.mkdir(exist_ok=True)
        with closing(sqlite3.connect(directory / "workspace.lock", timeout=0)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                raise WorkspaceBusy("Another workspace operation is already running. Try again when it finishes.") from None
            token = _operation.set(app)
            try:
                return function(*args, **kwargs)
            finally:
                _operation.reset(token)
    return run


def active_world(app, world=None):
    connection = connect(app, create=world is not None)
    if connection is None:
        return None
    with closing(connection) as db, db:
        if world is not None:
            db.execute("CREATE TABLE IF NOT EXISTS workspace_selection (id INTEGER PRIMARY KEY CHECK(id=1), world TEXT)")
            db.execute("INSERT OR REPLACE INTO workspace_selection VALUES (1, ?)", (world,))
            return world
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_selection'").fetchone():
            return None
        row = db.execute("SELECT world FROM workspace_selection WHERE id=1").fetchone()
        return row[0] if row else None
ATTEMPT_COLUMNS = ("requested_model", "model_reason", "actual_model", "objective_stage", "model_provider",
                   "savi_world", "savi_references", "reference_context", "request_text",
                   "conversation_context", "image_details", "savi_attachments", "user_feedback", "work_route",
                   "creator_note", "execution_phase", "inspection_tree", "inspection_key",
                   "model_calls", "prompt_chars")

TASK_SCHEMA = """
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    prompt TEXT NOT NULL,
    expect_file TEXT,
    expect_line TEXT
)
"""

ATTEMPT_SCHEMA = """
CREATE TABLE attempts (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    number INTEGER NOT NULL CHECK (number >= 1),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL,
    exit_code INTEGER,
    final_answer TEXT,
    diagnostic TEXT,
    token_usage TEXT,
    verification TEXT,
    diff TEXT,
    requested_model TEXT,
    model_reason TEXT,
    actual_model TEXT,
    objective_stage TEXT,
    model_provider TEXT,
    savi_world TEXT,
    savi_references TEXT,
    reference_context TEXT,
    request_text TEXT,
    conversation_context TEXT,
    image_details TEXT,
    savi_attachments TEXT,
    user_feedback TEXT,
    work_route TEXT,
    creator_note TEXT,
    execution_phase TEXT,
    inspection_tree TEXT,
    inspection_key TEXT,
    model_calls INTEGER,
    prompt_chars INTEGER,
    PRIMARY KEY (task_id, number)
)
"""


def connect(workspace: Path, *, create: bool = False) -> sqlite3.Connection | None:
    database = workspace.resolve() / DATABASE
    if create:
        database.parent.mkdir(exist_ok=True)
        connection = sqlite3.connect(database)
    elif database.is_file():
        connection = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)
    else:
        return None

    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def connect_readonly(workspace: Path) -> sqlite3.Connection | None:
    database = workspace.resolve() / DATABASE
    if not database.is_file():
        return None
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


PLAN_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_plans (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        version INTEGER NOT NULL CHECK(version >= 1),
        created_at TEXT NOT NULL, reason TEXT NOT NULL, metadata TEXT NOT NULL,
        PRIMARY KEY(task_id, version))""",
    """CREATE TABLE IF NOT EXISTS plan_phases (
        task_id TEXT NOT NULL, version INTEGER NOT NULL, phase_id TEXT NOT NULL,
        position INTEGER NOT NULL, definition TEXT NOT NULL,
        PRIMARY KEY(task_id, version, phase_id),
        FOREIGN KEY(task_id, version) REFERENCES task_plans(task_id, version))""",
    """CREATE TABLE IF NOT EXISTS phase_evidence (
        task_id TEXT NOT NULL, version INTEGER NOT NULL, phase_id TEXT NOT NULL,
        attempt INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, dev_revision TEXT,
        PRIMARY KEY(task_id, version, phase_id, attempt, kind),
        FOREIGN KEY(task_id, version, phase_id) REFERENCES plan_phases(task_id, version, phase_id),
        FOREIGN KEY(task_id, attempt) REFERENCES attempts(task_id, number))""",
    """CREATE TABLE IF NOT EXISTS savi_schedule (
        task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        phase_id TEXT NOT NULL, due REAL NOT NULL)""",
)

MODEL_CALL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS model_calls (
        call_id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        attempt_number INTEGER NOT NULL,
        execution_phase TEXT NOT NULL,
        operation_category TEXT NOT NULL,
        complexity TEXT NOT NULL,
        provider TEXT NOT NULL,
        requested_model TEXT, actual_model TEXT,
        requested_effort TEXT, actual_effort TEXT,
        is_recovery INTEGER NOT NULL CHECK(is_recovery IN (0, 1)),
        started_at TEXT NOT NULL, finished_at TEXT, duration_ms INTEGER,
        prompt_chars INTEGER NOT NULL,
        quota_checked_at TEXT, quota_stale INTEGER,
        five_hour_remaining INTEGER, five_hour_resets_at INTEGER,
        weekly_remaining INTEGER, weekly_resets_at INTEGER,
        ordinary_usage_allowed INTEGER,
        reported_input_tokens INTEGER, input_tokens INTEGER,
        cached_input_tokens INTEGER, uncached_input_tokens INTEGER,
        cache_write_input_tokens INTEGER, output_tokens INTEGER,
        reasoning_tokens INTEGER, total_tokens INTEGER,
        exit_code INTEGER, execution_outcome TEXT NOT NULL,
        validation_outcome TEXT, failure_class TEXT, owner_pid INTEGER, decision_json TEXT,
        FOREIGN KEY(task_id, attempt_number) REFERENCES attempts(task_id, number))""",
    """CREATE INDEX IF NOT EXISTS model_calls_attempt
        ON model_calls(task_id, attempt_number, call_id)""",
    """CREATE INDEX IF NOT EXISTS model_calls_pending
        ON model_calls(owner_pid) WHERE owner_pid IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS model_calls_started ON model_calls(started_at)""",
    """CREATE TABLE IF NOT EXISTS call_reservations (
        call_id INTEGER PRIMARY KEY REFERENCES model_calls(call_id) ON DELETE CASCADE,
        five_hour REAL NOT NULL, weekly REAL NOT NULL, measured INTEGER NOT NULL, correction_key TEXT UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS brief_checkpoints (
        task_id TEXT PRIMARY KEY REFERENCES tasks(task_id), attempt INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, draft TEXT NOT NULL, problem TEXT NOT NULL)""",
)


def migrate(connection: sqlite3.Connection) -> None:
    if (set(ATTEMPT_COLUMNS).issubset(attempt_columns(connection))
            and connection.execute("""SELECT COUNT(*) FROM sqlite_master
                WHERE type='table' AND name IN ('savi_schedule', 'model_calls', 'call_reservations',
                                                'brief_checkpoints')""").fetchone()[0] == 4
            and "decision_json" in {row[1] for row in connection.execute("PRAGMA table_info(model_calls)")}
            and connection.execute("SELECT 1 FROM sqlite_master WHERE name='model_calls_started'").fetchone()):
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = attempt_columns(connection)
        if not columns:
            create_attempt_history(connection)
        else:
            for column in ATTEMPT_COLUMNS:
                if column not in columns:
                    kind = "INTEGER" if column in ("model_calls", "prompt_chars") else "TEXT"
                    connection.execute(f"ALTER TABLE attempts ADD COLUMN {column} {kind}")
        for statement in (*PLAN_SCHEMA, *MODEL_CALL_SCHEMA):
            connection.execute(statement)
        if "decision_json" not in {row[1] for row in connection.execute("PRAGMA table_info(model_calls)")}:
            connection.execute("ALTER TABLE model_calls ADD COLUMN decision_json TEXT")


def attempt_columns(connection: sqlite3.Connection) -> set[str]:
    return {row[1] for row in connection.execute("PRAGMA table_info(attempts)")}


def create_attempt_history(connection: sqlite3.Connection) -> None:
    legacy = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
    if legacy:
        connection.execute("ALTER TABLE tasks RENAME TO legacy_tasks")
    connection.execute(TASK_SCHEMA)
    connection.execute(ATTEMPT_SCHEMA)
    connection.execute(
        "CREATE UNIQUE INDEX active_attempt ON attempts(task_id) WHERE outcome = 'running'"
    )
    if not legacy:
        return

    expect_file = "expect_file" if "expect_file" in legacy else "NULL"
    expect_line = "expect_line" if "expect_line" in legacy else "NULL"
    verification = "verification" if "verification" in legacy else "NULL"
    diff = "diff" if "diff" in legacy else "NULL"
    connection.execute(
        f"""
        INSERT INTO tasks (task_id, workspace, prompt, expect_file, expect_line)
        SELECT task_id, workspace, prompt, {expect_file}, {expect_line}
        FROM legacy_tasks
        """
    )
    connection.execute(
        f"""
        INSERT INTO attempts (
            task_id, number, started_at, finished_at, outcome, exit_code,
            final_answer, diagnostic, token_usage, verification, diff
        )
        SELECT task_id, 1, started_at, finished_at, outcome, exit_code,
               final_answer, diagnostic, token_usage, {verification}, {diff}
        FROM legacy_tasks
        """
    )
    connection.execute("DROP TABLE legacy_tasks")


@dataclass(frozen=True)
class TaskHistory:
    task: sqlite3.Row
    attempts: list[sqlite3.Row]
    plan: "TaskPlan | None" = None


def read_history(connection: sqlite3.Connection, task_id: str) -> TaskHistory | None:
    task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None:
        return None
    attempts = connection.execute(
        "SELECT * FROM attempts WHERE task_id = ? ORDER BY number", (task_id,)
    ).fetchall()
    from .plans import read_plan
    return TaskHistory(task, attempts, read_plan(connection, task_id))


def list_tasks(workspace: Path) -> list[sqlite3.Row]:
    connection = connect(workspace)
    if connection is None:
        return []
    with closing(connection):
        return read_task_rows(connection)


def read_task_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
            """
            WITH latest_plans AS (
                SELECT task_id, MAX(version) AS version FROM task_plans GROUP BY task_id
            )
            SELECT tasks.task_id, tasks.prompt, tasks.workspace, attempts.outcome, attempts.diagnostic,
                   attempts.number, attempts.requested_model, attempts.model_reason,
                   attempts.actual_model, attempts.objective_stage, attempts.model_provider,
                   attempts.final_answer, attempts.verification, attempts.diff, attempts.work_route,
                   COALESCE(attempts.finished_at, attempts.started_at) AS updated_at,
                   CASE
                       WHEN attempts.outcome = 'running' THEN 'running'
                       WHEN plan.version IS NULL THEN NULL
                       WHEN json_extract(plan.metadata, '$.hold') <> '' THEN 'paused'
                       ELSE COALESCE((
                           SELECT json_extract(phase.definition, '$.status') FROM plan_phases AS phase
                           WHERE phase.task_id = tasks.task_id AND phase.version = plan.version
                             AND json_extract(phase.definition, '$.status') NOT IN ('completed', 'superseded')
                           ORDER BY phase.position LIMIT 1
                       ), 'completed')
                   END AS plan_state
            FROM tasks JOIN attempts ON attempts.task_id = tasks.task_id
              AND attempts.number = (SELECT MAX(number) FROM attempts WHERE task_id = tasks.task_id)
            LEFT JOIN latest_plans ON latest_plans.task_id = tasks.task_id
            LEFT JOIN task_plans AS plan ON plan.task_id = tasks.task_id AND plan.version = latest_plans.version
            ORDER BY updated_at DESC, tasks.task_id
            """
    ).fetchall()


def list_attempts(workspace: Path, *, limit: int | None = None) -> list[sqlite3.Row]:
    connection = connect(workspace)
    if connection is None:
        return []
    with closing(connection):
        return connection.execute(
            """
            SELECT task_id, number, started_at, outcome, requested_model,
                   actual_model, model_reason, token_usage, objective_stage, model_provider, image_details, work_route,
                   model_calls, prompt_chars, diagnostic
            FROM attempts
            ORDER BY started_at DESC, number DESC, task_id
            LIMIT ?
            """, (-1 if limit is None else limit,),
        ).fetchall()


def attempt_verification(attempt: sqlite3.Row, is_edit: bool) -> str:
    if attempt["verification"]:
        return attempt["verification"]
    if attempt["outcome"] == "running":
        return "pending"
    if is_edit:
        return "not run"
    return "passed" if attempt["outcome"] == "success" else "failed"


def requested_model_label(attempt: sqlite3.Row) -> str:
    if attempt["objective_stage"] == "Savi verification":
        return "Local checks"
    if attempt["objective_stage"] == "Savi handoff" and not attempt["model_provider"]:
        return "Local brief"
    if attempt["objective_stage"] == "Trail spacing":
        return "Local calculation"
    if attempt["objective_stage"] == "Spawn dev":
        return "Git deployment"
    if ("model_calls" in attempt.keys() and attempt["model_calls"] == 0
            and not (attempt["model_provider"] or attempt["requested_model"])):
        return "Local workflow"
    return attempt["requested_model"] or ("CLI default" if attempt["model_reason"] else "unknown")
