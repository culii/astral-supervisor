"""Short, plain-language task results for the everyday interface."""

import json
import re


FILE = re.compile(r"(?<!\w)[\w./\\-]+\.(?:py|js|jsx|ts|tsx|json|md|txt|html|css|ya?ml|png|jpe?g|webp)\b", re.I)
PATH = re.compile(r"\b[A-Za-z]:\\[^\s,;]+")
CODE = re.compile(r"`[^`]*`|\{[^{}]*\}|\[[^][]*\]")


def plain_sentence(value, limit=175):
    if not isinstance(value, str):
        return ""
    text = CODE.sub("", value)
    text = PATH.sub("the project", text)
    text = FILE.sub("the relevant file", text)
    text = re.sub(r"\bREADME\b", "project documentation", text, flags=re.I)
    text = re.sub(r"\b(?:Dockerfile|Makefile|LICENSE)\b", "relevant file", text, flags=re.I)
    text = re.sub(r"[{}\[\]`]+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" -:;,.\n")
    if text:
        text = text[0].upper() + text[1:]
    # An explanation may contain many sentences; use only the first useful one.
    match = re.search(r"(?<=[.!?])\s+(?=[A-Z])", text)
    if match:
        text = text[:match.start()].strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    if text and text[-1] not in ".!?…":
        text += "."
    return text


def _worker_fields(attempt):
    try:
        value = json.loads(attempt["final_answer"] or "null")
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def task_result(attempt):
    """Report only observed work and the next action, without raw model output."""
    outcome = attempt["outcome"]
    fields = _worker_fields(attempt)
    if outcome == "running":
        return "Astral is working on this task."
    if outcome == "handoff_recommended":
        if attempt["savi_references"] and attempt["savi_references"] != "[]":
            return "Your Savi brief is ready to copy. Attach its reference images when you send it. Savi has not built it yet."
        return "Your Savi brief is ready to copy. Savi has not built it yet."
    if outcome == "brief_failed":
        return "Astral could not prepare the Savi brief. Open the task details to see why."
    if outcome == "blocked":
        detail = (attempt["diagnostic"] or "").lower()
        if "allowance" in detail or "quota" in detail:
            return "Astral paused because your model allowance is unavailable. Try again after it resets."
        if "sandbox" in detail or "approval" in detail or "runtime provisioning" in detail:
            return "Astral could not access the workspace. Open the task details for the blocker."
        if "timeout" in detail:
            return "Astral ran out of time. Your workspace was kept for inspection."
        return "Astral could not finish this task. Open the task details to see why."
    if outcome == "needs_clarification":
        question = plain_sentence(fields.get("clarification_question"), 180)
        return question or "Astral needs one detail before it can continue. Open Your feedback to reply."
    if outcome == "dev_push_failed":
        return "The local change was checked, but Astral could not confirm it in the dev world. Review the task before retrying."
    if outcome == "preparation_complete":
        return "Astral finished its preparation. Savi's build and final checks are still pending."
    if outcome == "stage_complete":
        return "Astral finished this step and is continuing the task."

    raw = attempt["final_answer"] or ""
    plain_raw = raw if not raw.lstrip().startswith(("{", "[")) else ""
    detail = plain_sentence(fields.get("user_summary") or fields.get("findings") or plain_raw, 175)
    if outcome == "answered":
        return detail or "Astral answered the question."
    if outcome == "success":
        if raw.strip() == "ASTRAL_OK":
            return "The Codex connection check passed."
        if detail:
            return detail
        return "Astral made the change and completed its local checks."
    if outcome == "needs_review":
        if attempt["diff"]:
            if "Spawn dev updated to " in (attempt["diagnostic"] or ""):
                return "The change is in the dev world. Please playtest it before publishing."
            return "Astral made the change, but it still needs your review."
        return ((detail + " Review the task before continuing.") if detail else
                "Astral has not confirmed the requested change. Open the task details to decide what to do next.")
    if outcome == "incomplete":
        return "The requested change was not found. You can retry this task."
    if outcome == "timeout":
        return "Astral ran out of time. You can inspect the saved attempt and retry."
    if outcome == "launch_failure":
        return "Astral could not start the worker. Open the task details to see why."
    if detail:
        return detail
    return "Astral saved the result. Open the task details for more information."
