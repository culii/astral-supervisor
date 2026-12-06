"""Local routing and brief generation for a creator's Savi chat."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import re
from uuid import uuid4

from .models import ModelSelection
from .spawn import CREDENTIAL, WORLD, saved_worlds
from .storage import connect
from .tasks import start_attempt, utc_now


PROMPT_SEPARATOR = "\n\n--- Next Savi prompt ---\n\n"


@dataclass(frozen=True)
class LockInBalance:
    account: str
    remaining: int
    checked_at: str


def lock_in_balance(app, account=None):
    connection = connect(app)
    if connection is None:
        return None
    with closing(connection) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='savi_creator_balances'").fetchone():
            row = (db.execute("SELECT * FROM savi_creator_balances WHERE account=?", (account,)).fetchone()
                   if account is not None else db.execute(
                       "SELECT * FROM savi_creator_balances ORDER BY checked_at DESC LIMIT 1"
                   ).fetchone())
            return LockInBalance(*row) if row else None
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='savi_balance'").fetchone():
            return None
        row = db.execute("SELECT account, remaining, checked_at FROM savi_balance WHERE id=1").fetchone()
        return LockInBalance(*row) if row and (account is None or row["account"] == account) else None


def save_lock_in_balance(app, account, remaining):
    account = account.strip().lower().lstrip("@")
    if not re.fullmatch(r"[a-z0-9_-]{1,30}", account) or CREDENTIAL.search(account):
        raise ValueError("Enter a Spawn creator username.")
    if type(remaining) is not int or remaining < 0:
        raise ValueError("Enter a nonnegative remaining Lock-in count.")
    with closing(connect(app, create=True)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS savi_creator_balances (
                   account TEXT PRIMARY KEY,
                   remaining INTEGER NOT NULL CHECK(remaining>=0), checked_at TEXT NOT NULL)""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='savi_balance'").fetchone():
            db.execute("""INSERT OR IGNORE INTO savi_creator_balances
                          SELECT account, remaining, checked_at FROM savi_balance""")
        db.execute("INSERT OR REPLACE INTO savi_creator_balances VALUES (?, ?, ?)", (account, remaining, utc_now()))


def saved_handoffs(app):
    connection = connect(app)
    if connection is None:
        return {}
    with closing(connection) as db:
        rows = db.execute("""SELECT t.prompt, a.* FROM attempts a JOIN tasks t USING (task_id)
                             WHERE objective_stage='Savi handoff' AND outcome='handoff_recommended'
                               AND final_answer IS NOT NULL
                             ORDER BY COALESCE(finished_at, started_at) DESC, a.task_id, a.number DESC""")
        latest = {}
        for row in rows:
            first_line = row["final_answer"].split("\n", 1)[0].removeprefix("/lock-in ")
            world = row["savi_world"] or first_line.removeprefix("Target world: ")
            world = world.lower() if WORLD.fullmatch(world) and not CREDENTIAL.search(world) else None
            latest.setdefault(world, row)
        return latest


def savi_route(request, connection_context, *, use_saved_world=False):
    text = re.sub(r'''"[^"]*"|'[^']*'|`[^`]*`''', "", request.lower())
    if re.search(r"\b(?:without|avoid|do not|don't|never)\b.{0,40}\bsavi\b", text):
        return None
    if re.search(r"\b(?:ask|give|send|hand|delegate|route)\b.{0,50}\bsavi\b|\b(?:savi brief|brief for savi)\b", text):
        return "You asked for a Savi handoff."
    if re.search(r"\b(?:use codex|with codex|via codex|use astral to edit)\b", text):
        return None
    if re.match(r"^\s*(?:what|why|how|explain|describe|summarize|join|play|publish|deploy|push)\b", text):
        return None
    if re.search(r"\b[\w./-]+\.(?:py|js|ts|tsx|jsx|yaml|yml|json|md|css|html)\b", text):
        return None
    in_spawn = connection_context or re.search(r"\bspawn\b", text) or WORLD.search(text)
    game_work = re.search(r"\b(?:game(?: mode|play)?|world|parkour|jumps?|checkpoint|terrain|quest|lighting|level|"
                          r"islands?|players?|multiplayer|leaderboard|inventory|hud|boss|npc|respawn|"
                          r"music|sprites?|covers?|textures?|art|assets?|voice|score|rounds?)\w*\b", text)
    if in_spawn or (game_work and use_saved_world and saved_worlds()):
        return "Savi can work in the Spawn build room and is included with Spawn. Drafting this handoff uses no Codex tokens."
    return None


def make_prompts(request, target, images, balance):
    request = re.sub(r"^\s*(?:ask|tell) savi to\s+", "", request, count=1, flags=re.I)
    domains = sum(bool(re.search(pattern, request, re.I)) for pattern in (
        r"\b(?:terrain|level design|map|lighting|art|assets|visuals)\b",
        r"\b(?:multiplayer|matchmaking|networking|synchronization)\b",
        r"\b(?:inventory|progression|persistence|save system|database)\b",
        r"\b(?:combat|boss|gameplay|game mode|quests|rules|parkour)\b",
        r"\b(?:hud|interface|menus?|onboarding|tutorial)\b",
    ))
    major = domains >= 3 or bool(re.search(
        r"\b(?:overhaul|from scratch|full redesign|rewrite|cross-system|major rework|rebuild the entire)\b",
        request, re.I,
    ))
    phased = major or domains >= 2 or bool(re.search(r"(?m)^\s*[-*]\s+", request))
    if not major:
        advice = "Use a regular Savi prompt and save Lock In for a larger build."
    elif balance is None:
        advice = "This is a Lock In candidate. Check the remaining count in Spawn before using one."
    elif balance.remaining == 0:
        advice = f"@{balance.account} last reported 0 Lock-ins. Use the regular prompts in sequence."
    else:
        advice = (f"Consider one Lock In for this larger build. @{balance.account} last reported "
                  f"{balance.remaining} remaining. Confirm availability in Spawn before starting.")

    references = ""
    if images:
        names = ", ".join(CREDENTIAL.sub("[redacted]", Path(image).name) for image in images)
        references = (f"\n\nImage references to attach in chat: {names}. "
                      "Use them to guide the requested visual changes and preserve the rest of the current world.")
    objective = f"Target world: {target}\n\nObjective\n{request}"
    if phased:
        lock_in = major and balance is not None and balance.remaining > 0
        first_pass = ("Use this deeper pass to resolve the dependencies and implement the core build in dev. "
                      if lock_in else "Start with the smallest playable slice that advances the objective. ")
        first = (f"{objective}{references}\n\nBreak this into playable milestones. {first_pass}"
                 "Preserve unrelated mechanics and work in the dev build. Tell me what is ready to playtest and what remains.")
        second = (f"{objective}\n\nContinue from the current dev build and the first pass. Finish the remaining "
                  "parts of this objective, integrate the changes, and check the combined result in Player Mode. "
                  "Tell me what to verify before publishing.")
        if lock_in:
            first = "/lock-in " + first
        return (first, second), advice
    return (f"{objective}{references}\n\nMake the requested change in the dev build. Preserve unrelated mechanics "
            "and assets. Tell me what to check in Player Mode before publishing.",), advice


def record_handoff(app, project, request, reason, connection_context, notify, *, images=()):
    request = CREDENTIAL.sub("[redacted]", request.replace("\\_", "_"))
    worlds = (set(WORLD.findall(request)) or set(WORLD.findall(connection_context or "")) or saved_worlds())
    target = next(iter(worlds)) if len(worlds) == 1 else "Confirm the target world in Spawn."
    images = tuple(str(Path(image).resolve()) for image in images if not CREDENTIAL.search(str(image)))
    creator = target[1:].split("/", 1)[0].lower() if WORLD.fullmatch(target) else None
    balance = lock_in_balance(app, creator) if creator else None
    prompts, advice = make_prompts(request.replace(PROMPT_SEPARATOR, "\n\n"), target, images, balance)
    brief = PROMPT_SEPARATOR.join(prompts)
    task_id = uuid4().hex
    with closing(connect(app, create=True)) as db, db:
        db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                   (task_id, str(Path(project or app).resolve()), request))
        start_attempt(db, task_id, 1, ModelSelection(None, reason))
        db.execute("""UPDATE attempts SET objective_stage='Savi handoff', finished_at=?,
                   outcome='handoff_recommended', final_answer=?, diagnostic=?, verification='not run',
                   savi_world=?, savi_references=?
                   WHERE task_id=? AND number=1""",
                   (utc_now(), brief, f"{reason} {advice}", target if WORLD.fullmatch(target) else None,
                    json.dumps(images), task_id))
    next_step = ("Copy the brief into your Savi chat in Spawn." if len(prompts) == 1
                 else f"Copy the {len(prompts)} Savi prompts in order, after reviewing each pass.")
    if images:
        next_step += " Attach the selected reference images in Spawn."
    notify(f"Savi recommended\n{reason}\n{advice}\n\n{next_step}")
    return task_id
