"""Render an offline voxel flower reference for a Savi handoff."""

import struct
import base64
import json
import os
from urllib.request import Request, build_opener
import zlib

from .spawn import NoRedirect


def generate_reference(path, prompt):
    key = os.environ.get("ASTRAL_IMAGE_API_KEY")
    if not key:
        return False
    request = Request(
        "https://api.openai.com/v1/images/generations",
        data=json.dumps({"model": os.environ.get("ASTRAL_IMAGE_MODEL") or "gpt-image-2.5-flare",
                         "prompt": prompt, "n": 1, "output_format": "png"}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=120) as response:
            result = json.loads(response.read(24_000_000))
        png = base64.b64decode(result["data"][0]["b64_json"], validate=True)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return False
    return True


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
