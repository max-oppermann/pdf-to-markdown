"""Read scanned books whose pages carry the text of an earlier OCR behind their image.

Such a text layer has the right words in the right places, but OCR has to guess their
look. One typeface becomes several fonts in several sizes, parts of words turn bold, and
all text has the same color. What the layout tells a reader is only in the image.

This module gives the text a look that follows the page: one font for letters with serifs
and one for those without, and the colors that are printed. It finds the coloured areas
and the icons of boxes in the image as well, and leaves out what OCR read in pictures.
"""

from __future__ import annotations

import contextlib
import re
from collections import Counter
from collections.abc import Iterator
from unittest import mock

import cv2
import numpy as np
import pymupdf

from .ocr import read_text
from .safety import warn_about_page

INVISIBLE = 3  # how text is drawn that only lies behind an image
SAMPLE = 40  # pages
IMAGE_DPI = 144
SERIFS = re.compile(
    r"palatino|times|antiqua|bookman|garamond|georgia|century(?!gothic)|cambria"
    r"|constantia|sylfaen|nimbusrom|minion|caslon|baskerville|bodoni|didot|charter"
    r"|(?<!sans)serif",
    re.IGNORECASE,
)
SERIF_FONT, SANS_FONT = "ScanSerif", "ScanSans"
WHITE = 0xFFFFFF
WORD = re.compile(r"[^\W\d_]+")
MIN_SATURATION = 28  # of a colored word
COMMON = 20  # times that a short word occurs
MIN_COUNT = 3  # of a word that corrects another one
SIMILAR = {"i": "l", "l": "i", "e": "c", "c": "e"}
UMLAUTS = {"A": "Ä", "O": "Ö", "U": "Ü"}
# How OCR reads the small arrows in front of words that a box explains
ARROWS = {*"•·^>►▸▶*"}
# Letters set apart, with at most a few pairs among them: "B u n d es k r i e g"
SPACED = re.compile(
    r"(?<![^\W_])(?:[^\W\d_] (?:[^\W\d_]{1,2} )*){2,}[^\W\d_]{1,2}(?![^\W_])"
)
SPACED_NUMBER = re.compile(r"(?<!\S)\d(?: \d){2,3}(?![^\s.,;)])")
DIGITS = str.maketrans("SlIO", "8110")
MONTHS = "Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober"
MONTH_NAMES = {*MONTHS.split("|"), "November", "Dezember"}
DATE_START = re.compile(rf"\s*[\d./–-]+\s*(?:{'|'.join(MONTH_NAMES)})\b(?! \d)")
DAY = re.compile(rf"\b[SlIO\d]{{1,2}}(?=\. ?(?:{MONTHS}|November|Dezember)\b)")
MAX_SHIFT = 11  # points between a text line and its place in the image
MAX_COLUMN = 0.55  # of the width of the page
MIN_PANEL = 3000  # square points
BOLD = pymupdf.TEXT_FONT_BOLD
BOLD_PRINT = pymupdf.mupdf.FZ_STEXT_BOLD


def is_scan(document: pymupdf.Document) -> bool:
    """Whether nearly all pages are images with invisible text."""
    step = max(1, document.page_count // SAMPLE)
    scanned = typeset = 0
    for number in range(0, document.page_count, step):
        page = document[number]
        kinds = {span["type"] for span in page.get_texttrace()}
        if not kinds:
            continue
        covered = any(
            (pymupdf.Rect(info["bbox"]) & page.rect).get_area()
            > 0.8 * page.rect.get_area()
            for info in page.get_image_info()
        )
        if covered and kinds == {INVISIBLE}:
            scanned += 1
        else:
            typeset += 1
    return scanned > 9 * typeset


class Scan:
    """The look of the text on the pages of a scan."""

    def __init__(self, document: pymupdf.Document) -> None:
        self.document = document
        self.serif, self.sans = self._usual_sizes()
        self.images: dict[int, np.ndarray] = {}  # only of the last page
        self.colors: dict[tuple, int] = {}
        self.icons: dict[int, list[pymupdf.Rect]] = {}
        self.paused = False
        self.unreadable: set[int] = set()  # pages that keep their stored text
        self.look_at_image = False  # which takes time, until the pages are arranged
        self.words: Counter[str] = Counter()
        for page in document:
            for line in page.get_text(flags=2).split("\n"):
                found = WORD.findall(line)
                self.words.update(found[:-1] if line.rstrip().endswith("-") else found)

    def _usual_sizes(self) -> tuple[float, float]:
        sizes: dict[bool, Counter[float]] = {True: Counter(), False: Counter()}
        step = max(1, self.document.page_count // (4 * SAMPLE))
        for number in range(0, self.document.page_count, step):
            for block in self.document[number].get_text("dict", flags=2)["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        serif = bool(SERIFS.search(span["font"]))
                        sizes[serif][round(span["size"], 1)] += len(span["text"])
        return tuple(middle(sizes[serif]) for serif in (True, False))

    def image(self, page: pymupdf.Page) -> np.ndarray:
        if page.number not in self.images:
            pixmap = page.get_pixmap(dpi=IMAGE_DPI, alpha=False)
            pixels = np.frombuffer(pixmap.samples, np.uint8)
            shape = (pixmap.height, pixmap.width, pixmap.n)
            self.images = {page.number: pixels.reshape(shape)[:, :, :3]}
            self.colors = {}
        return self.images[page.number]

    def cut(self, page: pymupdf.Page, area: tuple) -> np.ndarray:
        scale = IMAGE_DPI / 72
        x0, y0, x1, y1 = (max(0, round(value * scale)) for value in area)
        return self.image(page)[y0 : max(y1, y0 + 1), x0 : max(x1, x0 + 1)]

    def light(self, page: pymupdf.Page, area: tuple) -> np.ndarray:
        """How bright an area is, with white text on a dark ground turned around."""
        light = self.cut(page, area).astype(float).mean(axis=2)
        return 255 - light if np.median(light) < 140 else light

    def color(self, page: pymupdf.Page, area: tuple) -> int:
        """The printed color of a word: black, white or a full tone of its hue."""
        self.image(page)  # clears the colors of the last page
        key = tuple(round(value) for value in area)
        if key not in self.colors:
            x0, y0, x1, y1 = area
            self.colors[key] = ink_color(self.cut(page, (x0, y0 - 1, x1, y1 + 1)))
        return self.colors[key]

    # --- Boxes --------------------------------------------------------------------

    def areas(
        self, page: pymupdf.Page
    ) -> tuple[list[pymupdf.Rect], list[pymupdf.Rect]]:
        """The coloured areas of a page, and the icons at the start of boxes."""
        return find_areas(self.image(page)), self.icons.get(page.number, [])

    def is_text(self, line: dict) -> bool:
        words = WORD.findall(line_text(line))
        return len(line_letters(line)) > 5 or any(
            len(word) > 1 and self.words[word] > COMMON for word in words
        )

    def find_icons(self, page: pymupdf.Page, blocks: list[dict]) -> list[pymupdf.Rect]:
        """An icon stands in the indent of the first two lines of a box."""
        lines = [
            (pymupdf.Rect(line["bbox"]), line)
            for block in blocks
            for line in block.get("lines", [])
            if line["spans"] and not SERIFS.search(line["spans"][0]["font"])
        ]
        words = [area for area, line in lines if len(line_letters(line)) > 2]
        texts = [area for area, line in lines if self.is_text(line)]
        icons: list[pymupdf.Rect] = []
        for area in texts:
            height = area.height
            edges = [
                other.x0
                for other in texts
                if 0 < other.y0 - area.y0 < 6 * height
                and 1.4 * height < area.x0 - other.x0 < 4.5 * height
                and other.x1 > area.x0
            ]
            if not edges:
                continue
            edge = max(edges)
            beside = [
                other
                for other in texts
                if abs(other.y0 - area.y0) < 0.5 * height
                and other.x0 < area.x0 - 2 < other.x1 + 4.5 * height
                and other is not area
            ]
            if beside or any(
                near(icon, edge) and area.y0 - icon.y0 < 3.5 * height for icon in icons
            ):
                continue
            place = (
                edge - 1,
                area.y0 - 0.3 * height,
                area.x0 - 2,
                area.y0 + 2 * height,
            )
            if any(abs(pymupdf.Rect(place) & word) > 0.2 * abs(word) for word in words):
                continue
            light = self.cut(page, place).mean(axis=2)
            if 0.02 < (light < 110).mean() < 0.6:
                icon = (edge, area.y0, min(edge + 1.7 * height, area.x0 - 2), place[3])
                icons.append(pymupdf.Rect(icon))
        return icons

    # --- Correcting the text ------------------------------------------------------

    def restyle(self, page: pymupdf.Page, blocks: list[dict]) -> None:
        """Change the look of the text, given with each letter by itself."""
        if self.look_at_image:
            self.align(page, blocks)
            self.drop_icons(page, blocks)
            self.rebuild(page, blocks)
        for block in blocks:
            above = ""
            for line in block.get("lines", []):
                self.correct(line, above)
                above = line_text(line)
                # Where OCR takes words for bold, it is wrong about the numbers as well.
                bold = any(
                    span["flags"] & BOLD and has_words(span) for span in line["spans"]
                )
                line["spans"] = [
                    part
                    for span in line["spans"]
                    if span["chars"]
                    for part in self._restyle(page, span, keep_bold=not bold)
                ]

    def drop_icons(self, page: pymupdf.Page, blocks: list[dict]) -> None:
        icons = self.icons[page.number] = self.find_icons(page, blocks)
        for block in blocks:
            for line in block.get("lines", []):
                # What OCR read in the icon
                line["spans"] = [
                    span
                    for span in line["spans"]
                    if len(line_letters({"spans": [span]})) > 2
                    or self.is_text({"spans": [span]})
                    or not any(
                        pymupdf.Point(center(span["bbox"])) in icon + (-4, -4, 4, 6)
                        for icon in icons
                    )
                ]

    def align(self, page: pymupdf.Page, blocks: list[dict]) -> None:
        """Move lines to the height at which they are printed.

        OCR stores the lines of a block at even distances, which can put a date in a
        table beside the wrong entry.
        """
        columns, narrow = [], []
        numbers = {}
        for number, block in enumerate(blocks):
            lines = [line for line in block.get("lines", []) if line["spans"]]
            numbers |= {id(line): number for line in lines}
            if any(width(line) > MAX_COLUMN * page.rect.width for line in lines):
                columns.append(lines)
            else:
                narrow += lines
        for column in [*columns, *find_columns(narrow)]:
            rows: list[list[dict]] = []
            for line in sorted(column, key=baseline):
                if rows and baseline(line) - baseline(rows[-1][0]) < 1:
                    rows[-1].append(line)
                else:
                    rows.append([line])
            heights, printed, starts = [], [], []
            for row in rows:
                longest = max(row, key=width)
                x0, y0, x1, y1 = longest["bbox"]
                top = max(0, y0 - MAX_SHIFT)
                strip = self.light(page, (x0, top, x1, y1 + MAX_SHIFT))
                heights.append(baseline(longest))
                printed.append([top + height for height in find_rows(strip)])
                starts.append(
                    not starts
                    or numbers[id(row[0])] != numbers[id(rows[len(starts) - 1][0])]
                )
            for row, shift in zip(rows, find_shifts(heights, printed, starts)):
                for line in row if abs(shift) > 0.3 else []:
                    move(line, shift)

    def rebuild(self, page: pymupdf.Page, blocks: list[dict]) -> None:
        """Put the words together to the lines and blocks that are printed.

        The font that OCR has chosen can be too narrow, which leaves gaps in a line, or
        too wide, which closes the gap between two columns.
        """
        stored = [
            line
            for block in blocks
            for line in block.get("lines", [])
            if any(ink_of(span["chars"]) for span in line["spans"])
        ]
        rows: list[list[dict]] = []
        for line in sorted(stored, key=baseline):
            x0, _, x1, _ = line["bbox"]
            for row in rows[-3:]:
                if abs(baseline(line) - baseline(row[0])) < 1.5 and all(
                    min(x1, other["bbox"][2]) - max(x0, other["bbox"][0]) < 4
                    for other in row
                ):
                    row.append(line)
                    break
            else:
                rows.append([line])
        lines: list[dict] = []
        for row in rows:
            words = [
                span
                | {
                    "chars": word,
                    "bbox": union(ink_of(word)),
                    "line": id(line),
                    "is_date": bool(DATE_START.match(line_text(line)))
                    and "".join(c["c"] for c in word).strip() in MONTH_NAMES,
                }
                for line in row
                for span in line["spans"]
                for word in split_words(span["chars"])
                if ink_of(word)
            ]
            words.sort(key=lambda word: word["bbox"][0])
            line: list[dict] = []
            for word, following in zip(words, [*words[1:], None]):
                line.append(word)
                if following is None or self.is_gap(page, word, following):
                    limit = following["bbox"][0] if following else page.rect.width
                    self.fix_end(page, word, limit)
                    lines.append(make_line(line))
                    line = []
        others = [block for block in blocks if "lines" not in block]
        blocks[:] = [
            {
                "type": 0,
                "number": number,
                "bbox": union(block),
                "lines": block,
            }
            for number, block in enumerate(map(same_size, group_lines(lines)))
        ] + others

    def fix_end(self, page: pymupdf.Page, word: dict, limit: float) -> None:
        """Let the last word of a line end where it does in the image."""
        x0, y0, x1, y1 = word["bbox"]
        size = word["size"]
        start = max(x0, x1 - 2 * size)
        area = (start, y0 + 1, min(limit - 1, x1 + 3 * size), y1 - 1)
        if area[2] - area[0] < 0.5 * size:
            return
        light = self.light(page, area)
        ink = np.flatnonzero((light < np.median(light) - 70).any(axis=0))
        end, last = 0, 0
        for column in ink * 72 / IMAGE_DPI:
            if column - last > 0.5 * size and column > x1 - start - size:
                break
            end = last = column
        if ink.size and abs(start + end - x1) > 1:
            last_char = ink_of(word["chars"])[-1]
            left, top, _, bottom = last_char["bbox"]
            right = max(left + 0.5, start + end)
            last_char["bbox"] = (left, top, right, bottom)
            word["bbox"] = (x0, y0, right, y1)

    def is_gap(self, page: pymupdf.Page, left: dict, right: dict) -> bool:
        """Whether two words belong to different columns."""
        size = max(left["size"], right["size"])
        a, b = left["bbox"], right["bbox"]
        space = b[0] - a[2]
        if left["is_date"] and space > 0.45 * size:
            return True  # what happened on this day stands in the next column
        if space < (0.9 if left["line"] == right["line"] else 0.2) * size:
            return False
        if space > 5 * size:
            return True
        # Up to the middle of both words, as their places are not exact
        area = (
            (a[0] + a[2]) / 2 if a[2] - a[0] < 40 else a[2] - 20,
            min(a[1], b[1]) + 1,
            (b[0] + b[2]) / 2 if b[2] - b[0] < 40 else b[0] + 20,
            max(a[3], b[3]) - 1,
        )
        if area[2] - area[0] < size:
            return space > size
        light = self.light(page, area)
        blank = (light > np.median(light) - 60).mean(axis=0) > 0.94
        scale = 72 / IMAGE_DPI
        widest = run = end = 0
        for column, is_blank in enumerate(blank, start=1):
            run = run + 1 if is_blank else 0
            if run > widest:
                widest, end = run, column
        # OCR has kept the words of two columns apart already.
        apart = 1.4 if left["line"] == right["line"] else 0.7
        if not SERIFS.search(left["font"]):
            apart = max(apart, 1.0)  # its smaller text has wider spaces
        text = "".join(char["c"] for char in left["chars"]).strip()
        if re.fullmatch(r"\d{1,2}\.", text):
            apart = 1.6  # "27. Mai"
        if widest * scale <= apart * size:
            return False
        # The space between two columns goes on above or below the line, whereas other
        # words stand there in a text whose lines are set loosely.
        x0, x1 = area[0] + (end - widest) * scale, area[0] + end * scale
        return any(
            self.widest_blank(page, (x0, y0, x1, y1)) > 0.7 * size
            for y0, y1 in ((a[1] - size, a[3]), (a[1], a[3] + size))
        )

    def widest_blank(self, page: pymupdf.Page, area: tuple) -> float:
        """The width of the widest strip in an area that has no ink from top to bottom."""
        light = self.light(page, area)
        ink = (light < np.median(light) - 60).any(axis=0)
        edges = np.flatnonzero(np.concatenate([[True], ink, [True]]))
        return (np.diff(edges).max() - 1) * 72 / IMAGE_DPI

    def read(self, number: int, area: tuple) -> str:
        """What is printed in an area, where the text layer has nothing."""
        light = self.light(self.document[number], area)
        if np.percentile(light, 60) - np.percentile(light, 1) < 40:
            return ""  # empty
        page = self.document[number]
        pixmap = page.get_pixmap(clip=pymupdf.Rect(area), dpi=300, alpha=False)
        pixels = np.frombuffer(pixmap.samples, np.uint8)
        gray = pixels.reshape(pixmap.height, pixmap.width, 3).mean(axis=2)
        dark, bright = np.percentile(gray, 1), np.percentile(gray, 60)
        gray = np.clip((gray - dark) / (bright - dark), 0, 1) * 255
        gray = np.pad(gray, 40, constant_values=255).astype(np.uint8)
        height, width = gray.shape
        color = np.repeat(gray[:, :, None], 3, axis=2).tobytes()
        clear = pymupdf.Pixmap(pymupdf.csRGB, width, height, color, False)
        return " ".join(read_text(clear).split())

    def correct(self, line: dict, above: str) -> None:
        """Correct typical mistakes of OCR, going by the other words of the book."""
        chars = [char for span in line["spans"] for char in span["chars"]]
        text = "".join(char["c"] for char in chars)
        # Each step goes by the text as it was read, not by what the others changed.
        correct_signs(text, chars)
        dropped = self._correct_words(text, chars) | self._find_wrong_spaces(text)
        if line["spans"] and SERIFS.search(line["spans"][0]["font"]):
            dropped |= find_arrows(text)
        self._correct_rest_of_word(text, chars, above)
        if dropped:
            gone = {id(chars[n]) for n in dropped}
            for span in line["spans"]:
                span["chars"] = [c for c in span["chars"] if id(c) not in gone]

    def _correct_words(self, text: str, chars: list[dict]) -> set[int]:
        """Replace letters that OCR confuses. Returns the places of superfluous ones."""
        dropped: set[int] = set()
        for match in WORD.finditer(text):
            word = match[0]
            if word[0] in UMLAUTS:
                other = UMLAUTS[word[0]] + word[1:]
                if self.words[other] >= max(MIN_COUNT, 0.5 * self.words[word]):
                    chars[match.start()]["c"] = other[0]
                    continue
            if self.words[word] <= 2 and len(word) > 5:
                for n, char in enumerate(word):
                    place = match.start() + n
                    if word[n : n + 2] == "ii":  # "Riickzug"
                        other = f"{word[:n]}ü{word[n + 2 :]}"
                        if self.words[other] >= MIN_COUNT:
                            chars[place]["c"] = "ü"
                            dropped.add(place + 1)
                            break
                    similar = SIMILAR.get(char)
                    other = f"{word[:n]}{similar}{word[n + 1 :]}"
                    if similar and self.words[other] >= COMMON:
                        chars[place]["c"] = similar
                        break
        for match in re.finditer(r"\bI[iIl]{1,2}\b", text):  # "Kapitel Iii"
            for n in range(*match.span()):
                chars[n]["c"] = "I"
        return dropped

    def _find_wrong_spaces(self, text: str) -> set[int]:
        """The places of spaces inside of words and numbers."""
        dropped: set[int] = set()
        for match in SPACED_NUMBER.finditer(text):
            digits = match[0].replace(" ", "")
            if digits not in "123456789":  # the heads of columns
                spaces = re.finditer(" ", match[0])
                dropped |= {match.start() + space.start() for space in spaces}
        for match in SPACED.finditer(text):
            letters = match[0].replace(" ", "")
            if self.words[letters] or len(letters) > 7:
                spaces = re.finditer(" ", match[0])
                dropped |= {match.start() + space.start() for space in spaces}
        for match in re.finditer(r"([^\W\d_]+)( )(?=([^\W\d_]+))", text):
            first, second = match[1], match[3]
            joined = self.words[first + second]
            if joined >= MIN_COUNT and joined > 3 * min(
                self.words[first], self.words[second]
            ):
                dropped.add(match.start(2))
        return dropped

    def _correct_rest_of_word(self, text: str, chars: list[dict], above: str) -> None:
        """At the start of a line, "sehen" is often the end of "deutschen"."""
        start = re.match(r"\s*(s)eh(\w*)", text)
        before = re.search(r"([^\W\d_]+)-\s*$", above)
        if start and before:
            rest = "sch" + start[2]
            as_read = before[1] + "seh" + start[2]
            if not self.words[as_read] and (
                self.words[before[1] + rest] or before[1][-1] in "itndlrzkpuea"
            ):
                chars[start.start(1) + 1]["c"] = "c"

    def _restyle(
        self, page: pymupdf.Page, span: dict, *, keep_bold: bool
    ) -> list[dict]:
        serif = bool(SERIFS.search(span["font"]))
        usual = self.serif if serif else self.sans
        size = span["size"]
        if 0.75 * usual < size < (1.2 if serif else 1.17) * usual:
            size = usual
        else:
            size = round(size * 2) / 2
        flags, print_flags = span["flags"], span["char_flags"]
        if has_words(span) or not keep_bold:  # but numbers in an index are reliable
            flags &= ~BOLD
            print_flags &= ~BOLD_PRINT
        look = span | {
            "font": SERIF_FONT if serif else SANS_FONT,
            "size": size,
            "flags": flags,
            "char_flags": print_flags,
        }
        parts: list[dict] = []
        for word in split_words(span["chars"]):
            letters = [char for char in word if not char["c"].isspace()]
            if self.look_at_image and len(letters) > 2 and not serif:
                color = self.color(page, union(letters))
            else:
                color = parts[-1]["color"] if parts else 0
            if parts and parts[-1]["color"] == color:
                parts[-1]["chars"] += word
            else:
                parts.append(look | {"color": color, "chars": list(word)})
        for part in parts:
            part["bbox"] = union(part["chars"])
            part["origin"] = part["chars"][0]["origin"]
        return parts

    @contextlib.contextmanager
    def as_stored(self) -> Iterator[None]:
        """Show the unchanged text for a while, as to layout analysis."""
        self.paused = True
        try:
            yield
        finally:
            self.paused = False

    @contextlib.contextmanager
    def restyled(self) -> Iterator[None]:
        """While this context is active, extracted text has the look of the page."""
        extract_letters = pymupdf.TextPage.extractRAWDICT
        extract = pymupdf.TextPage.extractDICT

        def raw(textpage, *args, **options) -> dict:
            content = extract_letters(textpage, *args, **options)
            number = getattr(getattr(textpage, "parent", None), "number", None)
            if number is None or number in self.unreadable or self.paused:
                return content
            try:
                self.restyle(self.document[number], content["blocks"])
            except Exception as error:  # whatever it is, the other pages can go on
                warn_about_page(number, error)
                self.unreadable.add(number)
                content = extract_letters(textpage, *args, **options)
            return content

        def plain(textpage, *args, **options) -> dict:
            if self.paused:
                return extract(textpage, *args, **options)
            content = raw(textpage, *args, **options)
            for block in content["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        chars = span.pop("chars")
                        span["text"] = "".join(char["c"] for char in chars)
            return content

        with (
            mock.patch.object(pymupdf.TextPage, "extractRAWDICT", raw),
            mock.patch.object(pymupdf.TextPage, "extractDICT", plain),
        ):
            yield


def has_words(span: dict) -> bool:
    return sum(char["c"].isalpha() for char in span["chars"]) > 2


def ink_of(chars: list[dict]) -> list[dict]:
    return [char for char in chars if not char["c"].isspace()]


def make_line(words: list[dict]) -> dict:
    """A line of words, each with a single space behind it."""
    spans: list[dict] = []
    for word, following in zip(words, [*words[1:], None]):
        chars = ink_of(word["chars"])
        end = following["bbox"][0] if following else chars[-1]["bbox"][2] + 1
        x0, y0, x1, y1 = chars[-1]["bbox"]
        space = {"c": " ", "bbox": (x1, y0, max(x1 + 0.1, end), y1)}
        chars.append(chars[-1] | space | {"origin": (x1, chars[-1]["origin"][1])})
        look = ("font", "size", "flags", "char_flags")
        if spans and all(spans[-1][key] == word[key] for key in look):
            spans[-1]["chars"] += chars
        else:
            spans.append(word | {"chars": chars, "origin": chars[0]["origin"]})
    for span in spans:
        span["bbox"] = union(span["chars"])
    return {"spans": spans, "bbox": union(spans), "wmode": 0, "dir": (1.0, 0.0)}


def correct_signs(text: str, chars: list[dict]) -> None:
    """Correct dashes, the digits of dates and the like, which need no vocabulary."""
    for match in re.finditer(r"(?<!\S)-(?!\S)", text):
        if 0 < match.start():
            chars[match.start()]["c"] = "–"
    for match in DAY.finditer(text):
        for n in range(*match.span()):
            chars[n]["c"] = text[n].translate(DIGITS)
    for match in re.finditer(r"(?<![\w-])öl(?= auf )", text):
        chars[match.start()]["c"] = "Ö"


def find_arrows(text: str) -> set[int]:
    """The places of letters that are printed as arrows, with the space after them."""
    return {
        place
        for match in re.finditer(r"(?<!\S)(\S) ?(?=[^\W\d_])", text)
        if match[1] in ARROWS
        for place in range(*match.span())
    }


def stands_alone(line: dict) -> bool:
    """A page number beside the text, or a date beside what happened on that day."""
    text = line_text(line).strip()
    return text.isdecimal() or bool(DATE_START.fullmatch(text))


def group_lines(lines: list[dict]) -> list[list[dict]]:
    """The lines that follow each other without a gap, as blocks."""
    blocks: list[list[dict]] = []
    for line in lines:
        x0, _, x1, _ = line["bbox"]
        look = line["spans"][0]
        serif = bool(SERIFS.search(look["font"]))
        for block in reversed(blocks):
            above = block[-1]
            a0, _, a1, _ = above["bbox"]
            other = above["spans"][0]
            gap = baseline(line) - baseline(above)
            below = 0.1 < gap < 1.75 * look["size"] and (
                min(x1, a1) - max(x0, a0) > 0.5 * min(x1 - x0, a1 - a0)
            )
            beside = (
                abs(gap) <= 0.1
                and 0 < x0 - a1 < 1.3 * look["size"]
                and not stands_alone(above)
                and not stands_alone(line)
            )
            if (
                (below or beside)
                and serif == bool(SERIFS.search(other["font"]))
                and abs(look["size"] - other["size"]) < 2
            ):
                block.append(line)
                break
        else:
            blocks.append([line])
    return blocks


def same_size(lines: list[dict]) -> list[dict]:
    """OCR estimates the size of each line of a heading anew."""
    sizes = Counter()
    for line in lines:
        for span in line["spans"]:
            sizes[round(span["size"] * 2) / 2] += len(ink_of(span["chars"]))
    for line in lines:
        for span in line["spans"]:
            span["size"] = sizes.most_common(1)[0][0]
    return lines


def line_text(line: dict) -> str:
    return "".join(char["c"] for span in line["spans"] for char in span["chars"])


def line_letters(line: dict) -> str:
    return "".join(filter(str.isalnum, line_text(line)))


def baseline(line: dict) -> float:
    return line["spans"][0]["chars"][0]["origin"][1] if line["spans"] else 0


def move(line: dict, shift: float) -> None:
    def moved(item: dict) -> dict:
        x0, y0, x1, y1 = item["bbox"]
        x, y = item.get("origin", (0, 0))
        return {"bbox": (x0, y0 + shift, x1, y1 + shift), "origin": (x, y + shift)}

    for span in line["spans"]:
        for char in span["chars"]:
            char |= moved(char)
        span |= moved(span)
    line["bbox"] = moved(line)["bbox"]


def width(line: dict) -> float:
    return line["bbox"][2] - line["bbox"][0]


def find_columns(lines: list[dict]) -> list[list[dict]]:
    """Lines that stand above each other, going by how far they overlap."""
    columns: list[tuple[list[float], list[dict]]] = []
    for line in sorted(lines, key=width, reverse=True):
        x0, _, x1, _ = line["bbox"]
        for sides, column in columns:
            if min(x1, sides[1]) - max(x0, sides[0]) > 0.6 * (x1 - x0):
                column.append(line)
                break
        else:
            columns.append(([x0, x1], [line]))
    return [column for _, column in columns]


def find_shifts(
    heights: list[float], printed: list[list[float]], starts: list[bool]
) -> list[float]:
    """How far each line is from its place, if lines below each other move alike.

    Only the first line of a block can move quite differently from the one above.
    """
    paths: dict[float, tuple[float, list[float]]] = {0.0: (0.0, [])}
    for height, rows, start in zip(heights, printed, starts):
        weight = 0.4 if start else 1.5
        found: dict[float, tuple[float, list[float]]] = {}
        for shift, (cost, path) in paths.items():
            above = heights[len(path) - 1] + shift if path else -1
            free = [row for row in rows if row > above + 3]
            options = [  # Printed lines that are left out must belong to something.
                (row - height, 0.15 * abs(row - height) + 4.0 * skipped)
                for skipped, row in enumerate(free)
                if abs(row - height) < MAX_SHIFT
            ]
            for new, extra in [*options, (shift, 6.0)]:  # or it has not been found
                total = cost + extra + weight * abs(new - shift)
                key = round(new, 1)
                if key not in found or total < found[key][0]:
                    found[key] = (total, [*path, new])
        paths = dict(sorted(found.items(), key=lambda item: item[1][0])[:12])
    return min(paths.values(), key=lambda path: path[0])[1]


def find_rows(light: np.ndarray) -> list[float]:
    """The baselines of the printed lines in an area, in points from its top."""
    ink = (light < np.median(light) - 70).mean(axis=1)
    rows, start = [], None
    for y, has_ink in enumerate([*(ink > 0.012), False]):
        if has_ink and start is None:
            start = y
        elif not has_ink and start is not None:
            if y - start >= 4 * IMAGE_DPI / 72:
                # Below the baseline are only a few descenders.
                lower = np.arange(start + (y - start) // 2, y)
                following = np.append(ink, 0)
                drop = ink[lower] - following[lower + 1]
                rows.append((lower[np.argmax(drop)] + 1) * 72 / IMAGE_DPI)
            start = None
    return rows


def near(icon: pymupdf.Rect, edge: float) -> bool:
    return abs(icon.x0 - edge) < 15


def find_areas(image: np.ndarray) -> list[pymupdf.Rect]:
    """The areas with an even color other than that of the paper."""
    scale = IMAGE_DPI / 72
    small = cv2.resize(
        image, None, fx=1 / scale, fy=1 / scale, interpolation=cv2.INTER_AREA
    )
    # Without the letters
    filled = cv2.morphologyEx(small, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    lab = cv2.cvtColor(filled, cv2.COLOR_RGB2LAB).astype(int)
    tone = lab[:, :, 1:] - 128
    colored = (np.abs(tone).max(axis=2) > 3) | (lab[:, :, 0] < 240)
    grid = (lab // (12, 6, 6) * (1, 100, 10000)).sum(axis=2)
    areas = []
    for value, count in zip(*np.unique(grid[colored], return_counts=True)):
        if count < MIN_PANEL:
            continue
        near_value = colored & (
            np.abs(lab - np.median(lab[grid == value], axis=0)).max(axis=2) < 9
        )
        mask = cv2.morphologyEx(
            near_value.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)
        )
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        for x, y, width, height, size in stats[1:]:
            if (
                width > 60
                and height > 25
                and size > max(MIN_PANEL, 0.35 * width * height)
            ):
                area = pymupdf.Rect(x, y, x + width, y + height)
                if not any(abs(area - other) < 12 for other in areas):
                    areas.append(area)
    return areas


def middle(sizes: Counter[float]) -> float:
    half = sum(sizes.values()) / 2
    for size in sorted(sizes):
        half -= sizes[size]
        if half <= 0:
            return size
    return 0


def union(items: list[dict]) -> tuple[float, float, float, float]:
    boxes = [item["bbox"] for item in items]
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def center(box: tuple) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def split_words(chars: list[dict]) -> list[list[dict]]:
    """The words, each with the space behind it."""
    words: list[list[dict]] = [[]]
    for char in chars:
        if words[-1] and words[-1][-1]["c"].isspace() and not char["c"].isspace():
            words.append([])
        words[-1].append(char)
    return words


def ink_color(pixels: np.ndarray) -> int:
    values = pixels.reshape(-1, 3).astype(int)
    light = values.sum(axis=1) / 3
    order = np.sort(light)
    edges = np.median(np.concatenate([pixels[:2], pixels[-2:]]))
    if edges < 150 and order[int(0.95 * len(order))] > 200:
        return WHITE
    ink = values[light <= order[int(0.12 * len(order))]].mean(axis=0)
    paper = values[light >= order[int(0.7 * len(order))]].mean(axis=0)
    if paper.mean() - ink.mean() < 40 or ink.max() - ink.min() < MIN_SATURATION:
        return 0
    low, high = ink.min(), ink.max()
    red, green, blue = (255 * (ink > (low + high) / 2)).astype(int)
    return int(red) << 16 | int(green) << 8 | int(blue)
