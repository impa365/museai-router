# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Gera os PNGs do logo a partir do desenho (512px) para extensão/README."""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
SIZE = 512
C1 = (139, 92, 246)
C2 = (34, 211, 238)
C3 = (244, 114, 182)


def _lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def draw_logo() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    px = img.load()
    for y in range(SIZE):
        for x in range(SIZE):
            t = (x + y) / (2 * (SIZE - 1))
            if t < 0.55:
                color = _lerp(C1, C2, t / 0.55)
            else:
                color = _lerp(C2, C3, (t - 0.55) / 0.45)
            px[x, y] = color + (255,)

    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, SIZE - 1, SIZE - 1], radius=144, fill=255,
    )
    img.putalpha(mask)

    draw = ImageDraw.Draw(img, "RGBA")
    draw.rounded_rectangle([6, 6, SIZE - 7, SIZE - 7], radius=138,
                           outline=(255, 255, 255, 46), width=6)
    points = [
        ((256, 144), (144, 336)),
        ((256, 144), (368, 336)),
        ((144, 336), (368, 336)),
        ((256, 144), (256, 272)),
        ((256, 272), (144, 336)),
        ((256, 272), (368, 336)),
    ]
    for start, end in points:
        draw.line([start, end], fill=(255, 255, 255, 242), width=26, joint="curve")
    for cx, cy, radius in ((256, 144, 34), (144, 336, 34), (368, 336, 34), (256, 272, 26)):
        draw.ellipse(
            [cx - radius, cy - radius, cx + radius, cy + radius],
            fill=(255, 255, 255, 255),
        )
    return img


def main() -> None:
    logo = draw_logo()
    brand = BASE / "docs" / "brand"
    brand.mkdir(parents=True, exist_ok=True)
    logo.save(brand / "logo.png")
    logo.resize((128, 128), Image.LANCZOS).save(
        BASE / "extension" / "icons" / "128.png",
    )
    logo.resize((48, 48), Image.LANCZOS).save(
        BASE / "extension" / "icons" / "48.png",
    )
    logo.resize((16, 16), Image.LANCZOS).save(
        BASE / "extension" / "icons" / "16.png",
    )
    print("logo gerado")


if __name__ == "__main__":
    main()
