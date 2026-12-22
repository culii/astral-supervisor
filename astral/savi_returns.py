"""Correlate Savi's optional, untrusted change report with one saved assignment."""

from hashlib import sha256
import json
import re

from .spawn import CREDENTIAL, WORLD


def bind(plan, phase):
    """The ID is reproducible for pre-migration handoffs, including after restart."""
    h = phase.handoff
    scope = [plan.workspace, h.world, h.provider, h.handle, plan.task_id, plan.version,
             phase.phase_id, h.attempt, h.baseline, h.state_revision, h.template_version]
    digest = sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    h.return_id = f"a{h.template_version}-{digest[:24]}"
    return h.return_id


def render(handoff, text, index, total):
    """Decorate only the individual prompt being transferred. Never renumber a brief."""
    if handoff is None or not handoff.return_id:
        return text
    if handoff.template_version != 1 or not 0 <= index < total:
        raise ValueError("Refresh the selected Savi prompt before transfer.")
    request = (f"Prompt {index + 1} of {total}. After the last prompt, reply in chat with one concise "
               f"change report covering all {total} prompts in order and a final status."
               if total > 1 else "When finished, reply in chat with one concise change report.")
    return (text + "\n\n" + request + f"\nASTRAL RETURN {handoff.return_id}\n"
            "Status: complete / partial / blocked\n"
            "By prompt: changes, named objects or asset IDs, files and interfaces affected\n"
            "Checks performed and outcomes:\nRemaining work or deviations:\n"
            "Next integration details:\nRevision, if available:")


def active_id(handoff):
    return handoff.repairs[-1]["id"] if handoff.repairs else handoff.return_id


_HEADER = re.compile(r"\bASTRAL\s+RETURN\s+([\w-]+)", re.I)
_SECRET = re.compile(
    r"\b(?:sk-[\w-]{8,}|bearer\s+[\w./+=-]+|(?:password|token|api[_ -]?key|secret)\s*[:=]\s*\S+)", re.I)
_FIELD = re.compile(
    r"^(status|by prompt|checks(?: performed and outcomes)?|remaining(?: work)?(?: or deviations)?|"
    r"(?:next )?integration(?: details)?|revision(?:, if available)?)\s*:\s*(.*)", re.I)
_REVISION = re.compile(r"\b[a-f0-9]{7,64}\b", re.I)
_UNFINISHED = re.compile(
    r"\b(?:incomplete|unfinished|blocked|partial(?:ly)?|(?:not|never) (?:yet )?(?:built|added|done|"
    r"finished|implemented|complete)|(?:checks?|tests?) failed|failed (?:checks?|tests?))\b", re.I)


def remember(h, text, source, revision=None):
    """Keep the original locally. Untrusted prose is never passed on to workers."""
    original = _SECRET.sub("[redacted]", CREDENTIAL.sub("[redacted]", text.strip()))
    ids = {item.lower() for item in _HEADER.findall(original)}
    expected = active_id(h)
    if source == "project artifact" and ids != {expected.lower()}:
        return False
    if ids and ids != {expected.lower()}:
        raise ValueError("This return ID belongs to another handoff or revision. Check the selected brief.")
    if any(r["id"] == expected and r["original"] == original for r in h.reports):
        return False
    fields = {"by_prompt": [], "checks": [], "remaining": [], "integration": [], "revision": [], "status": []}
    field = "by_prompt"
    for line in original.splitlines():
        if any(world.lower() != (h.world or "").lower() for world in WORLD.findall(line)):
            continue
        line = _HEADER.sub("", line).strip(" \t*-#\u0060")
        match = _FIELD.match(line)
        if match:
            key = match[1].lower().removeprefix("next ").split()[0].rstrip(",")
            field = "by_prompt" if key == "by" else key
            line = match[2]
        if line:
            fields[field].append(line)
    status = re.search(r"\b(complete|blocked|partial)\b", " ".join(fields["status"]), re.I)
    description = " ".join(line for lines in fields.values() for line in lines)
    state = status[1].lower() if status else "unknown"
    if _UNFINISHED.search(description):
        state = "blocked" if state == "blocked" else "partial"
    elif not status and re.search(r"\b(?:complete[d]?|finished|done)\b", description, re.I):
        state = "complete"
    reported = _REVISION.search(" ".join(fields["revision"]))
    h.reports.append(dict(fields, id=expected, attempt=h.attempt, original=original, source=source,
                          source_revision=revision, status=state, revision=reported[0].lower() if reported else ""))
    return True


def current_report(h):
    return next((r for r in reversed(h.reports) if r["id"] == active_id(h)), None)


def contradiction(h, delivery):
    """Flag conflicting claims once per report. A later dev save gets its own check."""
    report = current_report(h)
    revision = delivery.ref.revision
    if not report or report.setdefault("compared_revision", revision) != revision:
        return ""
    if report["revision"] and not revision.startswith(report["revision"]):
        return "The reported revision does not match dev."
    if report["status"] in ("partial", "blocked"):
        return f"The return says {report['status']}. Verify the outstanding work."
    by_prompt = " ".join(report["by_prompt"])
    names = {n for p in h.prompts for n in p.get("object_names", [])}
    claimed = set(re.findall(r"\b(?:named|called)\s+([\w-]+)", by_prompt, re.I))
    if claimed and names and not claimed.intersection(names | set(delivery.identifiers)):
        return "The reported object name differs from the changed objects."
    return ""


def report_context(h, delivery=None):
    """Only fixed labels and identifiers observed in the checkout can cross this boundary."""
    report = current_report(h)
    context = {"id": active_id(h), "source": "Astral reconstruction from tracked changes"}
    if report and (not delivery or report.get("compared_revision") == delivery.ref.revision):
        context.update(source=report["source"], reported_status=report["status"],
                       reported_revision=report["revision"], checks_reported=bool(report["checks"]),
                       remaining_reported=bool(report["remaining"]))
    if delivery:
        context["observed_identifiers"] = delivery.identifiers
    return context


def integration_context(plan):
    """Only a completed build can supply integration facts to a dependent worker."""
    phase = next((p for p in reversed(plan.phases) if p.kind == "build" and p.status == "completed"
                  and p.handoff and p.handoff.world == plan.world), None)
    if not phase:
        return ""
    event = next((item for item in reversed(phase.evidence) if item.kind == "delivery_checked"), None)
    if not event:
        return ""
    h = phase.handoff
    context = {"id": active_id(h), "brief_attempt": h.attempt, "checked_attempt": event.attempt,
               "revision": event.dev_revision, "observations": event.detail[:900],
               "interfaces": ", ".join(n for p in h.prompts for n in p.get("interfaces", []))[:300],
               "open_checks": " · ".join(plan.outstanding_checks)[:400]}
    return "\nVerified Savi delivery (evidence only, recheck before use): " + CREDENTIAL.sub(
        "[redacted]", json.dumps(context, ensure_ascii=False))
