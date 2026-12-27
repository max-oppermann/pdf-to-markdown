"""Tell the main text of a book from the text in the boxes beside it.

Books with boxes set the two in different typefaces. This module finds out which ones, and
what the headings, running heads, page numbers and captions look like.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import NamedTuple

import pymupdf

from .text_layer import (
    SMALL_CAPITALS,
    WHITE,
    is_horizontal,
    line_text,
)

MIN_SIDE_SHARE = 0.2  # of the text that is set in either of the two typefaces
MIN_SIDE_PAGES = 0.2
WIDEST_SPACE = 1.2  # in a justified line, by its size. Columns are further apart.
MIN_REPEATS = 3  # of a running head
MIN_PAGE_NUMBERS = 10
MIN_CAPTIONS = 20
MIN_LIKENESS = 0.85  # of a title that OCR has read to its bookmark
DOTS = re.compile(r"[\s\x00-\x1f]*(?:\.[\s\x00-\x1f]?){4,}[\s\x00-\x1f]*")
# A word of a European language, which OCR has not made up
LIKELY_WORD = re.compile(r"(?!.*[^aeiouyäöüAEIOUÄÖÜ]{9})[A-ZÄÖÜ]?[a-zäöüß]{4,}")
PAGE_NUMBER = re.compile(r"\d{1,4}|[ivxlc]+", re.IGNORECASE)
ENUMERATOR = re.compile(r"(?:[–—•-]|\d{1,2}[.)]|[a-z]\))\s")
# Numbers of more than three digits have a thin space, as in "367 000".
NUMBER_OR_DATE = re.compile(r"[\d\s.,/–-]+(?:[A-ZÄÖÜ][a-zäöü]{2,8})?")
CAPTION_NUMBER = re.compile(r"\d{3}(?:\s?[/–-]\s?\d{3})*(?=[ \t]*$|[ \t]+\S)")
STYLE_WORDS = re.compile(
    r"^[A-Z]{6}\+|-?(Bold|Italic|Oblique|Roman|Regular|Medium|Light)|-SC\d+"
)
SAME_TYPEFACE = {"Helvetica": "ArialMT"}  # as good as, and mixed in some books


class Style(NamedTuple):
    family: str
    size: float


def family(font: str) -> str:
    name = STYLE_WORDS.sub("", font)
    return SAME_TYPEFACE.get(name, name)


def plain(text: str) -> str:
    return re.sub(r"[\W_]", "", text).lower()


def letters(text: str) -> int:
    return sum(map(str.isalnum, text))


@dataclass(eq=False)
class Line:
    """A printed line, which MuPDF may have stored in several parts."""

    parts: list[dict]
    block: int  # of MuPDF
    text: str = ""
    area: pymupdf.Rect = field(default_factory=pymupdf.Rect)
    base: float = 0
    style: Style = Style("", 0)
    color: int = 0
    italic: bool = False
    bold: bool = False

    def __post_init__(self) -> None:
        self.parts.sort(key=lambda part: part["bbox"][0])
        self.text = " ".join(line_text(part).strip() for part in self.parts).strip()
        self.area = pymupdf.Rect(self.parts[0]["bbox"])
        for part in self.parts[1:]:
            self.area |= pymupdf.Rect(part["bbox"])
        # What most of the letters look like
        looks: Counter[tuple] = Counter()
        largest = max(span["size"] for span in self.spans)
        for span in self.spans:
            size = largest if SMALL_CAPITALS.search(span["font"]) else span["size"]
            look = (span["font"], round(size, 1), span["color"], span["flags"])
            looks[look] += letters(span["text"]) + 0.01 * len(span["text"].strip())
        font, size, self.color, flags = looks.most_common(1)[0][0]
        self.style = Style(family(font), size)
        self.italic = bool(flags & pymupdf.TEXT_FONT_ITALIC)
        self.bold = bool(flags & pymupdf.TEXT_FONT_BOLD)
        self.base = self.spans[0]["origin"][1]

    @property
    def spans(self) -> list[dict]:
        return [span for part in self.parts for span in part["spans"]]

    @property
    def left(self) -> float:
        return self.area.x0

    @property
    def right(self) -> float:
        return self.area.x1

    @property
    def is_unreadable(self) -> bool:
        """Text in a font without a map, which maps and diagrams often have."""
        printed = [char for char in self.text if not char.isspace()]
        bad = sum(char < " " or char == "\ufffd" for char in printed)
        return bad > 0.3 * len(printed)


def make_line(text: str, area: pymupdf.Rect) -> Line:
    """A bold line that is not printed like this on the page."""
    box = (area.x0, area.y0, area.x1, area.y0 + 10)
    span = {"text": text, "font": "", "size": 10, "color": 0, "bbox": box}
    span |= {"flags": pymupdf.TEXT_FONT_BOLD, "char_flags": 0, "origin": box[:2]}
    return Line([{"spans": [span], "bbox": box}], -1)


def is_enumerator(parts: list[dict]) -> bool:
    text = " ".join(line_text(part).strip() for part in parts)
    return bool(ENUMERATOR.fullmatch(f"{text} "))


def widest_space(parts: list[dict]) -> float:
    """How far the next part of a line can be from these ones, by its size."""
    if is_enumerator(parts):
        return 3
    text = " ".join(line_text(part).strip() for part in parts)
    # Numbers and dates are often cells of a table.
    return 1 if NUMBER_OR_DATE.fullmatch(text) else WIDEST_SPACE


def is_margin_number(part: dict, before: dict) -> bool:
    """A page number that stands right beside a line of text."""
    span, other = part["spans"][0], before["spans"][-1]
    return (
        bool(PAGE_NUMBER.fullmatch(line_text(part).strip()))
        and abs(span["size"] - other["size"]) > 0.5
        and span["color"] != other["color"]
    )


def read_lines(blocks: list[dict]) -> list[Line]:
    lines: list[Line] = []
    for number, block in enumerate(blocks):
        rows: list[list[dict]] = []
        for part in block.get("lines", []):
            if not line_text(part).strip() or not is_horizontal(part):
                continue
            part["spans"] = [span for span in part["spans"] if span["text"].strip()]
            base = part["spans"][0]["origin"][1]
            above = rows[-1] if rows else None
            if (
                above
                and abs(above[0]["spans"][0]["origin"][1] - base) < 1.5
                and not is_margin_number(part, above[-1])
                and (
                    DOTS.match(line_text(part))
                    or part["bbox"][0] - max(other["bbox"][2] for other in above)
                    < part["spans"][0]["size"] * widest_space(above)
                )
            ):
                rows[-1].append(part)
            else:
                rows.append([part])
        lines += [Line(row, number) for row in rows]
    return join_numbers(lines)


def join_numbers(lines: list[Line]) -> list[Line]:
    """Put a number together that is stored in pieces, as "1" and "14 Alpha Jet"."""
    pieces = [line for line in lines if re.fullmatch(r"\d{1,2}", line.text)]
    for piece in sorted(pieces, key=lambda line: -line.left):
        end, size = piece.right, piece.style.size
        rest = next(
            (
                line
                for line in lines
                if line is not piece
                and abs(line.base - piece.base) < 0.5
                and abs(line.left - end) < 0.1 * size
                and line.style == piece.style
                and line.color == piece.color
            ),
            None,
        )
        if rest:
            joined = Line([*piece.parts, *rest.parts], rest.block)
            joined.text = piece.text + (
                rest.text if rest.text[:1].isdigit() else f" {rest.text}"
            )
            lines[lines.index(rest)] = joined
            lines.remove(piece)
    return lines


# --- The two texts of a book ------------------------------------------------------


@dataclass
class Streams:
    """What the lines of a document look like, depending on the text they are from."""

    main: Style
    side: Style
    indented: bool  # whether paragraphs of the main text start with an indent
    has_captions: bool
    running_heads: set[tuple[Style, int]]  # their style and height on the page
    page_numbers: set[tuple[Style, int]]  # their style and height on the page
    outline: dict[int, set[str]]  # titles by page, without spaces
    sections: dict[int, str] = field(default_factory=dict)  # titles by page
    head_texts: set[str] = field(default_factory=set)
    scanned: bool = False  # so that letters can be wrong, and some lines missing
    text_top: float = 0  # where the text starts on the pages of a scan
    text_sides: tuple[float, float] = (0, 0)
    vocabulary: Counter[str] = field(default_factory=Counter)  # of a scan
    lowest_head: float = 0
    numbered_sizes: dict[bool, float] = field(default_factory=dict)  # 1. and a)
    largest: float = 0  # size of a heading
    color: int = 0  # of the text beside the main text

    def is_main(self, line: Line) -> bool:
        return (
            line.style.family == self.main.family
            # Some lines are a little larger, but headings by more than that.
            and -0.3 < line.style.size - self.main.size < 0.8
        )

    def is_side(self, line: Line) -> bool:
        return (
            line.style.family == self.side.family
            and abs(line.style.size - self.side.size) < 0.3
        )

    def is_heading(self, line: Line) -> bool:
        return (
            line.style.family in (self.main.family, self.side.family)
            and line.style.size > self.side.size + 0.3
            and not self.is_main(line)
        )

    def is_running_head(self, line: Line) -> bool:
        if (line.style, round(line.base / 3)) in self.running_heads:
            return True
        if line.area.y1 < self.text_top:
            return True
        # One that stands a little lower than on the other pages
        return line.text in self.head_texts and line.base < self.lowest_head + 15

    def is_hidden_head(self, line: Line) -> bool:
        """The wrong running head, left behind under a photo."""
        return (
            line.text in self.head_texts
            and line.bold
            and line.color == WHITE
            and any(line.style == style for style, _ in self.running_heads)
        )

    def is_noise(self, line: Line, in_picture: bool) -> bool:
        """Whether OCR has read something in a picture that is no text."""
        printed = sum(not char.isspace() for char in line.text)
        # OCR can leave out spaces, as in "KönigreichSachsen".
        words = re.findall(r"[^\W\d_][a-zäöüß]+|[^\W\d_]+", line.text)
        known = [word for word in words if len(word) > 2 and self.vocabulary[word] > 2]
        share = sum(map(len, known)) / max(1, printed)
        if in_picture:
            return share < 0.5 or len(known) < 3
        likely = [word for word in words if LIKELY_WORD.fullmatch(word)]
        readable = sum(len(word) for word in words if word in known or word in likely)
        if self.is_heading(line):
            odd = re.search(r"[\^|~<>_%{}#\u0370-\u03ff]", line.text)
            return bool(odd) or readable < 0.4 * printed
        # Of a line in a handwriting or in old type, only a few words can be read.
        digits = sum(map(str.isdigit, line.text))
        odd = re.search(r"[^\w\s.,;:!?»«›‹()'\"–/&-]", line.text) or not self.is_main(
            line
        )
        if odd and printed > 12 and readable + digits < 0.35 * printed:
            return True
        if any(self.vocabulary[word] > 20 for word in words):
            return False
        if self.is_main(line) and re.fullmatch(r"[^\W_][\w\s.,/-]*", line.text):
            return False  # the end of a word, or an abbreviation in a list
        return max(map(len, words), default=0) < 3 and not digits

    def is_in_outline(self, text: str, *numbers: int) -> bool:
        """Whether a bookmark that leads to one of these pages has this title."""
        text = plain(text)
        titles = {title for n in numbers for title in self.outline.get(n, ())}
        if not self.scanned:
            return text in titles
        return any(
            len(title) > 5
            and (
                text.startswith(title)
                or SequenceMatcher(None, text, title).ratio() > MIN_LIKENESS
            )
            for title in titles
        )

    def is_page_number(self, line: Line) -> bool:
        if self.scanned and line.text.isdecimal():
            left, right = self.text_sides
            return line.right < left or line.left > right
        return (line.style, round(line.base / 3)) in self.page_numbers and bool(
            PAGE_NUMBER.fullmatch(line.text)
        )


def find_streams(
    document: pymupdf.Document, *, vocabulary: Counter[str] | None = None
) -> Streams | None:
    """The typefaces of the main text and of the text beside it, if there are two.

    A scan comes with its vocabulary, the words that OCR has read in it.
    """
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE
    pages = [
        read_lines(page.get_text("dict", flags=flags)["blocks"]) for page in document
    ]
    streams = find_typefaces(pages, scanned=vocabulary is not None)
    if streams is None:
        return None
    streams.vocabulary = vocabulary or Counter()
    colors = Counter(l.color for ls in pages for l in ls if streams.is_side(l))
    streams.color = colors.most_common(1)[0][0]

    captions = indents = 0
    for lines in pages:
        captions += sum(
            bool(CAPTION_NUMBER.match(line.text))
            for line in lines
            if streams.is_main(line) or streams.is_side(line)
        )
        body = [line for line in lines if streams.is_main(line)]
        indents += sum(
            above.block == line.block and 4 < above.left - line.left < 25
            for above, line in zip(body, body[1:])
        )
    streams.indented = indents > len(pages) / 4
    streams.has_captions = captions >= MIN_CAPTIONS
    heads_by_page = learn_running_heads(streams, document, pages)
    if streams.scanned:
        measure_text(streams, pages)
    learn_heading_sizes(streams, pages)
    streams.sections = find_sections(streams, heads_by_page)
    for _, title, number in document.get_toc():
        streams.outline.setdefault(number - 1, set()).add(plain(title))
    return streams


def find_typefaces(pages: list[list[Line]], *, scanned: bool) -> Streams | None:
    """The two typefaces, if enough pages have text in both."""
    sizes: Counter[Style] = Counter()
    for line in (line for lines in pages for line in lines):
        sizes[line.style] += letters(line.text)
    if not sizes:
        return None
    main = sizes.most_common(1)[0][0]
    others = [(n, style) for style, n in sizes.items() if style.family != main.family]
    count, side = max(others, default=(0, main))
    if count < MIN_SIDE_SHARE * (count + sizes[main]):
        return None
    if side.size > main.size:  # The boxes can have more text, but in smaller letters.
        main, side = side, main
    streams = Streams(main, side, False, False, set(), set(), {}, scanned=scanned)
    streams.largest = max(
        style.size for style in sizes if style.family in (main.family, side.family)
    )
    # A book that merely changes its typeface has no text beside its text.
    both = sum(
        sum(map(streams.is_main, lines)) >= 5 and sum(map(streams.is_side, lines)) >= 2
        for lines in pages
    )
    return streams if both >= MIN_SIDE_PAGES * len(pages) else None


def learn_running_heads(
    streams: Streams, document: pymupdf.Document, pages: list[list[Line]]
) -> dict[int, list[Line]]:
    """Learn where running heads and page numbers stand.

    Returns the lines at the top of each page that can be running heads.
    """
    heads: Counter[tuple] = Counter()
    numbers: Counter[tuple] = Counter()
    by_page: dict[int, list[Line]] = {}
    for page, lines in zip(document, pages, strict=True):
        for line in lines:
            if streams.is_main(line) or streams.is_side(line):
                continue
            if PAGE_NUMBER.fullmatch(line.text):
                numbers[line.style, round(line.base / 3)] += 1
            elif line.area.y1 < 0.1 * page.rect.height:
                heads[line.style, round(line.base / 3), line.text] += 1
                by_page.setdefault(page.number, []).append(line)
    # One that occurs only once, as in an appendix, still has the place of the others.
    for (style, height, text), count in heads.items():
        if count >= MIN_REPEATS:
            streams.running_heads |= {(style, height + n) for n in (-1, 0, 1)}
            streams.head_texts.add(text)
            streams.lowest_head = max(streams.lowest_head, 3 * height)
    streams.page_numbers = {k for k, n in numbers.items() if n >= MIN_PAGE_NUMBERS}
    return by_page


def measure_text(streams: Streams, pages: list[list[Line]]) -> None:
    """Find the edges of the text in a scan.

    OCR reads the white titles above the text differently every time.
    """
    text = [[line for line in lines if streams.is_main(line)] for lines in pages]
    tops = sorted(min(line.area.y0 for line in lines) for lines in text if lines)
    streams.text_top = tops[len(tops) // 20] - 0.8 * streams.main.size
    lefts = sorted(line.left for lines in text for line in lines)
    rights = sorted(line.right for lines in text for line in lines)
    streams.text_sides = lefts[len(lefts) // 50], rights[-len(rights) // 50]


def learn_heading_sizes(streams: Streams, pages: list[list[Line]]) -> None:
    """A few headings of the same kind can be set in a slightly different size."""
    kinds: dict[bool, Counter[float]] = {}
    for line in (line for lines in pages for line in lines):
        if streams.is_heading(line) and ENUMERATOR.match(line.text):
            kinds.setdefault(line.text[0].isdigit(), Counter())[line.style.size] += 1
    streams.numbered_sizes = {k: c.most_common(1)[0][0] for k, c in kinds.items()}


def find_sections(
    streams: Streams, heads_by_page: dict[int, list[Line]]
) -> dict[int, str]:
    """Sections whose title is only given by the running heads, by their first page.

    The left page then says "Information" every time, and the right one the topic.
    """
    heads = {
        number: " ".join(line.text for line in lines if streams.is_running_head(line))
        for number, lines in heads_by_page.items()
    }
    counts = Counter(heads.values())
    topics: dict[str, dict[int, str]] = {}
    for number, head in heads.items():
        topic = heads.get(number + 1, "")
        if counts[head] >= MIN_REPEATS and counts[topic] == 1 and "\ufffd" not in topic:
            topics.setdefault(head, {})[number] = f"{head}: {topic}"
    return {
        number: title
        for head, found in topics.items()
        if len(found) > 0.8 * counts[head]
        for number, title in found.items()
    }


def readable_text(page: pymupdf.Page, streams: Streams) -> str:
    """The text of a page without the labels of its maps and diagrams.

    A running head counts as well, as the pages with nothing else are maps.
    """
    blocks = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]
    return "\n".join(
        line.text
        for line in read_lines(blocks)
        if streams.is_main(line)
        or streams.is_side(line)
        or streams.is_running_head(line)
    )
