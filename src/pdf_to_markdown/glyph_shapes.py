"""Check that a character looks like what the PDF says it is.

Some fonts draw a union sign but claim that it is ">". Nothing in the file gives that
away, only the shape. So each character of an equation is compared with its usual shape
and with the shapes of other symbols, once for each font.
"""

from __future__ import annotations

from functools import cache

import cv2
import numpy as np
import pymupdf

SIZE = 28
REFERENCE_FONTS = ("tiro", "tiit", "tibo", "tibi", "helv", "heit", "symb")
RIVALS = (
    "αβγδεζηθικλμνξπρστυφχψωϕϑΓΔΘΛΞΠΣΦΨΩ∩∪⊂⊃⊆⊇∈∉∀∃∂∇∞≤≥≠≈≡∼≅∝×÷±⋅∗∧∨⊕⊗∅"
    "→←↔⇒⇐⇔∑∏∫√∠⊥|<>=+"
)
POOR_MATCH = 0.65
CLEAR_DIFFERENCE = 0.25


def normalized(pixmap: pymupdf.Pixmap) -> np.ndarray | None:
    """The ink of a picture in a standard size, slightly blurred."""
    ink = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, -1)
    ink = 255 - ink[:, : pixmap.width].astype(np.float32)
    rows, columns = np.where(ink > 100)
    if len(rows) < 4:
        return None
    ink = ink[rows.min() : rows.max() + 1, columns.min() : columns.max() + 1]
    scale = SIZE / max(ink.shape)
    height, width = (max(1, round(side * scale)) for side in ink.shape)
    small = cv2.resize(ink, (width, height), interpolation=cv2.INTER_AREA)
    result = np.zeros((SIZE + 8, SIZE + 8), np.float32)
    top, left = (SIZE + 8 - height) // 2, (SIZE + 8 - width) // 2
    result[top : top + height, left : left + width] = small
    result = cv2.GaussianBlur(result, (0, 0), 1.6)
    return result / np.linalg.norm(result)


@cache
def references(character: str) -> list[np.ndarray]:
    """What the character looks like in some common fonts."""
    shapes = []
    for name in REFERENCE_FONTS:
        font = pymupdf.Font(name)
        if not font.has_glyph(ord(character)):
            continue
        with pymupdf.open() as document:
            page = document.new_page(width=200, height=200)
            writer = pymupdf.TextWriter(page.rect)
            writer.append((50, 130), character, font=font, fontsize=100)
            writer.write_text(page)
            pixmap = page.get_pixmap(colorspace=pymupdf.csGRAY, alpha=False)
        if (shape := normalized(pixmap)) is not None:
            shapes.append(shape)
    return shapes


def similarity(shape: np.ndarray, character: str) -> float:
    return max((float((shape * r).sum()) for r in references(character)), default=0)


def is_disc(page: pymupdf.Page, char: dict, size: float) -> bool:
    """Whether a character is drawn as a small filled circle, which no letter is."""
    x0, y0, x1, y1 = char["bbox"]
    base = char["origin"][1]
    clip = pymupdf.Rect(x0, max(y0, base - size), x1, min(y1, base + 0.3 * size))
    pixmap = page.get_pixmap(
        clip=clip,
        matrix=pymupdf.Matrix(100 / size, 100 / size),
        colorspace=pymupdf.csGRAY,
        alpha=False,
    )
    ink = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, -1) < 128
    rows, columns = np.where(ink)
    if not len(rows):
        return False
    height = rows.max() - rows.min() + 1
    width = columns.max() - columns.min() + 1
    filled = len(rows) / (height * width)  # of a circle in its square: 0.785
    return 8 <= height <= 60 and abs(height - width) <= 3 and 0.72 < filled < 0.84


def looks_right(page: pymupdf.Page, char: dict, size: float) -> bool:
    """Whether a letter, digit or relation sign has roughly the shape it should have."""
    character = char["c"]
    if not character.isascii() or not (character.isalnum() or character in "<>=+"):
        return True
    x0, y0, x1, _ = char["bbox"]
    base = char["origin"][1]
    if character.isalnum():
        clip = pymupdf.Rect(x0, max(y0, base - 0.8 * size), x1, base + 0.3 * size)
    else:  # closely, because an index can stand right above
        clip = pymupdf.Rect(x0, base - 0.6 * size, x1, base + 0.12 * size)
    scale = pymupdf.Matrix(60 / size, 60 / size)
    pixmap = page.get_pixmap(
        clip=clip, matrix=scale, colorspace=pymupdf.csGRAY, alpha=False
    )
    shape = normalized(pixmap)
    if shape is None:
        return False
    own = similarity(shape, character)
    if own >= POOR_MATCH:
        return True
    rival = max(similarity(shape, other) for other in RIVALS if other != character)
    return rival - own < CLEAR_DIFFERENCE
