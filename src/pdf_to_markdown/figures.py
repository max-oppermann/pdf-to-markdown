"""Cut figures, tables and photos out of the PDF and refer to them in the Markdown.

Layout analysis says where they are on the page, but its boxes are drawn a little too
tight: a label or the outer line of a table can stick out. Each box is therefore fitted
to what is printed there before it is cut out.

In a scan the whole page is one image, and layout analysis cannot see where a figure
ends. A scanned page with a figure is saved as a whole.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pymupdf

from .shapes import drawn_shapes, is_scan, stored_images, text_lines

MIN_AREA = 4000  # in square points. Smaller pictures are icons and bullets.
MIN_AREA_IN_SCAN = 1000  # Layout analysis often sees only the label of a figure there.
MARGIN = 7
SCALE = 3  # pixels per point, which is 216 dpi
MAX_PIXELS = 1600  # of the longer side, when a picture is stored in a higher resolution
MAX_GROWTH = 1.6
LABEL_DISTANCE = 80
FORMULA_DISTANCE = 30
MIN_FORMULA_HEIGHT = 50

LABEL = re.compile(
    r"(Figure|Fig\.|Table|Map|Chart|Abbildung|Abb\.|Tabelle|Tab\.|Schaubild|Karte)\s*"
    r"((?:[A-Z]|[IVX]+|\d+)(?:[.–-]\d+)*)\b",
    re.IGNORECASE,
)
REFERENCE = re.compile(r"^!\[(?!Equation)[^\]\n]*\]\([^)\n]*\)$", re.MULTILINE)


def is_image(block: str) -> bool:
    return bool(REFERENCE.fullmatch(block.strip()))


def without_images(markdown: str) -> str:
    return REFERENCE.sub("", markdown)


def slug(text: str, length: int = 80) -> str:
    """Plain letters, digits and hyphens, which are safe in links and in Anki."""
    text = text.lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"}))
    text = text.replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) > length:
        text = text[: length + 1].rpartition("-")[0] or text[:length]
    return text


# --- Where to cut -----------------------------------------------------------------


def add_margin(area: pymupdf.Rect, around: list[pymupdf.Rect]) -> pymupdf.Rect:
    """Widen the area, but stop before anything that is printed next to it."""
    margins = dict.fromkeys(("left", "top", "right", "bottom"), MARGIN)
    for other in around:
        if not (other + (-MARGIN, -MARGIN, MARGIN, MARGIN)).intersects(area):
            continue
        gaps = {
            "left": area.x0 - other.x1,
            "top": area.y0 - other.y1,
            "right": other.x0 - area.x1,
            "bottom": other.y0 - area.y1,
        }
        side = max(gaps, key=lambda name: gaps[name])
        if gaps[side] > -3:  # else it is part of the figure
            margins[side] = min(margins[side], max(0, gaps[side] - 1))
    return area + (
        -margins["left"],
        -margins["top"],
        margins["right"],
        margins["bottom"],
    )


def fit(
    page: pymupdf.Page,
    box: pymupdf.Rect,
    captions: list[tuple[pymupdf.Rect, str]],
    paragraphs: list[pymupdf.Rect],
) -> tuple[pymupdf.Rect, float]:
    """The area to cut out for the box of a figure, and its scale."""
    for image, resolution in stored_images(page):
        if (image & box).get_area() >= 0.8 * box.get_area():
            # The figure is an image file with clear edges of its own.
            area = (box | image) if image.get_area() < 2 * box.get_area() else box
            limit = MAX_PIXELS / max(area.width, area.height)
            return area & page.rect, max(SCALE, min(resolution, limit))

    area = pymupdf.Rect(box)
    limit = MAX_GROWTH * box.get_area()
    paragraphs = [area for area in paragraphs if not area.intersects(box)]

    def may_include(other: pymupdf.Rect) -> bool:
        larger = area | other
        return larger.get_area() <= limit and not any(
            larger.intersects(paragraph) for paragraph in paragraphs
        )

    shapes = drawn_shapes(page)
    for _ in range(2):  # a line may only touch the figure through another one
        for shape in shapes:
            if shape.intersects(area) and may_include(shape):
                area |= shape
        for caption, text in captions:
            # The heading of a column or an axis that was taken for a caption
            near = (caption + (-14, -14, 14, 14)).intersects(area)
            if near and len(text) < 25 and not LABEL.match(text):
                area |= caption
    lines = text_lines(page)
    for line in lines:
        center = (line.tl + line.br) / 2
        if center in area and may_include(line):
            area |= line
    # The areas of single lines are too high, so that they reach into the figure.
    lines = [
        line
        for line in lines
        if not any((line.tl + line.br) / 2 in area for area in paragraphs)
    ]
    around = [other for other in paragraphs + lines + shapes if other not in area]
    return add_margin(area, around) & page.rect, SCALE


# --- What to call it --------------------------------------------------------------


def plain_text(markdown: str) -> str:
    return " ".join(re.sub(r"<[^>]+>|[*_#]", "", markdown).split())


def distance_to(box: pymupdf.Rect, caption: pymupdf.Rect) -> float:
    """How far a caption stands above or below a box, or infinity if beside it."""
    if min(caption.x1, box.x1) <= max(caption.x0, box.x0):
        return math.inf
    return max(caption.y0 - box.y1, box.y0 - caption.y1, 0)


def find_labels(boxes: list[Box]) -> list[tuple[pymupdf.Rect, str]]:
    """The captions of a page and the numbers they give, as in "Figure 1.3"."""
    labels = []
    for box in boxes:
        match = LABEL.match(box.text)
        # "Table 1.2 shows that ..." starts a paragraph, not a caption.
        if match and not (
            box.kind == "text" and box.text[match.end() :].lstrip(" .:")[:1].islower()
        ):
            labels.append((box.area, f"{match[1].capitalize()} {match[2]}"))
    return labels


def match_labels(
    boxes: list[pymupdf.Rect], labels: list[tuple[pymupdf.Rect, str]]
) -> list[str]:
    """The label of each box, or nothing. Every caption belongs to one box only.

    A caption can be closer to the next figure than to its own, so the distances of
    all pairs together have to be as small as possible.
    """

    @cache
    def best(index: int, used: frozenset[int]) -> tuple[float, tuple[str, ...]]:
        if index == len(boxes):
            return 0, ()
        cost, rest = best(index + 1, used)
        options = [(cost + LABEL_DISTANCE, ("", *rest))]
        for number, (area, label) in enumerate(labels):
            distance = distance_to(boxes[index], area)
            if number not in used and distance < LABEL_DISTANCE:
                cost, rest = best(index + 1, used | {number})
                options.append((cost + distance, (label, *rest)))
        return min(options)

    return list(best(0, frozenset())[1])


def is_line_of_text(page: pymupdf.Page, area: pymupdf.Rect) -> bool:
    """A small, wide image, which is how many EPUBs store an equation."""
    return (
        area.height >= 6
        and area.width >= 2.5 * area.height
        and any(
            (image & area).get_area() >= 0.8 * area.get_area()
            for image, _ in stored_images(page)
        )
    )


# --- What there is on a page ------------------------------------------------------


@dataclass
class Box:
    """What layout analysis found in one place of a page."""

    number: int
    kind: str
    area: pymupdf.Rect
    text: str
    start: int  # of the text on the page
    stop: int


def read_boxes(chunk: dict) -> list[Box]:
    return [
        Box(
            number,
            box["class"],
            pymupdf.Rect(box["bbox"]),
            plain_text(chunk["text"][slice(*box["pos"])]),
            *box["pos"],
        )
        for number, box in enumerate(chunk["page_boxes"])
    ]


def find_diagrams(boxes: list[Box]) -> set[int]:
    """The numbers of diagrams that were taken for formulas, but have a caption."""
    figures = [box for box in boxes if box.kind in ("picture", "table")]
    captions = [
        caption
        for caption, _ in find_labels(boxes)
        if not any(distance_to(box.area, caption) < LABEL_DISTANCE for box in figures)
    ]
    return {
        box.number
        for box in boxes
        if box.kind == "formula"
        and box.area.height >= MIN_FORMULA_HEIGHT
        and any(distance_to(box.area, c) < FORMULA_DISTANCE for c in captions)
    }


# --- The images of a document -----------------------------------------------------


@dataclass
class Cutout:
    page: int  # starts at 0
    area: pymupdf.Rect
    scale: float
    whole_page: bool


class Figures:
    """The figures of a PDF, which become files once the Markdown refers to them."""

    def __init__(self, pdf_path: Path, title: str) -> None:
        self.pdf_path = pdf_path
        # Anki keeps the images of all books in one folder, so the names have to differ
        # even between two editions. The same PDF always gets the same names.
        with pdf_path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()[:4]
        self.prefix = f"{slug(title, 32)}-{digest}".lstrip("-")
        self.folder_name = f"{self.prefix}-images"
        self.cutouts: dict[str, Cutout] = {}

    def references(
        self, page: pymupdf.Page, boxes: list[Box], diagrams: set[int]
    ) -> list[tuple[int, int, str]]:
        """References to the figures of a page, and where in its text they belong."""
        captions = [(box.area, box.text) for box in boxes if box.kind == "caption"]
        paragraphs = [
            box.area for box in boxes if box.kind not in ("picture", "table", "caption")
        ]
        scan = is_scan(page)
        kinds = ("picture", "table", "formula") if scan else ("picture", "table")
        found = [
            box
            for box in boxes
            if box.number in diagrams
            or box.kind in kinds
            and (
                box.area.get_area() >= (MIN_AREA_IN_SCAN if scan else MIN_AREA)
                or is_line_of_text(page, box.area)
            )
        ]
        if scan:
            if not found and not any(LABEL.match(text) for _, text in captions):
                return []
            position = min((box.start for box in found), default=0)
            cutout = Cutout(page.number, page.rect, SCALE, whole_page=True)
            alt = f"Scanned page {page.number + 1}"
            reference = self._refer(cutout, "whole page", alt)
            return [(position, position, f"{reference}\n\n")]
        edits = []
        names = match_labels([box.area for box in found], find_labels(boxes))
        for box, name in zip(found, names, strict=True):
            label = name or ("Table" if box.kind == "table" else "Picture")
            area, scale = fit(page, box.area, captions, paragraphs)
            cutout = Cutout(page.number, area, scale, whole_page=False)
            reference = self._refer(cutout, label, label)
            edits.append((box.start, box.start, f"{reference}\n\n"))
        return edits

    def equation(
        self,
        page: pymupdf.Page,
        area: pymupdf.Rect,
        number: str,
        paragraphs: list[pymupdf.Rect],
    ) -> str:
        """A reference to the image of an equation, unless the page is a scan."""
        if is_scan(page):
            return ""  # the whole page is saved
        area, scale = fit(page, area, [], paragraphs)
        cutout = Cutout(page.number, area, scale, whole_page=False)
        alt = f"Equation ({number})" if number else "Equation"
        return self._refer(cutout, alt, alt)

    def _refer(self, cutout: Cutout, name: str, alt: str) -> str:
        stem = f"{self.prefix}-p{cutout.page + 1:03}-{slug(name)}"
        file_name, number = f"{stem}.png", 1
        while file_name in self.cutouts:
            number += 1
            file_name = f"{stem}-no{number}.png"
        self.cutouts[file_name] = cutout
        return f"![{alt}]({self.folder_name}/{file_name})"

    def save(self, markdown: str, parent: Path) -> None:
        """Write the images that the Markdown refers to into a folder next to it."""
        used = {
            name: cutout for name, cutout in self.cutouts.items() if name in markdown
        }
        if not used:
            print("No figures, tables or photos found.")
            return
        folder = parent / self.folder_name
        folder.mkdir(exist_ok=True)
        with pymupdf.open(self.pdf_path) as document:
            for name, cutout in used.items():
                matrix = pymupdf.Matrix(cutout.scale, cutout.scale)
                document[cutout.page].get_pixmap(
                    matrix=matrix, clip=cutout.area, alpha=False
                ).save(folder / name)
        equations = sum(markdown.count(f"![Equation{end}") for end in ("]", " ("))
        print(f"Images: {len(used)} in {folder}")
        if equations:
            print(
                f"Equations among them that could not be written as LaTeX: {equations}"
            )
        if scans := sum(cutout.whole_page for cutout in used.values()):
            print(f"Whole scanned pages that still need cropping: {scans}")
