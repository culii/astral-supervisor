"""Open a linked Spawn world's Git working copy with scoped credentials."""

import os
from pathlib import Path
import sqlite3
import subprocess
from contextlib import closing

from .edit import DIFF_FLAGS, EditError, git, status
from .spawn import CREDENTIAL, PROVIDERS, WORLD, OfficialClient, SpawnError, connection, spawn_directory


# Git invokes this helper for the authenticated operation. It answers the credential protocol
# from the assigned provider's token file and never stores credentials in Git.
CREDENTIAL_HELPER = r"""!f() {
    [ "$1" = get ] || return 0
    protocol= host=
    while IFS= read -r line && [ -n "$line" ]; do
        case "$line" in protocol=*) protocol=${line#*=};; host=*) host=${line#*=};; esac
    done
    [ "$protocol" = https ] && [ "$host" = git.spawn.co ] || return 0
    IFS= read -r token < "$ASTRAL_SPAWN_TOKEN_FILE" || [ -n "$token" ] || return 1
    printf 'username=%s\npassword=%s\n' "$ASTRAL_SPAWN_USERNAME" "$token"
}; f"""


def verified_accounts(directory, client):
    accounts = {}
    database = directory / "enrollment.sqlite3"
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                accounts = dict(db.execute("SELECT provider, username FROM accounts"))
        except (OSError, sqlite3.Error):
            raise SpawnError("Could not read the saved Spawn account assignments.") from None
    for provider in PROVIDERS:
        token_file = directory / provider.lower() / "token"
        if token_file.resolve() != token_file.absolute() or token_file.is_symlink():
            continue
        try:
            identity = client.identity(token_file)
        except (SpawnError, OSError):
            continue
        expected_provider = next((name for name, username in accounts.items()
                                  if identity and identity.handle == f"@@{username}"), provider)
        if identity and expected_provider == provider and (
            provider not in accounts or identity.handle == f"@@{accounts[provider]}"
        ):
            yield provider, identity, token_file


def discover_worlds():
    """Recover editor worlds from provider credentials if the enrollment record is missing."""
    return {world for _, identity, _ in verified_accounts(spawn_directory(), OfficialClient())
            for world, role in identity.worlds.items() if role in {"owner", "admin", "editor"}}


def open_world(app, world, *, client=None, directory=None):
    if not WORLD.fullmatch(world) or CREDENTIAL.search(world):
        raise SpawnError("Enter the linked Spawn world as @owner/world.")
    client = OfficialClient() if client is None else client
    directory = spawn_directory() if directory is None else directory
    for provider, identity, token_file in verified_accounts(directory, client):
        if identity.worlds.get(world) in {"owner", "admin", "editor"}:
            break
    else:
        raise SpawnError(f"Could not verify editor access to {world} with the saved Spawn accounts.")

    owner, name = world[1:].split("/")
    remote = f"https://git.spawn.co/{world}.git"
    checkout = Path(app).resolve() / ".astral" / "worlds" / owner / name
    if checkout.resolve() != checkout.absolute():
        raise SpawnError("The Spawn working copy path points outside Astral’s workspace.")
    if checkout.exists():
        try:
            top = Path(git(checkout, "rev-parse", "--show-toplevel").decode().strip()).resolve()
            origin = git(checkout, "config", "--local", "--get", "remote.origin.url").decode().strip()
        except EditError:
            raise SpawnError("The saved Spawn working copy cannot be opened.") from None
        if top != checkout or origin != remote:
            raise SpawnError("The saved working copy does not match the linked Spawn world.")
    else:
        checkout.parent.mkdir(parents=True, exist_ok=True)
        clone_world(remote, checkout, token_file, identity.handle[2:])
    return checkout, connection(provider, identity, world)


def clone_world(remote, checkout, token_file, username):
    result = spawn_git(["clone", "--", remote, str(checkout)], token_file, username)
    if result.returncode:
        raise SpawnError("Git could not clone the linked Spawn world with the saved account.")


def refresh_world(app, checkout, *, client=None, directory=None):
    """Refresh a clean checkout from authenticated dev without discarding local work."""
    world = dev_world(app, checkout)
    if not world:
        raise SpawnError("The working copy does not match a linked Spawn world.")
    if status(checkout):
        raise SpawnError("Spawn refresh blocked: the working tree has local changes. Files were preserved for inspection.")
    before = git(checkout, "rev-parse", "HEAD").decode().strip()
    client = OfficialClient() if client is None else client
    directory = spawn_directory() if directory is None else directory
    for provider, identity, token_file in verified_accounts(directory, client):
        if identity.worlds.get(world) in {"owner", "admin", "editor"}:
            break
    else:
        raise SpawnError(f"Could not verify editor access to {world}. Check the saved account connection before retrying.")
    remote = f"https://git.spawn.co/{world}.git"
    result = spawn_git(["-C", str(checkout), "fetch", "--no-tags", "--no-recurse-submodules",
                        "--", remote, "refs/heads/main:refs/remotes/origin/main"], token_file, identity.handle[2:])
    if result.returncode:
        raise SpawnError("Spawn refresh failed: could not fetch the current dev revision. No worker was started.")
    try:
        current = git(checkout, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        if status(checkout) or git(checkout, "rev-parse", "HEAD").decode().strip() != before:
            raise SpawnError("Spawn refresh blocked: the workspace changed during the check. Files were preserved.")
        if current != before:
            ancestor = git(checkout, "merge-base", before, current, allowed=(0, 1)).decode().strip()
            if ancestor != before:
                raise SpawnError("Spawn refresh blocked: local commits differ from dev. No reset or rebase was attempted; inspect the local history.")
            git(checkout, "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false",
                "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--no-edit", current)
        if git(checkout, "rev-parse", "HEAD").decode().strip() != current or status(checkout):
            raise SpawnError("Spawn refresh could not confirm a clean checkout at the fetched dev revision.")
    except EditError:
        raise SpawnError("Spawn refresh could not safely fast-forward the working copy. Inspect the preserved workspace before retrying.") from None
    return (f"Spawn dev verified for {world}: {current[:12]} ({provider} · {identity.handle}). "
            + (f"Refreshed from {before[:12]}." if current != before else "Working copy was already current."))


def spawn_git(args, token_file, username):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        ASTRAL_SPAWN_TOKEN_FILE=str(token_file), ASTRAL_SPAWN_USERNAME=username,
    )
    try:
        return subprocess.run(
            ["git", "-c", "credential.helper=", "-c", f"credential.helper={CREDENTIAL_HELPER}",
             "-c", "http.followRedirects=false", "-c", "core.hooksPath=" + os.devnull, *args],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SpawnError("Git could not contact the linked Spawn world.") from None


def dev_world(app, checkout):
    root = Path(app).resolve() / ".astral" / "worlds"
    checkout = Path(checkout).resolve()
    if not checkout.is_relative_to(root):
        return None
    world = "@" + checkout.relative_to(root).as_posix()
    if not WORLD.fullmatch(world) or CREDENTIAL.search(world):
        return None
    remote = f"https://git.spawn.co/{world}.git"
    origin = git(checkout, "config", "--local", "--get", "remote.origin.url", allowed=(0, 1))
    return world if origin.decode().strip() == remote else None


def inspect_dev_checkout(app, world):
    """Use only a clean local checkout whose HEAD matches the current Spawn dev ref."""
    if not WORLD.fullmatch(world) or CREDENTIAL.search(world):
        return None
    checkout = Path(app).resolve() / ".astral" / "worlds" / world[1:].lower()
    if checkout.resolve() != checkout or not checkout.is_dir():
        return None
    try:
        if dev_world(app, checkout) != world.lower() or status(checkout):
            return None
        if Path(git(checkout, "rev-parse", "--show-toplevel").decode().strip()).resolve() != checkout:
            return None
        head = git(checkout, "rev-parse", "HEAD").decode().strip()
        for _, identity, token_file in verified_accounts(spawn_directory(), OfficialClient()):
            if world in identity.worlds:
                result = spawn_git(["-C", str(checkout), "ls-remote", "--exit-code",
                                    f"https://git.spawn.co/{world}.git", "refs/heads/main"],
                                   token_file, identity.handle[2:])
                if not result.returncode and result.stdout.split() == [head.encode("ascii"), b"refs/heads/main"]:
                    if not status(checkout) and git(checkout, "rev-parse", "HEAD").decode().strip() == head:
                        return checkout, head
    except (ValueError, OSError):
        return None
    return None


def send_to_dev(app, checkout, relative, patch, base):
    """Push exactly the verified file set to Spawn's dev branch using the linked account."""
    paths = (relative,) if isinstance(relative, str) else tuple(relative)
    if not paths or len(paths) > 4 or len(set(paths)) != len(paths):
        raise SpawnError("The verified dev edit needs one to four distinct files.")
    world = dev_world(app, checkout)
    if not world or not patch:
        raise SpawnError("A verified edit in a linked Spawn working copy is required.")
    remote = f"https://git.spawn.co/{world}.git"
    if git(checkout, "remote", "get-url", "--push", "origin").decode().strip() != remote:
        raise SpawnError("The working copy's push destination does not match Spawn.")
    if (git(checkout, "rev-parse", "HEAD").decode().strip() != base or
            status(checkout) != set(paths) or git(checkout, "diff", "--cached", "--name-only")):
        raise SpawnError("The working copy changed after verification. The dev push was skipped.")
    if git(checkout, "diff", *DIFF_FLAGS, "--binary", base, "--").decode("utf-8", "replace") != patch:
        raise SpawnError("The current diff differs from the verified edit. The dev push was skipped.")
    for _, identity, token_file in verified_accounts(spawn_directory(), OfficialClient()):
        if identity.worlds.get(world) in {"owner", "admin", "editor"}:
            username = identity.handle[2:]
            break
    else:
        raise SpawnError("Could not verify editor access for the dev push.")

    def remote_head():
        result = spawn_git(["-C", str(app), "ls-remote", "--exit-code", remote, "refs/heads/main"],
                           token_file, username)
        fields = result.stdout.split()
        if result.returncode or len(fields) != 2 or fields[1] != b"refs/heads/main":
            raise SpawnError("Could not verify Spawn dev's current revision.")
        return fields[0].decode("ascii")

    if remote_head() != base:
        raise SpawnError("Spawn dev has new changes. Sync the working copy before sending this edit.")
    git(checkout, "-c", f"user.name={username}", "-c", f"user.email={username}@users.noreply.invalid",
        "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
        "--literal-pathspecs", "commit", "--only", "-m", "Update verified files for Spawn dev", "--", *paths)
    commit = git(checkout, "rev-parse", "HEAD").decode().strip()
    if (git(checkout, "rev-parse", "HEAD^").decode().strip() != base or
            git(checkout, "diff", *DIFF_FLAGS, "--binary", base, commit, "--").decode("utf-8", "replace") != patch):
        raise SpawnError("The local commit differs from the verified edit. The dev push was skipped.")
    try:
        spawn_git(["-C", str(checkout), "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
                   "--", remote, f"{commit}:refs/heads/main"], token_file, username)
    except SpawnError:
        # The server might have accepted the push before the connection closed.
        pass
    try:
        if remote_head() == commit:
            return f"Spawn dev updated to {commit[:12]}. https://www.spawn.co/{world}@dev"
    except SpawnError:
        pass
    raise SpawnError(f"Spawn dev push could not be confirmed. Local commit: {commit}.")
