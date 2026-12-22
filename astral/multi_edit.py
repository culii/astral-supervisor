"""Bounded multi-file edit scope with Git and syntax verification."""

from dataclasses import dataclass
from pathlib import Path

from .edit import DIFF_FLAGS, EditVerification, git, git_paths, head_tree, status, target_file, untracked
from .planned_edit import syntax_checks


SUPPORTED = {".py", ".js", ".mjs", ".cjs", ".json", ".md", ".txt"}


@dataclass(frozen=True)
class MultiEditTarget:
    root: Path
    paths: tuple[str, ...]
    baseline: str
    existing_untracked: frozenset[str]


def prepare_multi_edit(root, names):
    """A saved inspection may authorize 2-4 existing tracked text files."""
    root = Path(root).resolve()
    if not isinstance(names, (list, tuple)) or not 2 <= len(names) <= 4:
        raise ValueError("The coordinated edit needs two to four named files.")
    if status(root):
        raise ValueError("The Git working tree must be clean before a coordinated edit.")
    paths = []
    for name in names:
        if not isinstance(name, str):
            raise ValueError("Every coordinated edit path must be a relative file name.")
        path = target_file(root, name)
        relative = path.relative_to(root).as_posix()
        if (relative in paths or not path.is_file() or path.suffix.lower() not in SUPPORTED
                or any(part.startswith(".") for part in Path(relative).parts)
                or path.stat().st_size > 512000
                or not git(root, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative,
                           allowed=(0, 1))):
            raise ValueError("The coordinated edit requires distinct, existing tracked source files.")
        path.read_text(encoding="utf-8")
        paths.append(relative)
    return MultiEditTarget(root, tuple(paths), head_tree(root), frozenset(untracked(root)))


def verify_multi_edit(target):
    root = target.root
    committed = git_paths(git(root, "diff", *DIFF_FLAGS, "--name-only", "-z",
                              target.baseline, head_tree(root), "--"))
    changed = status(root) | committed | (untracked(root) - target.existing_untracked)
    patch = git(root, "diff", *DIFF_FLAGS, "--binary", target.baseline, "--").decode("utf-8", "replace")
    unexpected = changed - set(target.paths)
    if unexpected:
        return EditVerification(patch, "unexpected_changes",
                                "Unexpected changed paths: " + ", ".join(map(ascii, sorted(unexpected))))
    if not changed or not patch:
        return EditVerification(patch, "missing_change", "The requested edit did not change any named file.")
    return EditVerification(patch, "success", "Only the approved files changed; the diff is saved.")


def check_multi_syntax(target, changed):
    results = []
    performed = {"git diff", "git diff --check"}
    for name in sorted(changed):
        path = target_file(target.root, name)
        if not path.is_file():
            raise ValueError("A coordinated source file was removed. The workspace is preserved for review.")
        checks, passed = syntax_checks(path, path.read_text(encoding="utf-8"))
        performed.update(passed)
        results.extend(checks)
    git(target.root, "diff", "--check", "--")
    results.append("Passed: Git whitespace check.")
    return results, performed
