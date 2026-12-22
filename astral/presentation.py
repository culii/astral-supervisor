"""Readable task results built from saved evidence, without another model call."""

import json
import re

from .spawn import CREDENTIAL


FILE = re.compile(r"(?<!\w)[\w./\\-]+\.(?:py|js|jsx|ts|tsx|json|md|txt|html|css|ya?ml|png|jpe?g|webp)\b", re.I)
PATH = re.compile(r"\b[A-Za-z]:\\[^\s,;]+")
CODE = re.compile(r"`[^`]*`|\{[^{}]*\}|\[[^][]*\]")
DEV_CONFIRMATION = re.compile(
    r"(?:^|\. |\n)Spawn dev updated to ([0-9a-f]{7,40})\."
    r"(?: (https://www\.spawn\.co/@[a-z0-9_-]+/[a-z0-9_-]+@dev))?\s*$", re.I,
)
PLAYTEST = re.compile(r"\b(?:Player Mode|play[ -]?test\w*|play through|in.game)\b", re.I)
DEV_FIRST = "Confirm the changes are on Spawn dev before testing them in Player Mode."
SCOPE_QUESTION = "What specific behaviour or file should change?"
PREPARATION_QUESTION = "Which prerequisite should Astral complete before preparing the Savi brief?"
EXPANSION_QUESTION = "Which of the proposed changes should be included?"


def _field(attempt, name, default=None):
    try:
        return attempt[name]
    except (KeyError, IndexError, TypeError):
        return default


def plain_excerpt(value, limit=240, sentences=2):
    if not isinstance(value, str):
        return ""
    text = CODE.sub("", value)
    text = PATH.sub("the project", text)
    text = FILE.sub("the relevant file", text)
    text = re.sub(r"\bREADME\b", "project documentation", text, flags=re.I)
    text = re.sub(r"\b(?:Dockerfile|Makefile|LICENSE)\b", "relevant file", text, flags=re.I)
    text = re.sub(r"[{}\[\]`]+", "", text)
    text = re.sub(r"\bthe the\b", "the", text, flags=re.I)
    text = re.sub(r"\b(?:const|let|var|def|function)\s+[A-Za-z_$][\w$]*\s*(?:\([^)]*\))?", "the relevant logic", text)
    text = re.sub(r"\s+", " ", text).strip(" -:;,.\n")
    if text:
        text = text[0].upper() + text[1:]
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    text = " ".join(parts[:sentences])
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    if text and text[-1] not in ".!?…":
        text += "."
    return text


def plain_sentence(value, limit=175):
    return plain_excerpt(value, limit, 1)


def _worker_fields(attempt):
    try:
        value = json.loads(attempt["final_answer"] or "null")
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _next_check(fields):
    checks = fields.get("proposed_checks", [])
    if not isinstance(checks, list):
        return ""
    for item in checks:
        if isinstance(item, str) and re.search(r"\b(?:Player Mode|playtest|play through|visual|in.game)\b", item, re.I):
            return plain_excerpt(item, 170, 1)
    return ""


def spawn_result(attempt):
    if (_field(attempt, "savi_world") or _field(attempt, "objective_stage") in ("Trail spacing", "Spawn dev")):
        return True
    workspace = str(_field(attempt, "workspace") or "").replace("\\", "/").lower()
    return "/.astral/worlds/" in workspace or "spawn dev" in (_field(attempt, "diagnostic") or "").lower()


def dev_confirmed(attempt):
    return (_field(attempt, "outcome") in ("success", "needs_review", "answered")
            and bool(DEV_CONFIRMATION.search(_field(attempt, "diagnostic") or "")))


def playtest_pending(attempt):
    verification = (_field(attempt, "verification") or "").lower()
    diagnostic = (_field(attempt, "diagnostic") or "").lower()
    return ("playtest pending" in verification
            or bool(PLAYTEST.search(diagnostic.partition("checks requiring review: ")[2]))
            or (_field(attempt, "outcome") in ("needs_review", "dev_push_failed")
                and bool(_field(attempt, "diff"))
                and bool(_next_check(_worker_fields(attempt)))))


def _wait_for_dev(attempt, advice):
    diagnostic = _field(attempt, "diagnostic") or ""
    known_from_history = (_field(attempt, "objective_stage") == "Answer"
                          and re.search(r"\bSpawn dev deployment was confirmed in attempt \d+ at [0-9a-f]{7,40}\.\s*$",
                                        diagnostic, re.I))
    return spawn_result(attempt) and not (dev_confirmed(attempt) or known_from_history) and PLAYTEST.search(advice)


def _remaining_work(fields):
    items = fields.get("remaining_work", [])
    if not isinstance(items, list):
        return ""
    return next((plain_excerpt(item, 175, 1) for item in items
                 if isinstance(item, str) and item.strip()), "")


def _lines(value):
    items = value if isinstance(value, list) else [value]
    return list(dict.fromkeys(s.strip() for s in items if isinstance(s, str) and s.strip()))


def _numbered(items):
    return "\n".join(f"{n}. {item}" for n, item in enumerate(items, 1))


def answer_sections(attempt, plan=None, *, historical=False):
    """Full saved response. Only the latest attempt may advertise live plan actions."""
    fields = _worker_fields(attempt)
    raw = (_field(attempt, "final_answer") or "").strip()
    outcome = attempt["outcome"]
    diagnostic = _field(attempt, "diagnostic") or ""
    sections = []

    def add(title, body):
        if isinstance(body, str) and body.strip():
            body = CREDENTIAL.sub("[redacted]", body.strip())
            if not any(text == body for _, text in sections):
                sections.append((title, body))

    steps = _lines(fields.get("remaining_work"))
    checks = _lines(fields.get("proposed_checks"))
    question = fields.get("clarification_question") or next(
        (q for q in (SCOPE_QUESTION, EXPANSION_QUESTION, PREPARATION_QUESTION) if diagnostic.endswith(q)), "")
    phase = plan.current if plan and not historical else None
    if historical:
        add("Earlier attempt", "This is a saved result. Select the latest attempt for the current action.")
    elif plan and plan.hold:
        add("Task paused", plan.next_action[1])
    elif plan and plan.signed_off:
        add("Task complete", "Creator checks were recorded.")
    elif plan and plan.retry_production_inspection:
        add("How to resume", "In Your feedback, enter Continue and select Continue task.")
        add("Why Astral stopped", "The inspection could not verify this pass or identify a safe edit. "
            "Astral can retry the inspection without you choosing a file.")
    elif phase and phase.handoff:
        owner, action = plan.next_action
        add("Monitoring" if owner == "astral" else "Your next step", action)
    elif outcome == "needs_clarification":
        add("Your input is needed", question or (plan.next_action[1] if phase else diagnostic))
        add("How to reply", "Enter your answer in Your feedback and select Continue task.")
    elif outcome == "dev_push_failed":
        add("Deployment unconfirmed", "Compare the saved Git diff with Spawn dev before retrying or playtesting.")
    elif outcome in ("blocked", "timeout", "launch_failure", "brief_failed"):
        add("Why Astral stopped", fields.get("blocker") or diagnostic or task_result(attempt))
        if "subscription usage is unavailable" in diagnostic.casefold():
            add("Your next step", "Retry after your usage resets or select an available provider.")
        elif phase:
            add("Your next step", plan.next_action[1])
    elif phase and phase.worker == "creator":
        add("Your next step", plan.next_action[1])
        if phase.kind in ("review", "playtest"):
            add("Checks to complete", _numbered(phase.checks))
            revision = plan.playtest_revision if phase.kind == "playtest" else None
            if not plan.world or phase.kind != "playtest" or revision:
                add("After all checks pass", "Enter “all good” in Your feedback and select Continue task. "
                    "For individual observations, use this line followed by one observation per check in order.\nSign off checks"
                    + (f" at {revision}" if revision else ""))
            checks = [item for item in checks if item not in phase.checks]
    elif outcome == "handoff_recommended":
        add("Your next step", "Send the prompts and assigned images to Savi. Then choose Savi has started.")
    elif outcome == "running" or (phase and phase.status == "running"):
        add("In progress", "Astral is working. No reply is needed.")
    elif phase and outcome != "answered":
        owner, action = plan.next_action
        add("Your next step" if owner == "creator" else "Astral’s next step", action)

    if plan and not historical and plan.mission:
        add("Production progress", plan.mission.focus)
    guard = not historical and not (plan and (plan.signed_off or plan.playtest_revision)) and (
        _wait_for_dev(attempt, raw) or (spawn_result(attempt) and _field(attempt, "diff")
                                       and not dev_confirmed(attempt)))
    if guard and outcome != "blocked":
        add("", DEV_FIRST)
    if steps and outcome == "answered":
        add("Next steps", _numbered(steps))
    add("Summary", fields.get("user_summary"))
    if steps and outcome != "answered":
        add("Remaining work", _numbered(steps))
    add("Question at this point" if historical else "Question", question)
    add("Reported blocker", fields.get("blocker"))
    findings = fields.get("findings")
    if not fields and raw:
        findings = task_result(attempt) if raw == "ASTRAL_OK" else raw
    elif fields and not findings:
        findings = fields.get("answer") or fields.get("message") or fields.get("result")
    if outcome == "success" and isinstance(findings, str):
        findings = re.sub(r"\bREADME\b(?!\.\w)", "project documentation", findings)
    add("Savi prompts" if outcome == "handoff_recommended" else "What Astral found", findings)
    if guard and outcome == "blocked" and checks:
        add("Before playtesting", DEV_FIRST)
    add("Previously suggested checks" if plan and plan.signed_off else "Suggested checks", _numbered(checks))
    if outcome != "success":
        add("Files mentioned", "\n".join(_lines(fields.get("affected_files"))))
    add("Verification", _field(attempt, "verification"))
    if dev_confirmed(attempt):
        add("Confirmed deployment", "Spawn dev updated to " + DEV_CONFIRMATION.search(diagnostic)[1])
    if outcome in ("blocked", "needs_review", "dev_push_failed", "timeout", "launch_failure", "brief_failed"):
        add("Supervisor details", diagnostic)
    if plan and not historical and plan.mission:
        m = plan.mission
        add("Checked passes", "\n\n".join(m.reports))
        if not m.done:
            add("Deferred checks", _numbered(m.pending))
        if m.routes:
            add("Work history", "See Attempt details for the production history. "
                "Select an attempt in the timeline to read its full findings.")
    if not sections or (not raw and not diagnostic and outcome != "running"):
        add("Result", task_result(attempt))
    return sections


def final_answer_text(attempt, plan=None, *, historical=False):
    return "\n\n".join((title + "\n" if title else "") + body
                       for title, body in answer_sections(attempt, plan, historical=historical))


def task_result(attempt):
    """Give the actual finding, completion evidence and next action."""
    outcome = attempt["outcome"]
    fields = _worker_fields(attempt)
    raw = _field(attempt, "final_answer") or ""
    plain_raw = raw if not raw.lstrip().startswith(("{", "[")) else ""
    # Findings usually contain the evidence that the one-line worker summary omits.
    detail = plain_excerpt(fields.get("findings") or fields.get("user_summary") or plain_raw)
    diagnostic = _field(attempt, "diagnostic") or ""
    verification = (_field(attempt, "verification") or "").lower()
    changed = bool(_field(attempt, "diff"))
    in_dev = dev_confirmed(attempt)
    spawn = spawn_result(attempt)
    if spawn and not in_dev and (PLAYTEST.search(detail) or outcome == "dev_push_failed"):
        detail = ""
    next_check = _next_check(fields)
    if outcome == "running":
        return "Astral is working on this task."
    if outcome in ("blocked", "brief_failed") and "Original failure —" in diagnostic:
        return diagnostic
    if outcome == "milestone_checked":
        return "Production pass checked. " + detail
    if _field(attempt, "objective_stage") == "Savi verification":
        return "Checked the construction on Spawn dev. Creator playtesting is still pending."
    if outcome == "handoff_recommended":
        goal = plain_excerpt(_field(attempt, "request_text"), 145, 1)
        first = "Prepared a Savi brief" + (" for: " + goal if goal else " for your requested change.")
        attachments = _field(attempt, "savi_references")
        action = "Copy the brief into Savi."
        if attachments and attachments != "[]":
            action += " Attach its reference images."
        return f"{first}\nStatus: Savi brief is ready to copy. Savi has not built or verified it.\nNext: {action}"
    if outcome == "brief_failed":
        cause = plain_sentence(diagnostic, 170)
        return "The Savi brief could not be prepared." + (f" {cause}" if cause else "") + "\nNext: Retry after resolving the reported problem."
    if outcome == "blocked":
        finding = f"Found: {detail}\n" if detail else ""
        cause = diagnostic.lower()
        if "execution interrupted" in cause:
            return diagnostic
        if ("production inspection inconclusive" in cause or ("planning stopped after" in cause
                and '"mission"' in (_field(attempt, "work_route") or ""))):
            issue = plain_excerpt(_remaining_work(fields) or fields.get("user_summary"), 195)
            return (issue + "\n" if issue else "") + "Inspection inconclusive. Reply Continue to retry this pass."
        if "planning stopped after" in cause:
            return "Astral could not produce a bounded patch after one retry. Provide a missing detail or a narrower scope."
        if match := re.search(r"Stopped before [^\n]+", diagnostic, re.I):
            return finding + match[0]
        if "subscription usage is unavailable" in cause or "usage limit" in cause or "quota exceeded" in cause:
            return finding + "Astral stopped because the signed-in model allowance is unavailable.\nNext: Retry after the allowance resets."
        if "sandbox" in cause or "approval" in cause or "runtime provisioning" in cause:
            return finding + "Astral could not use the workspace because execution or approval was blocked. No completed change was confirmed.\nNext: Resolve the execution blocker, then retry."
        if "timeout" in cause:
            return finding + "Astral ran out of time before confirming a result. The workspace was preserved.\nNext: Retry when the worker can finish."
        if "working tree must be clean" in cause or "working tree has local changes" in cause:
            action = ("Review the unpublished changes in Tasks before deploying them to Spawn dev."
                      if spawn else "Inspect those changes before continuing.")
            return finding + "Astral found existing workspace changes and left them untouched.\nNext: " + action
        return finding + "Astral stopped before confirming the requested change. The workspace was preserved.\nNext: Resolve the saved blocker, then retry."
    if outcome == "needs_clarification":
        if "Read-only review requested" in diagnostic:
            return (detail + "\n" if detail else "") + "Read-only review complete. No changes were applied."
        question = plain_sentence(fields.get("clarification_question"), 180)
        question = next((q for q in (EXPANSION_QUESTION, PREPARATION_QUESTION, SCOPE_QUESTION)
                         if diagnostic.endswith(q)), question)
        finding = f"Found: {detail}\n" if detail and detail != question else ""
        return finding + (f"Question: {question}\n" if question else "Astral needs one detail to continue.\n") + "Next: Reply in Your feedback."
    if outcome == "dev_push_failed":
        finding = f"Changed: {detail}\n" if detail else ""
        checked = "Local checks passed" if verification and "pass" in verification else "Local check results are saved"
        return finding + checked + ". Spawn dev deployment failed or is unconfirmed.\nCompare the saved local change with dev before testing or retrying."
    if outcome == "preparation_complete":
        finding = f"Prepared: {detail}\n" if detail else ""
        return finding + "Astral completed its preparation. Savi's build and final checks are still pending."
    if outcome == "stage_complete":
        return (f"Found: {detail}\n" if detail else "") + "Astral finished this step and is continuing the task."
    if outcome == "answered":
        action = _remaining_work(fields)
        advice = plain_sentence(fields.get("user_summary"), 195) or action or detail
        if _wait_for_dev(attempt, advice + " " + raw):
            return "Next: " + DEV_FIRST
        if action:
            return "Next: " + advice
        return detail or "Astral answered the question, but no readable explanation was saved."
    if outcome == "success":
        if raw.strip() == "ASTRAL_OK":
            return "The Codex connection check passed."
        result = f"Changed: {detail}\n" if detail else "The requested change was made.\n"
        if verification and ("pass" in verification or "verified" in verification):
            result += "Checked: Local verification passed."
        elif changed:
            result += "Checked: The saved change was verified by Astral."
        if in_dev:
            result += " The change reached the Spawn dev world."
        elif spawn and changed:
            result += "\nNext: " + DEV_FIRST
        return result.strip()
    if outcome == "needs_review":
        if changed:
            result = f"Changed: {detail}\n" if detail else "Astral made a local change.\n"
            local = ("Local checks passed" if "pass" in verification else
                     "Local verification was recorded" if verification and verification != "not run" else
                     "Local verification has not been confirmed")
            result += f"Checked: {local}. "
            if spawn and not in_dev:
                return result + "Spawn dev deployment is unconfirmed.\nNext: " + DEV_FIRST
            result += ("The change reached Spawn dev." if in_dev else "Final behavior remains unconfirmed.")
            return result + "\nNext: " + (next_check or "Review the changed behavior before accepting it.")
        result = f"Found: {detail}\n" if detail else "Astral did not confirm a change.\n"
        action = _remaining_work(fields)
        if _wait_for_dev(attempt, action):
            return result + DEV_FIRST
        if action:
            result += "Still needed: " + action + "\n"
        return result + "Next: Continue this task when ready; no completed edit was recorded."
    if outcome == "incomplete":
        finding = f"Found: {detail}\n" if detail else ""
        return finding + "The worker finished, but Astral did not find the requested change.\nNext: Retry this task."
    if outcome == "timeout":
        finding = f"Found: {detail}\n" if detail else ""
        return finding + "Astral ran out of time before confirming the change. The workspace was preserved.\nNext: Retry this task."
    if outcome == "launch_failure":
        return "Astral could not start the worker, so no change was confirmed.\nNext: Check the worker installation and retry."
    if detail:
        return detail
    return "Astral saved the result, but no readable summary was available."
