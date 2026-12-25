"""Cut figures, tables and photos out of the PDF and refer to them in the Markdown.

Layout analysis says where they are on the page, but its boxes are drawn a little too
tight: a label or the outer line of a table can stick out. Each box is therefore fitted
to what is printed there before it is cut out.

In a scan the whole page is one image, and layout analysis cannot see where a figure
ends. A scanned page with a figure is saved as a whole.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import pymupdf

MIN_AREA = 4000  # in square points. Smaller pictures are icons and bullets.
MIN_AREA_IN_SCAN = 1000  # Layout analysis often sees only the label of a figure there.
MARGIN = 7
SCALE = 3  # pixels per point, which is 216 dpi
MAX_PIXELS = 1600  # of the longer side, when a picture is stored in a higher resolution
MAX_GROWTH = 1.6
LABEL_DISTANCE = 80

LABEL = re.compile(
    r"(Figure|Fig\.|Table|Map|Chart|Abbildung|Abb\.|Tabelle|Tab\.|Schaubild|Karte)\s*"
    r"((?:[A-Z]|[IVX]+|\d+)(?:[.–-]\d+)*)\b",
    re.IGNORECASE,
)
REFERENCE = re.compile(r"^!\[[^\]\n]*\]\([^)\n]*\)$", re.MULTILINE)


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


def text_lines(page: pymupdf.Page) -> list[pymupdf.Rect]:
    blocks = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_LIGATURES)["blocks"]
    return [
        pymupdf.Rect(line["bbox"])
        for block in blocks
        for line in block.get("lines", [])
        if any(span["text"].strip() for span in line["spans"])
    ]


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
    page: pymupdf.Page, box: pymupdf.Rect, captions: list[tuple[pymupdf.Rect, str]]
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
    shapes = drawn_shapes(page)
    for _ in range(2):  # a line may only touch the figure through another one
        for shape in shapes:
            if shape.intersects(area) and (area | shape).get_area() <= limit:
                area |= shape
        for caption, text in captions:
            # The heading of a column or an axis that was taken for a caption
            near = (caption + (-14, -14, 14, 14)).intersects(area)
            if near and len(text) < 25 and not LABEL.match(text):
                area |= caption
    lines = text_lines(page)
    for line in lines:
        center = (line.tl + line.br) / 2
        if center in area and (area | line).get_area() <= limit:
            area |= line
    around = [other for other in lines + shapes if other not in area]
    return add_margin(area, around) & page.rect, SCALE


# --- What to call it --------------------------------------------------------------


def plain_text(markdown: str) -> str:
    return " ".join(re.sub(r"<[^>]+>|[*_#]", "", markdown).split())


def find_label(box: pymupdf.Rect, texts: list[tuple[str, pymupdf.Rect, str]]) -> str:
    """The number that the book gives a figure, as in "Figure 1.3", or nothing."""
    nearest, label = LABEL_DISTANCE, ""
    for kind, area, text in texts:
        match = LABEL.match(text)
        if not match:
            continue
        # "Table 1.2 shows that ..." starts a paragraph, not a caption.
        if kind == "text" and text[match.end() :].lstrip(" .:")[:1].islower():
            continue
        beside = min(area.x1, box.x1) <= max(area.x0, box.x0)
        distance = max(area.y0 - box.y1, box.y0 - area.y1, 0)
        if not beside and distance < nearest:
            nearest = distance
            label = f"{match[1].capitalize()} {match[2]}"
    return label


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

    def add_references(self, chunks: list[dict]) -> None:
        """Refer to each figure in the text of its page, where the figure belongs."""
        self.cutouts.clear()
        with pymupdf.open(self.pdf_path) as document:
            for page, chunk in zip(document, chunks, strict=True):
                references = self._find(page, chunk)
                for position, reference in reversed(references):
                    text = chunk["text"]
                    chunk["text"] = f"{text[:position]}{reference}\n\n{text[position:]}"

    def _find(self, page: pymupdf.Page, chunk: dict) -> list[tuple[int, str]]:
        texts = [
            (
                box["class"],
                pymupdf.Rect(box["bbox"]),
                plain_text(chunk["text"][slice(*box["pos"])]),
            )
            for box in chunk["page_boxes"]
        ]
        scan = is_scan(page)
        min_area = MIN_AREA_IN_SCAN if scan else MIN_AREA
        captions = [(area, text) for kind, area, text in texts if kind == "caption"]
        boxes = [
            (box["class"], area, box["pos"][0])
            for box, (_, area, _) in zip(chunk["page_boxes"], texts, strict=True)
            if box["class"] in ("picture", "table") and area.get_area() >= min_area
        ]
        if scan:
            if not boxes and not any(LABEL.match(text) for _, text in captions):
                return []
            position = min((position for _, _, position in boxes), default=0)
            cutout = Cutout(page.number, page.rect, SCALE, whole_page=True)
            alt = f"Scanned page {page.number + 1}"
            return [(position, self._refer(cutout, "whole page", alt))]
        references = []
        for kind, box, position in boxes:
            label = find_label(box, texts) or kind.capitalize()
            cutout = Cutout(page.number, *fit(page, box, captions), whole_page=False)
            references.append((position, self._refer(cutout, label, label)))
        return references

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
        print(f"Images: {len(used)} in {folder}")
        if scans := sum(cutout.whole_page for cutout in used.values()):
            print(f"Whole scanned pages that still need cropping: {scans}")
