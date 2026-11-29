#!/usr/bin/env python3
"""Draw the integration's brand icons (a generic probe thermometer).

Pure Python, no image library needed. Writes icon.png (256 px),
icon@2x.png (512 px) and dark_ variants into custom_components/typhur_ble/brand.

    python3 tools/make_icons.py
"""

from __future__ import annotations

import math
import pathlib
import struct
import zlib

OUT = pathlib.Path(__file__).parents[1] / "custom_components" / "typhur_ble" / "brand"
SAMPLES = 4  # supersampling per axis


def _png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + bytes(rgba[y * width * 4 : (y + 1) * width * 4]) for y in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )


def _capsule(px, py, ax, ay, bx, by, r):
    """Signed distance to a capsule (rounded segment) from a to b."""
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)) - r


def _shapes(x: float, y: float):
    """Return the color layer index at unit coordinates (0..1), or None."""
    # Probe: a slim shaft angled from the handle (top left) down to the tip
    # (bottom right), with a heat ring around the tip.
    handle = _capsule(x, y, 0.16, 0.16, 0.34, 0.34, 0.055)
    shaft = _capsule(x, y, 0.34, 0.34, 0.76, 0.76, 0.02)
    tip = _capsule(x, y, 0.76, 0.76, 0.81, 0.81, 0.011)
    ring = math.hypot(x - 0.80, y - 0.80) - 0.11
    if handle <= 0:
        return 0
    if shaft <= 0 or tip <= 0:
        return 1
    if -0.028 <= ring <= 0:
        return 2
    return None


def draw(size: int, colors: list[tuple[int, int, int]]) -> bytes:
    rgba = bytearray(size * size * 4)
    n = SAMPLES * SAMPLES
    for py in range(size):
        for px in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(SAMPLES):
                for sx in range(SAMPLES):
                    layer = _shapes((px + (sx + 0.5) / SAMPLES) / size, (py + (sy + 0.5) / SAMPLES) / size)
                    if layer is not None:
                        r, g, b = colors[layer]
                        acc[0] += r
                        acc[1] += g
                        acc[2] += b
                        acc[3] += 1
            i = (py * size + px) * 4
            if acc[3]:
                rgba[i : i + 4] = bytes(
                    [int(acc[0] / acc[3]), int(acc[1] / acc[3]), int(acc[2] / acc[3]), int(255 * acc[3] / n)]
                )
    return _png(size, size, rgba)


LIGHT = [(38, 38, 38), (140, 140, 140), (230, 81, 0)]
DARK = [(235, 235, 235), (170, 170, 170), (255, 138, 61)]

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for prefix, colors in (("", LIGHT), ("dark_", DARK)):
        (OUT / f"{prefix}icon.png").write_bytes(draw(256, colors))
        (OUT / f"{prefix}icon@2x.png").write_bytes(draw(512, colors))
    print("wrote", sorted(p.name for p in OUT.iterdir()))
