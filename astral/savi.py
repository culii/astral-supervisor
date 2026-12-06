"""Local routing and brief generation for a creator's Savi chat."""

from contextlib import closing
from pathlib import Path
import re
from uuid import uuid4

from .models import ModelSelection
from .spawn import CREDENTIAL, WORLD, saved_worlds
from .storage import connect
from .tasks import start_attempt, utc_now


def savi_route(request, connection_context, *, use_saved_world=False):
    text = re.sub(r'''"[^"]*"|'[^']*'|`[^`]*`''', "", request.lower())
    if re.search(r"\b(?:without|avoid|do not|don't|never)\b.{0,40}\bsavi\b", text):
        return None
    if re.search(r"\b(?:ask|give|send|hand|delegate|route)\b.{0,50}\bsavi\b|\b(?:savi brief|brief for savi)\b", text):
        return "You asked for a Savi handoff."
    if re.match(r"^\s*(?:what|why|how|explain|describe|summarize)\b", text):
        return None
    in_spawn = connection_context or re.search(r"\bspawn\b", text) or WORLD.search(text)
    if in_spawn and re.search(r"\b(?:generate|paint|voice|cut out)\b.{0,65}\b(?:art|assets?|covers?|sprites?|textures?|portraits?|dialogue|lines?|voiceovers?|images?|models?)\b", text):
        return "This Spawn request involves asset or voice generation, a creator-side Savi capability."
    if (re.search(r"\b(?:design|invent|plan|brainstorm|create|build)\b", text)
            and re.search(r"\b(?:levels?|quests?|terrain|worlds?|gameplay|game modes?|encounters?|story)\b", text)
            and not re.search(r"\b(?:fix|debug|rename|replace|refactor|test|script|files?|patch|git)\b", text)):
        if in_spawn or (use_saved_world and len(saved_worlds()) == 1):
            return "Savi is a fit for creative planning in the Spawn world."
    return None
    return None


def record_handoff(app, project, request, reason, connection_context, notify):
    request = CREDENTIAL.sub("[redacted]", request.replace("\\_", "_"))
    worlds = (set(WORLD.findall(request)) or set(WORLD.findall(connection_context or "")) or saved_worlds())
    target = next(iter(worlds)) if len(worlds) == 1 else "Confirm the target world in Spawn."
    brief = (
        f"Target world: {target}\n\n"
        f"Objective\n{request}\n\n"
        "Start with a short plan based on the current world. Preserve unrelated mechanics and assets. "
        "Describe how to preview the result in the build room and what to check before accepting it."
    )
    task_id = uuid4().hex
    with closing(connect(app, create=True)) as db, db:
        db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                   (task_id, str(Path(project or app).resolve()), request))
        start_attempt(db, task_id, 1, ModelSelection(None, reason))
        db.execute("""UPDATE attempts SET objective_stage='Savi handoff', finished_at=?,
                   outcome='handoff_recommended', final_answer=?, diagnostic=?, verification='not run'
                   WHERE task_id=? AND number=1""",
                   (utc_now(), brief, reason, task_id))
    notify(f"Savi recommended\n{reason}\n\nCopy the brief into your Savi chat in Spawn.\n\n{brief}")
    return task_id
