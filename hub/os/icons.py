"""The home-screen icon (PNG for iOS, which ignores SVG): an indigo rounded square with a white 'node' ring and dot. Drawn
here with no image library (zlib + struct), cached per size."""

from __future__ import annotations

import functools
import math
import struct
import zlib

BG = (11, 13, 18)
ACCENT = (124, 140, 255)
FG = (231, 234, 240)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


@functools.cache
def png(size: int) -> bytes:
    rows = []
    c = (size - 1) / 2
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            dx, dy = x - c, y - c
            r = math.hypot(dx, dy) / size
            # background: dark with an indigo glow from the top-left
            glow = max(0.0, 1.0 - math.hypot(x - size * 0.25, y - size * 0.2) / (size * 0.9))
            px = _mix(BG, ACCENT, glow * 0.55)
            ring = abs(r - 0.27) < 0.045
            dot = r < 0.085
            if ring:
                px = _mix(px, FG, 0.95)
            if dot:
                px = _mix(px, ACCENT, 1.0)
            # three small satellites on the ring (the agents)
            for k in range(3):
                a = -math.pi / 2 + k * 2 * math.pi / 3
                sx, sy = c + math.cos(a) * size * 0.27, c + math.sin(a) * size * 0.27
                if math.hypot(x - sx, y - sy) < size * 0.05:
                    px = _mix(px, FG, 1.0)
            row += bytes(px) + b"\xff"
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#0b0d12"/>'
    '<circle cx="32" cy="32" r="16" fill="none" stroke="#e7eaf0" stroke-width="3"/><circle cx="32" cy="32" r="5" fill="#7c8cff"/>'
    '<circle cx="32" cy="16" r="3" fill="#e7eaf0"/><circle cx="45.9" cy="40" r="3" fill="#e7eaf0"/>'
    '<circle cx="18.1" cy="40" r="3" fill="#e7eaf0"/></svg>'
)
