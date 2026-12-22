"""Launch Codex and extract reported model information and token counts."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

from .models import model_id


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int
    timed_out: bool = False
    usage: dict[str, int] | None = None
    actual_model: str | None = None
    model_rejected: bool = False
    tool_failure: str | None = None
    actual_effort: str | None = None
    dispatch_failed: bool = False
    prompt_chars: int | None = None
    observed_usage: dict[str, int] | None = None


def resolve_codex() -> str:
    if os.name != "nt":
        executable = shutil.which("codex")
        if executable:
            return executable
    else:
        executable = shutil.which("codex.exe")
        if executable and Path(executable).suffix.lower() == ".exe":
            return executable

        # A global npm install can put only a batch shim on PATH. Locate the
        # native binary so the command still runs directly without a shell.
        shim = shutil.which("codex.cmd")
        if shim:
            npm_root = Path(shim).parent / "node_modules" / "@openai"
            package = npm_root / "codex"
            for arch, target in (
                ("x64", "x86_64-pc-windows-msvc"),
                ("arm64", "aarch64-pc-windows-msvc"),
            ):
                native_package = f"codex-win32-{arch}"
                for root in (
                    package / "node_modules" / "@openai" / native_package,
                    npm_root / native_package,
                    package,
                ):
                    binary = root / "vendor" / target / "codex" / "codex.exe"
                    if binary.is_file():
                        return str(binary)

    raise FileNotFoundError("Codex executable was not found on PATH.")


MODEL_REJECTION = re.compile(
    r"\b(?:model_not_found|unsupported_model|invalid_model|model_not_allowed|model_access_denied)\b"
    r"|\b(?:unknown|unsupported|invalid|unrecognized) model\b"
    r"|\bmodel\b.{0,240}\b(?:does not exist|not found|not supported|not available|unavailable"
    r"|not enabled|not allowed|not permitted|access denied)\b"
    r"|\b(?:do not|does not|don't|doesn't) have access to (?:this |the )?model\b",
    re.IGNORECASE,
)

TOOL_FAILURES = (
    (
        re.compile(r"\bapp runtime provisioning service is unavailable\b", re.IGNORECASE),
        "Codex reported that its Windows execution runtime provisioning service is unavailable.",
    ),
    (
        re.compile(
            r"\b(?:sandbox_startup_failed|sandbox_setup_failed|sandbox_unavailable)\b"
            r"|\b(?:could not|failed to) (?:start|initialize|launch|provision|set up) "
            r"(?:the )?(?:(?:windows|workspace) )?sandbox\b"
            r"|\bsandbox (?:startup|setup(?: refresh)?) (?:failed|failure)\b"
            r"|\bsandbox (?:could not|failed to) (?:start|initialize|launch)\b"
            r"|\bwindows sandbox failed: (?:open sandbox provisioning service"
            r"|registered core process has no package identity)",
            re.IGNORECASE,
        ),
        "Codex reported a sandbox startup failure.",
    ),
    (
        re.compile(
            r"\b(?:approval_failed|approval_denied|approval_rejected)\b"
            r"|\bapproval(?: request(?: for [^.\r\n]{1,80}?)?)? "
            r"(?:was )?(?:failed|denied|rejected)\b"
            r"|\b(?:could not|failed to) (?:request|obtain) approval\b"
            r"|\bapproval policy is never; reject command\b",
            re.IGNORECASE,
        ),
        "Codex reported that the approval request failed or was denied.",
    ),
)


def explicit_tool_failure(detail: object) -> str | None:
    if isinstance(detail, str):
        for pattern, diagnostic in TOOL_FAILURES:
            if pattern.search(detail):
                return diagnostic
    return None


def read_events(stdout) -> tuple[dict[str, int] | None, str | None, bool, str | None]:
    return _read_events(stdout)[:4]


def reported_effort(value):
    return value if value in ("minimal", "low", "medium", "high", "xhigh") else None


def _read_events(stdout):
    fields = (
        "input_tokens",
        "cached_input_tokens",
        "uncached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    )
    usage = None
    actual_model = None
    actual_effort = None
    rejected = False
    tool_failure = None
    for line in stdout:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type in ("thread.started", "turn.started", "turn.completed"):
            actual_effort = reported_effort(event.get("reasoning_effort", event.get("effort"))) or actual_effort
            reported = event.get("actual_model", event.get("model"))
            if reported is not None:
                try:
                    actual_model = model_id(reported)
                except ValueError:
                    pass
        if event_type in ("error", "turn.failed"):
            error = event.get("error", event)
            if isinstance(error, dict):
                for detail in (error.get("code"), error.get("message")):
                    tool_failure = tool_failure or explicit_tool_failure(detail)
                    if isinstance(detail, str) and MODEL_REJECTION.search(detail):
                        rejected = True
        if event_type == "item.completed" and tool_failure is None:
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "command_execution":
                if item.get("status") == "failed" or item.get("exit_code") not in (None, 0):
                    tool_failure = explicit_tool_failure(item.get("aggregated_output"))
        if event_type != "turn.completed":
            continue
        rejected = False
        reported = event.get("actual_model", event.get("model"))
        if reported is not None:
            try:
                actual_model = model_id(reported)
            except ValueError:
                pass
        counts = event.get("usage")
        if isinstance(counts, dict):
            numeric_counts = {
                field: counts[field]
                for field in fields
                if type(counts.get(field)) is int and counts[field] >= 0
            }
            if numeric_counts:
                usage = numeric_counts
    return usage, actual_model, rejected, tool_failure, actual_effort


def session_model(stdout, home=None):
    return session_metadata(stdout, home)[0]


def session_metadata(stdout, home=None):
    """Read model metadata only for the thread started by this subprocess.

    Some Codex exec versions omit the model in JSON completion events but
    report it in their own turn_context. Never copy raw session data to history.
    """
    threads = set()
    for line in stdout:
        try:
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") == "thread.started":
                identifier = event.get("thread_id")
                if isinstance(identifier, str) and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", identifier):
                    threads.add(identifier)
        except (ValueError, RecursionError):
            continue
    if len(threads) != 1:
        return None, None
    root = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    try:
        paths = list(root.glob(f"*/*/*/*{next(iter(threads))}.jsonl"))
        if len(paths) != 1:
            return None, None
        with paths[0].open("r", encoding="utf-8") as stream:
            lines = stream.read(4 * 1024 * 1024).splitlines()
        reported = None
        effort = None
        for line in lines:
            try:
                event = json.loads(line)
                if isinstance(event, dict) and event.get("type") == "turn_context":
                    payload = event.get("payload")
                    if isinstance(payload, dict):
                        if payload.get("model") is not None:
                            reported = model_id(payload["model"])
                        effort = reported_effort(payload.get("reasoning_effort", payload.get("effort"))) or effort
            except (ValueError, RecursionError):
                continue
        return reported, effort
    except (OSError, ValueError):
        return None, None


def run_codex(
    workspace: Path, prompt: str, last_message: Path, timeout: float,
    *, sandbox: str = "read-only", model: str | None = None, images: tuple[Path, ...] = (),
    effort: str | None = None, output_schema: Path | None = None,
) -> ProcessResult:
    command = [
        resolve_codex(),
        "exec",
        "--sandbox",
        sandbox,
        "--json",
        "--output-last-message",
        str(last_message),
    ]
    if model is not None:
        command.extend(("--model", model_id(model)))
    if output_schema is not None:
        command.extend(("--output-schema", str(output_schema.resolve())))
    if effort is not None:
        if effort not in ("minimal", "low", "medium", "high", "xhigh"):
            raise ValueError("Unsupported Codex reasoning effort.")
        command.extend(("--config", f"model_reasoning_effort={effort}"))
    for image in images:
        command.extend(("--image", str(image)))
    command.extend(("--", prompt))
    use_stdin = len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 > 24000
    if use_stdin:
        command[-1] = "-"
    # A temporary file has no pipe buffer to fill while we wait for Codex.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(
            command,
            cwd=workspace,
            env={key: value for key, value in os.environ.items()
                 if not key.upper().startswith("SPAWN_") and key.upper() != "ASTRAL_IMAGE_API_KEY"},
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
        ) as process:
            timed_out = False
            try:
                if use_stdin:
                    process.communicate(input=prompt.encode("utf-8"), timeout=timeout)
                else:
                    process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
            except KeyboardInterrupt:
                process.kill()
                process.wait()
                raise

        stdout.seek(0)
        usage, actual_model, rejected, tool_failure, actual_effort = _read_events(stdout)
        if actual_model is None or actual_effort is None:
            stdout.seek(0)
            session_reported, session_effort = session_metadata(stdout)
            if session_reported in (None, actual_model) or actual_model is None:
                actual_effort = actual_effort or session_effort
            actual_model = actual_model or session_reported
        check_model_error = process.returncode != 0 and not timed_out
        stderr.seek(0)
        for line in stderr:
            detail = line.decode("utf-8", "replace")
            tool_failure = tool_failure or explicit_tool_failure(detail)
            if check_model_error and not rejected:
                rejected = MODEL_REJECTION.search(detail) is not None
            if tool_failure and (rejected or not check_model_error):
                break
        return ProcessResult(process.returncode, timed_out, usage, actual_model, rejected, tool_failure,
                             actual_effort=actual_effort)
