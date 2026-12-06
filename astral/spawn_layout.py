"""Read the required Spawn reference and apply checked local Sky Trail edits."""

import json
import math
import re
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

from .edit import EditTarget, git, head_tree, status, target_file, untracked, verify_edit


REFERENCE = "https://www.spawn.co/core/_/page"
HOP = re.compile(r"(?m)^hop(\d+):[ \t]*\n(?:[ \t]+[^\n]*\n?)+")
KIND = re.compile(r"(?m)^  hop: \{ kind: (\d+), n: (\d+) \}$")
PLAN_PROMPT = (
    'If the parkour objective can be handled by local spacing changes in trail.yml, include '
    '"layout_edits" as an array of objects with block (e.g. "hop12"), field ("at" or "size"), '
    'before and after (the exact numeric arrays). Use at most 40 entries. Change horizontal '
    'values only, by at most 1 metre per coordinate. Preserve the first and final blocks, '
    'every slime pad and the adjacent launch and landing blocks. Measure normal walking jumps '
    'using the game movement code, retaining a margin and the requested constraints. Put the '
    'measurement assumptions and any transitions needing Player Mode in proposed_checks. '
    'Inspect only. Astral validates and applies the proposed arrays after inspection.'
)


def fetch_reference():
    request = Request(REFERENCE, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            if response.geturl() != REFERENCE:
                raise ValueError
            page = json.loads(response.read(512_001)).get("page")
        if not isinstance(page, str) or not page.strip():
            raise ValueError
    except (ValueError, OSError, AttributeError):
        raise ValueError("Spawn’s required public reference could not be retrieved. No edit was attempted.") from None
    return page


def is_spawn_workspace(app, workspace):
    return workspace.is_relative_to(Path(app).resolve() / ".astral" / "worlds")


def plan_layout(workspace, edits):
    path = target_file(workspace, "trail.yml")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 40:
        raise ValueError("The trail proposal must contain 1 to 40 coordinate changes.")
    git(workspace, "ls-files", "--error-unmatch", "--", "trail.yml")
    if status(workspace):
        raise ValueError("The Spawn working copy must be clean before applying the trail proposal.")
    raw = path.read_bytes()
    if b"\r\n" in raw and b"\n" in raw.replace(b"\r\n", b""):
        raise ValueError("The trail has mixed line endings. Review the file before applying a proposal.")
    text = raw.decode("utf-8").replace("\r\n", "\n")
    blocks = list(HOP.finditer(text))
    identifiers = [f"hop{match[1]}" for match in blocks]
    if not blocks or len(set(identifiers)) != len(blocks):
        raise ValueError("The trail layout could not be identified safely.")
    protected = {identifiers[0], identifiers[-1]}
    for index, match in enumerate(blocks):
        kind = KIND.search(match[0])
        if not kind or kind[2] != match[1]:
            raise ValueError("The trail contains an unrecognized hop definition.")
        if kind[1] == "5":
            protected.update(identifiers[max(0, index - 1):index + 2])
    by_id = dict(zip(identifiers, blocks))
    spans = {}
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("A trail proposal entry is malformed.")
        block, field = edit.get("block"), edit.get("field")
        if not isinstance(block, str) or block not in by_id or block in protected or field not in ("at", "size"):
            raise ValueError("The proposal touches a protected block or unsupported field.")
        match = by_id[block]
        row = re.search(rf"(?m)^  {field}: (\[[^\n]+\])$", match[0])
        if not row:
            raise ValueError("A proposed coordinate field could not be read.")
        before, after = edit.get("before"), edit.get("after")
        length = 4 if field == "at" else 3
        for values in (before, after):
            if (not isinstance(values, list) or len(values) != length or
                    not all(type(value) in (int, float) and abs(value) <= 100_000 and math.isfinite(value)
                            for value in values)):
                raise ValueError("Trail coordinates must be finite numeric arrays.")
        horizontal = (1, 3) if field == "at" else (0, 2)
        if (before != json.loads(row[1]) or before == after or
                any(abs(b - a) > 1 if index in horizontal else b != a
                    for index, (b, a) in enumerate(zip(before, after))) or
                (field == "size" and min(after) <= 0)):
            raise ValueError("A trail proposal does not match the file or exceeds the coordinate bounds.")
        span = (match.start() + row.start(1), match.start() + row.end(1))
        if span in spans:
            raise ValueError("The proposal changes the same coordinate field twice.")
        spans[span] = json.dumps(after)
    for (start, end), replacement in sorted(spans.items(), reverse=True):
        text = text[:start] + replacement + text[end:]
    if b"\r\n" in raw:
        text = text.replace("\n", "\r\n")
    return path, raw, text.encode("utf-8")


def apply_layout(workspace, edits):
    path, before, after = plan_layout(workspace, edits)
    target = EditTarget(workspace, "trail.yml", "", head_tree(workspace), untracked(workspace))
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "trail.yml"
        staged.write_bytes(after)
        if path.read_bytes() != before:
            raise ValueError("The trail changed during inspection. Submit the objective again.")
        staged.replace(path)
    checked = verify_edit(target)
    if (not checked.diff or checked.outcome == "unexpected_changes" or
            status(workspace) != {"trail.yml"} or path.read_bytes() != after):
        raise ValueError("Unexpected files changed while applying the local trail proposal. Review the working copy.")
    git(workspace, "diff", "--check")
    return checked.diff
