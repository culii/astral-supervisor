"""Assemble short handovers and identify reusable local Git evidence."""

import hashlib
import json

from .edit import DIFF_FLAGS, EditError, git, git_paths, head_tree, status, target_file
from .progression import report
from .spawn import CREDENTIAL


BACKGROUND_LIMIT = 6_000
FINDINGS_LIMIT = 2_400
DIFF_LIMIT = 2_000
PRIOR_RESULTS = "\n\nSaved results of this same task for review continuation:"
REVISION_CONTEXT = "\n\nOriginal creator request for context on this revision:"


def clipped(value, limit):
    return value if len(value) <= limit else value[:limit] + " … [excerpt]"


def continuation_context(history):
    rows = history.attempts
    # Rebuild from saved evidence. Historical rows can contain recursively embedded handovers.
    background = next((row["conversation_context"] for row in rows if row["conversation_context"]), "")
    background = background.partition(PRIOR_RESULTS)[0].partition(REVISION_CONTEXT)[0]
    evidence = []
    newest_diff = next((row for row in reversed(rows) if row["diff"]), None)
    seen = set()
    for row in (rows[-1], newest_diff, *reversed(rows)):
        if row is None:
            continue
        data = report(row)
        result = data.get("findings") or row["final_answer"] or row["diagnostic"] or ""
        if not isinstance(result, str):
            result = row["final_answer"] or ""
        pending = [item for key in ("remaining_work", "proposed_checks")
                   for item in (data.get(key) if isinstance(data.get(key), list) else ())
                   if isinstance(item, str)]
        identity = (" ".join(result.split()), tuple(pending), row["verification"], bool(row["diff"]))
        if identity in seen:
            continue
        seen.add(identity)
        item = {"attempt": row["number"], "stage": row["objective_stage"], "outcome": row["outcome"],
                "findings": clipped(result, FINDINGS_LIMIT if not evidence else 1000),
                "verification": row["verification"]}
        if row["diagnostic"] and row["diagnostic"] != result:
            item["diagnostic"] = clipped(row["diagnostic"], 600)
        if pending:
            item["pending"] = clipped("\n".join(dict.fromkeys(pending)), 900)
        if newest_diff is not None and row["number"] == newest_diff["number"]:
            item["diff"] = clipped(row["diff"], DIFF_LIMIT)
        evidence.append(item)
        if len(evidence) == 2:
            break
    checks = history.plan.outstanding_checks if history.plan else []
    return CREDENTIAL.sub("[redacted]", clipped(background, 1800) + PRIOR_RESULTS + "\n" +
                          clipped(json.dumps(evidence, ensure_ascii=False), BACKGROUND_LIMIT) +
                          ("\nOutstanding plan checks: " + json.dumps(checks, ensure_ascii=False) if checks else ""))


def clean_tree(workspace):
    """Reuse tracked-file findings only from a clean Git checkout."""
    try:
        index = git(workspace, "ls-files", "-v", "--stage", "-z").split(b"\0")
        if status(workspace) or any(entry.startswith((b"S ", b"H 160000 ", b"H 120000 ")) or entry[:1].islower()
                                    for entry in index):
            return None
        return head_tree(workspace)
    except EditError:
        return None


def tracked_file(workspace, path):
    try:
        return target_file(workspace, path).is_file() and bool(git(
            workspace, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", path, allowed=(0, 1)))
    except EditError:
        return False


def inspection_key(request, action, documents, conversation, connection):
    inputs = json.dumps([request, action, documents, conversation, connection], ensure_ascii=False)
    return hashlib.sha256(inputs.encode()).hexdigest()


def changed_paths(workspace, before, after):
    if not before or before == after:
        return []
    try:
        command = ("diff", *DIFF_FLAGS, "--name-only", "-z", before)
        paths = git_paths(git(workspace, *command, *((after,) if after else ()), "--"))
        return sorted(paths if after else paths | status(workspace))
    except EditError:
        return []
