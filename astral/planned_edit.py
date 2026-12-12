"""Validate an inspector's single-file patch and run fixed syntax checks."""

import ast
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess

from .edit import EditTarget, git, head_tree, status, target_file, untracked


PLAN_FORMAT = (
    "Inspection is a read-only planning stage; do not attempt writes or probe write access. "
    "Its read-only permission is intentional, not evidence that the later editor cannot write. "
    "The next Edit worker runs with workspace-write permissions. "
    "For a clear implementation request that fits one existing file, include edit_plan as an object "
    "with path (repo-relative) and replacements (1-8 objects with before and after strings). "
    "Read the current file and copy each before string exactly so it occurs once. "
    "Each after string is the concrete replacement implementing the user's request. "
    "Supported files are .py, .js, .mjs, .cjs, .json, .md and .txt. "
    "Astral validates the patch and hands it to a writable worker automatically. "
    "Do not claim implementation is blocked merely because this inspection stage is read-only. "
    "The request authorises ordinary in-scope implementation, fixed checks and eligible Spawn dev deployment. "
    "Do not seek approval for routine steps or a previously agreed approach. Respect all explicit restrictions. "
    "If an important design choice, material scope expansion or missing information cannot be resolved "
    "from the project, return one actionable clarification_question and omit edit_plan. "
    "For a permission problem, unsafe operation or unresolved conflict return blocker with the reason. "
    "Never publish live, run a push yourself or send a brief to Savi. "
    "For a coordinated change across 2-4 existing tracked source files, list all target paths in affected_files "
    "and describe the implementation in remaining_work. Astral will give those files to a writable worker "
    "and verify the resulting Git diff and syntax. Do not claim this scope is blocked by a one-file patch limit. "
    "For wider or uncertain changes, explain what needs review instead of inventing a patch. "
    "Keep Player Mode checks in proposed_checks; never claim they ran without evidence."
)


def implementation_paused(request):
    # The newest task-specific feedback can authorize a previously read-only review.
    text = request.rsplit("\nUser feedback on attempt ", 1)[-1].lower().replace("’", "'")
    text = re.split(r"\nupdated scope: (?=(?:yes[, ]+)?(?:please )?(?:now )?"
                    r"(?:implement|apply|make the changes|edit)\b)", text)[-1]
    return bool(re.search(
        r"\b(?:inspect|review|analyse|analyze|plan|planning|inspection)[ -]+only\b"
        r"|\b(?:only|just)\s+(?:inspect|review|analyse|analyze|plan|investigate|prepare a plan)\b"
        r"|\b(?:do not|don't|never)\s+(?:edit|implement|modify|change|proceed|continue|touch|write|"
        r"(?:make|apply)\s+(?:any\s+)?changes)\b"
        r"|\bavoid (?:editing|modifying|making changes|changes)\b"
        r"|(?:^|[.,;!\n]\s*|\bthen\s+)(?:please )?(?:pause|stop)(?: here| for now)?(?:[.!,;]|$)"
        r"|\b(?:pause|stop|wait) (?:before|after|for (?:me|my approval))\b"
        r"|\bask\s+(?:me\s+)?before\s+(?:editing|implementing|making changes)\b", text))


@dataclass(frozen=True)
class PlannedEdit:
    target: EditTarget
    path: Path
    before: str
    expected: str


def prepare_plan(root, plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("path"), str):
        raise ValueError("The inspection edit plan needs one repo-relative file path.")
    relative = plan["path"]
    path = target_file(root, relative)
    relative = path.relative_to(root).as_posix()
    if path.suffix.lower() not in {".py", ".js", ".mjs", ".cjs", ".json", ".md", ".txt"} or any(
            part.startswith(".") for part in Path(relative).parts):
        raise ValueError("The inspection patch must target one supported source or text file.")
    if status(root):
        raise ValueError("The Git working tree must be clean before applying the inspection patch.")
    if not path.is_file() or not git(root, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative, allowed=(0, 1)):
        raise ValueError("The inspection patch must target an existing tracked file.")
    replacements = plan.get("replacements")
    if not isinstance(replacements, list) or not 1 <= len(replacements) <= 8:
        raise ValueError("The inspection patch needs 1-8 exact replacements.")
    if len(json.dumps(plan)) > 64000 or path.stat().st_size > 512000:
        raise ValueError("The inspection patch exceeds the supported single-file size.")
    before = expected = path.read_text(encoding="utf-8")
    for item in replacements:
        if (not isinstance(item, dict) or not isinstance(item.get("before"), str)
                or not item["before"] or not isinstance(item.get("after"), str)
                or item["before"] == item["after"]):
            raise ValueError("Every inspection replacement needs distinct before and after strings.")
        if expected.count(item["before"]) != 1:
            raise ValueError("The inspection patch does not match the current file exactly once. No editor was launched.")
        expected = expected.replace(item["before"], item["after"], 1)
    if before == expected:
        raise ValueError("The inspection patch makes no change.")
    line = next(iter(expected.splitlines()), "")
    return PlannedEdit(EditTarget(root, relative, line, head_tree(root), untracked(root)), path, before, expected)


def syntax_checks(path, source):
    """Fixed checks only. Never execute a model-proposed shell command."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        ast.parse(source)
        return [f"Passed: Python syntax in {path.name}."], {"syntax", "python syntax"}
    if suffix == ".json":
        json.loads(source)
        return [f"Passed: JSON syntax in {path.name}."], {"syntax", "json syntax"}
    if suffix in {".js", ".mjs", ".cjs"}:
        node = shutil.which("node")
        if not node:
            raise ValueError("JavaScript syntax verification needs Node.js. The edit was preserved but cannot be deployed yet.")
        try:
            result = subprocess.run([node, "--input-type=" + ("commonjs" if suffix == ".cjs" else "module"), "--check"],
                                    input=source, encoding="utf-8", capture_output=True, timeout=30, cwd=path.parent)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("JavaScript syntax verification could not complete. The edit was preserved.") from None
        if result.returncode:
            raise ValueError(f"JavaScript syntax verification failed in {path.name}. The edit was preserved and was not deployed.")
        return [f"Passed: JavaScript syntax in {path.name} (Node.js --check; no game code executed)."], {"syntax", "javascript syntax", "node --check"}
    return [], set()
