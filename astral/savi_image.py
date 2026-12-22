"""Generate reference images through signed-in Codex and render offline voxel concepts."""

import struct
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import zlib

from .codex_catalog import available_models, cached_models
from .budget import ExecutionBudget
from .adaptive import DispatchBlocked, unwrap_json
from .call_history import ModelCall
from .effort import configured_effort, effort_reason
from .models import pick_model
from .quota import current_quota
from .runner import run_codex
from .preferences import Behavior


@dataclass(frozen=True)
class ImageResult:
    success: bool
    diagnostic: str
    actual_model: str | None = None
    usage: dict | None = None

    def __bool__(self):
        return self.success


def generate_reference(path, prompt, *, images=(), runner=None, before_call=None, behavior=None,
                       call_context=None, dispatch=None):
    runner = runner or run_codex
    behavior = behavior or Behavior()
    model = pick_model(available_models() if runner is run_codex else cached_models(), "visual")
    quota = current_quota() if runner is run_codex else None
    if ExecutionBudget.for_scope("Savi image", prompt, quota).exhausted:
        return ImageResult(False, "Codex reports that ordinary subscription usage is unavailable.")
    effort = configured_effort(model, "low", quota, behavior) if runner is run_codex and not dispatch else None
    result = call = None
    validated = False
    failure = "invalid_image"
    try:
        path = Path(path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="image-job-", dir=path.parent) as directory:
            workspace = Path(directory)
            answer = workspace / "image-result.json"
            instruction = (
                "Generate one reference image using your built-in image_gen tool and signed-in Codex account. "
                "Use the visual specification below. Keep its composition and style. "
                "Return only JSON with image_path containing the absolute path of the PNG saved by the tool. "
                "If image_gen is unavailable, return JSON with error and stop. "
                "Do not call an API endpoint, ask for an API key, or substitute a code drawing.\n\n"
                + ("Use the attached creator screenshots as the visual source for the game's palette, "
                   "materials, typography and rendering style. Produce a new concept that visibly shows "
                   "the requested design changes. Never return or recreate a screenshot as the deliverable.\n\n"
                   if images else "")
                + prompt
            )
            if before_call and (problem := before_call(instruction)):
                return ImageResult(False, problem)
            call = ModelCall(call_context, "savi_reference_image", quota=quota) if call_context else None
            options = {"sandbox": "read-only", "model": model}
            if images:
                options["images"] = images
            if effort:
                options["effort"] = effort
            result = (call.run(runner, workspace, instruction, answer, 600, dispatch=dispatch, **options) if call
                      else runner(workspace, instruction, answer, 600, **options))
            if dispatch:
                effort = call.requested_effort
                if result.model_rejected or (result.actual_model and result.actual_model != call.requested_model):
                    failure = "model_mismatch"
                    return ImageResult(False, "The selected image model was rejected or changed.",
                                       result.actual_model, result.usage)
            if result.timed_out:
                return ImageResult(False, "Signed-in Codex image generation reached its 10-minute timeout.",
                                   result.actual_model, result.usage)
            if result.tool_failure or result.exit_code:
                return ImageResult(False, result.tool_failure or "Signed-in Codex image generation failed.",
                                   result.actual_model, result.usage)
            response = answer.read_text(encoding="utf-8-sig")
            data = json.loads(unwrap_json(response) if dispatch else response)
            if not isinstance(data, dict) or not isinstance(data.get("image_path"), str):
                return ImageResult(False, "The signed-in Codex session did not return a saved image.",
                                   result.actual_model, result.usage)
            source = Path(data["image_path"]).resolve()
            if not source.is_relative_to(workspace):
                generated = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve() / "generated_images"
                if not source.is_relative_to(generated):
                    return ImageResult(False, "Codex returned an image outside its generation storage.")
            if source.stat().st_size > 24_000_000:
                return ImageResult(False, "The generated image exceeds the supported size.")
            png = source.read_bytes()
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return ImageResult(False, "Codex returned an invalid PNG image.")
        failure = "image_save_failed"
        path.write_bytes(png)
        validated = True
    except DispatchBlocked as error:
        return ImageResult(False, str(error))
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return ImageResult(False, "Could not retrieve a PNG from signed-in Codex image generation.",
                           result.actual_model if result else None, result.usage if result else None)
    except (KeyboardInterrupt, SystemExit):
        if call:
            call.validate("interrupted", "interrupted")
        raise
    finally:
        if call:
            call.validate("passed" if validated else "failed", None if validated else failure)
    note = effort_reason(effort, preference=behavior.effort) if runner is run_codex else ""
    return ImageResult(True, "Reference image generated through signed-in Codex." + note,
                       result.actual_model, result.usage)


def write_flower_reference(path):
    blocks = {(x, y, 0): (113, 150, 85) for x in range(-2, 3) for y in range(-2, 3)}
    for z in range(1, 8):
        blocks[0, 0, z] = (96, 179, 95)
    blocks.update({(-1, 0, 3): (119, 196, 99), (-2, 0, 4): (119, 196, 99),
                   (1, 0, 4): (119, 196, 99), (2, 0, 5): (119, 196, 99)})
    for x, z in ((-1, 7), (1, 7), (-1, 8), (1, 8), (0, 9), (0, 7)):
        blocks[x, 0, z] = (240, 116, 163)
    blocks[0, 1, 8] = (255, 211, 99)
    write_voxel_reference(path, blocks)


def write_voxel_reference(path, blocks):
    size = 480
    pixels = [bytearray(bytes((22, 30, 43)) * size) for _ in range(size)]

    def face(points, color):
        for y in range(max(0, min(point[1] for point in points)), min(size, max(point[1] for point in points))):
            crossings = sorted(
                round(x1 + (y + 0.5 - y1) * (x2 - x1) / (y2 - y1))
                for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1])
                if min(y1, y2) <= y < max(y1, y2)
            )
            if len(crossings) == 2:
                left, right = max(0, crossings[0]), min(size, crossings[1])
                if left < right:
                    pixels[y][3 * left:3 * right] = bytes(color) * (right - left)

    def cube(x, depth, z, color):
        cx = 240 + 26 * (x - depth)
        cy = 374 + 13 * (x + depth) - 26 * z
        top = (cx, cy - 26)
        left, right, front = (cx - 26, cy - 13), (cx + 26, cy - 13), (cx, cy)
        bottom = (cx, cy + 26)
        face([left, front, bottom, (left[0], left[1] + 26)], tuple(round(c * .76) for c in color))
        face([front, right, (right[0], right[1] + 26), bottom], tuple(round(c * .61) for c in color))
        face([top, right, front, left], color)

    for (x, y, z), color in sorted(blocks.items(), key=lambda item: (sum(item[0]), item[0][2])):
        cube(x, y, z, color)

    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in pixels)))
                     + chunk(b"IEND", b""))
