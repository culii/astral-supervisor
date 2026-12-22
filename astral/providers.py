"""Adapters available to the supervisor and its separately selected model."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Callable

from .edit import EditError, git, target_file
from .models import ModelSettingsError, model_id, pick_model
from .runner import ProcessResult, resolve_codex, run_codex
from .spawn import CREDENTIAL
from .settings_io import save_preferences


SETTINGS = Path(".astral") / "supervisor.json"
DEFAULT_ASTRA = "gpt-6.3-astra"
SUPERVISOR_CONTEXT_LIMIT = 16_000


@dataclass(frozen=True)
class Provider:
    label: str
    run: Callable[..., ProcessResult]
    default: str
    accepts_images: bool = False
    executable: str | None = None


def provider_availability(provider):
    if provider.executable is None:
        return "Unchecked"
    if provider.run is run_codex:
        try:
            resolve_codex()
        except OSError:
            return "Unavailable · CLI not found"
        return "CLI found · Sign-in unchecked"
    return "CLI found · Sign-in unchecked" if shutil.which(provider.executable) else "Unavailable · CLI not found"


def claude_context(workspace, prompt):
    """Limit the tool-free supervisor to tracked filenames, named files and the active diff."""
    try:
        names = git(workspace, "ls-files", "-z").decode("utf-8", errors="replace").split("\0")
        diff = git(workspace, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--",
                   allowed=(0, 128)).decode("utf-8", errors="replace")
    except EditError:
        return ""
    allowed = (".py", ".js", ".ts", ".jsx", ".tsx", ".md", ".txt", ".yml", ".yaml", ".html", ".css")
    public_names = [name for name in names if name.endswith(allowed) and not name.startswith(".")]
    objective = prompt.partition("\n")[0]
    named = sorted((entry for entry in public_names if entry in prompt), key=lambda name: name not in objective)
    excerpts = []
    for name in named[:5]:
        try:
            with target_file(workspace, name).open(encoding="utf-8") as file:
                value = file.read(2201)
                excerpts.append(name + "\n" + value[:2200] + ("\n[excerpt]" if len(value) > 2200 else ""))
        except (OSError, ValueError):
            continue
    context = "\n\nNamed-file excerpts\n" + "\n\n".join(excerpts) if excerpts else ""
    if diff:
        context = "\n\nWorking diff\n" + diff[:3500] + ("\n[excerpt]" if len(diff) > 3500 else "") + context
    paths = "\n".join(public_names)
    context += "\n\nTracked paths\n" + paths[:1400] + ("\n[excerpt]" if len(paths) > 1400 else "")
    return CREDENTIAL.sub("[redacted]", context[:SUPERVISOR_CONTEXT_LIMIT])


def run_claude(workspace, prompt, output, timeout, *, sandbox, model):
    if sandbox != "read-only":
        raise ValueError("Claude Code is configured for supervision only.")
    executable = shutil.which("claude.exe" if os.name == "nt" else "claude")
    if not executable:
        return ProcessResult(1, tool_failure="Install and sign in to the native Claude Code CLI to use this supervisor.",
                             dispatch_failed=True)
    flags = [
        executable, "--print", "--output-format", "json", "--model", model_id(model),
        "--safe-mode", "--restricted", "--tools", "", "--disallowedTools", "*",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--no-chrome", "--no-session-persistence",
    ]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("SPAWN_")}
    content = CREDENTIAL.sub("[redacted]", prompt) + (
        "\nUse the provided project context. You have no tools and cannot open referenced paths. "
        "If the evidence is incomplete, say what is missing."
    ) + claude_context(workspace, prompt)
    try:
        result = subprocess.run(flags, input=content, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=timeout, cwd=output.parent, env=env)
    except subprocess.TimeoutExpired:
        return ProcessResult(1, timed_out=True, prompt_chars=len(content))
    except OSError:
        return ProcessResult(1, tool_failure="Could not start the Claude Code supervisor.",
                             dispatch_failed=True, prompt_chars=len(content))
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = None
    counts = data.get("usage") if isinstance(data, dict) else None
    usage = None
    if isinstance(counts, dict):
        fields = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
                  "cache_read_input_tokens": "cached_input_tokens", "cache_creation_input_tokens": "cache_write_input_tokens"}
        usage = {target: counts[key] for key, target in fields.items()
                 if type(counts.get(key)) is int and counts[key] >= 0} or None
    if (result.returncode or not isinstance(data, dict) or data.get("is_error")
            or not isinstance(data.get("result"), str)):
        return ProcessResult(result.returncode or 1, tool_failure="Claude Code did not complete the supervisor stage. Check its sign-in and model access.",
                             prompt_chars=len(content), observed_usage=usage)
    output.write_text(CREDENTIAL.sub("[redacted]", data["result"]), encoding="utf-8")
    models = data.get("modelUsage")
    actual = model_id(next(iter(models))) if isinstance(models, dict) and len(models) == 1 else None
    return ProcessResult(0, usage=usage, actual_model=actual, prompt_chars=len(content))


PROVIDERS = {
    "codex": Provider("Codex", run_codex, DEFAULT_ASTRA, accepts_images=True, executable="codex"),
    "claude": Provider("Claude Code", run_claude, "sonnet", executable="claude"),
}


@dataclass(frozen=True)
class Supervisor:
    provider: str = "codex"
    model: str | None = None

    def selected_model(self, catalog=()):
        if self.model is not None:
            return self.model
        if self.provider == "codex" and catalog:
            if DEFAULT_ASTRA in catalog:
                return DEFAULT_ASTRA
            return pick_model(catalog, "deep")
        return PROVIDERS[self.provider].default


def validate_supervisor(provider, model):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ModelSettingsError("Choose an available supervisor provider.")
    if model in (None, ""):
        return Supervisor(provider)
    return Supervisor(provider, model_id(model))


def load_supervisor(app):
    try:
        data = json.loads((app / SETTINGS).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Supervisor()
    except (OSError, ValueError) as error:
        raise ModelSettingsError("Could not read the supervisor settings.") from error
    if not isinstance(data, dict):
        raise ModelSettingsError("Supervisor settings must be a JSON object.")
    return validate_supervisor(data.get("provider"), data.get("model"))


def save_supervisor(app, provider, model):
    selection = validate_supervisor(provider, model)
    save_preferences(app, {SETTINGS: asdict(selection)})
    return selection
