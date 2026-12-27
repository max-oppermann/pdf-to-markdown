"""Put lines of text in reading order, and divide them into paragraphs or table rows.

This goes by what a reader sees as well: the space between columns, indents, gaps and
lines that end early.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from statistics import median

import pymupdf

from .streams import (
    ENUMERATOR,
    Line,
    Streams,
    is_enumerator,
)
from .text_layer import (
    KEPT_HYPHEN,
    WIDE_SPACE,
)

MIN_GUTTER = 5
MAX_LOWER_CASE = 0.25  # of the entries in a list
MIN_FULL_LINE = 40  # letters, for text that is narrower beside a picture
CONTENTS_LINE = re.compile(r"\.{3}[\s.]*\d+$")
DASHES = "–—•-"
SENTENCE_END = re.compile(r"[.!?:;…\]][»«\"”“’)‹›\]]*$")
CELL_END = re.compile(r"(?<=\w\w)\s*(?:\t| {2})\s*(?=\S)|(?<=\d)\t(?=\d)")
WIDE_CELL_END = re.compile(rf"{CELL_END.pattern}|(?<=\w\w){WIDE_SPACE}")


# --- Columns ----------------------------------------------------------------------


def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


def find_gutter(lines: list[Line]) -> float | None:
    """Where the space between two columns is, which only few lines cross."""
    best, gutter = 0, None
    for x in sorted({line.left for line in lines}):
        right = [line for line in lines if line.left >= x - 0.5]
        left = [line for line in lines if line.right <= x - MIN_GUTTER]
        if not left or not right:
            continue
        # Lines above or below both columns do not matter.
        top = max(min(l.base for l in side) for side in (left, right))
        bottom = min(max(l.base for l in side) for side in (left, right))
        # A loose line falls into pieces as well, but these stand in a single row.
        few = min(len(left), len(right)) < 3 or bottom - top < 1.8 * lines[0].style.size
        crossing = sum(
            (few or top <= line.base <= bottom)
            and line.left < x - 0.5
            and line.right > x - MIN_GUTTER
            for line in lines
        )
        score = min(len(left), len(right)) - 2 * crossing
        if score <= best or not any(
            overlap(a.area.y0, a.area.y1, b.area.y0, b.area.y1) > 0
            for a in left
            for b in right
        ):
            continue
        best, gutter = score, x
    return gutter


def split_columns(lines: list[Line]) -> list[list[Line]]:
    """The columns in reading order. Lines across all columns divide the page."""
    gutter = find_gutter(lines)
    if gutter is None:
        return [sorted(lines, key=lambda line: (round(line.base), line.left))]
    across = [
        line
        for line in lines
        if line.left < gutter - 0.5 and line.right > gutter + MIN_GUTTER
    ]
    result: list[list[Line]] = []
    rest = sorted((l for l in lines if l not in across), key=lambda line: line.base)
    for line in [*sorted(across, key=lambda line: line.base), None]:
        band = [l for l in rest if line is None or l.base < line.base]
        rest = rest[len(band) :]
        left = [l for l in band if l.left < gutter - 0.5]
        for side in (left, [l for l in band if l not in left]):
            if side:
                result += split_columns(side)
        if line:
            if result and not band and result[-1][-1] in across:
                result[-1].append(line)
            else:
                result.append([line])
    return result


def find_table(lines: list[Line], *, main: bool, share: float = 0.4) -> list[Line]:
    """The lines of a table or timeline that layout analysis has missed.

    Unlike the lines of a text in columns, its entries do not fill their columns.
    """
    cells = split_lines(lines)
    rows = group_rows(cells)
    several = [index for index, row in enumerate(rows) if len(row) > 1]
    if len(several) < 3:
        return []
    first, last = several[0], several[-1]
    if len(several) < share * (last - first + 1):
        return []
    columns = find_columns(rows[first : last + 1])
    # The last entry can have more than one line.
    while (
        last + 1 < len(rows)
        and rows[last + 1][0].left > columns[-1][0] - 3
        and rows[last + 1][0].base - rows[last][0].base < 1.6 * rows[last][0].style.size
    ):
        last += 1
    rows = rows[first : last + 1]
    if len(columns) < (3 if main else 2):
        return []
    for x0, x1 in columns:
        inside = [
            cell
            for row in rows
            for cell in row
            if overlap(cell.left, cell.right, x0, x1) > 0
        ]
        if all(is_enumerator(cell.parts) for cell in inside):
            return []  # just a list
        full = sum(cell.right - cell.left > 0.93 * (x1 - x0) for cell in inside)
        if x1 - x0 > 90 and full > 0.5 * len(inside):
            return []  # running text
    top, bottom = rows[0][0].base - 2, rows[-1][0].base + 2
    return [line for line in lines if top < line.base < bottom]


def split_lines(lines: list[Line], *, wide_spaces: bool = False) -> list[Line]:
    """The cells of a table, which can be stored as a single line with tabs.

    Wide spaces only count on request, as they also occur in justified text.
    """
    cells = []
    for line in lines:
        groups: list[list[dict]] = []
        for part in line.parts:
            size = part["spans"][0]["size"]
            for piece in split_at_tabs(
                part, WIDE_CELL_END if wide_spaces else CELL_END
            ):
                above = groups[-1] if groups else None
                if (
                    above
                    and not piece["apart"]
                    and piece["bbox"][0] - above[-1]["bbox"][2]
                    < (3 * size if is_enumerator(above) else 3)
                ):
                    above.append(piece)
                else:
                    groups.append([piece])
        cells += [Line(group, line.block) for group in groups]
    return cells


def split_at_tabs(part: dict, end: re.Pattern[str]) -> list[dict]:
    """Divide a line at the tabs after its words, but not after a number like "3."."""
    pieces: list[list[dict]] = [[]]
    for span in part["spans"]:
        above = pieces[-1][-1] if pieces[-1] else None
        if (
            above
            and span["bbox"][0] - above["bbox"][2] > 0.5 * span["size"]
            and not ENUMERATOR.fullmatch(above["text"].strip() + " ")
        ):
            pieces.append([])
        while match := end.search(span["text"]):  # the place is only an estimate
            text, (x0, y0, x1, y1) = span["text"], span["bbox"]
            middle = x0 + (x1 - x0) * match.start() / len(text)
            after = x0 + (x1 - x0) * match.end() / len(text)
            before = {"text": text[: match.start()], "bbox": (x0, y0, middle, y1)}
            pieces[-1].append(span | before)
            pieces.append([])
            span = span | {"text": text[match.end() :], "bbox": (after, y0, x1, y1)}
        pieces[-1].append(span)
        if re.search(r"\w\s*\t\s*$", span["text"]):
            pieces.append([])
    result = []
    for spans in pieces:
        spans = [span for span in spans if span["text"].strip()]
        if spans:
            box = pymupdf.Rect(spans[0]["bbox"])
            for span in spans[1:]:
                box |= pymupdf.Rect(span["bbox"])
            apart = bool(result)  # although the gap can look like none
            result.append(part | {"spans": spans, "bbox": tuple(box), "apart": apart})
    return result


def group_rows(cells: list[Line]) -> list[list[Line]]:
    rows: list[list[Line]] = []
    for cell in sorted(cells, key=lambda cell: cell.base):
        if rows and abs(cell.base - rows[-1][0].base) < 1.5:
            rows[-1].append(cell)
        else:
            rows.append([cell])
    return [sorted(row, key=lambda cell: cell.left) for row in rows]


def tidy_cell(text: str) -> str:
    """A cell without extra spaces, also in "5. - 12. May"."""
    text = " ".join(text.replace(KEPT_HYPHEN, "").split())
    return re.sub(r"(?<=[\w.]) ?- ?(?=\d)", "-", text)


def find_columns(rows: list[list[Line]]) -> list[tuple[float, float]]:
    """The left and right edges of the columns, going by the fullest rows."""
    most = max(map(len, rows))
    columns: list[tuple[float, float]] = []
    cells = [cell for row in rows if len(row) > 0.9 * most for cell in row]
    for cell in sorted(cells, key=lambda cell: cell.left):
        if columns and cell.left < columns[-1][1]:
            columns[-1] = (columns[-1][0], max(columns[-1][1], cell.right))
        else:
            columns.append((cell.left, cell.right))
    return columns


def page_columns(lines: list[Line]) -> list[tuple[float, float]]:
    return find_columns(group_rows(split_lines(lines)))


def write_table(lines: list[Line], *, main: bool) -> list[list[str]]:
    """The cells of such a table. A line that only fills the last column continues it."""
    columns = page_columns(lines)
    rows = group_rows(split_lines(lines, wide_spaces=len(columns) == 3))
    result: list[list[str]] = []
    last_base = 0.0
    for row in rows:
        texts = [""] * len(columns)
        for cell in row:
            place = max(
                range(len(columns)),
                key=lambda n: overlap(cell.left, cell.right, *columns[n]),
            )
            texts[place] = f"{texts[place]} {cell.text}".strip()
        texts = [tidy_cell(text) for text in texts]
        above = result[-1] if result else None
        gap = row[0].base - last_base
        last_base = row[0].base
        near = gap < 2.5 * row[0].style.size
        continues = near and above and above[-1] and not any(texts[:-1])
        # The date of an entry can start on the line above its text.
        if above and (continues or main and not above[-1]):
            for place, text in enumerate(texts):
                if above[place].endswith("-") and text[:1].islower():
                    above[place] = above[place][:-1] + text
                else:
                    above[place] = tidy_cell(f"{above[place]} {text}")
        else:
            result.append(texts)
    return result


# --- Paragraphs -------------------------------------------------------------------


@dataclass
class Paragraph:
    lines: list[Line]
    marker: str = ""
    kind: str = "text"
    area: pymupdf.Rect | None = None  # of a table or picture
    titled: bool = False  # whether an icon marks it as the start of a box
    cells: list[list[str]] | None = None  # of a table that this module has found

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines)

    @property
    def box(self) -> pymupdf.Rect:
        if self.area:
            return self.area
        area = pymupdf.Rect(self.lines[0].area)
        for line in self.lines[1:]:
            area |= line.area
        return area


def is_short(lines: list[Line], line: Line) -> bool:
    """Whether a line ends before the lines above it, as the last of a paragraph."""
    if not lines:
        return False
    return line.right < max(other.right for other in lines[-3:]) - 10


def first_word_width(line: Line) -> float:
    """An estimate that includes the space before the word."""
    word = line.text.split()[0]
    return (len(word) + 1) / len(line.text) * (line.right - line.left)


def has_hanging_indents(column: list[Line], *, main: bool) -> bool:
    """Whether the lines after the first are indented, as in an index."""
    pairs = [
        (above, line)
        for above, line in zip(column, column[1:])
        if 0 < line.base - above.base < 1.6 * line.style.size
    ]
    indented = [
        (above, line)
        for above, line in pairs
        if 4 < line.left - above.left < 25 and not above.bold
    ]
    if len(indented) < 2:
        return False
    # Text can also run around a picture, which gives every line another start.
    places = Counter(round(line.left / 2) for _, line in indented)
    if places.most_common(1)[0][1] < 0.6 * len(indented):
        return False
    edge = max(line.right for line in column)
    # Without justification, a line is full if the next word would not fit.
    full = sum(
        not main
        or above.right > edge - 25
        or above.right + 1.1 * first_word_width(line) > edge
        for above, line in indented
    )
    outdented = sum(
        above.left - line.left > 4 and line.base > above.base
        for above, line in zip(column, column[1:])
    )
    # Lines below a full line of the same start are running text.
    running = sum(
        abs(above.left - line.left) < 1 and above.right > edge - 6
        for above, line in pairs
    )
    return (
        full > 0.7 * len(indented)
        and outdented >= 0.5 * len(indented)
        and running < len(indented)
    )


def find_running_text(column: list[Line], gap: float) -> set[int]:
    """The lines of the texts between lists with hanging indents, by their identity."""
    groups: list[list[Line]] = []
    for line in column:
        if groups and 0 < line.base - groups[-1][-1].base < gap:
            groups[-1].append(line)
        else:
            groups.append([line])
    return {
        id(line)
        for group in groups
        if len(group) >= 3
        and max(l.left for l in group) - min(l.left for l in group) < 3
        and all(l.right > group[0].right - 10 for l in group[:-1])
        for line in group
    }


def has_short_entries(column: list[Line]) -> bool:
    """Whether each line is an entry of its own, so that few end at the same edge."""
    ends = [line.right for line in column if not line.italic]
    if len(ends) < 5 or median(ends) > max(ends) - 25:
        return False
    inside = sum(line.text[:1].islower() for line in column)
    if inside > MAX_LOWER_CASE * len(column):
        return False  # text whose lines begin in the middle of a sentence
    # Text beside a picture is narrower than the rest, but has an edge as well.
    return max(sum(abs(end - other) < 3 for other in ends) for end in ends) < max(
        3, 0.3 * len(ends)
    )


def same_look(first: Line, second: Line) -> bool:
    return first.style == second.style and first.color == second.color


def is_heading_by_color(lines: list[Line], line: Line) -> bool:
    """Whether the lines above are a title that only its color tells from the text."""
    above = {span["color"] for other in lines for span in other.spans}
    return len(above) == 1 and above.isdisjoint(span["color"] for span in line.spans)


def split_paragraphs(
    column: list[Line], streams: Streams, *, main: bool
) -> list[Paragraph]:
    """Divide a column where a reader would see the start of a new paragraph."""
    result: list[Paragraph] = []
    if not column:
        return result
    hanging = has_hanging_indents(column, main=main)
    pitches = [
        line.base - above.base
        for above, line in zip(column, column[1:])
        if line.block == above.block and line.base > above.base
    ]
    pitch = median(pitches) if pitches else 1.25 * column[0].style.size
    entries = has_short_entries(column)
    edge = min(line.left for line in column)
    right_edge = max(line.right for line in column)

    plain_text = find_running_text(column, 1.35 * pitch) if hanging else set()

    def starts_paragraph(lines: list[Line], line: Line) -> bool:
        first, above = lines[0], lines[-1]
        gap = line.base - above.base
        heading = streams.is_heading(line)
        if heading != streams.is_heading(above):
            return True
        if heading:
            return (
                line.style != above.style
                or line.color != above.color
                or gap > 1.6 * line.style.size
                or bool(ENUMERATOR.match(line.text))
            )
        ended = bool(SENTENCE_END.search(above.text))
        goes_on = above.text.endswith("-") or (
            not ended
            and line.text[:1].islower()
            and (above.right > right_edge - 25 or len(above.text) > MIN_FULL_LINE)
        )
        if gap > 1.35 * pitch and not ended and line.text[:1].islower():
            return line.italic != above.italic  # goes on below a picture
        if gap > 1.35 * pitch and (ended or not main or gap > 3 * pitch):
            # A picture can stand in the middle of a paragraph.
            return ended or not above.text.endswith("-")
        if CONTENTS_LINE.search(above.text) or CONTENTS_LINE.search(first.text):
            return True
        # The rest of an entry from the last column, unlike "22. Juni" in a sentence
        after_entry = first.text[:1].islower() and line.left < above.left - 4
        if ENUMERATOR.match(line.text) and (
            line.left > edge + 4
            or after_entry
            or ENUMERATOR.match(first.text)
            or above.text.endswith(":")
        ):
            alike = (line.text[0] in DASHES) == (first.text[0] in DASHES)
            if (abs(line.left - first.left) < 3 and alike) or after_entry or ended:
                return True
        if ENUMERATOR.match(first.text):
            if line.left > first.left + 3:
                return False
            if first.text[0] in DASHES and above.right < right_edge - 10:
                return True  # the text after a list
        if main and ended and line.left < above.left - 4:
            # The text after a list as well, or after the rest of its last entry
            indents = {round(other.left) for other in lines}
            if len(lines) > 1 and (
                len(indents) == 1
                or ENUMERATOR.match(first.text)
                and above.left > first.left + 3
            ):
                return True
        if not main and not goes_on and is_heading_by_color(lines, line):
            return True
        if entries and not line.italic and line.left < edge + 4 and not goes_on:
            return True
        if id(line) in plain_text:
            return False
        if hanging and line.bold == above.bold:
            return line.left < above.left - 3 or (
                abs(line.left - above.left) < 3 and above is first and not goes_on
            )
        if main:
            if not ended and (
                line.text[:1].islower() or not is_short(lines[:-1], above)
            ):
                return False  # moved aside by a picture
            return 4 < line.left - edge < 25 and line.left - above.left > 4
        if line.bold != above.bold and (is_short(lines[:-1], above) or above is first):
            return True
        if line.italic != above.italic and not {line.text[:1], above.text[-1:]} <= {""}:
            whole = all(l.italic == above.italic for l in lines)
            if whole and (ended or is_short([line], above)):
                return True
        return not line.italic and ended and is_short(lines[:-1] or [line], above)

    for line in column:
        if result and not starts_paragraph(result[-1].lines, line):
            result[-1].lines.append(line)
        else:
            result.append(Paragraph([line]))
    for paragraph in result:
        first = paragraph.lines[0]
        if re.match(r"[–—•-]\s", first.text) and (
            len(paragraph.lines) == 1 or paragraph.lines[1].left > first.left + 3
        ):
            paragraph.kind = "list-item"
    return result
