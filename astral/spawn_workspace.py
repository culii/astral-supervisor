"""Open a linked Spawn world's Git working copy with scoped credentials."""

import os
from pathlib import Path
import sqlite3
import subprocess
from contextlib import closing

from .edit import EditError, git
from .spawn import CREDENTIAL, PROVIDERS, WORLD, OfficialClient, SpawnError, connection, spawn_directory


# Git invokes this helper only for the clone. It answers the credential protocol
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
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        ASTRAL_SPAWN_TOKEN_FILE=str(token_file), ASTRAL_SPAWN_USERNAME=username,
    )
    try:
        result = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", f"credential.helper={CREDENTIAL_HELPER}",
             "-c", "http.followRedirects=false", "clone", "--", remote, str(checkout)],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SpawnError("Git could not open the linked Spawn world.") from None
    if result.returncode:
        raise SpawnError("Git could not clone the linked Spawn world with the saved account.")
