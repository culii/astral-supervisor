"""Bounded prior context for the selected world or local project."""

import json
from pathlib import Path
import re

from .recall import scoped_anchor, select_evidence
from .references import reference_context
from .mission import CONTINUE
from .spawn import WORLD
from .progression import APPROVAL, HANDOFF_ACTION, READ_PLAN, STOP, delivery_report, status_question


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


def prior_context(app, project, request, world):
    """Return the scoped follow-up anchor and quoted context, without a model call."""
    if FRESH_TOPIC.search(request):
        return [], ""
    anchor, _, background = select_evidence(app, project, world, request,
                                            follow_up=bool(FOLLOW_UP.search(request)), reuse_reference=False)
    return [anchor] if anchor else [], background


def converse(app, project, request, runner, notify, *, connection_context=None, references=(),
             images=(), savi_writer=None, task_id=None, on_started=None):
    from .objectives import objective
    from .savi import record_handoff
    from .routing import WorkRoute, project_work_route

    fresh_marker = FRESH_TOPIC.search(request)
    fresh = fresh_marker is not None
    if fresh_marker:
        request = request[fresh_marker.end():].lstrip(" \t\r\n:,-–—")
        if not request:
            raise ValueError("What would you like to build?")
        task_id = None
    explicit = WORLD.search(request.lower())
    selected = WORLD.search(connection_context or "")
    world = explicit[0] if explicit else selected[0] if selected else None
    follow_up = not fresh and bool(FOLLOW_UP.search(request))
    reuse_reference = not fresh and bool(REUSE_REFERENCE.search(request))
    documents = reference_context(references)
    # Resolve short replies before routing a new objective or inheriting a brief.
    # Only the selected project/world can supply an implicit task identity.
    reply = (APPROVAL.fullmatch(request.strip()) or STOP.fullmatch(request.strip()) or CONTINUE.fullmatch(request.strip())
             or re.match(r"^savi(?:'s|’s)? (?:response|reply)\s*:", request, re.I)
             or status_question(request) or READ_PLAN.fullmatch(request.strip()) or delivery_report(request)
             or HANDOFF_ACTION.fullmatch(request.strip())
             or re.fullmatch(r"resume task[.! ]*", request, re.I))
    previous, source, background = None, None, ""
    if not fresh and (reply or task_id):
        if not task_id:
            previous = scoped_anchor(app, project, world, request)
    elif not fresh:
        previous, source, background = select_evidence(
            app, project, world, request, follow_up=follow_up, reuse_reference=reuse_reference and not documents)
    correction = re.match(r"^(?:instead\b|i meant\b|(?:also|actually)[, ]+(?:add|fix|change|remove|use)\b|"
                          r"(?:change|make|update|fix) (?:it|that|this)\b)", request, re.I)
    if not fresh and (task_id or reply or (previous and correction and previous["objective_stage"] != "Savi handoff")):
        from .tasks import get_task
        from .replay import continue_task
        history = get_task(app, task_id or previous["task_id"]) if task_id or previous else None
        if history and (task_id or reply or history.plan):
            if task_id and (project or world) and (
                    (world and (history.plan.world if history.plan else history.attempts[-1]["savi_world"]) != world)
                    or (project and not world and str(Path(project).resolve()) != history.task["workspace"])):
                raise ValueError("The pending task belongs to another target. Select its project or start a new task.")
            return continue_task(app, history.task["task_id"], request, expected_attempt=history.attempts[-1]["number"],
                                 images=images, runner=runner, notify=notify, on_started=on_started,
                                 savi_writer=savi_writer, documents=documents)
        if reply:
            raise ValueError("Select the saved task in Tasks or choose its project or world first.")
    if not documents:
        if source:
            origin = f"task {source['task_id']} · attempt {source['number']}"
            why = "requested saved reference" if reuse_reference else "reference from the task being followed up"
            documents = source["reference_context"]
            background += f"\n\nSaved reference source: {origin} ({why}).\n"
            notify(f"Using saved reference from task {source['task_id']} · attempt {source['number']}.")
        elif reuse_reference:
            raise ValueError("No saved reference document was found for this world or project. Add the reference file in Overview.")
    if background:
        notify(f"Using saved context for {world or 'this project'}.")
    route = project_work_route(app, project, request, world)
    inherit_handoff = route.policy == "uncertain"
    if (follow_up and not task_id and previous and previous["objective_stage"] == "Savi handoff"
            and (route.mode == "savi" or inherit_handoff)):
        prior_images = previous["savi_references"]
        reuse_images = not images
        try:
            images = tuple(images) or tuple(json.loads(prior_images or "[]"))
        except (TypeError, ValueError):
            pass
        handoff_route = WorkRoute("savi", "Revising the selected Savi handoff using saved context.", savi_scope=request)
        try:
            saved = json.loads(previous["work_route"] or "null")
            if isinstance(saved, dict) and saved.get("mode") == "mixed":
                handoff_route = WorkRoute("mixed", saved["reason"], saved["direct_scope"],
                                          saved["savi_scope"] + "\nCreator feedback: " + request)
        except (ValueError, KeyError, TypeError):
            pass
        return record_handoff(
            app, project, handoff_route.savi_scope, "Revising the previous Savi handoff using its saved context.", world, notify,
            images=images, writer=savi_writer, task_id=previous["task_id"],
            documents=documents, conversation=background, on_started=on_started,
            work_route=handoff_route, inherit_image_assignments=reuse_images,
            continuation_attempt=previous["number"],
        )
    return objective(app, project, request, runner, notify, task_id,
                     connection_context=world, references=references, images=images,
                     savi_writer=savi_writer, on_started=on_started,
                     conversation=background, documents=documents, start_fresh=fresh)
