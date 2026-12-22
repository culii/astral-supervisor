"""Validate and inspect the Git working tree for a single-file edit."""

from dataclasses import dataclass
import os
from pathlib import Path
from shutil import copymode
import subprocess
from tempfile import NamedTemporaryFile


class EditError(ValueError):
    """The requested edit could not be prepared or verified."""


def git(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> bytes:
    try:
        result = subprocess.run(
            ["git", "--no-pager", "-C", str(root), *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
    except OSError as error:
        raise EditError("Could not start Git.") from error
    if result.returncode not in allowed:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise EditError(detail or f"Git {args[0]} failed.")
    return result.stdout


def git_paths(output: bytes) -> set[str]:
    return set(output.decode("utf-8", errors="surrogateescape").split("\0")) - {""}


def head_tree(root: Path) -> str:
    head = git(root, "rev-parse", "--verify", "-q", "HEAD^{tree}", allowed=(0, 1))
    if not head:
        head = git(root, "hash-object", "-t", "tree", "--stdin")
    return head.decode("ascii").strip()


def status(root: Path) -> set[str]:
    output = git(
        root, "status", "--porcelain=v1", "-z", "--no-renames",
        "--untracked-files=all", "--ignore-submodules=none",
    )
    return {entry[3:] for entry in git_paths(output)}


def untracked(root: Path) -> set[str]:
    # Include ignored files so a newly created ignored file cannot go unnoticed.
    return git_paths(git(root, "ls-files", "--others", "-z"))


def target_file(root: Path, relative: str) -> Path:
    path = Path(relative)
    if (
        path.anchor
        or not path.parts
        or any(part == ".." or part.casefold() == ".git" for part in path.parts)
    ):
        raise EditError("The expected file must be a relative path inside the Git worktree.")
    full_path = root / path
    try:
        resolved = full_path.resolve()
        if not resolved.is_relative_to(root) or resolved != full_path:
            raise EditError("The expected path must directly identify a file inside the repo.")
        if full_path.is_symlink() or (full_path.exists() and not full_path.is_file()):
            raise EditError("The expected path must identify a regular file.")
    except (OSError, RuntimeError) as error:
        raise EditError("Could not resolve the expected file.") from error
    return full_path


def contains_line(path: Path, line: str) -> bool:
    try:
        with path.open(encoding="utf-8", newline=None) as file:
            return any(candidate.removesuffix("\n") == line for candidate in file)
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError) as error:
        raise EditError("Could not read the expected file as UTF-8 text.") from error


def replace_file_text(path: Path, text: str, newline: str):
    """Publish the exact UTF-8 replacement only after its full contents are written."""
    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, encoding="utf-8", newline=newline,
                                mode="w", delete=False) as file:
            staged = Path(file.name)
            file.write(text)
        copymode(path, staged)
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


@dataclass(frozen=True)
class EditTarget:
    root: Path
    relative: str
    line: str
    baseline: str
    existing_untracked: set[str]


def prepare_edit(project: Path, relative: str, line: str) -> EditTarget:
    if "\n" in line or "\r" in line:
        raise EditError("The verification rule must specify a single line.")
    try:
        root = Path(git(project, "rev-parse", "--show-toplevel").decode("utf-8").rstrip("\r\n")).resolve()
    except (EditError, UnicodeError) as error:
        raise EditError("The project must be a Git working tree.") from error
    expected = target_file(root, relative)
    relative = expected.relative_to(root).as_posix()
    if status(root):
        raise EditError("The Git working tree must be clean before running Codex.")
    ignored = untracked(root)
    if relative in ignored:
        raise EditError("The expected file is ignored by Git.")
    if contains_line(expected, line):
        raise EditError("The expected line already exists in the target file.")
    return EditTarget(root, relative, line, head_tree(root), ignored)


@dataclass(frozen=True)
class EditVerification:
    diff: str
    outcome: str
    diagnostic: str


DIFF_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
    "--ignore-submodules=none",
)


def verify_edit(target: EditTarget) -> EditVerification:
    root = target.root
    current_tree = head_tree(root)
    committed = git_paths(git(
        root, "diff", *DIFF_FLAGS, "--name-only", "-z",
        target.baseline, current_tree, "--",
    ))
    new_untracked = untracked(root) - target.existing_untracked
    changed = status(root) | committed | new_untracked
    # Git can report a different case for the same Windows filename.
    expected = {path for path in changed if Path(path) == Path(target.relative)}
    patch = git(root, "diff", *DIFF_FLAGS, "--binary", target.baseline, "--")
    if expected & new_untracked:
        try:
            target_file(root, target.relative)
        except EditError:
            pass
        else:
            patch += git(
                root, "diff", "--no-index", "--no-ext-diff", "--no-color", "--binary",
                "--", "/dev/null", target.relative, allowed=(0, 1),
            )
    diff = patch.decode("utf-8", errors="replace")
    unexpected = sorted(changed - expected)
    if unexpected:
        paths = ", ".join(ascii(path) for path in unexpected)
        return EditVerification(diff, "unexpected_changes", f"Unexpected changed paths: {paths}")
    try:
        has_line = contains_line(target_file(root, target.relative), target.line)
    except EditError as error:
        return EditVerification(diff, "missing_change", str(error))
    if not expected or not has_line:
        return EditVerification(diff, "missing_change", "The expected file change or exact line is missing.")
    return EditVerification(diff, "success", "Only the expected file changed and it contains the exact line.")
