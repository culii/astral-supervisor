"""Local routing and brief generation for a creator's Savi chat."""

from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from uuid import uuid4

from .adaptive import Dispatch, DispatchBlocked, unwrap_json
from .brief_recovery import BriefRecovery, fingerprint
from .budget import ExecutionBudget, reserve_call
from .call_history import CallContext, ModelCall
from .execution_context import BACKGROUND_LIMIT, clipped
from .models import ModelSelection
from .settings import load_configuration
from .runner import ProcessResult
from .savi_image import ImageResult, generate_reference, write_flower_reference, write_voxel_reference
from .spawn import CREDENTIAL, WORLD, PROVIDERS, HANDLE, saved_links, saved_worlds
from .storage import active_world, connect
from .tasks import start_attempt, utc_now
from .references import reference_context, unique_documents
from .savi_assets import InvalidAssignment, assignment, image_prompt_numbers, validate_assignments
from .savi_construction import (INTERNAL_WORK, PHASE_FIELDS, construction_context, local_snapshot,
                                readable_reference, validate_phase_order)
from .spawn_workspace import DevRef, dev_world, inspect_dev_checkout, read_dev
from .plan_workflow import begin_phase, brief_baseline, finish_brief
from .plan_recovery import guarded_work
from .plans import Handoff, read_plan


SUBSTANTIAL_BUILD = re.compile(
    r"\b(?:from scratch|first (?:prompt|build)|new game|foundation|overhaul|"
    r"full redesign|initial (?:build|game)|cross-system)\b", re.I,
)


PROMPT_SEPARATOR = "\n\n--- Next Savi prompt ---\n\n"
FRESH_REFERENCES = re.compile(r"\bgenerate\s+(?:exactly\s+)?(?:(?:[1-3]|one|two|three)\s+)?new\s+"
                              r"(?:(?:visual|reference|concept)\s+)?(?:references?|images?|concepts?)\b", re.I)
EXACT_REFERENCE_COUNT = re.compile(r"\bgenerate exactly ([1-3]|one|two|three) new\b", re.I)
PHASE_FORMAT = (
    'For example, "prompts": [{"phase":{"provides":["boss"]},"text":"Build the boss."},'
    '{"phase":{"requires":["boss"]},"text":"Test boss pacing."}]. '
    'Replace these example IDs with the actual dependencies. Every entry in a multipart brief '
    'must include a phase object, even if it is empty. Return a phase object for a single prompt too. '
    'Include every named prerequisite, including the prerequisites of checks within one prompt. '
    'In each phase also list object_names and '
    'interfaces (exact required project identifiers only, never guesses) and acceptance_checks '
    '(concrete verifiable construction criteria) as arrays of strings. Keep applicable gameplay checks in the text. '
    'For each verified_existing ID, include existing_evidence keyed by its lowercase ID, with '
    'path (a tracked game implementation or asset at the confirmed revision) and anchor (exact text on '
    'one line identifying the implemented feature, including its ID; an empty anchor is allowed for '
    'a named binary asset). Cite implemented game data, never plans, comments, tests or placeholders. '
    'Keep evidence and internal IDs out of the copyable text. '
)


def _assignments(phases, count):
    records = [{"number": index} for index in range(1, count + 1)]
    for index, phase in enumerate(phases or []):
        record = records[0 if count == 1 else index]
        for key in PHASE_FIELDS:
            if phase.get(key):
                values = [CREDENTIAL.sub("[redacted]", item.strip()) for item in phase[key]]
                record[key] = list(dict.fromkeys([*record.get(key, []), *values]))
        if phase.get("existing_evidence"):
            record.setdefault("existing_evidence", {}).update(phase["existing_evidence"])
    if count == 1:
        record = records[0]
        if record.get("requires"):
            record["requires"] = [item for item in record["requires"] if item.casefold() not in {
                feature.casefold() for feature in record.get("provides", [])}]
    return records


def _baseline(app, target, context, live):
    """An advertised commit can be retained even without a matching local clone."""
    if not WORLD.fullmatch(target):
        return None
    expected = None
    parts = (context or "").split(" · ")
    if (len(parts) >= 4 and parts[0] in PROVIDERS and HANDLE.fullmatch(parts[1])
            and not CREDENTIAL.search(parts[1]) and parts[2:4] == [target, "verified"]):
        expected = DevRef(target, parts[0], parts[1])
    try:
        if not expected:
            links = {provider: handle for world, provider, handle, role, _ in saved_links()
                     if world == target and handle and role != "viewer"}
            expected = next((DevRef(target, p, links[p]) for p in PROVIDERS if p in links), None)
        if live or expected:
            return read_dev(app, target, expected)
    except (ValueError, OSError, sqlite3.Error):
        return expected
SOURCE_FILE = re.compile(
    r"(?<![\w])(?:[\w./\\:-]+\.(?:md|markdown|txt|docx?|pdf|json|ya?ml|csv|tsv|rst|toml|log|py|[mc]?js|html?|xml))\b", re.I,
)
SOURCE_DEPENDENCY = re.compile(
    r"\b(?:attached|uploaded|supplied)\s+(?:reference\s+)?(?:file|document)s?\b"
    r"|\b(?:read|see|consult|refer to|follow|look up|use)\s+(?:the\s+)?(?:design|reference|local|astral)\s+"
    r"(?:files?|documents?|notes|markdown|logs?)\b"
    r"|\b(?:conversation (?:logs?|history|transcript)|astral (?:documents?|handoffs?|task records?)|"
    r"(?:earlier|previous) (?:chat|conversation|brief|handoff))\b"
    r"|\b(?:read|consult|open|download|look up|refer to)\b[^.!?\n]{0,40}(?:https?://|file://|[a-z]:\\)", re.I,
)
NO_LOCK_INS = re.compile(
    r"\b(?:no|zero|0)\s+lock[ -]?ins?\s+(?:left|remaining)\b"
    r"|\b(?:don't|dont|do not)\s+have\s+(?:any\s+)?lock[ -]?ins?\b"
    r"|\b(?:have|got)\s+(?:no|zero|0)\s+lock[ -]?ins?\b"
    r"|\b(?:out of|run out of|ran out of)\s+lock[ -]?ins?\b", re.I,
)
IMAGE_REQUEST = re.compile(
    r"\b(?:and\s+)?(?:generate|create|make|provide|include|add|draw)\s+(?:\w+\s+){0,4}"
    r"(?:refer[ea]nce images?|concept images?|visual refer[ea]nces?)\b", re.I,
)
VISUAL_REPLACEMENT = re.compile(
    r"\b(?:regenerate|redraw|redo|replace|redesign|refine)\s+(?:(?:the|my|our|your|existing|previous|old|"
    r"current|reference|concept|visual|first|second|third)\s+){0,4}(?:images?|refs?|references?|concepts?|visuals?)\b"
    r"|\b(?:images?|refs?|references?|concepts?|visuals?)\b[^.!?\n]{0,90}"
    r"\b(?:mismatch|off.theme|doesn.t match|don.t match|didn.t match|do not match|does not match|"
    r"did not match|too (?:bright|dark|cartoony))\b", re.I,
)
IMAGE_ORIENTATION = re.compile(
    r"\b(?:fac(?:e|es|ing)|look(?:s|ing)?|point(?:s|ing)?|turn(?:s|ed|ing)?)\s+"
    r"(?:(?:directly|slightly|toward(?:s)?|to|the|viewer['’]s|camera|screen|image)\s+)*"
    r"(left|right|forward|backward|away|front)\b"
    r"|\b(?:overhead|top[- ]down|bird['’]s[- ]eye|side[- ]on|side profile|"
    r"front view|rear view|three[- ]quarter view)\b",
    re.I,
)


def build_scope(request):
    request = re.sub(r"^\s*(?:please\s+)?(?:i (?:need|want) you to\s+)?"
                     r"(?:(?:create|write|prepare|make)\s+(?:a\s+)?(?:brief|prompt)\s+for\s+savi\s+to\s+"
                     r"|(?:ask|tell)\s+savi\s+to\s+)", "", request, flags=re.I)
    image_request = IMAGE_REQUEST.search(request)
    if image_request:
        request = IMAGE_REQUEST.sub("", request)
        request = re.sub(r"[ ,]+(?:too|as well)\b(?:\s+for Savi to use)?", " ", request, flags=re.I)
        request = re.sub(r",\s*remember\s+", ". ", request, flags=re.I)
    return request.strip(" ,"), bool(image_request)


def reference_prompt(draft, objective, viewpoint="", orientation="", *, correction=""):
    """Apply the chosen composition, giving explicit creator requirements priority."""
    direction_source = correction if IMAGE_ORIENTATION.search(correction) else objective
    clauses = [clause.strip() for clause in re.split(r"[.!?;\n]+", direction_source)
               if IMAGE_ORIENTATION.search(clause)]
    sides = {match[1].lower() for match in IMAGE_ORIENTATION.finditer(direction_source if clauses else orientation)
             if match[1] and match[1].lower() in {"left", "right"}}
    if len(sides) == 1 and not any(re.search(r"\b(?:not|never|avoid|without)\b|n['’]t\b", clause, re.I)
                                   for clause in clauses):
        side, = sides

        def align(match):
            if match[1] and match[1].lower() in {"left", "right"}:
                return match[0][:match.start(1) - match.start()] + side
            return match[0]

        draft = IMAGE_ORIENTATION.sub(align, draft)
        if clauses:
            orientation = IMAGE_ORIENTATION.sub(align, orientation)
    composition = []
    if clauses:
        composition.append(f"Creator's directional requirements (highest priority): {'; '.join(clauses)}")
    if viewpoint:
        composition.append(f"Chosen camera viewpoint: {viewpoint}")
    if orientation:
        composition.append(f"Chosen subject orientation: {orientation}")
    if not composition:
        return draft
    composition.append("Follow these composition constraints over conflicting details in the visual description. "
                       "For left or right facing, point the subject's front toward the corresponding edge "
                       "of the image as seen by the viewer, unless a different frame is specified. "
                       "Keep the intended composition without mirroring.")
    return "\n".join(composition) + f"\n\nVisual concept: {draft}"


def voxel_flower(request):
    return (re.search(r"\b(?:make|build|add|create|place|design)\b[^.!?]{0,90}\b(?:flower|blossom)\b", request, re.I)
            and re.search(r"\bvoxel\b", request, re.I))


def design_notes(documents):
    try:
        items = json.loads(documents.rpartition("\n")[2])
        return "\n\n".join(SOURCE_FILE.sub("the design requirements", item["content"])
                           for item in items if isinstance(item, dict) and isinstance(item.get("content"), str))
    except (ValueError, TypeError):
        return ""


@dataclass(frozen=True)
class LockInBalance:
    account: str
    remaining: int
    checked_at: str
    source: str = "Creator report"

    @property
    def fresh(self):
        try:
            checked = datetime.fromisoformat(self.checked_at)
            checked = checked.replace(tzinfo=timezone.utc) if checked.tzinfo is None else checked
            return timedelta(0) <= datetime.now(timezone.utc) - checked <= timedelta(days=7)
        except (TypeError, ValueError):
            return False


def lock_in_balance(app, account=None):
    account = account.strip().lower().lstrip("@") if account else None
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


def save_lock_in_balance(app, account, remaining, *, source="Creator report"):
    account = account.strip().lower().lstrip("@")
    if not re.fullmatch(r"[a-z0-9_-]{1,30}", account) or CREDENTIAL.search(account):
        raise ValueError("Enter a Spawn creator username.")
    if type(remaining) is not int or remaining < 0:
        raise ValueError("Enter a nonnegative remaining Lock-in count.")
    with closing(connect(app, create=True)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS savi_creator_balances (
                   account TEXT PRIMARY KEY,
                   remaining INTEGER NOT NULL CHECK(remaining>=0), checked_at TEXT NOT NULL,
                   source TEXT NOT NULL DEFAULT 'Creator report')""")
        if "source" not in {row[1] for row in db.execute("PRAGMA table_info(savi_creator_balances)")}:
            db.execute("ALTER TABLE savi_creator_balances ADD COLUMN source TEXT NOT NULL DEFAULT 'Creator report'")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='savi_balance'").fetchone():
            db.execute("""INSERT OR IGNORE INTO savi_creator_balances(account, remaining, checked_at)
                          SELECT account, remaining, checked_at FROM savi_balance""")
        db.execute("INSERT OR REPLACE INTO savi_creator_balances VALUES (?, ?, ?, ?)", (account, remaining, utc_now(), source))


def handoff_history(app):
    """Return saved briefs grouped by world, newest first."""
    connection = connect(app)
    if connection is None:
        return {}
    with closing(connection) as db:
        rows = db.execute("""SELECT t.prompt, a.* FROM attempts a JOIN tasks t USING (task_id)
                             WHERE objective_stage='Savi handoff' AND outcome IN ('handoff_recommended', 'brief_failed')
                               AND final_answer IS NOT NULL
                             ORDER BY COALESCE(finished_at, started_at) DESC, a.task_id, a.number DESC""")
        history = {}
        for row in rows:
            first_line = row["final_answer"].split("\n", 1)[0].removeprefix("/lock-in ")
            world = row["savi_world"] or first_line.removeprefix("Target world: ")
            world = world.lower() if WORLD.fullmatch(world) and not CREDENTIAL.search(world) else None
            history.setdefault(world, []).append(row)
        return history


def saved_handoffs(app):
    return {world: rows[0] for world, rows in handoff_history(app).items()}


def savi_route(request, connection_context, *, use_saved_world=False, project=None, app=None):
    from .routing import choose_work_route, project_work_route
    route = (project_work_route(app, project, request, connection_context) if app is not None
             else choose_work_route(request, connection_context))
    return route.reason if route.mode == "savi" else None


def make_prompts(request, images):
    request, _ = build_scope(request)
    request = re.sub(r"\s+(?:in|for|on)\s+@[\w-]+/[\w-]+\b", "", request, flags=re.I).strip()
    references = "\n\nUse the supplied visual references to guide the changes." if images else ""
    if voxel_flower(request):
        location = "waiting area" if re.search(r"\bwaiting area\b", request, re.I) else None
        placement = ("Place it at the edge of the waiting area where it can be seen without narrowing the walkway."
                     if location else "Use the placement requested below and keep the player route clear.")
        flower = (
            "Build a decorative voxel flower in the dev build. Use a stepped block silhouette, a green stem "
            "with two leaves, and a compact cluster of petals around a contrasting centre. Match the world's "
            f"existing voxel scale, palette and materials. {placement} Leave existing gameplay and props intact."
        )
        objective = (f"Build\n{flower}\n\nPlacement and constraints from the creator\n"
                     f"{request}\n\nPlayer Mode checks\nWalk through the area along the usual route. Confirm the "
                     "flower is visible, has no floating blocks, and leaves movement and spawn paths clear. "
                     "Report where it was placed and what to inspect before publishing.")
        return (objective + references,)
    return (f"In the dev build, complete this change.\n{request}{references}\n\n"
            "Check referenced prerequisites in dev. Build any missing prerequisites assigned here before connecting or "
            "testing dependent work. Check the result in Player Mode and report what changed.",)


def focused_brief(request):
    return len(request) < 550 and not re.search(
        r"\b(?:from scratch|overhaul|redesign|entire|full game|multiple worlds|architecture|several systems|then|first|second|third|four(?:-| )stage|four steps)\b",
        request, re.I)


def first_prompt_exclusions(feedback):
    """Recognize explicit omissions and corrections to an unwanted first-prompt reference."""
    text = (feedback or "").casefold().replace("’", "'")
    if not re.search(r"\b(?:first|1st)\b.{0,32}\b(?:prompt|handoff)\b|\bprompt\s+(?:1|one)\b", text):
        return set()
    if not re.search(r"\b(?:still|again|avoid|omit|remove|exclude|stop|without|doesn'?t exist|didn'?t exist|does not exist|do not|don'?t|never|no longer)\b", text):
        return set()
    matches = re.findall(
        r"\b(?:mention\w*|referenc\w*|omit|remove|exclude|avoid)\s+"
        r"(?:(?:the (?:word|phrase)|an?|the)\s+)?"
        r"(?:[\"`]([\w -]{1,60})[\"`]|([\w-]+(?: [\w-]+){0,4}?))"
        r"(?=\s*(?:[,.!?;]|$)|\s+(?:at all|from|in|on|before|that|which|when|until|because|does|doesn't|didn't)\b)", text,
    )
    return {quoted or plain for quoted, plain in matches}


def draft_handoff(writer, app, request, target, images, balance, model, documents="", conversation="", scope_guard="",
                  prior_assignments=(), *, feedback=None, dev_snapshot=None, enforce_phases=False,
                  effort=None, refresh_visuals=False, generated_inputs=(), before_call=None,
                  required_checks=(), plan_context=None, previous_draft=None, recover_first=False,
                  call_context=None, quota=None, recovery=False, dispatch=None, dependencies=()):
    exclusions = first_prompt_exclusions(feedback)
    focused = focused_brief(design_notes(documents) + request + (feedback or "")) and not exclusions
    requires_later_prompt = bool(readable_reference(request, exclusions))
    prior_by_path = {Path(item["path"]): item for item in prior_assignments}
    input_paths = tuple(Path(path) for path in images if Path(path).is_file())
    count_match = EXACT_REFERENCE_COUNT.search(feedback or "") or EXACT_REFERENCE_COUNT.search(request)
    required_images = {"one": 1, "two": 2, "three": 3, "1": 1, "2": 2, "3": 3}
    requested_total = required_images[count_match[1].lower()] if count_match else 0
    prompt = (
        "Write a ready-to-paste implementation brief addressed to Savi, the Spawn world builder. "
        "Do not edit files, call Spawn, or execute the objective. Turn the request into concrete deliverables, "
        "constraints, and applicable Player Mode checks. Preserve explicit creator details. "
        "Make every prompt self-contained for Savi. Reference documents, filenames, local paths and previous "
        "Astral task records are internal source material for you. Extract their relevant requirements into "
        "the brief itself. Never ask Savi to read, follow, look up or update those documents, and omit their "
        "filenames, including design.md. State relevant gameplay numbers directly when they are known. "
        "If a value is unknown, mark it provisional or ask Savi to check the dev build. "
        "Write implementation instructions only. Omit target-world headers and image attachment instructions. "
        "Earlier drafts are saved for context. Do not assume the creator sent them or that Savi acted on them. "
        "Work in dev and leave publishing to the creator. Describe Player Mode checks for the dev build after "
        "the relevant changes reach it. Saved handoffs are plans and do not establish that a feature exists. "
        "Before drafting, inspect the confirmed game snapshot for relevant assets, characters, mechanics and areas. "
        "Separate implemented game state, planned features, completed Astral work, Savi's deliverable and unresolved "
        "dependencies. An inspected implementation can establish current game state; a creator delivery report, draft, "
        "design document or old verification alone is insufficient. Use task history to understand scope and scoped "
        "corrections. Do not treat earlier corrections as rules for unrelated work. Only known game facts and necessary "
        "prerequisites belong in Savi's instructions. Plan the construction before writing the prompts. "
        "For multipart briefs, put each phase in its own prompt entry and give stage_reason explaining why a single "
        "build pass would be unsuitable. Do not copy stage_reason into any prompt. "
        "For each phase, decide what Savi builds, what existing or earlier work it can rely on, and what can be "
        "tested immediately after that phase. In the phase object, use arrays of matching feature IDs: "
        "requires, provides, verified_existing, and check_in_dev. Use provides for newly established features. "
        "Use requires for existing work being refined. Name provided features with readable IDs that "
        "match their names in the prompts. Include prerequisites for acceptance checks in requires. "
        "Earlier phases need their own playable stopping point defined by their completed work. "
        "Move an end-to-end check to the phase that finishes its last prerequisite. Do not tell Savi to create, "
        "assume, prepare a placeholder for, or test a later feature in an earlier phase. "
        "Put builds before their checks. For example, verify boss pacing and lift unlock only after creating the boss. "
        "Do not list work from a later prompt as an existing feature or a conditional prerequisite. "
        "Use verified_existing only for features you can cite in the confirmed checkout. Use check_in_dev only for "
        "uncertain pre-existing features, and make those steps explicitly conditional in the prompt. "
        "Use one short prompt for focused work. Use multiple prompts only when the request has "
        "distinct, substantial build phases that cannot be handled in one pass, even when the request is short. "
        "Do not split similar changes "
        "into separate prompts. Savi is the builder, not an orchestrator: do not tell Savi to hand work off, "
        "delegate it, create another brief, or ask Astral to implement any part of the assigned build. "
        "Ask Savi to report its own result to the creator only when useful. Keep Astral's preparation, monitoring, "
        "integration, deployment and verification instructions out of the copyable text. "
        "Use plain language. Assess whether a 20-minute Savi Lock In is worthwhile for this request, including "
        "the supplied game design and previous context. Initial game foundations, important first builds, "
        "or substantial connected systems are candidates. Small polish usually uses a regular prompt. "
        "Return lock_in as an object with recommended (boolean) and reason (string). "
        "A zero, stale or unknown balance uses ordinary prompts and does not change the construction stages. "
        "Aim for at most 1600 characters per ordinary prompt. Treat mentions of past "
        "Lock-ins and complaints about previous prompts as history, not instructions to start one. "
        "Astral adds the /lock-in prefix when appropriate. Do not add it yourself. "
        "Return strictly valid JSON with no trailing commas and keys prompts (array of 1-8 objects with "
        "nonempty text directed to Savi), stage_reason (string), image_prompts, references, input_images, and lock_in. "
        + PHASE_FORMAT +
        "When the creator requests visual references to attach to Savi, Astral generates them before the handoff. "
        "Put those requests in image_prompts and tell Savi how to use the references to implement the changes. "
        "Ask Savi to create art only when the creator assigns Savi an in-game art deliverable. "
        "For requested images, or visual assets where a concept would materially help, describe up to 3 "
        "distinct compositions in image_prompts, an array of objects with string keys prompt, viewpoint "
        "and orientation. Every image also needs prompt_numbers (a nonempty array of 1-based prompt numbers "
        "in this response only, e.g. [1] for a single prompt, regardless of earlier phase numbers) "
        "and purpose (how Savi should use that image in those prompts). Generate an image only when it directly "
        "helps the assigned build step. For example a Stage 2 body reference belongs to the body-design prompt. "
        "Astral shows image filenames and prompt assignments beside the prompt. "
        "Do not invent filenames or tell the creator to attach every image to the first prompt. "
        "The prompt describes the art and subject. Choose a concrete camera angle and "
        "framing in viewpoint even when the creator gives no visual direction. Choose how the subject faces "
        "or sits relative to the frame in orientation whenever that affects the reference, else use an empty string. "
        "Choose views for how Savi will use the image: show silhouette and proportions for an asset, layout and "
        "paths for an environment, or a player's sightline for placement. Use complementary views only when "
        "each shows something useful. Make reasonable visual decisions without asking the creator. "
        "Follow the creator's requested medium, palette, mood, viewpoint and subject. For example, a Zen garden "
        "can be a natural landscape concept or an overhead design as requested. Do not assume voxel art. "
        "Preserve explicit facing and camera directions in every variant. For left or right facing, "
        "name which side of the frame the front of the subject points toward. "
        "Only when the user asks for voxel art, you may also provide offline voxel equivalents in references: "
        "an array of objects each with a short "
        "label and blocks. blocks is an array of 1-220 entries [x,y,z,\"RRGGBB\"] with integer x and y from "
        "-4 to 4 and z from 0 to 10. Use [] when images are unnecessary. Choose a recognizable silhouette "
        "and style suited to the objective. Attached images, if any, are visual context. "
        "input_images maps existing images to prompts using image_index, prompt_numbers and purpose. "
        "Use only image_index values in the input-image manifest, with one entry per input and all applicable "
        "prompt_numbers on that entry. Return input_images: [] when the manifest is empty. "
        "Preserve previous prompt assignments when still applicable. "
        "If prompt order or responsibility changes, remap images by what each step builds, including when the number "
        "of prompts stays the same. Leave an input image unassigned if it is only "
        "background context for Astral. Offline references also need prompt_numbers and purpose. "
        "For follow-ups that only change execution intensity or wording, keep prior assets and set "
        "image_prompts to []. Preserve useful deliverables from the previous brief while applying the correction. "
        "Describe how Savi should use the concepts when relevant.\n\n"
        + ("This is a visual revision. Treat creator screenshots as the source of truth for the game's style. "
           "Use those screenshots as context for generation only. Leave them out of input_images and "
           "do not tell Savi to attach or consult them. Describe the relevant visual traits in the brief. "
           "Return at least one new image_prompts entry to replace the criticized concepts. "
           "Only assign an earlier Astral-generated concept in input_images if the creator explicitly liked "
           "or asked to retain that particular concept. Use its purpose to limit it to the approved element. "
           "Leave rejected concepts unassigned.\n\n" if refresh_visuals else "")
        + json.dumps({"target": target, "objective": request, "reported_lock_ins": balance.remaining if balance else None,
                      "lock_in_report": asdict(balance) | {"fresh": balance.fresh} if balance else None,
                      "brief_size": "one focused prompt" if focused else "as few prompts as distinct build phases require",
                      "input_image_manifest": [{"image_index": index, "filename": Path(path).name,
                                                "source": "earlier Astral concept" if path.resolve() in generated_inputs
                                                else "creator attachment",
                                                "previous_prompt_numbers": prior_by_path.get(path, {}).get("prompt_numbers", []),
                                                "previous_purpose": prior_by_path.get(path, {}).get("purpose", "")}
                                               for index, path in enumerate(input_paths, start=1)]})
        + ("\nScope boundary: Work owned by Astral, whether completed or deferred. Exclude this assignment from all Savi prompts: "
           + scope_guard + ". Use its results only where there is evidence below and Savi needs them to build."
           if scope_guard else "")
        + (f"\nConfirmed {'Spawn dev' if WORLD.fullmatch(target) else 'local project'} revision {dev_snapshot[1]}. "
           "Inspect its local tracked files read-only for relevant features."
           if dev_snapshot else "\nCurrent Spawn dev state is unconfirmed. Leave verified_existing and existing_evidence "
           "empty in every phase. Use check_in_dev for uncertain features and explicitly condition their use on finding them in dev.")
        + ("\n\nPersistent task plan for scope and evidence:\n" + json.dumps(plan_context, ensure_ascii=False)
           if plan_context else "")
        + unique_documents(documents)
        + clipped(conversation, BACKGROUND_LIMIT)
        + ("\nOutstanding checks from the plan. Include only checks Savi can perform on its own completed construction: "
           + json.dumps(required_checks, ensure_ascii=False) if required_checks else "")
        + ("\n\nPrevious draft and construction plan. Use for revision only, with no implication of delivery:\n"
           + clipped(json.dumps(previous_draft, ensure_ascii=False), BACKGROUND_LIMIT) if previous_draft else "")
        + ("\n\nCurrent creator correction. Update the construction steps, dependencies, interpretation and image "
           "assignments as applicable. Apply this ahead of any earlier brief or scope it corrects:\n"
           + json.dumps(feedback, ensure_ascii=False) if feedback else "")
        + ("\nHard constraint for prompt 1: omit " + ", ".join(sorted(exclusions))
           + " everywhere, including headings, compound labels, and acceptance checks. "
           "Use a checkpoint defined by the work completed in prompt 1. Keep excluded work and its checks in later prompts."
           if exclusions else "")
    )

    def validate(data, revision):
        if not isinstance(data, dict):
            raise ValueError("The brief must be a JSON object.")
        prompts = data.get("prompts")
        phases = data.get("phases")
        if isinstance(prompts, list) and prompts and all(isinstance(item, dict) for item in prompts):
            if "phases" in data:
                raise ValueError("Put phase objects inside prompt entries and omit the top-level phases key.")
            entries = prompts
            prompts = [item.get("text") for item in entries]
            if len(entries) > 1 or "phase" in entries[0]:
                for index, item in enumerate(entries, 1):
                    if not isinstance(item.get("phase"), dict):
                        raise ValueError(f"Prompt {index} needs a phase object beside its text.")
                phases = [item["phase"] for item in entries]
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 8 or any(
            not isinstance(item, str) or not item.strip() or len(item) > 6000 or PROMPT_SEPARATOR in item
            or item.lstrip().lower().startswith("/lock-in") for item in prompts
        ):
            raise ValueError("prompts must contain 1-8 entries with nonempty text of at most 6000 characters.")
        prompts = [clean_savi_prompt(item) for item in prompts]
        if any(re.search(r"^\s*/lock-in\b", item, re.I | re.M) for item in prompts):
            raise ValueError("Leave Lock-in commands out of the brief. Astral applies the creator's balance.")
        if not all(prompts):
            raise ValueError("Each prompt needs an executable construction instruction.")
        if any(SOURCE_FILE.search(item) or SOURCE_DEPENDENCY.search(item) for item in prompts):
            raise ValueError("The brief still relies on source documents. Include their requirements inline.")
        if any(INTERNAL_WORK.search(item) for item in prompts):
            raise ValueError("Keep the brief within Savi's construction scope. Remove delegation, Astral communications and workflow instructions.")
        excluded = readable_reference(prompts[0], exclusions)
        if excluded:
            raise ValueError(f"Prompt 1 must omit '{excluded}', including compound labels and checks. Rewrite prompt 1 and keep that work in later prompts.")
        if requires_later_prompt and len(prompts) < 2:
            raise ValueError("Keep at least two prompts so the work excluded from prompt 1 remains in a later prompt.")
        if not input_paths:
            # There is nothing to attach, including images mentioned only in task history.
            data["input_images"] = []
        # Check the rest of the draft before authorizing a one-field repair.
        faults = []
        validate_assignments(data, len(prompts), len(input_paths), faults=faults if dispatch else None)
        if refresh_visuals and not data.get("image_prompts"):
            raise ValueError("Provide new image_prompts for the requested visual revision.")
        if requested_total and len(data.get("image_prompts") or []) != requested_total:
            raise ValueError(f"Return exactly {requested_total} new image_prompts for this revision.")
        if enforce_phases or phases not in (None, []) or (len(prompts) > 1 and "phases" in data):
            validate_phase_order(phases, prompts, dev_snapshot,
                                 recover_unverified=bool(dispatch) or recover_first or revision == 1)
            excluded = readable_reference(prompts[0], exclusions)
            if excluded:
                raise ValueError(f"Prompt 1 must omit '{excluded}' from dev checks too.")
        stage_reason = data.get("stage_reason")
        reason_given = isinstance(stage_reason, str) and bool(stage_reason.strip()) and len(stage_reason) <= 800
        earlier_builds = set()
        dependent_stage = False
        for phase in phases or []:
            dependent_stage |= any(feature.strip().casefold() in earlier_builds
                                   for feature in phase.get("requires", []))
            earlier_builds.update(feature.strip().casefold() for feature in phase.get("provides", []))
        consolidate = focused and len(prompts) > 1 and not (reason_given and dependent_stage)
        if enforce_phases and len(prompts) > 1 and not consolidate and not reason_given:
            raise ValueError("Explain what makes multiple construction stages necessary in stage_reason, or combine them.")
        for field in ("image_prompts", "references", "input_images"):
            if any(SOURCE_FILE.search(plan["purpose"]) or SOURCE_DEPENDENCY.search(plan["purpose"])
                   or INTERNAL_WORK.search(plan["purpose"])
                   for plan in data.get(field) or []):
                raise ValueError("Image purposes must describe their use directly without source-document references.")
        if len(faults) > 1:
            raise ValueError("Multiple invalid image assignments. " + str(faults[0]))
        if faults:
            raise faults[0]
        if consolidate:
            # A model may over-split a small assignment. Keep every instruction,
            # but give Savi one build pass and one set of attached references.
            prompts = ["\n\n".join(dict.fromkeys(prompts))]
            for field in ("image_prompts", "references", "input_images"):
                for plan in data.get(field) or []:
                    plan["prompt_numbers"] = [1]
        phase_records = _assignments(phases, len(prompts))
        if len(prompts) > 1 and reason_given:
            phase_records[0]["stage_reason"] = CREDENTIAL.sub("[redacted]", stage_reason.strip()[:800])
        return ([CREDENTIAL.sub("[redacted]", item.strip()) for item in prompts],
                data.get("image_prompts"), data.get("references"), data.get("lock_in"),
                data.get("input_images"), phase_records)

    result = call = checkpoint = None
    usage = {}

    def stopped(reason):
        if checkpoint and checkpoint.problem:
            reason = checkpoint.stopped(reason)
        return None, replace(result, tool_failure=reason) if result else ProcessResult(1, tool_failure=reason)

    try:
        with tempfile.TemporaryDirectory(prefix="astral-savi-") as directory:
            answer = Path(directory) / "brief.json"
            original_prompt = prompt
            validation_error = saved = None
            if dispatch:
                key = fingerprint(prompt, dependencies, input_paths, dev_snapshot)
                checkpoint = BriefRecovery(call_context, key)
                saved = checkpoint.load() if recovery else None
            for revision in range(2):
                answer.unlink(missing_ok=True)
                if saved and not revision:
                    response_text = saved
                else:
                    if before_call and (problem := before_call(prompt, bool(revision))):
                        if validation_error:
                            detail = CREDENTIAL.sub("[redacted]", validation_error)
                            problem = f"Codex draft validation failed. {detail}\n{problem}"
                        return stopped(problem)
                    call = (ModelCall(call_context, "savi_brief", recovery=recovery or bool(revision), quota=quota)
                            if call_context else None)
                    options = {"sandbox": "read-only", "model": model, "images": input_paths}
                    if effort:
                        options["effort"] = effort
                    workspace = dev_snapshot[0] if dev_snapshot else app
                    active = dispatch
                    if dispatch and revision:
                        active = replace(dispatch, failure="invalid_brief", correction_scope=key)
                    result = (call.run(writer, workspace, prompt, answer, 300, dispatch=active, **options)
                              if call else writer(workspace, prompt, answer, 300, **options))
                    for name, count in (result.usage or {}).items():
                        usage[name] = usage.get(name, 0) + count
                    result = replace(result, usage=usage or None)
                    if result.exit_code or result.timed_out or result.tool_failure or (dispatch and result.model_rejected):
                        if dispatch and revision:
                            reason = result.tool_failure or ("Correction timed out." if result.timed_out else
                                                              f"Correction failed with exit {result.exit_code}.")
                            return stopped(reason)
                        return None, result
                    if dispatch and result.actual_model and result.actual_model != call.requested_model:
                        call.validate("failed", "model_mismatch")
                        return stopped("Codex reported a different drafting model.")
                    response_text = answer.read_text(encoding="utf-8-sig")
                if dispatch and fingerprint(original_prompt, dependencies, input_paths, dev_snapshot) != key:
                    raise ValueError("A reference changed during drafting. Recheck the inputs.")
                fault = validation_error = None
                failure_class = "invalid_brief"
                try:
                    data = json.loads(unwrap_json(response_text) if dispatch else response_text)
                    if dispatch and revision:
                        data = checkpoint.merge(data)
                    drafted = validate(data, revision)
                except json.JSONDecodeError as error:
                    validation_error = f"Invalid JSON at line {error.lineno}, column {error.colno}. {error.msg}"
                    if dispatch:
                        failure_class = "invalid_format"
                except ValueError as error:
                    validation_error = str(error)
                    if isinstance(error, InvalidAssignment):
                        fault = error
                if validation_error:
                    if call:
                        call.validate("failed", failure_class)
                    if dispatch:
                        if revision:
                            return stopped("Correction rejected. " + validation_error)
                        checkpoint.problem = CREDENTIAL.sub("[redacted]", validation_error)[:1500]
                        if fault:
                            texts = [p["text"] if isinstance(p, dict) else p for p in data["prompts"]]
                            prompt = checkpoint.correction(data, fault, texts)
                            if prompt:
                                continue
                        return stopped("No safe independent correction is available.")
                    if revision == 0:
                        prompt = (original_prompt + "\n\nCorrect this validation problem: " + validation_error
                                  + "\nReturn the complete valid JSON response again, preserving the requested work. "
                                  "For multiple prompts, put each phase object beside the text in its prompt entry. "
                                  + ("Keep the first prompt exclusion and put that work in a later prompt. " if requires_later_prompt else
                                     "If you cannot give one matching phase record per prompt, use a single ordered prompt with build steps before dependent checks. ")
                                  + "Keep any image assignments valid "
                                  "for the new prompt count. "
                                  "Excerpt from the previous response:\n" + clipped(response_text, 4000))
                        continue
                    return None, replace(result, tool_failure="Codex draft validation failed. " + validation_error)
                if call:
                    call.validate("passed")
                return drafted, result
    except (KeyError, OSError, TypeError, ValueError, RecursionError) as error:
        if call and not isinstance(error, DispatchBlocked):
            failure = "missing_result" if isinstance(error, FileNotFoundError) else "invalid_brief"
            call.validate("failed", "unavailable_evidence" if dispatch else failure)
        if dispatch:
            return stopped(str(error) if isinstance(error, ValueError) else "Draft or reference could not be read.")
        return None, result


def render_references(app, task_id, plans):
    paths = []
    if not isinstance(plans, list):
        return paths
    for index, plan in enumerate(plans[:3], start=1):
        try:
            blocks = plan["blocks"]
            if not isinstance(blocks, list) or not 1 <= len(blocks) <= 220:
                continue
            voxels = {}
            for x, y, z, color in blocks:
                if (any(type(value) is not int for value in (x, y, z)) or not (-4 <= x <= 4 and -4 <= y <= 4
                    and 0 <= z <= 10) or not isinstance(color, str) or not re.fullmatch(r"[0-9a-fA-F]{6}", color)):
                    raise ValueError
                voxels[x, y, z] = tuple(bytes.fromhex(color))
            path = Path(app).resolve() / ".astral" / "references" / task_id / f"savi-concept-{index}.png"
            write_voxel_reference(path, voxels)
        except (KeyError, OSError, TypeError, ValueError):
            continue
        paths.append(str(path))
    return paths


def lock_in_choice(request, _context, balance, proposed=None):
    request = request.replace("’", "'")
    if balance is not None and balance.remaining == 0:
        return False, f"@{balance.account} last reported 0 Lock-ins remaining. Prepared regular prompts."
    decline = NO_LOCK_INS.search(request) or re.search(
        r"\b(?:without|no)\s+(?:(?:a|any)\s+)?lock[ -]?ins?\b"
        r"|\b(?:don't|dont|do not|never|avoid|skip)\s+(?:(?:use|using|a|any)\s+){0,2}lock[ -]?ins?\b",
        request, re.I,
    )
    if decline:
        return False, "Using regular prompts as requested."
    explicit = bool(re.search(
        r"\b(?:use|start|activate|prepare|make|needs? to be|should be|want|need|would like)"
        r"(?:\s+\w+){0,5}\s+lock[ -]?in\b", request, re.I,
    ))
    detail = proposed.get("reason") if isinstance(proposed, dict) and proposed.get("recommended") is True else None
    small = re.search(r"\b(?:small|minor|simple|single|decorative)\b", request, re.I) and focused_brief(request)
    substantial = bool(SUBSTANTIAL_BUILD.search(request)) or (bool(detail) and not small)
    if not explicit and not substantial:
        return False, "A regular Savi prompt fits this focused change."
    if balance is None:
        return False, "Lock-in balance is unknown. Prepared regular prompts. Check the remaining count in Spawn."
    if not balance.fresh:
        return False, (f"@{balance.account} last reported {balance.remaining} Lock-ins on {balance.checked_at[:10]}. "
                       "That report is older than seven days or undated. Prepared regular prompts.")
    report = f"@{balance.account} reported {balance.remaining} remaining on {balance.checked_at[:10]}."
    if explicit:
        return True, f"Lock-in requested for prompt 1. {report} Confirm availability and activate in Savi."
    reason = (CREDENTIAL.sub("[redacted]", detail[:500]) if isinstance(detail, str)
              else "The build covers a substantial construction milestone.")
    return True, f"Lock-in recommended for prompt 1. {reason} {report} Confirm availability and activate in Savi."


def clean_savi_prompt(prompt):
    prompt = re.sub(r"(?im)^(\s*/lock-in\s+)?Target world: @[^\s]+\s*", r"\1", prompt)
    return re.sub(r"(?im)\n*^(?:Attach [^\n]+ with prompt \d+\.[^\n]*|"
                  r"Image references to attach in chat:[^\n]*)", "", prompt).strip()


def transfer_text(app, prompt, world, feedback, handoff, index, total):
    """Apply live Lock-in limits and the versioned return request only at transfer."""
    from dataclasses import replace
    from .savi_repairs import pending_repair
    from .savi_returns import render

    repair = pending_repair(handoff)
    if repair:
        return render(replace(handoff, return_id=repair["id"]), repair["text"], 0, 1)
    return render(handoff, available_prompt(app, prompt, world, feedback), index, total)


def available_prompt(app, prompt, target=None, feedback=None):
    world = WORLD.search(target or prompt)
    prompt = clean_savi_prompt(prompt)
    if FRESH_REFERENCES.search(feedback or ""):
        prompt = re.sub(r"(?i)\bthe attached (?:current.game )?screenshots and "
                        r"((?:[1-3]|one|two|three) new references)\b", r"the \1", prompt)
    if re.search(r"^\s*/lock-in\b", prompt, re.I | re.M):
        balance = lock_in_balance(app, world[0][1:].split("/", 1)[0]) if world else None
        if not balance or not balance.remaining or not balance.fresh:
            return re.sub(r"^[ \t]*(?:/lock-in\b\s*)+", "", prompt, flags=re.I | re.M)
    return prompt


def keep_prior_savi_concepts(feedback):
    return bool(feedback and not FRESH_REFERENCES.search(feedback) and re.search(
        r"\b(?:keep|retain|reuse|like|liked)(?:\s+[\w-]+){0,4}\s+"
        r"(?:icons?|concepts?|references?|images?)\b", feedback, re.I
    ))


def handoff_image_paths(attempt):
    try:
        references = json.loads(attempt["savi_references"] or "[]")
        assignments = json.loads(attempt["savi_attachments"] or "[]")
    except (ValueError, TypeError, RecursionError):
        return ()
    if not isinstance(references, list) or not isinstance(assignments, list):
        return ()
    paths = tuple(path for path in references if isinstance(path, str) and path and "\0" not in path
                  and image_prompt_numbers(attempt["savi_attachments"], path) != [])
    # Current records explicitly store the final set with each image's purpose.
    if not attempt["user_feedback"] or any(isinstance(item, dict) and item.get("purpose") for item in assignments):
        return paths
    task_id = attempt["task_id"]
    generated = tuple(path for path in paths if (
        Path(path).parent.name == task_id or
        (Path(path).parent.name.startswith("attempt-") and Path(path).parent.parent.name == task_id)
    ))
    current = tuple(path for path in generated if Path(path).parent.name == f"attempt-{attempt['number']}")
    if current and not keep_prior_savi_concepts(attempt["user_feedback"]):
        return current
    return generated


@guarded_work
def record_handoff(app, project, request, reason, connection_context, notify, *, images=(), writer=None,
                   references=(), task_id=None, documents="", conversation="", on_started=None, selection=None,
                   work_route=None, preparation_attempt=None, continuation_attempt=None, user_feedback=None,
                   inherit_image_assignments=False, original_request=None, use_project_memory=True,
                   configuration=None):
    _, models, behavior = configuration or load_configuration(app)
    request = CREDENTIAL.sub("[redacted]", request.replace("\\_", "_"))
    user_feedback = CREDENTIAL.sub("[redacted]", user_feedback) if user_feedback else None
    worlds = (set(WORLD.findall(request)) or set(WORLD.findall(connection_context or ""))
              or ({selected} if project is None and (selected := active_world(app)) else set())
              or (saved_worlds() if project is None else set()))
    if project and Path(project).exists() and Path(project).resolve().is_relative_to(Path(app).resolve() / ".astral/worlds"):
        linked = dev_world(app, project)
        if not linked or (worlds and {w.lower() for w in worlds} != {linked}):
            raise ValueError("The selected checkout does not match the Savi handoff world.")
        worlds = {linked}
    target = next(iter(worlds)) if len(worlds) == 1 else "Confirm the target world in Spawn."
    if WORLD.fullmatch(target):
        target = target.lower()
    images = tuple(dict.fromkeys(str(Path(image).resolve()) for image in images if not CREDENTIAL.search(str(image))))
    existing_id = task_id
    task_id = task_id or uuid4().hex
    world = target if WORLD.fullmatch(target) else None
    creator = world[1:].split("/", 1)[0] if world else None
    latest_message = (user_feedback or original_request or request).replace("’", "'")
    report_zero = bool(creator and (not existing_id or continuation_attempt is not None)
                       and NO_LOCK_INS.search(latest_message))
    balance = (LockInBalance(creator, 0, utc_now(), "Creator report in task") if report_zero
               else lock_in_balance(app, creator) if creator else None)
    construction_request = CREDENTIAL.sub("[redacted]", work_route.savi_scope) if work_route and work_route.savi_scope else request
    scope, image_requested = build_scope(construction_request)
    # A manual replay already carries the original context, including an empty one.
    # Recalling this failure as new evidence would invalidate its own checkpoint.
    replaying = behavior.adaptive_execution and existing_id and selection is not None
    if use_project_memory and (project or world) and not replaying:
        from .recall import HEADER, select_evidence
        if HEADER not in conversation:
            _, _, memory = select_evidence(app, project, world, construction_request,
                                           follow_up=False, reuse_reference=False)
            conversation = conversation + memory
    from .runner import run_codex
    from .codex_catalog import available_models
    from .effort import allowance_remaining, configured_effort, effort_reason
    from .quota import current_quota
    catalog = available_models() if writer is run_codex else ()
    quota = current_quota() if writer is run_codex else None
    complex_brief = bool(SUBSTANTIAL_BUILD.search(scope))
    budget = ExecutionBudget.for_scope("Savi handoff", request, quota,
                                       files=3 if complex_brief else 0, risk=bool(user_feedback or images),
                                       conserve=behavior.conserve_usage, adaptive=behavior.adaptive_execution)
    pin = selection.model_id if selection else (
        models[0] if behavior.adaptive_options.model_selection == "configured" else None)
    if selection is None:
        model = models[0] if writer else None
        if writer is run_codex and not model:
            from .models import pick_model
            model = pick_model(catalog, "focused" if focused_brief(request) or budget.limited else "standard")
        selection = ModelSelection(model, reason + (" Focused Savi brief drafting." if writer and focused_brief(request)
                                                    else " Savi brief drafting." if writer else ""))
    else:
        model = selection.model_id
    effort = None
    quota_blocked = budget.exhausted
    if writer is run_codex and not quota_blocked and not budget.adaptive:
        desired = ("low" if focused_brief(request) and not (user_feedback or complex_brief)
                   else budget.desired_effort("Savi handoff"))
        effort = configured_effort(model, desired, quota, behavior)
        selection = ModelSelection(model, selection.reason + effort_reason(effort, preference=behavior.effort)
                                   + budget.allowance_reason)
    if work_route and not preparation_attempt:
        from .workers import Resources
        resources = Resources(allowance=allowance_remaining(quota),
                              lock_ins=balance.remaining if balance and (balance.fresh or not balance.remaining) else None)
        work_route = replace(work_route, evidence=tuple(dict.fromkeys([*work_route.evidence, *resources.describe()])))
    documents = unique_documents(documents or reference_context(references))
    prior_assignments = []
    previous_draft = None
    recovery = False
    baseline = brief_baseline(app, project, world)
    with closing(connect(app, create=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if existing_id:
            latest = db.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1", (task_id,)).fetchone()
            recoverable = latest is not None and latest["objective_stage"] == "Inspect" and latest["outcome"] == "blocked" and not latest["diff"]
            prepared = (latest is not None and preparation_attempt == latest["number"]
                        and latest["outcome"] in ("preparation_complete", "success", "needs_review") and work_route is not None
                        and work_route.mode in ("mixed", "savi"))
            redirected = (latest is not None and continuation_attempt == latest["number"]
                          and latest["outcome"] in ("needs_review", "needs_clarification", "answered", "success")
                          and bool(user_feedback) and work_route is not None and work_route.mode == "savi")
            if latest and latest["objective_stage"] != "Savi handoff" and inherit_image_assignments and user_feedback:
                plan = read_plan(db, task_id)
                redirected = redirected or bool(plan and plan.current and plan.current.kind == "build")
            if latest is None or (latest["objective_stage"] != "Savi handoff" and not recoverable and not prepared and not redirected):
                raise ValueError("The saved Savi brief could not be resumed.")
            if latest["outcome"] == "running":
                raise ValueError("Another attempt for this task is already running.")
            if continuation_attempt is not None and latest["number"] != continuation_attempt:
                raise ValueError("This task has a newer attempt. Refresh it before revising.")
            number = latest["number"] + 1
            recovery = latest["outcome"] in ("blocked", "brief_failed")
            if inherit_image_assignments:
                previous = db.execute("""SELECT number,final_answer,savi_attachments FROM attempts WHERE task_id=?
                     AND objective_stage='Savi handoff' AND outcome='handoff_recommended' ORDER BY number DESC LIMIT 1""",
                                      (task_id,)).fetchone()
                if previous:
                    prior_plan = read_plan(db, task_id)
                    prior_handoff = next((phase.handoff for phase in reversed(prior_plan.phases)
                                          if phase.handoff and phase.handoff.attempt == previous["number"]), None) if prior_plan else None
                    previous_draft = {"prompts": previous["final_answer"].split(PROMPT_SEPARATOR),
                                      "dependencies": prior_handoff.prompts if prior_handoff else []}
                try:
                    saved = json.loads(previous["savi_attachments"] or "[]") if previous else []
                    prior_assignments = [item for item in saved if isinstance(item, dict) and item.get("path") in images]
                    validate_assignments({"input_images": [dict(item, image_index=index)
                                                          for index, item in enumerate(prior_assignments, 1)]},
                                         len(previous_draft["prompts"]) if previous_draft else 0, len(prior_assignments))
                except (ValueError, TypeError, RecursionError):
                    prior_assignments = []
        else:
            number = 1
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                       (task_id, str(Path(project or app).resolve()),
                        CREDENTIAL.sub("[redacted]", original_request) if original_request else request))
        start_attempt(db, task_id, number, selection)
        db.execute("UPDATE attempts SET model_calls=0,prompt_chars=0 WHERE task_id=? AND number=?", (task_id, number))
        if work_route is not None:
            db.execute("UPDATE attempts SET work_route=? WHERE task_id=? AND number=?",
                       (work_route.saved(), task_id, number))
        if user_feedback:
            db.execute("UPDATE attempts SET user_feedback=? WHERE task_id=? AND number=?",
                       (user_feedback, task_id, number))
        db.execute("""UPDATE attempts SET objective_stage='Savi handoff', model_provider=?,
                      reference_context=?, request_text=?, conversation_context=?, savi_world=?
                      WHERE task_id=? AND number=?""",
                   ("Codex" if writer else None, documents or None, request, conversation or None,
                    world, task_id, number))
        # Keep the attempt's creator message separate from the effective plan scope.
        revision = user_feedback or (request if continuation_attempt else None)
        if replaying and recovery and revision == latest["user_feedback"]:
            revision = None
        plan = begin_phase(db, task_id, number, work_route, feedback=revision, prepared=bool(preparation_attempt))

    from .savi_returns import integration_context
    conversation = integration_context(plan) + conversation
    if report_zero:
        save_lock_in_balance(app, creator, 0, source=balance.source)

    call_context = CallContext(Path(app), task_id, number, plan.current.phase_id, budget.tier)
    dispatch = (Dispatch(behavior, budget, "Savi handoff", construction_request, pin,
                         mission=plan.mission, read_quota=current_quota if writer is run_codex else None,
                         desired_effort="low" if focused_brief(request) and not (user_feedback or complex_brief) else None)
                if budget.adaptive else None)

    def reserve(prompt, retry=False):
        with closing(connect(app)) as ledger:
            return reserve_call(ledger, task_id, number, plan.current.phase_id, "Savi handoff", budget, prompt,
                                retry=retry, mission=plan.mission)
    if on_started:
        on_started(task_id)
    artifact_id = task_id if number == 1 else f"{task_id}/attempt-{number}"
    reference_root = Path(app).resolve() / ".astral" / "references" / task_id
    generated_inputs = {Path(path).resolve() for path in images if Path(path).resolve().is_relative_to(reference_root)}
    visual_inputs = tuple(Path(path).resolve() for path in images
                          if Path(path).is_file() and Path(path).resolve() not in generated_inputs)
    fresh_references = bool(FRESH_REFERENCES.search(user_feedback or ""))
    refresh_visuals = fresh_references or bool(generated_inputs and VISUAL_REPLACEMENT.search(user_feedback or ""))
    keep_prior_concept = keep_prior_savi_concepts(user_feedback)
    drafted = result = None
    dev_snapshot = None
    ref = _baseline(app, target, connection_context, writer is run_codex) if not quota_blocked else None
    draft_images = tuple(path for path in images if Path(path).is_file())
    if writer and dispatch and len(draft_images) != len(images):
        result = ProcessResult(1, tool_failure="A reference is missing. Reattach it before resuming.")
    elif writer and not quota_blocked:
        notify("Drafting the Savi brief and any visual references…")
        if ref and ref.revision:
            dev_snapshot = inspect_dev_checkout(app, target, ref)
        elif not world:
            dev_snapshot = local_snapshot(project, baseline)
        drafted, result = draft_handoff(writer, Path(app).resolve(), construction_request, target, draft_images, balance, model,
                                        documents, conversation, plan.direct_scope,
                                        prior_assignments, feedback=user_feedback, dev_snapshot=dev_snapshot,
                                        enforce_phases=writer is run_codex or bool(dispatch),
                                        effort=effort, refresh_visuals=refresh_visuals, generated_inputs=generated_inputs,
                                        before_call=None if dispatch else reserve, previous_draft=previous_draft,
                                        recover_first=budget.tight, dispatch=dispatch,
                                        dependencies=(baseline, asdict(ref) if ref else None, plan.current.phase_id,
                                                      documents, conversation, user_feedback, previous_draft),
                                        call_context=call_context, quota=quota, recovery=recovery,
                                        plan_context=construction_context(plan),
                                        required_checks=[check for phase in plan.phases
                                                         if phase.kind == "playtest" and phase.status == "pending"
                                                         for check in phase.checks if not INTERNAL_WORK.search(check)])
    elif quota_blocked:
        message = "Codex reports that ordinary subscription usage is unavailable."
        if dispatch and recovery and "Original failure —" in (latest["diagnostic"] or ""):
            original = latest["diagnostic"].partition("Original failure —")[2].splitlines()[0].strip()
            message = BriefRecovery(call_context, "", problem=original).stopped(message)
        result = ProcessResult(1, tool_failure=message)
    reference_note = ""
    concepts = []
    reused_concepts = 0
    image_details = []
    bindings = []
    prior_by_path = {Path(item["path"]): item for item in prior_assignments}
    reuse_by_key = {item["visual_key"]: item["path"] for item in prior_assignments
                    if isinstance(item.get("visual_key"), str) and Path(item["path"]).is_file()}
    if drafted:
        for image_plan in drafted[4] or []:
            path = draft_images[image_plan["image_index"] - 1]
            if not refresh_visuals or (keep_prior_concept and Path(path).resolve() in generated_inputs):
                binding = assignment(path, image_plan)
                if key := prior_by_path.get(Path(path), {}).get("visual_key"):
                    binding["visual_key"] = key
                bindings.append(binding)
        if not refresh_visuals and drafted[4] is None and previous_draft:
            old = [clean_savi_prompt(prompt.removeprefix("/lock-in ")) for prompt in previous_draft["prompts"]]
            new = drafted[0]
            remap = {index: new.index(text) + 1 for index, text in enumerate(old, 1) if new.count(text) == 1}
            if len(old) == len(new) == 1:
                remap = {1: 1}
            for item in prior_assignments:
                numbers = [remap[number] for number in item["prompt_numbers"] if number in remap]
                if numbers and item["path"] in draft_images:
                    bindings.append(dict(item, prompt_numbers=sorted(set(numbers))))
    image_prompts = drafted[1] if drafted else None
    if isinstance(image_prompts, list):
        for index, fields in enumerate(image_prompts[:3], start=1):
            draft = fields.get("prompt")
            if not isinstance(draft, str) or not draft.strip() or len(draft) > 4000:
                continue
            composition = [CREDENTIAL.sub("[redacted]", value.strip()) if isinstance(value, str) else ""
                           for value in (fields.get("viewpoint"), fields.get("orientation"))]
            filename = f"savi-revised-{number}-{index}.png" if refresh_visuals else f"savi-reference-{index}.png"
            path = Path(app).resolve() / ".astral" / "references" / artifact_id / filename
            prompt = reference_prompt(CREDENTIAL.sub("[redacted]", draft), construction_request, *composition,
                                      correction=user_feedback or "")
            if refresh_visuals:
                prompt += "\n\nCreator's visual correction:\n" + CREDENTIAL.sub("[redacted]", user_feedback)
            visual_key = sha256(" ".join(prompt.casefold().split()).encode()).hexdigest()
            if not fresh_references and (existing_path := reuse_by_key.get(visual_key)):
                if not any(item["path"] == existing_path for item in bindings):
                    bindings.append(dict(assignment(existing_path, fields), visual_key=visual_key))
                reused_concepts += 1
                continue
            notify(f"Generating Savi reference {index} through signed-in Codex…")
            options = {"images": visual_inputs} if visual_inputs else {}
            options["call_context"] = call_context
            if dispatch:
                options["dispatch"] = replace(dispatch, pin=None, read_quota=current_quota, desired_effort="low")
                options["behavior"] = behavior
            elif writer is run_codex:
                options["before_call"] = reserve
                options["behavior"] = behavior
            generated = generate_reference(path, prompt, **options)
            if isinstance(generated, ImageResult):
                image_details.append({"file": path.name, "prompt_numbers": fields["prompt_numbers"],
                                      "purpose": fields["purpose"], **asdict(generated)})
            if generated:
                concepts.append(str(path))
                bindings.append(dict(assignment(path, fields), visual_key=visual_key))
    if concepts:
        images += tuple(concepts)
        reference_note = f"Saved {len(concepts)} generated reference image(s)."
    elif drafted and re.search(r"\bvoxel\b", scope, re.I) and (voxels := render_references(app, artifact_id, drafted[2])):
        images += tuple(voxels)
        for index, image_plan in enumerate(drafted[2], start=1):
            path = Path(app).resolve() / ".astral" / "references" / artifact_id / f"savi-concept-{index}.png"
            if str(path) in voxels:
                bindings.append(assignment(path, image_plan))
        reference_note = f"Saved {len(voxels)} local voxel concept image(s)."
    elif image_requested and voxel_flower(scope) and writer is None:
        path = Path(app).resolve() / ".astral" / "references" / artifact_id / "voxel-flower.png"
        try:
            write_flower_reference(path)
        except OSError:
            reference_note = "Could not save the generated voxel reference image."
        else:
            images += (str(path),)
            bindings.append(assignment(path, {"prompt_numbers": [1], "purpose": "guide the voxel flower's silhouette and palette."}))
            reference_note = "Generated voxel-flower.png as a concept reference."
    elif (image_requested or image_prompts) and not bindings:
        reference_note = "No reference image was returned by signed-in Codex."
    failures = [item["diagnostic"] for item in image_details if not item["success"]]
    if failures:
        reference_note += " " + " ".join(dict.fromkeys(failures))
    if drafted:
        prompts = [clean_savi_prompt(item) for item in drafted[0]]
        advice = "Review the prepared prompts before pasting them into Savi."
    elif not writer:
        local_request = SOURCE_DEPENDENCY.sub("the design requirements below", SOURCE_FILE.sub(
            "the design requirements", construction_request.replace(PROMPT_SEPARATOR, "\n\n")))
        prompts = make_prompts(local_request, images)
        advice = "Prepared from the construction request and supplied requirements."
        notes = design_notes(documents)
        if notes:
            prompts = (prompts[0] + "\n\nDesign requirements\n" +
                       SOURCE_DEPENDENCY.sub("the design requirements", notes), *prompts[1:])
        for path in images:
            if not any(binding["path"] == str(path) for binding in bindings):
                bindings.append(assignment(path, {"prompt_numbers": [1],
                                                  "purpose": "Guide the requested visual changes."}))
    else:
        prompts, advice = (), ""
    lock_scope = user_feedback if user_feedback and re.search(r"\block[ -]?ins?\b", user_feedback, re.I) else construction_request
    # Drafts and image generation can run while the creator updates the balance.
    balance = lock_in_balance(app, creator) if creator else None
    use_lock_in, lock_reason = lock_in_choice(lock_scope, "", balance, drafted[3] if drafted else None)
    prompts = [] if user_feedback and not writer else list(prompts)
    if not writer and any(INTERNAL_WORK.search(prompt) or SOURCE_DEPENDENCY.search(prompt) for prompt in prompts):
        prompts = []
    if use_lock_in and prompts:
        prompts[0] = "/lock-in " + prompts[0]
    brief = PROMPT_SEPARATOR.join(prompts)
    state_note = (f"Drafting used {'the matching Spawn dev checkout' if world else 'the clean local checkout'} "
                  f"at {dev_snapshot[1][:12]}." if dev_snapshot else
                  f"Spawn dev baseline {ref.revision[:12]} recorded without a matching checkout." if ref and ref.revision
                  else "Current Spawn dev state was not confirmed. Use manual verification.")
    diagnostic = " ".join(filter(None, (reason, state_note, advice, lock_reason, reference_note,
                         "Ready to copy. Delivery is unconfirmed; Savi's result has not been verified.")))
    outcome = "handoff_recommended"
    if not prompts or (writer and not drafted):
        outcome = "brief_failed"
        failure = "The model returned an invalid brief or no readable result."
        if not writer:
            failure = "The request needs a Savi drafting model to turn this scope into executable construction instructions."
        elif result is None:
            failure = "The Codex drafting process could not be started or its result could not be read."
        elif dispatch and result.tool_failure:
            failure = result.tool_failure
        elif result.timed_out:
            failure = "Codex timed out while drafting the brief."
        elif result.tool_failure:
            failure = result.tool_failure
        elif result.model_rejected:
            failure = "Codex rejected the selected drafting model."
        elif result.exit_code:
            failure = f"Codex exited with code {result.exit_code} while drafting."
        diagnostic = "Savi brief generation failed. " + failure
        brief = diagnostic
    elif refresh_visuals and isinstance(image_prompts, list) and len(concepts) + reused_concepts != len(image_prompts):
        outcome = "brief_failed"
        diagnostic = "Savi visual revision failed. " + reference_note
        brief = diagnostic
    elif generated_inputs:
        attached = {Path(binding["path"]).resolve() for binding in bindings}
        images = tuple(path for path in images if Path(path).resolve() not in generated_inputs - attached)
    with closing(connect(app, create=True)) as db, db:
        db.execute("""UPDATE attempts SET objective_stage='Savi handoff', finished_at=?,
                   outcome=?, final_answer=?, diagnostic=?, verification='not run',
                   savi_world=?, savi_references=?, actual_model=?, token_usage=?, exit_code=?, image_details=?,
                   savi_attachments=?
                   WHERE task_id=? AND number=?""",
                   (utc_now(), outcome, brief, diagnostic, target if WORLD.fullmatch(target) else None,
                    json.dumps(images), result.actual_model if result else None,
                    json.dumps(result.usage) if result and result.usage else None,
                    result.exit_code if result else None, json.dumps(image_details) if image_details else None,
                    json.dumps(bindings), task_id, number))
        handoff = Handoff(number, target if WORLD.fullmatch(target) else None,
                          ref.provider if ref else None, ref.handle if ref else None, ref.revision if ref else None,
                          drafted[5] if drafted else _assignments(None, len(prompts)), [],
                          state_revision=dev_snapshot[1] if dev_snapshot else None)
        finish_brief(db, task_id, number, outcome, handoff, baseline)
        if dispatch:
            db.execute("DELETE FROM brief_checkpoints WHERE task_id=? AND (attempt<>? OR ?<>'brief_failed')",
                       (task_id, number, outcome))
    if outcome == "brief_failed":
        from .presentation import task_result
        notify(task_result({"outcome": outcome, "objective_stage": "Savi handoff", "final_answer": brief,
                            "diagnostic": diagnostic, "diff": None, "request_text": request,
                            "savi_references": json.dumps(images)}))
        return task_id
    from .presentation import task_result
    notify(task_result({"outcome": outcome, "objective_stage": "Savi handoff", "final_answer": brief,
                        "diagnostic": diagnostic, "diff": None, "request_text": request,
                        "savi_references": json.dumps(images)}))
    return task_id
