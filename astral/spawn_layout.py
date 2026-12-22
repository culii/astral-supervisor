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


def requires_reference(workspace):
    guide = workspace / "AGENTS.md"
    if not guide.is_file():
        return False
    text = guide.read_text(encoding="utf-8")
    return REFERENCE in text or bool(re.search(r"\bspawn\s+ref\b", text))


def is_spawn_workspace(app, workspace):
    return workspace.is_relative_to(Path(app).resolve() / ".astral" / "worlds")


def vary_gaps(workspace):
    """Propose staggered horizontal hops using the world's normal jump settings."""
    movement = target_file(workspace, "walk.js").read_text(encoding="utf-8")
    settings = target_file(workspace, "match.yml").read_text(encoding="utf-8")

    def setting(pattern, source):
        match = re.search(pattern, source)
        if not match or float(match[1]) <= 0:
            raise ValueError("Normal jump settings could not be verified.")
        return float(match[1])

    speed = setting(r"(?m)^const WALK = (\d+(?:\.\d+)?);", movement)
    gravity = setting(r"(?m)^const FALL = (\d+(?:\.\d+)?);", movement)
    height = setting(r"(?m)^\s+jumpHeight: \{ value: (\d+(?:\.\d+)?),", settings)
    text = target_file(workspace, "trail.yml").read_text(encoding="utf-8")
    hops = []
    for block in HOP.finditer(text):
        kind = KIND.search(block[0])
        position = re.search(r"(?m)^  at: (\[[^\n]+\])$", block[0])
        size = re.search(r"(?m)^  size: (\[[^\n]+\])$", block[0])
        if not kind or not position or not size:
            raise ValueError("A trail block is missing its shape or coordinates.")
        hops.append((int(block[1]), int(kind[1]), json.loads(position[1]), json.loads(size[1])))

    def gap(left, right):
        _, _, (_, x, y, z), (width, depth, length) = left
        _, _, (_, tx, ty, tz), (tw, td, tl) = right
        rise = ty + td / 2 - y - depth / 2
        reach = speed * (math.sqrt(2 * gravity * height) +
                         math.sqrt(max(0, 2 * gravity * (height - rise)))) / gravity
        distance = math.hypot(tx - x, tz - z) - (min(width, length) + min(tw, tl)) / 2
        return distance, reach * 0.85 - 0.25 if rise < height else 0

    edits = []
    minimum_margin = math.inf
    index = 2
    while index < len(hops) - 2 and len(edits) < 12:
        left, middle, right = hops[index - 1:index + 2]
        index += 1
        if any(hop[1] != 0 for hop in (left, middle, right)) or right[0] - left[0] != 2:
            continue
        first, _ = gap(left, middle)
        second, _ = gap(middle, right)
        if min(first, second) < 0.6 or abs(first - second) > 0.22:
            continue
        dx = right[2][1] - left[2][1]
        dz = right[2][3] - left[2][3]
        length = math.hypot(dx, dz)
        if not length:
            continue
        for offset in (-0.32, 0.32):
            coords = list(middle[2])
            coords[1] = round(coords[1] + offset * dx / length, 2)
            coords[3] = round(coords[3] + offset * dz / length, 2)
            shifted = (middle[0], middle[1], coords, middle[3])
            outgoing = (gap(left, shifted), gap(shifted, right))
            distances = [distance for distance, _ in outgoing]
            if min(distances) < 0.4 or abs(distances[0] - distances[1]) < abs(first - second) + 0.25:
                continue
            margin = min(limit - distance for distance, limit in outgoing)
            if margin < 0:
                continue
            minimum_margin = min(minimum_margin, margin)
            edits.append(dict(block=f"hop{middle[0]}", field="at", before=middle[2], after=coords))
            index += 1
            break
    if not edits:
        raise ValueError("No repeated grass-block gaps fit the normal-jump safety margin.")
    return edits, minimum_margin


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
