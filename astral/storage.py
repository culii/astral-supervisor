"""Store task metadata and numbered attempts in the local SQLite database."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3


DATABASE = Path(".astral") / "tasks.sqlite3"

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


def migrate(connection: sqlite3.Connection) -> None:
    if table_exists(connection, "attempts"):
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if table_exists(connection, "attempts"):
            return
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


def table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


@dataclass(frozen=True)
class TaskHistory:
    task: sqlite3.Row
    attempts: list[sqlite3.Row]


def read_history(connection: sqlite3.Connection, task_id: str) -> TaskHistory | None:
    task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None:
        return None
    attempts = connection.execute(
        "SELECT * FROM attempts WHERE task_id = ? ORDER BY number", (task_id,)
    ).fetchall()
    return TaskHistory(task, attempts)
