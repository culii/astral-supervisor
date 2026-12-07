"""Bounded prior context for the selected world or local project."""

from contextlib import closing
import json
from pathlib import Path
import re

from .references import reference_context
from .spawn import CREDENTIAL, WORLD
from .storage import connect, read_history


FOLLOW_UP = re.compile(
    r"\b(?:i forgot|forgot to|i meant|instead|same (?:task|brief|game|world)|"
    r"(?:make|change|update|revise|redo|regenerate) (?:it|that|this|the brief|the prompt)|"
    r"continue|follow[- ]?up|needs? to be (?:a )?lock[ -]?in|use (?:a )?lock[ -]?in)\b", re.I,
)
FRESH_TOPIC = re.compile(r"^\s*(?:new task|new topic|start fresh|unrelated request)\b", re.I)
REUSE_REFERENCE = re.compile(
    r"\b(?:supplied|provided|given|previous|earlier|existing|saved)\s+"
    r"(?:references?(?!\s+images?\b)|designs?|documents?|specs?|files?)\b"
    r"|\b(?:use|using|follow|based on|as per)\s+(?:(?:my|the|our|this|that)\s+)?"
    r"(?:reference(?!\s+images?\b)|design document|specification)\b",
    re.I,
)


def saved_reference(app, project, world):
    db = connect(app)
    if db is None:
        return None
    with closing(db):
        scope = "a.savi_world=?" if world else "t.workspace=? AND a.savi_world IS NULL"
        value = world or str(Path(project or app).resolve())
        return db.execute(f"""
            SELECT a.task_id, a.number, a.reference_context FROM attempts a JOIN tasks t USING(task_id)
            WHERE {scope} AND a.reference_context IS NOT NULL AND a.reference_context<>''
            ORDER BY a.started_at DESC, a.rowid DESC LIMIT 1
        """, (value,)).fetchone()


def prior_context(app, project, request, world):
    """Read recent task evidence without a model call or cross-world context."""
    if FRESH_TOPIC.search(request):
        return [], ""
    db = connect(app)
    if db is None:
        return [], ""
    with closing(db):
        if world:
            rows = db.execute("""
                SELECT task_id FROM attempts WHERE savi_world=?
                GROUP BY task_id ORDER BY MAX(started_at) DESC, MAX(rowid) DESC LIMIT 4
            """, (world,)).fetchall()
        else:
            workspace = str(Path(project or app).resolve())
            rows = db.execute("""
                SELECT t.task_id FROM tasks t JOIN attempts a USING(task_id)
                WHERE t.workspace=? AND a.savi_world IS NULL
                GROUP BY t.task_id ORDER BY MAX(a.started_at) DESC, MAX(a.rowid) DESC LIMIT 4
            """, (workspace,)).fetchall()
        histories = [read_history(db, row["task_id"]) for row in rows]
    entries = []
    for history in histories:
        latest = history.attempts[-1]
        lines = [f"Task {history.task['task_id']} · {latest['outcome']}",
                 "Original objective: " + history.task["prompt"][:3000]]
        for attempt in history.attempts[-3:]:
            if attempt["request_text"] and attempt["request_text"] != history.task["prompt"]:
                lines.append("User follow-up: " + attempt["request_text"][:2000])
        lines.append("Latest result: " + (latest["final_answer"] or latest["diagnostic"] or "")[:5000])
        entries.append("\n".join(lines))
    background = (
        "\n\nPrevious task context for this same workspace. Use it to resolve follow-ups. "
        "The current user request takes priority and a new objective may change scope.\n"
        + "\n\n".join(reversed(entries))
    ) if entries else ""
    return histories, CREDENTIAL.sub("[redacted]", background[:50000])


def converse(app, project, request, runner, notify, *, connection_context=None, references=(),
             images=(), savi_writer=None, task_id=None, on_started=None):
    from .objectives import objective
    from .savi import record_handoff
    from .routing import WorkRoute, project_work_route

    explicit = WORLD.search(request.lower())
    selected = WORLD.search(connection_context or "")
    world = explicit[0] if explicit else selected[0] if selected else None
    histories, background = prior_context(app, project, request, world)
    follow_up = bool(histories and FOLLOW_UP.search(request) and not FRESH_TOPIC.search(request))
    documents = reference_context(references)
    reuse_reference = bool(REUSE_REFERENCE.search(request))
    if not documents and (follow_up or reuse_reference):
        source = saved_reference(app, project, world)
        if source:
            documents = source["reference_context"]
            notify(f"Using saved reference from task {source['task_id']} · attempt {source['number']}.")
        elif reuse_reference:
            raise ValueError("No saved reference document was found for this world or project. Add the reference file in Overview.")
    if background:
        notify(f"Using saved context for {world or 'this project'}.")
    previous = histories[0] if histories else None
    route = project_work_route(app, project, request, world)
    inherit_handoff = route.reason.startswith("No scoped")
    if (follow_up and not task_id and previous.attempts[-1]["objective_stage"] == "Savi handoff"
            and (route.mode == "savi" or inherit_handoff)):
        prior_images = previous.attempts[-1]["savi_references"]
        try:
            images = tuple(images) or tuple(json.loads(prior_images or "[]"))
        except (TypeError, ValueError):
            pass
        handoff_route = WorkRoute("savi", "Revising the selected Savi handoff using saved context.", savi_scope=request)
        try:
            saved = json.loads(previous.attempts[-1]["work_route"] or "null")
            if isinstance(saved, dict) and saved.get("mode") == "mixed":
                handoff_route = WorkRoute("mixed", saved["reason"], saved["direct_scope"],
                                          saved["savi_scope"] + "\nCreator feedback: " + request)
        except (ValueError, KeyError, TypeError):
            pass
        return record_handoff(
            app, project, handoff_route.savi_scope, "Revising the previous Savi handoff using its saved context.", world, notify,
            images=images, writer=savi_writer, task_id=previous.task["task_id"],
            documents=documents, conversation=background, on_started=on_started,
            work_route=handoff_route,
        )
    return objective(app, project, request, runner, notify, task_id,
                     connection_context=connection_context, references=references, images=images,
                     savi_writer=savi_writer, on_started=on_started,
                     conversation=background, documents=documents)
