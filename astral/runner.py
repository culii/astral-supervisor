"""Launch Codex and extract token counts from its JSON event stream."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from dataclasses import dataclass


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int
    timed_out: bool = False
    usage: dict[str, int] | None = None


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


def read_usage(stdout) -> dict[str, int] | None:
    fields = (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    )
    usage = None
    for line in stdout:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        counts = event.get("usage")
        if isinstance(counts, dict):
            numeric_counts = {
                field: counts[field]
                for field in fields
                if type(counts.get(field)) is int and counts[field] >= 0
            }
            if numeric_counts:
                usage = numeric_counts
    return usage


def run_codex(
    workspace: Path, prompt: str, last_message: Path, timeout: float,
    *, sandbox: str = "read-only",
) -> ProcessResult:
    command = [
        resolve_codex(),
        "exec",
        "--sandbox",
        sandbox,
        "--json",
        "--output-last-message",
        str(last_message),
        "--",
        prompt,
    ]
    # A temporary file has no pipe buffer to fill while we wait for Codex.
    with tempfile.TemporaryFile() as stdout:
        with subprocess.Popen(
            command,
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.DEVNULL,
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
        return ProcessResult(process.returncode, timed_out, read_usage(stdout))
