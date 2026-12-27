"""Read books that surround their text with boxes, captions, maps and photos.

Some textbooks run two texts side by side: the main text, and boxes with biographies,
sources or definitions that can fill whole pages. Layout analysis mixes them up. It puts
captions into sentences, takes the right column before the left one, and leaves half a
sentence in front of three pages of boxes.

Such books set the two texts in different typefaces, which is a much better guide. So if
a document has two typefaces for running text, this module arranges its pages itself:

1. Every line belongs to the main text, to the text beside it, to the headings or to the
   running heads, by its typeface, size and place.
2. The lines are put in order column by column and divided into paragraphs. This takes
   indents, gaps and short lines into account, as readers do.
3. Main text that continues on a later page is joined across the boxes in between, which
   follow behind it as block quotes.

Tables and pictures still come from layout analysis. All other documents are left alone.
"""

from __future__ import annotations

import contextlib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cmp_to_key
from unittest import mock

import pymupdf
from pymupdf4llm.helpers import document_layout

from .columns import (
    SENTENCE_END,
    Paragraph,
    find_table,
    group_rows,
    has_hanging_indents,
    has_short_entries,
    is_short,
    overlap,
    page_columns,
    same_look,
    split_columns,
    split_lines,
    split_paragraphs,
    write_table,
)
from .safety import warn_about_page
from .scans import Scan
from .streams import (
    CAPTION_NUMBER,
    DOTS,
    ENUMERATOR,
    Line,
    Streams,
    letters,
    make_line,
    read_lines,
)
from .text_layer import (
    KEPT_HYPHEN,
    WIDE_SPACE,
    WORD,
    resolve_hyphen,
)

# These stand at the start of a paragraph, from here until join_streams().
CONTINUED = "\ue0c1"  # main text that continues the last paragraph of the main text
BOX_START = "\ue0c2"
BOX = "\ue0c3"
BOX_CONTINUED = "\ue0c4"  # a box that continues the one on an earlier page
CAPTION = "\ue0c5"
MARKERS = CONTINUED + BOX_START + BOX + BOX_CONTINUED + CAPTION
MAX_HEADING_LENGTH = 160
MIN_NUMBER_ROWS = 4  # of a table. Fewer can be captions of portraits in a row.
MIN_PANEL = 3000  # square points
MIN_PANEL_HEIGHT = 20  # to tell it from the stripes of a table
NUMBER = re.compile(r"[\d\s.,–-]+")
INDEX_ENTRY = re.compile(
    r"[^\W\d_]{2}.*?\s\d{1,3}(?: ?ff?\.)?(?:[-–, ]+\d+(?: ?ff?\.)?)*,?$"
)
MIN_INDEX_ENTRIES = 8
MAX_CELL = 160  # letters in a table within the main text
MIN_FILLED = 0.4  # share of its cells
YEAR_IN_TEXT = re.compile(r"(?<!\d)1\d{3}(?: ?[-–/] ?\d{2,4})?(?!\d)")
YEARS = re.compile(r"\d{4}(\s?[-–]\s?\d{4})?")
YEAR = re.compile(r"\d{4}(?: ?[-–/] ?\d{2,4})?")
DAY = re.compile(
    r"(?:[\d./–-]+ ?)?(?:Jan|Feb|März|Apr|Mai|Jun|Jul|Aug|Sep|Okt|Nov|Dez)[a-z]*"
)
MIN_DATES = 4  # of a timeline
OPEN_END = re.compile(r"[^\W_]$|[,–—-]$")


# --- Arranging a page -------------------------------------------------------------


@dataclass
class Page:
    number: int
    size: pymupdf.Rect
    boxes: list[tuple]  # from layout analysis
    grids: dict[tuple, list[float]]  # the vertical lines of its tables
    panels: list[pymupdf.Rect]
    icons: list[pymupdf.Rect]
    words: list[tuple]


def is_cut_apart(page: Page, box: tuple) -> bool:
    """Whether the columns of a supposed table run through words."""
    area = pymupdf.Rect(box[:4])
    grid = page.grids.get(tuple(pymupdf.IRect(area)), [])
    inside = [
        word
        for word in page.words
        if letters(word[4]) >= 3 and pymupdf.Rect(word[:4]).intersects(area)
    ]
    cut = sum(any(w[0] + 2 < x < w[2] - 2 for x in grid) for w in inside)
    return cut >= 3 and cut > 0.05 * len(inside)


def is_index(lines: list[Line]) -> bool:
    """Whether page numbers follow the entries, instead of standing in a column."""
    entries = [line for line in lines if INDEX_ENTRY.search(line.text)]
    ends = Counter(round(line.right / 3) for line in entries)
    return (
        len(entries) >= MIN_INDEX_ENTRIES
        and len(entries) > 0.6 * len(lines)
        and max(ends.values()) < 0.4 * len(entries)
    )


def area_in(area: tuple, inset: float) -> tuple:
    x0, y0, x1, y1 = area
    return x0 + inset, y0 - inset / 4, x1 - inset, y1 + inset / 4


def is_date(line: Line) -> bool:
    return bool(YEAR.fullmatch(line.text) or DAY.fullmatch(line.text))


def is_running_text(cells: list[list[str]]) -> bool:
    """Whether a supposed timeline is just text in columns."""
    every = [cell for row in cells for cell in row]
    # Lines with wide spaces fall into pieces, which end up in many columns.
    filled = sum(map(bool, every)) / len(every)
    return len(cells) < 4 or filled < MIN_FILLED or max(map(len, every)) > MAX_CELL


def find_cut_lines(page: Page, box: tuple, lines: list[Line]) -> list[Line]:
    """The lines of a table in which its columns run through words."""
    area = pymupdf.Rect(box[:4])
    grid = page.grids.get(tuple(pymupdf.IRect(area)), [])
    cut = [
        (word[1], word[3])
        for word in page.words
        if letters(word[4]) >= 2
        and pymupdf.Rect(word[:4]).intersects(area)
        and any(word[0] + 1 < x < word[2] - 1 for x in grid)
    ]
    return [
        line
        for line in lines
        if any(y0 < line.base - 2 and line.base - 1 < y1 for y0, y1 in cut)
    ]


def find_captions(
    lines: list[Line], streams: Streams, used: list[int]
) -> list[Paragraph]:
    """The numbered captions, which also stand in the middle of other text.

    Their numbers go on from the ones on the pages before, or start again.
    """
    captions: list[Paragraph] = []
    if not streams.has_captions:
        return captions
    above: Line | None = None
    size = streams.side.size
    for line, following in zip(lines, [*lines[1:], None]):
        close = (
            above is not None
            and line.block == above.block
            and 0 < line.base - above.base < 1.5 * size
        )
        follows = close and captions and captions[-1].lines[-1] is above
        # A number can stand above the caption, but also in a table.
        number_only = (
            len(line.text) == 3
            and following is not None
            and following.block == line.block
            and letters(following.text) > 3
            and not following.text.isdecimal()
        )
        has_words = number_only or re.search(r"[^\W\d_]{2}", line.text)
        starts = has_words and CAPTION_NUMBER.match(line.text)
        starts = starts and (
            not used
            or int(line.text[:3]) < 8
            or -5 < int(line.text[:3]) - max(used) < 25
            and int(line.text[:3]) not in used
        )
        if starts and follows:  # the next number, or one in the text?
            starts = 0 < int(line.text[:3]) - int(captions[-1].text[:3]) < 6
        if starts and (follows or not close):
            captions.append(Paragraph([line], CAPTION, "caption"))
        elif follows:
            captions[-1].lines.append(line)
        above = line
    taken = {id(line) for caption in captions for line in caption.lines}
    free = [line for line in lines if id(line) not in taken]
    for caption in captions:
        # The rest of a caption can be stored somewhere else.
        while True:
            last = caption.lines[-1]
            line = next(
                (
                    line
                    for line in free
                    if min(abs(line.left - last.left), abs(line.right - last.right)) < 3
                    and 0 < line.base - last.base < 1.5 * size
                ),
                None,
            )
            if line is None:
                break
            free.remove(line)
            caption.lines.append(line)
    for line in free:
        # In a row of portraits, the years in office stand above the name.
        below = [
            (caption.lines[0].base - line.base, number)
            for number, caption in enumerate(captions)
            if abs(caption.lines[0].left - line.left) < 4
            and 0 < caption.lines[0].base - line.base < 90
        ]
        if YEARS.fullmatch(line.text) and below:
            for span in line.spans:
                span["text"] = span["text"].strip()
            line.spans[0]["text"] = "(" + line.spans[0]["text"]
            line.spans[-1]["text"] += ")"
            captions[min(below)[1]].lines.append(line)
    return sorted(captions, key=lambda caption: caption.text[:3])


def find_numbers(row: list[Line]) -> list[Line]:
    return [cell for cell in row if NUMBER.fullmatch(cell.text)]


def leave_out_notes(group: list[Line]) -> list[Line]:
    """The lines without the italic ones, as below a table, unless they are cells."""
    cells = [line for line in group if not line.italic]
    return [
        line
        for line in group
        if not line.italic or any(abs(line.base - cell.base) < 1.5 for cell in cells)
    ]


def group_by_panel(lines: list[Line], panels: list[pymupdf.Rect]) -> list[list[Line]]:
    """The lines of each coloured area, in the order in which one reads the areas."""
    middles = [(line.block, (line.area.tl + line.area.br) / 2) for line in lines]
    blocks = Counter(block for block, _ in middles)
    # The edge of a photo in the background can run through a text.
    panels = [
        panel
        for panel in panels
        if all(
            count == blocks[block]
            for block, count in Counter(b for b, m in middles if m in panel).items()
        )
    ]
    votes: dict[int, Counter[int]] = {}
    for line in lines:
        middle = (line.area.tl + line.area.br) / 2
        around = [i for i, panel in enumerate(panels) if middle in panel]
        smallest = min(around, key=lambda i: panels[i].get_area(), default=-1)
        votes.setdefault(line.block, Counter())[smallest] += 1
    groups: dict[int, list[Line]] = {}
    for line in lines:
        groups.setdefault(votes[line.block].most_common(1)[0][0], []).append(line)

    def area(group: list[Line]) -> pymupdf.Rect:
        return Paragraph(group).box

    def compare(first: list[Line], second: list[Line]) -> float:
        a, b = area(first), area(second)
        beside = overlap(a.x0, a.x1, b.x0, b.x1) < 5
        if beside and overlap(a.y0, a.y1, b.y0, b.y1) > 0:
            return a.x0 - b.x0
        return a.y0 - b.y0

    return sorted(groups.values(), key=cmp_to_key(compare))


def merge_equal(spans: list[dict]) -> list[dict]:
    """Join spans of the same look, and give signs the look of the word beside them."""
    merged: list[dict] = []
    for span in spans:
        above = merged[-1] if merged else None
        if above and above["bbox"][2] > span["bbox"][0] - 0.1 * span["size"]:
            touching = above["text"][-1:].strip() and span["text"][:1].strip()
            signs = re.match(r"[^\w\s]+", span["text"]) if touching else None
            if signs:  # "**word**." becomes "**word.**"
                above["text"] += signs[0]
                span["text"] = span["text"][signs.end() :]
                touching = False
            before = re.search(r"(?:^|(?<=\s))[^\w\s]+$", above["text"])
            if touching and before:
                span["text"] = before[0] + span["text"]
                above["text"] = above["text"][: before.start()]
            if not span["text"]:
                continue
            if above["flags"] == span["flags"]:
                above["text"] += span["text"]
                a, b = pymupdf.Rect(above["bbox"]), pymupdf.Rect(span["bbox"])
                above["bbox"] = a | b
                continue
        merged.append(span)
    return [span for span in merged if span["text"].strip()]


def make_bold(spans: list[dict]) -> None:
    for span in spans:
        span["flags"] |= pymupdf.TEXT_FONT_BOLD


def split_title(lines: list[Line]) -> tuple[list[Line], list[Line]]:
    """Separate the title that stands beside the icon of a box, if there is one."""
    size = lines[0].style.size
    right = max(line.right for line in lines[:10])
    end = 0
    for number, (above, line) in enumerate(zip(lines, lines[1:5]), start=1):
        if (line.italic and not above.italic) or line.base - above.base > 1.6 * size:
            end = number
            break
    else:
        while end < len(lines[:5]) and lines[end].right <= right - 6:
            end += 1
        if end == len(lines[:5]) and len(lines) > end:
            return [], lines  # just narrow text
    if end and lines[end - 1].text.endswith(("-", KEPT_HYPHEN)):
        return [], lines  # a sentence that goes on
    return lines[:end], lines[end:]


def is_other_box(above: Line, line: Line, page: Page) -> bool:
    """Whether a coloured box separates two lines, which then belong to different ones."""
    return any(
        above.base - 2 < panel.y0
        and panel.y1 < line.area.y0 + 4
        and overlap(panel.x0, panel.x1, line.left, line.right) > 0
        # The frame of a photo has no text.
        and sum(pymupdf.Point(word[:2]) in panel for word in page.words) > 5
        for panel in page.panels
    )


def arrange_group(
    group: list[Line], page: Page, streams: Streams
) -> list[list[Paragraph]]:
    """The boxes in one area, each as its paragraphs."""
    starts = find_box_starts(group, page)
    boxes: list[list[Paragraph]] = []
    found = find_table(leave_out_notes(group), main=False)
    table = (
        Paragraph(found, BOX, cells=write_table(found, main=False)) if found else None
    )
    group = [line for line in group if line not in found]
    for column in split_columns(group) if group else []:
        cuts = [
            n
            for n, line in enumerate(column)
            if id(line) in starts or n and is_other_box(column[n - 1], line, page)
        ]
        for begin, end in zip([0, *cuts], [*cuts, len(column)]):
            part = column[begin:end]
            if not part:
                continue
            titled = id(part[0]) in starts
            paragraphs = arrange_box(part, group, streams, titled=titled)
            apart = begin and not titled  # what follows below another box
            if titled or apart or not boxes:
                boxes.append(paragraphs)
                paragraphs[0].marker = BOX_START
                paragraphs[0].titled = titled
            else:
                if is_unfinished(boxes[-1]) and not is_title(paragraphs[0]):
                    paragraphs[0].marker = BOX_CONTINUED  # in the next column
                boxes[-1] += paragraphs
    if table:
        insert_table(table, boxes)
    return boxes


def find_box_starts(group: list[Line], page: Page) -> set[int]:
    """The identities of the lines beside an icon, which start a new box."""
    starts: set[int] = set()
    for icon in page.icons:
        beside = [
            line
            for line in group
            if overlap(line.area.y0, line.area.y1, icon.y0, icon.y1) > 2
            and 0 < line.left - icon.x1 < 30
        ]
        if beside:
            starts.add(id(min(beside, key=lambda line: line.base)))
    return starts


def arrange_box(
    part: list[Line], group: list[Line], streams: Streams, *, titled: bool
) -> list[Paragraph]:
    """The paragraphs of a box, or of a part of it, with its titles in bold."""
    title, rest = split_title(part) if titled else ([], part)
    paragraphs = split_paragraphs(rest, streams, main=False)
    colors = Counter(line.color for line in group)
    usual = colors.most_common(1)[0][0]
    if len(group) < 4 or colors[streams.color] > 0.2 * len(group):
        usual = streams.color
    for paragraph in paragraphs:
        lines = paragraph.lines
        if len(paragraph.text) < MAX_HEADING_LENGTH and (
            all(line.color != usual for line in lines)
            or all(streams.is_heading(line) for line in lines)
        ):
            make_bold([span for line in lines for span in line.spans])
    if title:
        make_bold([span for line in title for span in line.spans])
        paragraphs.insert(0, Paragraph(title))
    elif titled and paragraphs:
        # The term that the box explains stands out by its colour.
        spans = [span for line in paragraphs[0].lines for span in line.spans]
        make_bold(
            [
                span
                for span in spans
                if span["color"] != usual and letters(span["text"]) >= 2
            ]
        )
    for paragraph in paragraphs:
        paragraph.marker = BOX
    return paragraphs


def insert_table(table: Paragraph, boxes: list[list[Paragraph]]) -> None:
    """Put the table of a box in its place, or into a box of its own."""
    if not boxes:
        table.marker = BOX_START
        boxes.append([table])
        return
    above = [p for p in boxes[-1] if p.box.y0 < table.box.y0]
    boxes[-1].insert(len(above), table)
    if not above:
        table.marker, boxes[-1][1].marker = boxes[-1][1].marker, BOX


def is_title(paragraph: Paragraph) -> bool:
    return all(
        span["flags"] & pymupdf.TEXT_FONT_BOLD
        for line in paragraph.lines
        for span in line.spans
    )


def is_unfinished(box: list[Paragraph]) -> bool:
    """Whether a box stops in the middle of a sentence."""
    last = box[-1]
    return (
        last.kind == "text"
        and not last.cells
        and len(last.lines) >= 2
        and not SENTENCE_END.search(last.text)
        and not last.lines[-1].italic
        and not is_short(last.lines[:-1], last.lines[-1])
    )


class Arranger:
    """Arranges page after page, as text can continue from one to the next."""

    def __init__(self, streams: Streams, scan: Scan | None = None) -> None:
        self.streams = streams
        self.scan = scan
        self.markers: dict[int, list[str]] = {}  # for each box of a page
        self.lines: dict[int, list[Line]] = {}  # by the identity of their paragraph
        self.main_open = False  # whether the last main text was not a heading
        self.last_text = ""  # of the main text
        self.last_is_entry = False  # whether it was from a list
        self.used_captions: list[int] = []
        self.box_open = False  # whether a box stops in the middle of a sentence

    def arrange(self, page: Page, blocks: list[dict]) -> list[Paragraph] | None:
        streams = self.streams
        lines = read_lines(blocks)
        if streams.scanned:
            lines = self._leave_out_noise(lines, page)
        if not any(map(self._is_text, lines)) and any(
            not streams.is_running_head(line) and not line.is_unreadable
            for line in lines
        ):
            return None  # a title page, or text from OCR

        result, rest = self._take_headers(lines, page)
        tables, pictures, rest = self._take_tables(rest, page)
        rest = [line for line in rest if not line.is_unreadable]
        captions = self._find_captions(rest, page)
        taken = {id(line) for caption in captions for line in caption.lines}
        rest = [line for line in rest if id(line) not in taken]
        main, side = self._separate(rest)
        result += self._arrange_main(main, tables, page)
        result += self._arrange_side(side, tables, page)
        return result + pictures + captions

    def _leave_out_noise(self, lines: list[Line], page: Page) -> list[Line]:
        """Leave out what OCR has read in the pictures of a scan."""
        pictures = [pymupdf.Rect(box[:4]) for box in page.boxes if box[4] == "picture"]
        return [
            line
            for line in lines
            if not self.streams.is_noise(
                line,
                any((line.area.tl + line.area.br) / 2 in area for area in pictures),
            )
        ]

    def _take_headers(
        self, lines: list[Line], page: Page
    ) -> tuple[list[Paragraph], list[Line]]:
        """Running heads and page numbers, and the lines that remain."""
        streams = self.streams
        result: list[Paragraph] = []
        rest: list[Line] = []
        for line in lines:
            if streams.is_running_head(line):
                in_outline = streams.is_in_outline(line.text, page.number) and not any(
                    other is not line and other.text == line.text for other in lines
                )
                if in_outline:
                    self._enlarge([line], streams.largest)
                kind = "section-header" if in_outline else "page-header"
                result.append(Paragraph([line], "", kind))
                self.main_open = self.main_open and not in_outline
            elif streams.is_page_number(line) or streams.is_hidden_head(line):
                result.append(Paragraph([line], "", "page-header"))
            else:
                rest.append(line)
        return result, rest

    def _take_tables(
        self, rest: list[Line], page: Page
    ) -> tuple[list[Paragraph], list[Paragraph], list[Line]]:
        """The tables and pictures of layout analysis, and the lines that remain."""
        tables, pictures = [], []
        for box in page.boxes:
            area = pymupdf.Rect(box[:4])
            inside = [l for l in rest if (l.area.tl + l.area.br) / 2 in area]
            if box[4] == "table" and self._is_table(box, inside, page):
                tables.append(Paragraph(inside, "", "table", area))
                rest = [line for line in rest if line not in inside]
            elif box[4] == "picture":
                labels = [
                    line
                    for line in inside
                    if not self._is_book_text(line) or letters(line.text) < 3
                ]
                rest = [line for line in rest if line not in labels]
                labels = [line for line in labels if not line.is_unreadable]
                pictures.append(Paragraph(labels, "", "picture", area))
        return tables, pictures, rest

    def _is_table(self, box: tuple, inside: list[Line], page: Page) -> bool:
        """Whether layout analysis is right about a table and its cells."""
        figure = sum(line.is_unreadable for line in inside) > 0.3 * len(inside)
        if figure or not inside or is_index(inside) or is_cut_apart(page, box):
            return False
        main = any(map(self.streams.is_main, inside))
        if self.streams.scanned:
            if main and sum(is_date(line) for line in inside) >= MIN_DATES:
                return False  # a timeline, which is completed later
            if find_table(leave_out_notes(inside), main=main):
                return False  # which finds the cells, instead of guessing lines
        titles_in_table = find_cut_lines(page, box, inside)
        if titles_in_table or main:
            # Its columns run through a title above it, or entries share a row.
            below = [line for line in inside if line not in titles_in_table]
            found = find_table(below, main=main)
            if found and not (main and len(page_columns(found)) > 3):
                return False
        return True

    def _find_captions(self, lines: list[Line], page: Page) -> list[Paragraph]:
        side = [line for line in lines if self.streams.is_side(line)]
        in_tables: list[Line] = []  # where a number starts no caption
        for group in group_by_panel(side, page.panels):
            found = find_table(leave_out_notes(group), main=False)
            rows = group_rows(split_lines(found))
            if sum(len(find_numbers(row)) > 1 for row in rows) >= MIN_NUMBER_ROWS:
                in_tables += found
        captions = find_captions(
            [line for line in side if line not in in_tables],
            self.streams,
            self.used_captions,
        )
        numbers = [int(caption.text[:3]) for caption in captions]
        if (
            numbers
            and self.used_captions
            and min(numbers) < max(self.used_captions) - 5
        ):
            self.used_captions.clear()  # a new part of the book
        self.used_captions += numbers
        return captions

    def mark_page_headers(self, page: Page, blocks: list[dict], boxes: list) -> list:
        """Find the running heads and page numbers on a page left to layout analysis."""
        streams = self.streams
        lines = read_lines([block for block in blocks if block["type"] == 0])
        result = []
        for box in boxes:
            area = pymupdf.Rect(box[:4])
            inside = [l for l in lines if (l.area.tl + l.area.br) / 2 in area]
            if inside and all(
                streams.is_page_number(line)
                or streams.is_running_head(line)
                and not streams.is_in_outline(line.text, page.number)
                for line in inside
            ):
                box = [*box[:4], "page-header", *box[5:]]
            result.append(box)
        return result

    def _enlarge(self, lines: list[Line], size: float) -> None:
        """Change the size of a heading, which decides about its level."""
        for line in lines:
            for span in line.spans:
                span["size"] = size

    def _is_text(self, line: Line) -> bool:
        streams = self.streams
        return streams.is_main(line) or streams.is_side(line)

    def _is_book_text(self, line: Line) -> bool:
        """Unlike the labels of a drawing, which have a typeface of their own."""
        return self._is_text(line) or self.streams.is_heading(line)

    def _separate(self, lines: list[Line]) -> tuple[list[Line], list[Line]]:
        """Divide the lines between the main text with its headings and the boxes."""
        streams = self.streams
        main = [line for line in lines if streams.is_main(line)]
        side = [line for line in lines if streams.is_side(line)]
        others = [line for line in lines if not self._is_text(line)]
        headings: list[Line] = []
        for line in others:
            if not streams.is_heading(line):
                side.append(line)
            elif line.style.size > streams.side.size + 3:
                headings.append(line)
            elif main:
                below = [m for m in main if m.base > line.base - 2]
                starts_column = any(
                    abs(line.left - other.left) < 12 for other in below
                ) or any(abs(line.base - other.base) < 2 for other in main)
                (headings if starts_column else side).append(line)
            else:
                side.append(line)
        main += headings
        dates = [line for line in main if is_date(line)]
        if streams.scanned and len(dates) >= MIN_DATES:
            for line in [line for line in side if is_date(line)]:
                if any(abs(line.left - other.left) < 5 for other in dates):
                    side.remove(line)
                    main.append(line)
        # The second line of a heading is indented.
        for line in list(side):
            if streams.is_heading(line) and any(
                same_look(line, other)
                and 0 < line.base - other.base < 1.6 * line.style.size
                and abs(line.left - other.left) < 30
                for other in main
            ):
                side.remove(line)
                main.append(line)
        return main, side

    def _arrange_main(
        self, main: list[Line], tables: list[Paragraph], page: Page
    ) -> list[Paragraph]:
        streams = self.streams
        result: list[Paragraph] = []
        margin = self._find_margin_headings(main)
        body = [line for line in main if line not in margin]
        if table := self._find_main_table(body, page):
            result.append(table)
            body = [line for line in body if line not in table.lines]
            self.main_open = False
        for column in split_columns(body) if body else []:
            for index, paragraph in enumerate(
                split_paragraphs(column, streams, main=True)
            ):
                first = paragraph.lines[0]
                for line in margin:
                    if abs(line.base - first.base) < 2 and 0 < first.left - line.right:
                        result.append(Paragraph([line], "", "section-header"))
                        self.main_open = False
                        break
                heading = streams.is_heading(first)
                if heading:
                    if len(paragraph.text) < MAX_HEADING_LENGTH:
                        paragraph.kind = "section-header"
                    above = result[-1] if result else None
                    if (
                        above
                        and above.kind == paragraph.kind == "section-header"
                        and above.lines[-1].style == first.style
                        and above.text[-1:] in {":", "–", "—"}
                    ):  # a title and its subtitle
                        above.lines += paragraph.lines
                        continue
                elif index == 0 and self._continues_last(first, column):
                    paragraph.marker = CONTINUED
                self.main_open = not heading
                self.last_text = paragraph.text
                self.last_is_entry = bool(ENUMERATOR.match(paragraph.text))
                result.append(paragraph)
        self._set_levels(result, page)
        for table in tables:
            if any(map(streams.is_side, table.lines)):
                continue
            place = sum(p.box.y0 < table.area.y0 for p in result)
            result.insert(place, table)
            self.main_open = False
        return result

    def _find_margin_headings(self, main: list[Line]) -> list[Line]:
        """Headings in the margin, which belong to the paragraph beside them."""
        streams = self.streams
        return [
            line
            for line in main
            if streams.is_heading(line)
            and not any(
                streams.is_main(other)
                and overlap(line.left, line.right, other.left, other.right) > 0
                for other in main
            )
            and any(
                streams.is_main(other)
                and abs(line.base - other.base) < 2
                and other.left - line.right < 60
                and other.left > line.right
                for other in main
            )
        ]

    def _find_main_table(self, body: list[Line], page: Page) -> Paragraph | None:
        """A table or timeline in the main text that has no lines around its cells."""
        streams = self.streams
        text = [
            line
            for line in body
            if streams.is_main(line) or streams.scanned and is_date(line)
        ]
        dated = self.scan and sum(map(is_date, text)) >= MIN_DATES
        if dated:
            text = self._complete_timeline(page.number, text)
        share = 0.2 if dated else 0.4  # as lines can be missing
        lines = [] if is_index(text) else find_table(text, main=True, share=share)
        cells = write_table(lines, main=True) if lines else []
        if not cells or is_running_text(cells):
            return None
        return Paragraph(lines, cells=cells)

    def _continues_last(self, first: Line, column: list[Line]) -> bool:
        """Whether a column goes on with the last paragraph of the one before."""
        if not self.main_open:
            return False
        ended = SENTENCE_END.search(self.last_text)
        hyphenated = self.last_text.endswith("-")
        at_edge = first.left - min(line.left for line in column) < 4
        # the rest of an indented entry in a list
        rest_of_entry = (
            first.text[:1].islower()
            and (hyphenated or self.last_is_entry)
            and not ended
        )
        if not at_edge and not rest_of_entry:
            return False
        if has_short_entries(column) or has_hanging_indents(column, main=True):
            return hyphenated
        return self.streams.indented or not ended

    def _set_levels(self, paragraphs: list[Paragraph], page: Page) -> None:
        """Give headings of the same kind the same size, which decides on the level."""
        streams = self.streams
        for paragraph in paragraphs:
            if paragraph.kind != "section-header":
                continue
            text = paragraph.text
            # A photo can take up the page that the bookmark leads to.
            if streams.is_in_outline(text, page.number, page.number - 1):
                self._enlarge(paragraph.lines, streams.largest)
            elif ENUMERATOR.match(text):
                self._enlarge(
                    paragraph.lines, streams.numbered_sizes[text[0].isdigit()]
                )

    def _complete_timeline(self, number: int, lines: list[Line]) -> list[Line]:
        """Add the dates of a timeline in a scan that OCR has overlooked before."""
        years = [line for line in lines if YEAR.fullmatch(line.text)]
        days = [line for line in lines if is_date(line) and line not in years]
        column = max(
            ([l for l in years if abs(l.left - year.left) < 5] for year in years),
            key=len,
            default=[],
        )
        if len(column) >= 2:
            left = min(line.left for line in column) - 4
            right = max(line.right for line in column) + 4
        elif len(days) >= MIN_DATES:
            right = min(line.left for line in days) - 4
            left = right - 7.5 * days[0].style.size
        else:
            return lines
        found = []
        for row in group_rows(lines):
            if any(overlap(cell.left, cell.right, left, right) > 0 for cell in row):
                continue
            line = self._read_date(number, row[0], left, right)
            if line and YEAR.fullmatch(line.text):
                found.append(line)
        return lines + found

    def _read_date(
        self, number: int, beside: Line, left: float, right: float
    ) -> Line | None:
        base, size = beside.base, beside.style.size
        area = (left, base - size, right, base + 0.4 * size)
        # A wrong year would be worse than none.
        votes: Counter[str] = Counter()
        for inset in (0, 2, 4, 1, 3, 5):
            text = self.scan.read(number, area_in(area, inset))
            if year := YEAR_IN_TEXT.search(text):
                votes[year[0]] += 1
                if votes[year[0]] == 2:
                    break
        else:
            return None
        text = year[0]
        span = beside.spans[0] | {"text": text, "origin": (left + 4, base)}
        span["bbox"] = (left + 4, area[1], right - 4, base)
        return Line([{"spans": [span], "bbox": span["bbox"]}], beside.block)

    def _arrange_side(
        self, side: list[Line], tables: list[Paragraph], page: Page
    ) -> list[Paragraph]:
        boxes = [
            box
            for group in group_by_panel(side, page.panels)
            for box in arrange_group(group, page, self.streams)
        ]
        for table in tables:
            if not any(map(self.streams.is_side, table.lines)):
                continue
            table.marker = BOX
            above = [
                (table.area.y0 - paragraph.box.y1, n, i)
                for n, box in enumerate(boxes)
                for i, paragraph in enumerate(box)
                if paragraph.box.y0 < table.area.y0
                and overlap(
                    paragraph.box.x0, paragraph.box.x1, table.area.x0, table.area.x1
                )
                > 0
            ]
            if above:
                _, n, i = min(above)
                boxes[n].insert(i + 1, table)
            else:
                table.marker = BOX_START
                boxes.insert(0, [table])
        # A box can continue in the next area, or on the next page.
        for before, box in zip([None, *boxes], boxes):
            first = box[0]
            if (
                (self.box_open or before and is_unfinished(before))
                and first.kind == "text"
                and not first.cells
                and len(first.lines) >= 2
                and not first.titled
                and not is_title(first)
            ):
                first.marker = BOX_CONTINUED
                self.box_open = False
        if boxes:
            self.box_open = any(map(is_unfinished, boxes))
        result = [paragraph for box in boxes for paragraph in box]
        if title := self.streams.sections.get(page.number):
            for paragraph in result[:1]:
                paragraph.marker = BOX
            result.insert(0, Paragraph([make_line(title, page.size)], BOX_START))
        return result


# --- Handing the result to pymupdf4llm ----------------------------------------------


def is_rectangle(drawing: dict) -> bool:
    """Whether a shape is an upright rectangle, which can also be drawn line by line."""
    kinds = {item[0] for item in drawing["items"]}
    if kinds == {"re"}:
        return len(drawing["items"]) == 1
    area = drawing["rect"]
    if kinds == {"qu"} and len(drawing["items"]) == 1:
        quad = drawing["items"][0][1]
        corners = [quad.ul, quad.ur, quad.ll, quad.lr]
    elif kinds == {"l"} and 3 <= len(drawing["items"]) <= 5:
        corners = [point for item in drawing["items"] for point in item[1:3]]
    else:
        return False
    ends = [area.tl, area.tr, area.bl, area.br]
    nearest = [min(ends, key=lambda end: abs(end - point)) for point in corners]
    return len({tuple(end) for end in nearest}) == 4 and all(
        abs(end - point) < 0.5 for end, point in zip(nearest, corners)
    )


def find_panels(page: pymupdf.Page) -> tuple[list[pymupdf.Rect], list[pymupdf.Rect]]:
    """The coloured or framed areas of a page, and the small icons on it."""
    panels, icons = [], []
    for drawing in page.get_drawings():
        area = drawing["rect"] & page.rect
        if is_rectangle(drawing):
            if (
                area.get_area() >= MIN_PANEL
                and area.width > 60
                and area.height >= MIN_PANEL_HEIGHT
            ):
                panels.append(area)
            if 8 < area.width < 30 and 8 < area.height < 30:
                icons.append(area)
    for info in page.get_image_info():
        area = pymupdf.Rect(info["bbox"])
        if 8 < area.width < 30 and 8 < area.height < 30:
            icons.append(area)
    unique: list[pymupdf.Rect] = []
    for icon in icons:
        if not any(icon.intersects(other) for other in unique):
            unique.append(icon)
    return panels, unique


@contextlib.contextmanager
def arranged_pages(
    streams: Streams | None, words: Counter[str], scan: Scan | None = None
) -> Iterator[dict[int, list[str]]]:
    """Let pymupdf4llm use this arrangement of the pages while this context is active.

    Yields the marker for each box of a page, by the number of the page.
    """
    if streams is None:
        yield {}
        return
    arranger = Arranger(streams, scan)
    markers: dict[int, list[str]] = {}
    chunks: dict[tuple, Paragraph] = {}
    current: dict = {}
    get_layout = document_layout.get_layout_locked
    sort_boxes = document_layout.utils.find_reading_order
    get_raw_lines = document_layout.get_raw_lines

    def remember_page(page: pymupdf.Page, **options) -> None:
        with scan.as_stored() if scan else contextlib.nullcontext():
            get_layout(page, **options)
        current["page"] = page
        current["grids"] = {
            tuple(pymupdf.IRect(box["group_bbox"])): [
                box["group_bbox"][0] + x for x in box["table_grid"].v_lines
            ]
            for box in page.layout_information
            if box["class_name"] == "table" and box["table_grid"]
        }

    def arrange(page_rect, blocks, boxes, **options) -> list:
        page = current["page"]
        chunks.clear()
        try:
            return arrange_page(page, page_rect, blocks, boxes, **options)
        except Exception as error:  # whatever it is, the other pages can go on
            warn_about_page(page.number, error)
            chunks.clear()
            markers.pop(page.number, None)
            return sort_boxes(page_rect, blocks, boxes, **options)

    def arrange_page(page, page_rect, blocks, boxes, **options) -> list:
        panels, icons = scan.areas(page) if scan else find_panels(page)
        info = Page(
            page.number,
            page_rect,
            [tuple(box) for box in boxes],
            current["grids"],
            panels,
            icons,
            page.get_text("words"),
        )
        paragraphs = arranger.arrange(info, [b for b in blocks if b["type"] == 0])
        if paragraphs is None:
            boxes = arranger.mark_page_headers(info, blocks, boxes)
            return sort_boxes(page_rect, blocks, boxes, **options)
        markers[page.number] = [paragraph.marker for paragraph in paragraphs]
        result = []
        for number, paragraph in enumerate(paragraphs):
            # Makes each box unique, as several can have the same place.
            area = pymupdf.Rect(paragraph.box) + (0, 0, 0, number * 1e-3)
            result.append([*area, paragraph.kind])
            chunks[tuple(area)] = paragraph
        return result

    def lines_of_box(*args, clip=None, **options) -> list:
        paragraph = chunks.get(tuple(clip)) if clip else None
        if paragraph is None:
            return get_raw_lines(*args, clip=clip, **options)
        if paragraph.cells:
            return table_lines(paragraph)
        return paragraph_lines(paragraph.lines, words)

    with (
        mock.patch.object(scan or arranger, "look_at_image", True, create=True),
        mock.patch.object(document_layout, "get_layout_locked", remember_page),
        mock.patch.object(document_layout.utils, "find_reading_order", arrange),
        mock.patch.object(document_layout, "get_raw_lines", lines_of_box),
    ):
        yield markers


def table_lines(table: Paragraph) -> list:
    """A table in Markdown as a single piece of text."""
    first, *rest = ["|".join(["", *row, ""]) for row in table.cells or []]
    rule = "|" + "---|" * len(table.cells[0]) if table.cells else ""
    span = table.lines[0].spans[0] | {
        "text": "\n".join([first, rule, *rest]),
        "bbox": table.box,
        "flags": 0,
        "char_flags": 0,
        "line": 0,
        "block": 0,
        "dir": (1.0, 0.0),
    }
    return [[table.box, [span]]]


def paragraph_lines(lines: list[Line], words: Counter[str]) -> list:
    """The lines of a paragraph in the form that pymupdf4llm expects."""
    result = []
    for number, line in enumerate(lines):
        spans = merge_equal(line.spans)
        if not spans:
            continue
        last = spans[-1]
        text = last["text"].rstrip()
        if (
            number + 1 < len(lines)
            and text.endswith("-")
            and not text.endswith(KEPT_HYPHEN + "-")
        ):
            last["text"] = resolve_hyphen(text, lines[number + 1].text, words)
        for span in spans:
            span["bbox"] = pymupdf.Rect(span["bbox"])
            span["line"], span["block"], span["dir"] = number, 0, (1.0, 0.0)
            span["text"] = DOTS.sub(
                " … ", span["text"].replace("\t", " ").replace(WIDE_SPACE, " ")
            )
        result.append([line.area, spans])
    return result


# --- Finishing the Markdown -------------------------------------------------------


def has_markers(markdown: str) -> bool:
    return any(marker in markdown for marker in MARKERS)


def join_streams(markdown: str) -> str:
    """Join the main text across the boxes in between, which become block quotes."""
    words = Counter(word.lower() for word in WORD.findall(markdown))
    result: list[str] = []
    main: int | None = None  # the last paragraph of the main text
    box: int | None = None  # the last box
    boxes: list[int] = []
    for block in markdown.split("\n\n"):
        block = block.strip()
        marker, text = block[:1], block[1:].strip()
        if not block or (marker in MARKERS and not text):
            continue
        if marker == CONTINUED and main is not None:
            result[main] = join_texts(result[main], text, words)
        elif marker == CAPTION:
            result.append(f"[{text}]")
        elif marker == BOX_CONTINUED and box is not None:
            target = next(
                (n for n in reversed(boxes[-5:]) if OPEN_END.search(result[n])),
                box,
            )
            result[target] = join_texts(result[target], text, words)
        elif marker == BOX and box is not None:
            result[box] += f"\n>\n{quote(text)}"
        elif marker in (BOX, BOX_START, BOX_CONTINUED):
            result.append(quote(text))
            box = len(result) - 1
            boxes.append(box)
        else:
            result.append(text if marker == CONTINUED else block)
            if block.startswith(("#", "|", "![", "[Text in")):
                main = main if block.startswith(("![", "[Text in")) else None
            else:
                main = len(result) - 1
    return "\n\n".join(result) + "\n"


def quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.split("\n"))


def join_texts(first: str, second: str, words: Counter[str]) -> str:
    if first.endswith("-"):
        first = resolve_hyphen(first, second, words)
    if first.endswith("-"):
        return (first[:-1] + second).replace(KEPT_HYPHEN, "-")
    return f"{first} {second}".replace(KEPT_HYPHEN, "-")
