"""Where a page shows images, lines and text."""

from __future__ import annotations

import pymupdf


def stored_images(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, float]]:
    """Where the page shows image files, and their resolution in pixels per point."""
    return [
        (pymupdf.Rect(info["bbox"]) & page.rect, info["width"] / width)
        for info in page.get_image_info()
        if (width := info["bbox"][2] - info["bbox"][0]) > 0
    ]


def is_scan(page: pymupdf.Page) -> bool:
    return any(
        area.get_area() >= 0.9 * page.rect.get_area() for area, _ in stored_images(page)
    )


def drawn_shapes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """The areas of lines and shapes. One path can hold several that do not touch."""
    shapes: list[pymupdf.Rect] = []
    for drawing in page.get_drawings():
        end = None
        for kind, *values in drawing["items"]:
            if kind in ("re", "qu"):
                shapes.append(
                    pymupdf.Rect(values[0].rect if kind == "qu" else values[0])
                )
                end = None
                continue
            points = [pymupdf.Point(value) for value in values]
            if end is None or abs(points[0] - end) > 0.1:
                shapes.append(pymupdf.Rect(points[0], points[0]))
            for point in points:
                shapes[-1].include_point(point)
            end = points[-1]
    # A line has no area of its own, which would keep it from touching anything.
    return [shape + (-0.5, -0.5, 0.5, 0.5) for shape in shapes]


def drawn_slashes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Slanted bars that could be a "/" which was drawn instead of written.

    Whether one really is a slash depends on the text around it.
    """
    slashes = []
    for drawing in page.get_drawings():
        area = drawing["rect"]
        if drawing["type"] != "f" or not 0.2 < area.width / (area.height or 1) < 0.6:
            continue
        points = []
        for kind, *values in drawing["items"]:
            if kind == "l":
                points += values
            elif kind == "qu":
                points += [values[0].ul, values[0].ur, values[0].lr, values[0].ll]
            else:
                break  # a curve or an upright box
        else:
            top = [p.x for p in points if p.y < area.y0 + 0.1 * area.height]
            bottom = [p.x for p in points if p.y > area.y1 - 0.1 * area.height]
            if len(top) + len(bottom) == len(points) and min(top) > max(bottom):
                slashes.append(area)
    return slashes


def text_lines(page: pymupdf.Page) -> list[pymupdf.Rect]:
    blocks = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_LIGATURES)["blocks"]
    return [
        pymupdf.Rect(line["bbox"])
        for block in blocks
        for line in block.get("lines", [])
        if any(span["text"].strip() for span in line["spans"])
    ]
