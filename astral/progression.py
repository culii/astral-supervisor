"""Local decisions about a saved objective. No model, Git or Spawn calls."""

import json
import re

from .presentation import DEV_CONFIRMATION, DEV_FIRST, spawn_result
from .spawn import CREDENTIAL


class Information(str):
    """Display inline without announcing a completed run."""


READ_PLAN = re.compile(
    r"(?:please )?(?:(?:can|could|would) you )?(?:(?:show|read|display|summarize|tell) (?:me )?|"
    r"what(?:'s| is) )?(?:the |my |our )?(?:saved |current |task ){0,3}(?:plan|objective plan)[?.! ]*", re.I)


def saved_plan(history):
    plan = history.plan
    if not plan:
        return Information("There is no saved phase plan for this task.\n" + saved_status(history))
    names = {phase.phase_id: index for index, phase in enumerate(plan.phases, 1)}
    lines = [f"Saved plan · version {plan.version}", plan.effective_objective]
    for phase in plan.phases:
        dependencies = ", ".join(str(names[dep]) for dep in phase.dependencies if dep in names)
        lines.append(f"{names[phase.phase_id]}. {phase.deliverable} · {phase.status.replace('_', ' ')}"
                     + (f" · depends on {dependencies}" if dependencies else ""))
    if plan.outstanding_checks:
        lines.append("Outstanding checks")
        lines.extend(f"- {check}" for check in plan.outstanding_checks)
    return Information(CREDENTIAL.sub("[redacted]", "\n".join([*lines, plan.next_action[1]])))


ALL_CHECKS_PASSED = re.compile(
    r"(?:(?:it['’]?s|it is|we['’]?re)\s+)?all good(?:[,!. ]+continue)?[.! ]*"
    r"|(?:all (?:the )?checks|everything) (?:passed|passes|is good)[.! ]*", re.I)


APPROVAL = re.compile(
    r"(?:(?:yes|ok(?:ay)?|sounds good|looks good)[, ]+)?(?:please )?"
    r"(?:apply(?: that)?(?: fix)?(?: sounds good)?|go ahead|"
    r"(?:continue|proceed|resume|carry on|keep going)(?: (?:with )?(?:the )?(?:workflow|next step))?|"
    r"looks good|sounds good|approved|yes|ok(?:ay)?)(?: please)?[.! ]*", re.I)
STOP = re.compile(r"(?:please )?(?:pause|stop|hold off|wait|cancel|do not proceed|don't continue)"
                  r"(?: (?:the task|this|for now|here|now|working))?[.! ]*", re.I)
STATUS = re.compile(
    r"(?:^|[,.!?]\s*|\n)(?:please )?(?:(?:can|could|would) you )?(?:(?:tell|show|give) me )?"
    r"(?:what(?:'s| is)? (?:next|left|remaining|pending|(?:the )?(?:current )?status|the progress|the next step|"
    r"happened|changed|did you (?:do|change|find)|(?:should|do|can) (?:i|we|you) do)|now what|next steps?|"
    r"what now|why (?:did (?:it|you) stop|is (?:it|this) blocked)|"
    r"how(?:'s| is) (?:it|that|the (?:work|task|project)) (?:going|progressing)|where (?:do we|does it) stand|"
    r"how (?:did (?:it|that|the .+?) go|is (?:it|that) going|far|are (?:we|you) doing)|"
    r"where (?:are we|did you stop)|(?:a |an |any |task |current )?(?:status|updates?|progress)(?: report)?|"
    r"anything (?:else|left|next)|(?:can|should|may) (?:i|we) (?:play(?:test)?|test|try|publish)|"
    r"(?:did|has|have|was|is|are) .{0,70}?(?:dev|deploy\w*|push\w*|pass\w*|work\w*|"
    r"finish\w*|done|ready|complete\w*|succeed\w*|fail\w*|blocked|tested)|ready|on dev|safe to playtest)\b", re.I)
DELIVERY = re.compile(
    r"\b(?:savi|handoff)\b.{0,70}\b(?:finished|done|built|complete[d]?|applied|pushed)\b"
    r"|\b(?:ran|completed|applied)\b.{0,45}\b(?:savi|handoff)\b", re.I)
HANDOFF_ACTION = re.compile(r"(savi (?:has )?started|(?:i )?sent (?:the )?(?:savi )?handoff|"
                            r"check dev(?: again)?|pause monitoring|resume monitoring)[.! ]*", re.I)
IMPLEMENT = re.compile(r"\b(?:implement|apply|edit|fix|change|add|build|update|animate|integrate|modify|replace|adjust|wire|refactor)\b", re.I)

# Deliberately narrow. A question naming a choice, larger scope or permission
# boundary is never answered on the creator's behalf.
ROUTINE = re.compile(
    r"(?:(?:(?:should|can|may|shall) (?:i|we)|(?:do you want|would you like) me to) "
    r"(?:go ahead(?: and)? )?(?:(?:proceed|continue)(?: with)?|apply|implement|make)|do you approve)"
    r"(?: (?:the|this|that|these|those))?(?: (?:proposed|planned|requested|above|same|bounded))?"
    r"(?: (?:fix|implementation|changes?|edits?|patch|plan|approach))?(?: now)?\s*\?", re.I)


def status_question(text):
    text = text.lower().replace("’", "'").strip()
    return bool(STATUS.search(text) and not re.search(
        r"(?:^|[.!?,]\s*|\bthen |\band )(?:please )?(?:(?:can|could|would) you )?"
        r"(?:fix|add|build|implement|change|edit|replace|update|remove|create|apply|deploy|push)\b", text))


def delivery_report(text):
    return bool(DELIVERY.search(text) and not text.rstrip().endswith("?") and not re.search(
        r"\b(?:not|never|hasn't|didn't|hasn’t|didn’t|incomplete|failed|if|when|once)\b", text, re.I))


def report(row):
    try:
        data = json.loads(row["final_answer"] or "null")
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def coordinated(data, *, production=False):
    files, work = data.get("affected_files"), data.get("remaining_work")
    if not (isinstance(files, list) and 2 <= len(files) <= 4 and isinstance(work, list)):
        return False
    if production and data.get("action"):
        # An investigation can name files and describe a possible fix without authorising edits.
        return data["action"] == "coordinate" and any(isinstance(item, str) and item.strip() for item in work)
    return any(isinstance(item, str) and IMPLEMENT.search(item) for item in work)


def reusable_inspection(row):
    if row["objective_stage"] != "Inspect" or row["outcome"] not in (
            "needs_review", "needs_clarification", "stage_complete") or row["diff"]:
        return False
    data = report(row)
    if any(data.get(flag) for flag in ("scope_expansion", "out_of_scope", "requires_decision", "blocked", "blocker")):
        return False
    question = data.get("clarification_question")
    if question and (not isinstance(question, str) or not ROUTINE.fullmatch(question.strip())):
        return False
    return bool(data.get("edit_plan") or coordinated(data))


def replay_barrier(history):
    """Keep manual retries separate from approvals and unsafe replays."""
    plan = history.plan
    if not plan:
        return
    if plan.hold:
        return "This task is paused. Use Resume task in feedback to release the pause."
    phase = plan.current
    if phase and phase.kind == "deploy":
        return "Reconcile the saved local diff and Spawn dev revision before any further work. Do not repeat the edit."
    if phase and any(e.kind == "interrupted" for e in phase.evidence):
        return "Interrupted operation. Reconcile the working tree, dev and external effects before giving new instructions."
    if phase and phase.handoff and phase.handoff.baseline and phase.handoff.started is not None:
        return "Use Check dev again or Revise handoff in Your feedback."
    if (phase and phase.status == "ready" and history.attempts[-1]["diff"] and phase.kind != "brief"
            and not (plan.mission and phase.kind == "work" and not phase.attempts)):
        return "An edit was saved before review. Check the preserved diff before giving new instructions."
    if phase and phase.worker == "creator":
        return "Report the outstanding checks or describe a correction in feedback."
    if not phase and any(p.kind in ("deploy", "integrate") or any(
            e.kind == "local_checks" for e in p.evidence) for p in plan.phases):
        return "The edit is complete. Describe a new change in feedback."
    if phase and phase.status in ("failed", "blocked", "awaiting_creator_input"):
        if any(e.kind == "planning_recovery" for e in phase.evidence) and not plan.retry_production_inspection:
            return "The planning retry was used. Provide a missing detail or a revised request in feedback."
        if any(e.kind == "decision" for e in phase.evidence):
            return "Answer the saved question in feedback before re-attempting."
        failures = [e for e in phase.evidence if e.kind in ("review_required", "draft_failed")]
        if len(failures) >= 2:
            return "The same blocker persisted after a retry. Resolve it and describe what changed in feedback."


def continuation_notice(history, feedback):
    """Return an inline result when this reply cannot advance the current phase."""
    if READ_PLAN.fullmatch(feedback):
        return saved_plan(history)
    if status_question(feedback):
        return saved_status(history)
    plan = history.plan
    phase = plan.current if plan else None
    barrier = replay_barrier(history)
    if (plan and plan.hold) or (phase and (phase.kind == "deploy" or any(
            e.kind == "interrupted" for e in phase.evidence))):
        return Information(barrier)
    if phase and phase.kind == "build" and DELIVERY.search(feedback) and not delivery_report(feedback):
        return saved_status(history)
    if APPROVAL.fullmatch(feedback):
        if plan and (not phase or plan.route == "read_only" or phase.status != "ready"):
            return saved_status(history)
        if barrier:
            return Information(barrier)
        if not (phase and phase.kind == "brief") and not reusable_inspection(history.attempts[-1]):
            return saved_status(history)


def saved_status(history):
    """Summarise evidence without upgrading a baseline or creator report to a result."""
    latest = history.attempts[-1]
    plan = history.plan
    phase = plan.current if plan else None
    lines = [f"Attempt {latest['number']} · {latest['objective_stage']} · {latest['outcome']}"]
    if plan and plan.mission:
        lines.append(plan.mission.focus)
    if plan and plan.signed_off:
        lines = ["Creator checks recorded."]
    elif latest["outcome"] == "handoff_recommended":
        lines.append("Savi brief prepared. Delivery has not been verified.")
    elif latest["outcome"] in ("blocked", "dev_push_failed", "brief_failed", "needs_clarification", "needs_review"):
        diagnostic = (latest["diagnostic"] or "")[-500:]
        if plan and plan.next_action[1] in diagnostic:
            diagnostic = diagnostic.replace(plan.next_action[1], "").strip()
        if not plan or not phase or phase.kind != "deploy":
            lines.append(diagnostic)
    elif latest["outcome"] in ("success", "answered"):
        lines.append(str(report(latest).get("findings", ""))[:300])
    edit = next((a for a in reversed(history.attempts) if a["diff"]), None)
    if edit:
        lines.append(f"Local verification (attempt {edit['number']}) · {edit['verification'] or 'unconfirmed'}")
    if (plan and plan.world) or spawn_result(latest) or spawn_result(history.task):
        confirmation = None
        if edit and edit["outcome"] in ("success", "needs_review"):
            if plan:
                confirmation = next((e.dev_revision for p in plan.phases for e in p.evidence
                                     if e.attempt == edit["number"] and e.kind == "dev_deployed"), None)
            elif match := DEV_CONFIRMATION.search(edit["diagnostic"] or ""):
                confirmation = match[1]
        if confirmation:
            lines.append(f"Spawn dev deployment confirmed at {confirmation} (attempt {edit['number']}).")
        elif edit:
            lines.append("Spawn dev deployment unconfirmed. " + DEV_FIRST)
        elif plan and plan.playtest_revision:
            lines.append("Delivery checked on Spawn dev at " + plan.playtest_revision + ".")
        else:
            lines.append("No confirmed dev deployment for this task.")
    if plan:
        lines.append(plan.next_action[1])
        if phase and phase.worker == "creator" and not plan.hold and (
                phase.kind != "playtest" or not plan.world or plan.playtest_revision):
            lines.extend(phase.checks[:5])
    elif latest["outcome"] == "handoff_recommended":
        lines.append("Share the brief with Savi and report what was built.")
    return Information(CREDENTIAL.sub("[redacted]", "\n".join(filter(None, lines))))
