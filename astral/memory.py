"""Search saved attempts within one project or Spawn world."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path

from .routing import work_route_label
from .spawn import CREDENTIAL
from .storage import connect


RESULT_LIMIT = 100
CATEGORIES = ("All evidence", "Task history", "Savi briefs", "Routing decisions", "Verification")


@dataclass(frozen=True)
class MemoryEntry:
    task_id: str
    number: int
    date: str
    stage: str
    outcome: str
    excerpt: str
    details: tuple[tuple[str, str], ...]


def excerpt(value, terms):
    line = " ".join(value.split())
    positions = [line.lower().find(term) for term in terms]
    start = max(0, min((p for p in positions if p >= 0), default=0) - 28)
    end = start + 130
    return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")


def result_text(answer):
    try:
        fields = json.loads(answer or "null")
    except (ValueError, RecursionError):
        return answer
    if isinstance(fields, dict) and isinstance(fields.get("findings"), str):
        return fields["findings"]
    return answer


def memory_rows(db, app, project, world, *, task_id=None, references=False):
    # Legacy Spawn attempts may have a managed checkout but no saved world column.
    if world:
        checkout = Path(app).resolve() / ".astral" / "worlds" / world.removeprefix("@")
        predicate = "(a.savi_world = ? COLLATE NOCASE OR (a.savi_world IS NULL AND t.workspace = ? COLLATE NOCASE))"
        parameters = (world, str(checkout))
    else:
        predicate = "t.workspace = ? COLLATE NOCASE AND a.savi_world IS NULL"
        parameters = (str(Path(project).resolve()),)
    if task_id:
        predicate += " AND a.task_id = ? COLLATE NOCASE"
        parameters += (task_id,)
    reference_columns = ", a.reference_context, a.savi_references" if references else ""
    return db.execute(f"""
        SELECT t.prompt, a.task_id, a.number, a.outcome, a.objective_stage,
               a.request_text, COALESCE(a.creator_note || char(10) || a.user_feedback,
                                        a.creator_note, a.user_feedback) AS user_feedback,
               a.final_answer, a.work_route, a.inspection_key,
               a.model_reason, a.verification, a.diagnostic,
               COALESCE(a.finished_at, a.started_at) AS entry_date {reference_columns}
        FROM attempts a JOIN tasks t USING(task_id)
        WHERE {predicate}
        ORDER BY entry_date DESC, a.number DESC, a.task_id
    """, parameters)


def search_memory(app, project, world, query, category="All evidence"):
    if not (project or world):
        return []
    db = connect(app)
    if db is None:
        return []

    terms = query.lower().split()
    entries = []
    with closing(db):
        rows = memory_rows(db, app, project, world)
        for row in rows:
            brief = row["objective_stage"] == "Savi handoff" and row["outcome"] == "handoff_recommended"
            route = work_route_label(row["work_route"])
            groups = {
                "Savi briefs": [("Savi brief", row["final_answer"])] if brief else [],
                "Routing decisions": [("Work route", route if route != "Unreported" else None),
                                      ("Model selection reason", row["model_reason"])],
                "Verification": [("Verification", row["verification"]), ("Diagnostic", row["diagnostic"])],
                "Task history": [("Feedback", row["user_feedback"]),
                                 ("Follow-up request", row["request_text"] if row["request_text"] != row["prompt"] else None),
                                 ("Findings / answer", result_text(row["final_answer"]) if not brief else None),
                                 ("Original objective", row["prompt"])],
            }
            details = tuple((label, CREDENTIAL.sub("[redacted]", value))
                            for fields in groups.values() for label, value in fields if value)
            labels = {label for label, value in groups.get(category, ()) if value}
            candidates = [value for label, value in details if category == "All evidence" or label in labels]
            if not candidates or not all(any(term in value.lower() for value in candidates) for term in terms):
                continue
            match = max(candidates, key=lambda value: sum(term in value.lower() for term in terms))
            entries.append(MemoryEntry(row["task_id"], row["number"], row["entry_date"],
                                       row["objective_stage"] or "Attempt", row["outcome"],
                                       excerpt(match, terms), details))
            if len(entries) > RESULT_LIMIT:
                break
    return entries
