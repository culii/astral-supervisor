"""Local Spawn invite handling and verification."""

from contextlib import closing
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


ORIGIN = "https://www.spawn.co"
PROVIDERS = ("Codex", "Claude")
CREDENTIAL = re.compile(r"\b(?:sbk|sak)_[a-z0-9_-]+", re.I)
WORLD = re.compile(r"(?<![\w@])@[a-z0-9_-]+/[a-z0-9_-]+", re.I)
HANDLE = re.compile(r"@@[a-z0-9_]{1,30}")


class SpawnError(ValueError):
    pass


@dataclass(frozen=True)
class Join:
    invite: str = field(repr=False)
    world: str
    reconnect_handle: str | None = None


def parse_join(text: str) -> Join | None:
    text = text.replace("\\_", "_")
    secrets = set(CREDENTIAL.findall(text))
    if not secrets:
        if re.search(r"joining .{1,120} on Spawn|spawn login\s+--(?:invite|reconnect)", text, re.I):
            raise SpawnError("Paste a fresh Spawn join prompt with its complete invite.")
        return None
    invites = {value for value in secrets if value.startswith("sbk_") and len(value) >= 12}
    if len(invites) != 1:
        raise SpawnError("Paste a Spawn join prompt containing one complete invite.")
    world = WORLD.search(CREDENTIAL.sub("", text))
    if not world:
        raise SpawnError("Paste the Spawn prompt copied from the target world’s code page.")
    reconnect = None
    invite = next(iter(invites))
    if re.search(r"spawn login\s+--reconnect\s+" + re.escape(invite), text):
        handles = set(HANDLE.findall(CREDENTIAL.sub("", text)))
        if len(handles) != 1:
            raise SpawnError("Include the exact @@handle that this reconnect code belongs to.")
        reconnect = handles.pop()
    return Join(invite, world.group().lower(), reconnect)


@dataclass(frozen=True)
class Identity:
    handle: str
    worlds: dict[str, str]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# The documented CLI receives its normal arguments inside Bun. The invite travels over stdin
# so it never appears in the OS command line or a subprocess exception's command.
LOGIN_SCRIPT = """
const args = JSON.parse(await Bun.stdin.text());
const entry = process.argv[process.argv.length - 1];
process.argv = [process.execPath, entry, ...args];
await import(require("node:url").pathToFileURL(entry).href);
"""


class OfficialClient:
    def __init__(self):
        self.bun = shutil.which("bun")
        self.entry = (Path(os.environ.get("BUN_INSTALL", Path.home() / ".bun")).absolute()
                      / "install/global/node_modules/@spawnco/client/loader/spawn.mjs")

    def identity(self, token_file):
        if not token_file.exists():
            return None
        token = token_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"sak_[a-zA-Z0-9_-]+", token):
            raise SpawnError("Spawn credential needs reconnect.")
        request = Request(ORIGIN + "/api/agent/v1/me", headers={"Authorization": f"Bearer {token}"})
        try:
            with build_opener(NoRedirect()).open(request, timeout=15) as response:
                data = json.loads(response.read(2_000_000))
            handle = data["handle"]
            if data["actorClass"] != "agent" or not HANDLE.fullmatch(handle) or CREDENTIAL.search(handle):
                raise ValueError
            worlds = {}
            for world in data["worlds"]:
                address = world["address"]
                if WORLD.fullmatch(address) and not CREDENTIAL.search(address):
                    role = world.get("standing")
                    worlds[address.lower()] = role if role in ("owner", "admin", "editor", "viewer") else "unknown"
            return Identity(handle, worlds)
        except HTTPError as error:
            if error.code == 401:
                raise SpawnError("Spawn credential needs reconnect.") from None
            raise SpawnError("Spawn identity check unavailable.") from None
        except (OSError, ValueError, KeyError, TypeError):
            raise SpawnError("Spawn identity check unavailable.") from None

    def join(self, join, token_file, username):
        if not self.bun or not self.entry.is_file():
            raise SpawnError("Install Bun and Spawn’s official client before submitting a fresh world invite.")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith(("SPAWN_", "BUN_", "NODE_"))}
        env.update(SPAWN_TOKEN_FILE=str(token_file), SPAWN_ORIGIN=ORIGIN,
                   SPAWN_CLIENT_CACHE_DIR=str(token_file.parent / "client-cache"))
        args = ["login", "--reconnect" if join.reconnect_handle else "--invite", join.invite]
        if username and not join.reconnect_handle:
            args += ["--username", username]
        try:
            result = subprocess.run(
                [self.bun, "-e", LOGIN_SCRIPT, "--", str(self.entry)],
                input=json.dumps(args), encoding="utf-8", errors="replace",
                capture_output=True, cwd=token_file.parent, env=env, timeout=110,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unconfirmed"
        if result.returncode and re.search(r"\b(?:invite|reconnect)_(?:expired|used)\b",
                                           result.stderr + result.stdout):
            return "expired"
        return "unconfirmed"


def available_providers():
    return [name for name in PROVIDERS if shutil.which(name.lower())]


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.resolve() != path.absolute():
        raise SpawnError("Spawn credential storage must be a local directory without redirects.")
    if os.name == "nt":
        result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                capture_output=True, text=True, timeout=10)
        sid = next(csv.reader(result.stdout.splitlines()), [])[-1:] if result.returncode == 0 else []
        if not sid or not re.fullmatch(r"S-1-[0-9-]+", sid[0]):
            raise SpawnError("Could not verify the Windows user for Spawn credential storage.")
        result = subprocess.run(["icacls", str(path), "/inheritance:r",
                                 "/grant:r", f"*{sid[0]}:(OI)(CI)F"],
                                capture_output=True, timeout=10)
        if result.returncode:
            raise SpawnError("Could not restrict Spawn credential storage.")
    else:
        path.chmod(0o700)


def spawn_directory():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "Astral" / "Spawn"


def saved_worlds():
    """Read the last verified world addresses without opening credential files."""
    database = spawn_directory() / "enrollment.sqlite3"
    if not database.is_file():
        return set()
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            return {world for (world,) in db.execute("SELECT DISTINCT world FROM enrollment WHERE state='verified'")
                    if WORLD.fullmatch(world) and not CREDENTIAL.search(world)}
    except (OSError, sqlite3.Error):
        return set()


def saved_links():
    """Return offline enrollment metadata, with a fallback for older verified invites."""
    database = spawn_directory() / "enrollment.sqlite3"
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        links = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='verified_links'").fetchone():
            for world, provider, handle, permission, checked in db.execute("SELECT * FROM verified_links"):
                links[world, provider] = (handle, permission, checked)
        accounts = dict(db.execute("SELECT provider, username FROM accounts"))
        for world, provider in db.execute("SELECT DISTINCT world, provider FROM enrollment WHERE state='verified'"):
            username = accounts.get(provider)
            links.setdefault((world, provider), (f"@@{username}" if username else None, None, None))
    return [
        (world, provider, handle if handle and HANDLE.fullmatch(handle) and not CREDENTIAL.search(handle) else None,
         permission if permission in ("owner", "admin", "editor", "viewer") else None, checked)
        for (world, provider), (handle, permission, checked) in sorted(links.items())
        if world and WORLD.fullmatch(world) and not CREDENTIAL.search(world) and provider in PROVIDERS
    ]


def save_verified_link(db, provider, identity, world):
    db.execute("""INSERT OR REPLACE INTO verified_links VALUES (?, ?, ?, ?, ?)""",
               (world, provider, identity.handle, identity.worlds[world], datetime.now(timezone.utc).isoformat()))


def enroll(join, *, client=None, providers=None, directory=None, notify=lambda message: None):
    """Serialize enrollment and retain reservations across interrupted joins."""
    client = OfficialClient() if client is None else client
    if isinstance(client, OfficialClient) and (not client.bun or not client.entry.is_file()):
        raise SpawnError("Install Bun and Spawn’s official client before submitting a fresh world invite.")
    providers = available_providers() if providers is None else providers
    directory = Path(directory) if directory is not None else spawn_directory()
    private_directory(directory)
    digest = hashlib.sha256(join.invite.encode()).hexdigest()
    with closing(sqlite3.connect(directory / "enrollment.sqlite3", timeout=2)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS enrollment (
                   fingerprint TEXT PRIMARY KEY, world TEXT, provider TEXT, state TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS accounts (provider TEXT PRIMARY KEY, username TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS verified_links (
                   world TEXT, provider TEXT, handle TEXT, permission TEXT, checked_at TEXT,
                   PRIMARY KEY (world, provider))""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            identities, tokens, unavailable = {}, {}, set()
            for provider in PROVIDERS:
                folder = directory / provider.lower()
                private_directory(folder)
                token = tokens[provider] = folder / "token"
                if token.is_symlink() or token.resolve() != token.absolute():
                    raise SpawnError("Spawn credential files must remain in their provider directory.")
                try:
                    identities[provider] = client.identity(token)
                except (SpawnError, OSError):
                    identities[provider] = None
                    unavailable.add(provider)
            linked = {p: i for p, i in identities.items() if i and join.world in i.worlds}
            if len({i.handle for i in identities.values() if i}) != sum(i is not None for i in identities.values()):
                raise SpawnError("The provider credentials resolve to the same Spawn account. Enrollment is paused.")
            accounts = dict(db.execute("SELECT provider, username FROM accounts"))
            for provider, identity in identities.items():
                if identity and provider in accounts and identity.handle != f"@@{accounts[provider]}":
                    raise SpawnError("A provider credential resolves to a different Spawn account. Enrollment is paused.")
                if identity and any(name != provider and identity.handle == f"@@{username}"
                                    for name, username in accounts.items()):
                    raise SpawnError("This Spawn account belongs to the other provider. Enrollment is paused.")
            for provider, identity in linked.items():
                save_verified_link(db, provider, identity, join.world)
                db.execute("UPDATE enrollment SET state='verified' WHERE world=? AND provider=? AND state IN ('pending', 'uncertain')",
                           (join.world, provider))
            pending = db.execute("SELECT provider, state FROM enrollment WHERE world=? AND state IN ('pending', 'uncertain')",
                                 (join.world,)).fetchone()
            if len(linked) == 2:
                return ("\n".join(connection(provider, identity, join.world) for provider, identity in linked.items())
                        + NEXT_ACTIONS)
            prior = db.execute("SELECT provider, state FROM enrollment WHERE fingerprint=?", (digest,)).fetchone()
            if prior and prior[1] == "verified" and prior[0] in linked:
                return connection(prior[0], linked[prior[0]], join.world) + NEXT_ACTIONS
            if prior and prior[1] == "expired":
                return "Spawn invite expired or already used. Paste a fresh world invite."
            recovering = pending and pending[1] == "uncertain" and (
                (join.reconnect_handle and join.reconnect_handle[2:] == accounts.get(pending[0]))
                or (not join.reconnect_handle and identities[pending[0]] is not None)
            )
            if pending and not recovering:
                return f"{pending[0]} join could not be confirmed after checking its account. Enrollment is paused for {join.world}."
            if prior:
                return "This invite was already submitted. Paste a fresh world invite."
            if join.reconnect_handle:
                account = db.execute("SELECT provider FROM accounts WHERE username=?",
                                     (join.reconnect_handle[2:],)).fetchone()
                candidates = [account[0]] if account and account[0] in providers and not identities[account[0]] else []
            else:
                candidates = [p for p in PROVIDERS if p in providers and p not in linked and p not in unavailable]
            busy = {row[0] for row in db.execute("SELECT provider FROM enrollment WHERE state='pending'")}
            candidates = [p for p in candidates if p not in busy]
            if recovering:
                candidates = [p for p in candidates if p == pending[0]]
            if not candidates:
                return "No eligible provider for this Spawn invite. Check provider availability or reconnect its existing account."
            provider = candidates[0]
            identity = identities[provider]
            account = db.execute("SELECT username FROM accounts WHERE provider=?", (provider,)).fetchone()
            username = identity.handle[2:] if identity else account[0] if account else f"astral_{provider.lower()}_{uuid4().hex[:10]}"
            db.execute("INSERT OR REPLACE INTO accounts VALUES (?, ?)", (provider, username))
            db.execute("INSERT INTO enrollment VALUES (?, ?, ?, 'pending')", (digest, join.world, provider))
        notify(f"Linking {provider} to {join.world} on Spawn…")
        try:
            verdict = client.join(join, tokens[provider], None if identity else username)
        except (SpawnError, OSError, subprocess.TimeoutExpired):
            verdict = "unconfirmed"
        try:
            verified = client.identity(tokens[provider])
        except (SpawnError, OSError):
            verified = None
        other_handles = {item.handle for name, item in identities.items() if item and name != provider}
        if verified and verified.handle == f"@@{username}" and verified.handle not in other_handles and join.world in verified.worlds:
            with db:
                db.execute("UPDATE enrollment SET state='verified' WHERE fingerprint=?", (digest,))
                save_verified_link(db, provider, verified, join.world)
            return connection(provider, verified, join.world) + NEXT_ACTIONS
        if verdict == "expired":
            with db:
                db.execute("UPDATE enrollment SET state='expired' WHERE fingerprint=?", (digest,))
            return f"{provider}: Spawn invite expired or already used. Paste a fresh world invite."
        with db:
            db.execute("UPDATE enrollment SET state='uncertain' WHERE fingerprint=? AND state='pending'", (digest,))
        return f"{provider} join could not be confirmed after checking its account. Enrollment is paused for {join.world}."


def connection(provider, identity, world):
    return f"{provider} · {identity.handle} · {world} · verified · permission: {identity.worlds[world]}"


NEXT_ACTIONS = "\nNext objective: Help me build or Join a game."
