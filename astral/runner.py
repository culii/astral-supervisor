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


def read_events(stdout) -> tuple[dict[str, int] | None, str | None, bool]:
    fields = (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    )
    usage = None
    actual_model = None
    rejected = False
    for line in stdout:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type in ("error", "turn.failed"):
            error = event.get("error", event)
            if isinstance(error, dict):
                rejected |= any(
                    isinstance(detail, str) and MODEL_REJECTION.search(detail) is not None
                    for detail in (error.get("code"), error.get("message"))
                )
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
    return usage, actual_model, rejected


def run_codex(
    workspace: Path, prompt: str, last_message: Path, timeout: float,
    *, sandbox: str = "read-only", model: str | None = None,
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
    command.extend(("--", prompt))
    # A temporary file has no pipe buffer to fill while we wait for Codex.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(
            command,
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
        ) as process:
            timed_out = False
            try:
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
        usage, actual_model, rejected = read_events(stdout)
        if process.returncode and not timed_out and not rejected:
            stderr.seek(0)
            rejected = any(MODEL_REJECTION.search(line.decode("utf-8", "replace")) for line in stderr)
        return ProcessResult(process.returncode, timed_out, usage, actual_model, rejected)
