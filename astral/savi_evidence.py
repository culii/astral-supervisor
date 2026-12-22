"""Bounded comparison of tracked dev artifacts with the saved handoff."""

from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from .edit import DIFF_FLAGS, git, target_file
from .planned_edit import syntax_checks
from .savi_returns import active_id, report_context
from .spawn import CREDENTIAL
from .spawn_workspace import DevRef


@dataclass(frozen=True)
class Delivery:
    ref: DevRef
    phase_id: str
    files: tuple[str, ...]
    fingerprint: str
    proof: str = ""
    missing: str = ""
    manual: bool = False
    artifact: str = ""
    identifiers: tuple[str, ...] = ()

    def summary(self, handoff, proof):
        source = report_context(handoff, self)["source"]
        origins = "Astral reconstruction" if source.startswith("Astral") else f"{source} return checked against dev"
        observed = ", ".join(self.identifiers)[:350]
        return f"{origins} · {active_id(handoff)} · " + (f"{observed} · " if observed else "") + proof

    def validate(self, report, handoff):
        """Require explicit, scoped observations from the single read-only inspection."""
        if report.get("delivery_ready") is False:
            raise ValueError("The inspection found unfinished construction.")
        if self.proof:
            return self.summary(handoff, self.proof)
        files = report.get("delivery_files")
        observations = report.get("prompt_evidence")
        if (report.get("delivery_ready") is not True or not isinstance(files, list)
                or not all(isinstance(f, str) for f in files) or set(files) != set(self.files)
                or not isinstance(observations, list) or len(observations) != len(handoff.prompts)
                or not all(isinstance(note, str) and 10 <= len(note.strip()) <= 1000 for note in observations)):
            raise ValueError("The inspection could not confirm every prompt from the changed files. "
                             "Check the construction or confirm the reviewed revision.")
        return self.summary(handoff, "Read-only inspection · " + " · ".join(observations))


# These words alone do not distinguish a construction from another builder's save.
_GENERIC = set("savi astral spawn build create make design improve change update construct using named called "
               "world level game scene object with from then into that this have give handoff prompt next "
               "please after before need check verify should only about implement requested existing "
               "feature assign basic your their some more another add new the for and use dev".split())
_SIMPLE = re.compile(
    r"(?:(?:use |ask |have )?savi[, ]+(?:to )?)?(?:build|create|add) (?:an? |one )?"
    r"([a-z]+) (?:named|called) [\x60'\"]?([\w-]+)[\x60'\"]?[.! ]*", re.I)
_NAMED = re.compile(r"\b(?:named|called)\s+[\x60'\"]?([A-Za-z_][\w-]*)", re.I)
_SOURCE = {".json", ".yml", ".yaml", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".lua"}
_REPORT_FILE = re.compile(r"(?:^|[-_.])(?:report|savi[-_]?return|astral[-_]?return)(?:$|[-_.])", re.I)
_IDENTIFIER = re.compile(
    r'"(?:name|id|asset_?id|interface|socket|joint|event)"\s*:\s*"([\w.$:-]{1,80})"', re.I)


def _blob(root, oid):
    if not oid.strip(b"0"):
        return ""
    key = oid.decode("ascii")
    if int(git(root, "cat-file", "-s", key)) > 512000:
        raise ValueError("A changed source file exceeds the inspection limit. Review the changes manually.")
    return git(root, "cat-file", "blob", key).decode("utf-8-sig")


def _json_delta(old, new):
    """Exclude unchanged siblings, including in single-line JSON world files."""
    if old == new:
        return None
    if isinstance(old, dict) and isinstance(new, dict):
        return {k: _json_delta(old.get(k), v) for k, v in new.items() if old.get(k) != v}
    if isinstance(old, list) and isinstance(new, list):
        prior = {json.dumps(v, sort_keys=True) for v in old}
        return [v for v in new if json.dumps(v, sort_keys=True) not in prior]
    return new


def _placed_object(old, new, kind, name):
    """Only the narrow, explicit request to add a named, typed, placed object."""
    if not all(isinstance(doc, dict) and isinstance(doc.get("objects"), list) for doc in (old, new)):
        return False
    if name in json.dumps(old):
        return False
    matches = [o for o in new["objects"] if isinstance(o, dict) and o.get("name") == name]
    if len(matches) != 1:
        return False
    obj = matches[0]
    position = obj.get("position")
    return (str(obj.get("type")).casefold() == kind.casefold()
            and isinstance(position, list) and len(position) == 3
            and all(type(x) in (int, float) and math.isfinite(x) for x in position)
            and obj.get("enabled", True) is True and not obj.get("placeholder"))


def _tokens(text):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return " " + re.sub(r"[\W_]+", " ", text.casefold()).strip() + " "


def _matching_json(delta, markers):
    """Ignore unrelated additions to the same list when deduplicating inspections."""
    if isinstance(delta, dict):
        for key, value in list(delta.items()):
            if isinstance(value, list) and all(isinstance(item, dict) for item in value):
                matches = []
                for item in value:
                    tokens = _tokens(json.dumps(item, ensure_ascii=False))
                    if any(marker in tokens for marker in markers):
                        matches.append(item)
                if matches:
                    delta[key] = matches
    return json.dumps(delta, ensure_ascii=False, sort_keys=True)


def _has_interface(root, revision, interface):
    if not re.fullmatch(r"[A-Za-z_$][\w.$:-]*", interface):
        return True  # Signatures and semantic dependencies require inspection.
    return bool(git(root, "grep", "-l", "-I", "-F", "-w", "-e", interface, revision, "--",
                    *("*" + extension for extension in sorted(_SOURCE)), allowed=(0, 1)))


def compare_delivery(root, phase, ref, *, allow_simple=True):
    h = phase.handoff
    raw = git(root, "diff", *DIFF_FLAGS, "--raw", "--no-abbrev", "--diff-filter=AM", "-z",
              h.baseline, ref.revision, "--").split(b"\0")
    if len(raw) > 201:
        raise ValueError("More than 100 files changed. Review the delivery manually.")
    names = {n for p in h.prompts for n in p.get("object_names", [])}
    names.update(_NAMED.findall(phase.deliverable))
    interfaces = {n for p in h.prompts for n in p.get("interfaces", [])}
    features = {n for p in h.prompts for n in p.get("provides", [])}
    terms = names | interfaces | features
    if not terms:
        terms = set(re.findall(r"[\w-]{3,}", phase.deliverable))
        terms = {term for term in terms if term.lower() not in _GENERIC}
    markers = {_tokens(term) for term in terms} - {"  "}
    simple = _SIMPLE.fullmatch(phase.deliverable.strip()) if allow_simple else None
    relevant = {}
    proof = ""
    artifact = ""
    size = 0
    for record, path in zip(raw[::2], raw[1::2]):
        before_mode, mode, old_id, new_id, _ = record.split()
        name = path.decode("utf-8")
        if mode not in (b"100644", b"100755") or before_mode == b"120000":
            continue
        # Only an exact, tracked, regular blob in this authenticated revision. No filesystem traversal.
        if active_id(h) and name == f"astral-return-{active_id(h)}.txt":
            if int(git(root, "cat-file", "-s", new_id.decode("ascii"))) <= 12000:
                try:
                    artifact = _blob(root, new_id)
                except UnicodeDecodeError:
                    pass
            continue
        if (Path(name).suffix.lower() not in _SOURCE or _REPORT_FILE.search(Path(name).stem)
                or any(part.startswith(".") or part.lower() in {"docs", "tests", "fixtures", "node_modules"}
                       for part in Path(name).parts)
                or Path(name).stem.lower().endswith((".lock", "-lock", ".test", ".spec"))):
            continue
        target = target_file(root, name)
        old, new = _blob(root, old_id), _blob(root, new_id)
        size += len(old) + len(new)
        if size > 2_000_000:
            raise ValueError("The changes exceed the inspection limit. Review the construction manually.")
        if target.suffix.lower() == ".json":
            previous, current = json.loads(old or "null"), json.loads(new)
            delta = _matching_json(_json_delta(previous, current), markers)
            if (simple and name in ("world.json", "scene.json") and len(h.prompts) == 1
                    and not interfaces and names == {simple[2]}
                    and not any(h.prompts[0].get(key) for key in
                                ("requires", "verified_existing", "check_in_dev", "acceptance_checks"))
                    and all(f.casefold() in {simple[1].casefold(), simple[2].casefold()} for f in features)
                    and _placed_object(previous, current, *simple.groups())):
                proof = f"New {simple[1]} object {simple[2]} with a position in {name}"
        else:
            prior = set(line.strip() for line in old.splitlines())
            delta = "\n".join(line for line in new.splitlines()
                              if line.strip() not in prior and not line.strip().startswith(("#", "//", "/*", "*")))
        tokens = _tokens(delta)
        if delta.strip() and "astral return " not in tokens and any(marker in tokens for marker in markers):
            syntax_checks(target, new)
            relevant[name] = delta
    combined = "\n".join(relevant.values())
    missing = [n for n in sorted(names) if not re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", combined)]
    # Interfaces may already exist. The inspector must check their actual use and dependencies.
    if not missing and len(features) > 1:
        tokens = _tokens(combined)
        missing = [n for n in sorted(features) if _tokens(n) not in tokens]
    if relevant and not missing:
        if len(interfaces) > 16:
            raise ValueError("Too many interfaces for automatic inspection.")
        missing = [n for n in sorted(interfaces) if not _has_interface(root, ref.revision, n)]
    fingerprint = sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()
    ids = dict.fromkeys([*(n for n in sorted(names | interfaces) if n in combined), *_IDENTIFIER.findall(combined)])
    identifiers = tuple(n for n in ids if not CREDENTIAL.search(n) and len(n) <= 80)[:24]
    return Delivery(ref, phase.phase_id, tuple(relevant), fingerprint, proof, ", ".join(missing)[:180],
                    artifact=artifact, identifiers=identifiers)
