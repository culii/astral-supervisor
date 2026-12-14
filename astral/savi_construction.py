"""Build dependencies and current-state evidence for a Savi brief."""

import json
from pathlib import Path, PurePosixPath
import re

from .edit import git, status
from .spawn import CREDENTIAL


PHASE_FIELDS = ("provides", "requires", "verified_existing", "check_in_dev",
                "object_names", "interfaces", "acceptance_checks")
INTERNAL_WORK = re.compile(
    r"\b(?:delegate|hand\s+(?:off|over)|assign|route)\b[^.!?\n]{0,90}\b(?:agent|worker|astral|codex|handoff)\w*\b"
    r"|\b(?:astral|codex)\s+(?:must|needs? to|should|will)\b"
    r"|\b(?:ask|tell|notify|message|contact|send|give|report\s+to|coordinate\s+with|wait\s+for)\b"
    r"[^.!?\n]{0,55}\b(?:astral|codex|another (?:agent|worker))\b"
    r"|\b(?:create|prepare|draft|write|produce|save|update|manage)\b[^.!?\n]{0,55}"
    r"\b(?:handoffs?|astral(?:'s|’s)? (?:workflow|task plan|projects? memory))\b"
    r"|\b(?:git (?:commit|push|fetch|checkout|merge|branch)|push (?:a commit|the changes|to (?:git|dev|production))|"
    r"deploy (?:to|the code)|run (?:the test suite|unit tests)|publish (?:live|to live))\b", re.I,
)
BUILD = re.compile(r"\b(?:add|assemble|build|construct|create|implement|place|set up|spawn)\b", re.I)
USE = re.compile(r"\b(?:activate|attach|check|connect|link|playtest|test|trigger|tune|use|verify)\b", re.I)
STEPS = re.compile(r"[.!?;\n]+|,?\s+\b(?:then|and then)\b\s+", re.I)


def local_snapshot(project, revision):
    if not project or not revision:
        return None
    root = Path(project).resolve()
    try:
        if (not status(root) and git(root, "rev-parse", "HEAD").decode().strip() == revision
                and Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() == root):
            return root, revision
    except (ValueError, OSError):
        pass


def construction_context(plan):
    """Completed prep is evidence, while work owned by Astral stays out of the build."""
    completed = []
    for phase in plan.phases:
        for item in phase.evidence:
            if phase.status == "completed" and item.kind in (
                    "preparation", "local_checks", "dev_deployed", "delivery_checked"):
                completed.append({"work": phase.deliverable[:1200], "evidence": item.detail[:1200],
                                  "kind": item.kind, "revision": item.dev_revision})
    return {
        "version": plan.version,
        "construction_scope": plan.savi_scope,
        "astral_scope_excluded_from_brief": plan.direct_scope,
        "completed_work": completed[-8:],
        "delivery_status": "The brief is being drafted. Prior drafts and creator reports do not verify construction.",
    }


def readable_reference(text, names):
    def normalize(value):
        return re.sub(r"[\s_-]+", " ", value.casefold()).strip()

    normalized = normalize(text)
    for term in sorted(names):
        name = normalize(term)
        if name and re.search(rf"(?<!\w){re.escape(name)}(?:s|es)?(?!\w)", normalized):
            return term
    return None


def verify_existing(feature, citation, snapshot):
    if not snapshot or not isinstance(citation, dict):
        return False
    path, anchor = citation.get("path"), citation.get("anchor", "")
    if (not isinstance(path, str) or not path or len(path) > 500 or CREDENTIAL.search(path)
            or not isinstance(anchor, str) or len(anchor) > 500 or CREDENTIAL.search(anchor)
            or "\n" in anchor or "\r" in anchor):
        return False
    file = PurePosixPath(path)
    if (file.is_absolute() or ".." in file.parts or "\\" in path or ":" in path
            or file.suffix.lower() in (".md", ".txt", ".rst", ".log", ".docx", ".pdf")
            or {part.casefold() for part in file.parts} & {".git", "docs", "tests"}):
        return False
    root, revision = snapshot
    try:
        entry = git(root, "--literal-pathspecs", "ls-tree", revision, "--", path)
        if not entry.startswith((b"100644 blob ", b"100755 blob ")):
            return False
        if not anchor.strip():
            assets = (".png", ".jpg", ".webp", ".glb", ".gltf", ".obj", ".wav", ".ogg")
            return file.suffix.lower() in assets and bool(readable_reference(file.stem, {feature}))
        if not readable_reference(anchor, {feature}):
            return False
        matches = git(root, "--literal-pathspecs", "grep", "-I", "-n", "-m", "12", "-F", "-e", anchor,
                      revision, "--", path, allowed=(0, 1)).decode("utf-8", errors="replace").splitlines()
        for match in matches:
            line = match.split(":", 3)[-1].lstrip()
            if not line.startswith(("//", "#", "/*", "*", "<!--")) and not re.search(
                    r"\b(?:todo|planned|placeholder|not implemented|future)\b", line, re.I):
                return True
        return False
    except ValueError:
        return False


def validate_phase_order(phases, prompts, snapshot, *, recover_unverified=False):
    if not isinstance(phases, list) or len(phases) != len(prompts):
        count = len(phases) if isinstance(phases, list) else 0
        raise ValueError(f"Return one phase dependency record per prompt, in prompt order. "
                         f"Received {count} records for {len(prompts)} prompts.")
    if len(json.dumps(phases)) > 32000:
        raise ValueError("Keep phase requirements within 32,000 characters.")
    plans = []
    unverified = set()
    failures = []
    for index, phase in enumerate(phases, 1):
        if not isinstance(phase, dict):
            raise ValueError("Each phase must be a dependency record.")
        fields = {}
        for key in PHASE_FIELDS:
            items = phase.get(key, [])
            if not isinstance(items, list) or len(items) > 40 or any(
                    not isinstance(item, str) or not item.strip() or len(item) > 500 for item in items):
                raise ValueError(f"Prompt {index}: {key} must be a list of nonempty strings.")
            fields[key] = {item.strip().casefold() for item in items}
        citations = phase.get("existing_evidence", {})
        if not isinstance(citations, dict) or set(citations) != fields["verified_existing"]:
            raise ValueError(f"Prompt {index}: cite a current tracked path and exact evidence for each existing feature.")
        for feature, citation in citations.items():
            if not verify_existing(feature, citation, snapshot):
                failures.append(f"Prompt {index}: '{feature}' lacks current tracked evidence.")
                unverified.add(feature)
        plans.append(fields)

    if failures:
        problem = (" ".join(failures[:10]) + " Remove unsupported IDs from verified_existing and "
                   "existing_evidence. For required new work, build it first and list it in provides. "
                   "For uncertain dependencies, list them in check_in_dev and explicitly say what to do "
                   "if they are absent in dev. Review every phase for the same problem.")
        if not recover_unverified:
            raise ValueError(problem)
        _condition_unverified(phases, plans, prompts, unverified, problem)

    available = set()
    named = set()
    rewritten = bool(failures)
    for index, (phase, prompt) in enumerate(zip(plans, prompts), 1):
        provides, requires, existing, conditional = (phase[key] for key in PHASE_FIELDS[:4])
        later = set().union(*(item["provides"] for item in plans[index:])) - available - provides
        missing = (requires - available - provides - existing - conditional) | (requires & later)
        if missing:
            raise ValueError(f"Prompt {index} requires {', '.join(sorted(missing))} before it is built. "
                             "Move its check after the build phase.")
        if conditional & (later | provides) or existing & (later | provides):
            raise ValueError(f"Prompt {index}: planned construction cannot be recorded as existing or conditional.")
        later_names = set().union(*(item["object_names"] for item in plans[index:] if item["provides"]))
        early = readable_reference(prompt, (later | (later_names - named - phase["object_names"])) - existing)
        if early:
            raise ValueError(f"Prompt {index} mentions '{early}' before it is built. "
                             "Keep that feature and its checks in the build prompt or later.")
        needs_guard = set()
        for feature in sorted(conditional - available):
            clauses = [line for line in re.split(r"[.!?;\n]+", prompt) if readable_reference(line, {feature})]
            if not clauses or not any(re.search(r"\b(?:if|unless|only after|once confirmed)\b", line, re.I)
                                      for line in clauses):
                problem = f"Prompt {index}: explicitly condition work on finding '{feature}' in dev."
                if not recover_unverified:
                    raise ValueError(problem)
                needs_guard.add(feature)
        if needs_guard:
            prompts[index - 1] = _guard_prompt(prompt, needs_guard, problem)
            rewritten = True
        for feature in sorted(provides - available):
            for step in STEPS.split(prompt):
                if not readable_reference(step, {feature}):
                    continue
                build, use = BUILD.search(step), USE.search(step)
                if use and (not build or use.start() < build.start()):
                    raise ValueError(f"Prompt {index} uses '{feature}' before building it. Put construction first.")
                if build:
                    break
        available.update(provides | existing)
        named.update(phase["object_names"])
    if rewritten:
        validate_phase_order(phases, prompts, snapshot)


def _guard_prompt(prompt, features, problem):
    labels = []
    for feature in sorted(features):
        label = re.sub(r"[_-]+", " ", feature).strip()
        if not re.fullmatch(r"[a-z0-9]+(?: [a-z0-9]+){0,11}", label) or CREDENTIAL.search(feature):
            raise ValueError(problem)
        labels.append(f'"{label}"')
    guard = (f"First check if dev contains the following features: {', '.join(labels)}. "
             "If any are missing, pause the steps that depend on them and report what is missing. "
             "Only use features confirmed in dev.\n\n")
    if len(guard) + len(prompt) > 6000 or INTERNAL_WORK.search(guard):
        raise ValueError(problem)
    return guard + prompt


def _condition_unverified(phases, plans, prompts, unverified, problem):
    """Guard affected instructions when no further correction pass is available."""
    for i, (phase, fields) in enumerate(zip(phases, plans)):
        affected = unverified & (fields["verified_existing"] | fields["requires"])
        affected.update(name for name in unverified if readable_reference(prompts[i], {name}))
        if not affected:
            continue
        # Never splice an arbitrary evidence key into the copyable instructions.
        for name in affected:
            if not re.fullmatch(r"[\w-]+(?: [\w-]+){0,5}", name) or not readable_reference(prompts[i], {name}):
                raise ValueError(problem)
        prompts[i] = _guard_prompt(prompts[i], affected, problem)
        fields["verified_existing"].difference_update(affected)
        fields["check_in_dev"].update(affected)
        phase["verified_existing"] = sorted(fields["verified_existing"])
        phase["check_in_dev"] = sorted(fields["check_in_dev"])
        for name in affected:
            phase.get("existing_evidence", {}).pop(name, None)
