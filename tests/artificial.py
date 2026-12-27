"""Draw small books for the tests, so that no real book has to be published with them."""

from __future__ import annotations

import random
import textwrap
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import pymupdf

WIDTH, HEIGHT = 468, 680
COLUMNS = (43, 241)  # left edges
COLUMN_WIDTH = 186
BOX_TOP = 430
WIDEST_SPACE = 10  # more than the size of the text, so that lines fall into pieces
WORDS = (
    "der die das eine Armee Stadt Festung König Bürger Soldaten Verträge Grenzen Jahre "
    "Handel Reform Offiziere Mannschaft Ordnung Verwaltung Gesellschaft wurde waren hatte "
    "konnte sollte führte bildete stellte zwischen gegen unter nach durch ohne wichtige "
    "große neue alte schnelle lange politische militärische ländliche dauerhafte und oder"
).split()


@dataclass
class Book:
    path: Path
    paragraphs: list[str] = field(default_factory=list)  # of the main text
    boxes: list[tuple[str, str]] = field(default_factory=list)  # titles and texts
    captions: list[str] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)

    def drop(self, lines: list[tuple[float, str, bool]]) -> None:
        """Take back the end of the last paragraph, which has not been printed."""
        rest = " ".join(line for _, line, _ in lines)
        if rest:
            self.paragraphs[-1] = self.paragraphs[-1].removesuffix(rest).strip()


class Writer:
    """Sentences of real words that never repeat, always the same for the same seed."""

    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.count = 0

    def text(self, sentences: int) -> str:
        found = []
        for _ in range(sentences):
            self.count += 1
            words = self.random.choices(WORDS, k=self.random.randint(8, 14))
            words.insert(3, f"{1500 + self.count}")
            sentence = " ".join(words)
            found.append(sentence[0].upper() + sentence[1:] + ".")
        return " ".join(found)


@cache
def face(font: str) -> pymupdf.Font:
    return pymupdf.Font(font)


def length(text: str, font: str, size: float) -> float:
    return face(font).text_length(text, size)


def set_lines(text: str, font: str, size: float, width: float, indent: float) -> list:
    """Break a text into lines, each with its indent."""
    lines: list[tuple[float, str]] = []
    line, left = "", indent
    for word in text.split():
        longer = f"{line} {word}".strip()
        if line and length(longer, font, size) > width - left:
            lines.append((left, line))
            line, left = word, 0
        else:
            line = longer
    return [*lines, (left, line)]


def draw_line(
    page: pymupdf.Page,
    x: float,
    y: float,
    line: str,
    font: str,
    size: float,
    end: float,
) -> None:
    """Write a line. If its end is given, the spaces are stretched to reach it."""
    words = line.split()
    widths = [length(word, font, size) for word in words]
    space = length(" ", font, size)
    if end and len(words) > 1:
        # A real book would hyphenate a word before the spaces get any wider.
        space = min(WIDEST_SPACE, (end - x - sum(widths)) / (len(words) - 1))
    writer = pymupdf.TextWriter(page.rect)
    for word, width in zip(words, widths):
        writer.append((x, y), word + " ", font=face(font), fontsize=size)
        x += width + space
    writer.write_text(page)


def textbook(path: Path, *, pages: int = 22) -> Book:
    """Two columns of main text, with a box, a caption or both below them.

    The main text runs on from column to column and page to page, as in a textbook.
    """
    book = Book(path)
    writer = Writer(1)
    document = pymupdf.open()
    waiting: list[tuple[float, str, bool]] = []  # lines of the main text
    for number in range(pages):
        page = document.new_page(width=WIDTH, height=HEIGHT)
        draw_line(page, 43, 30, "Das Zeitalter der Reformen", "hebo", 11, 0)
        draw_line(page, 13, 537, str(number + 16), "hebo", 10, 0)
        for column, left in enumerate(COLUMNS):
            y = 70.0
            if number % 5 == 0 and column == 0:
                heading = f"{number // 5 + 1}. Aufbau und Wandel der Verwaltung"
                book.headings.append(heading)
                draw_line(
                    page, left, y, heading.split(" und ")[0] + " und", "helv", 11, 0
                )
                draw_line(
                    page, left + 14, y + 13, "Wandel der Verwaltung", "helv", 11, 0
                )
                y += 40
                book.drop(waiting)
                waiting = []
            while y < BOX_TOP - 20:
                if not waiting:
                    paragraph = writer.text(4)
                    book.paragraphs.append(paragraph)
                    lines = set_lines(paragraph, "tiro", 9, COLUMN_WIDTH, 10)
                    waiting = [(x, text, text is lines[-1][1]) for x, text in lines]
                indent, line, is_last = waiting.pop(0)
                end = 0 if is_last else left + COLUMN_WIDTH
                draw_line(page, left + indent, y, line, "tiro", 9, end)
                y += 12
        draw_box(page, book, writer, number)
    book.drop(waiting)
    document.save(path)
    return book


def draw_box(page: pymupdf.Page, book: Book, writer: Writer, number: int) -> None:
    title = f"Person {'ABCDEFGHIJKLMNOPQRSTUV'[number]}. Muster (17{number + 10}-18{number + 10})"
    text = writer.text(12)
    caption = f"{number + 1:03} Bild einer Festung. Zeichnung, um 18{number + 10}."
    book.boxes.append((title, text))
    book.captions.append(caption)
    top = BOX_TOP
    black = (0, 0, 0)
    page.draw_rect((43, top, 427, 610), color=None, fill=(0.93, 0.9, 0.8))
    page.draw_rect((48, top + 6, 60, top + 21), color=black, fill=(1, 1, 1), width=0.5)
    page.draw_rect((55, top + 16, 62, top + 24), color=None, fill=black)  # like an "S"
    draw_line(page, 68, top + 13, title, "helv", 7.5, 0)
    lines = set_lines(text, "helv", 7.5, 370, 18)
    for place, (indent, line) in enumerate(lines):
        end = 0 if place == len(lines) - 1 else 420
        draw_line(page, 50 + indent, top + 23 + 10 * place, line, "helv", 7.5, end)
    draw_line(page, 241, 630, caption, "helv", 7.5, 0)


def scan(source: Path, path: Path) -> None:
    """Turn a book into images with invisible text, whose look OCR has only guessed."""
    chance = random.Random(2)
    result = pymupdf.open()
    with pymupdf.open(source) as document:
        for page in document:
            image = page.get_pixmap(dpi=200)
            copy = result.new_page(width=page.rect.width, height=page.rect.height)
            copy.insert_image(copy.rect, stream=image.tobytes("png"))
            copy.insert_text((54, BOX_TOP + 24), "S", fontsize=9, render_mode=3)
            for block in page.get_text("rawdict")["blocks"]:
                serif = chance.choice(("tiro", "tiro", "tibo"))
                factor = chance.choice((0.92, 0.96, 1.0, 1.04))
                for line in block.get("lines", []):
                    write_invisible(copy, line, serif, factor)
    result.save(path)


def write_invisible(page: pymupdf.Page, line: dict, serif: str, factor: float) -> None:
    """Put each word where it is printed, but stretched, as OCR does."""
    first = line["spans"][0]
    font = serif if "Roman" in first["font"] else "helv"
    size = first["size"] * factor
    words: list[list[dict]] = [[]]
    for char in (char for span in line["spans"] for char in span["chars"]):
        if char["c"].isspace():
            words.append([])
        else:
            words[-1].append(char)
    for word in filter(None, words):
        text = "".join(char["c"] for char in word)
        start = pymupdf.Point(word[0]["origin"])
        width = word[-1]["bbox"][2] - start.x
        page.insert_text(
            start,
            f"{text} ",
            fontname=font,
            fontsize=size,
            render_mode=3,
            morph=(start, pymupdf.Matrix(width / length(text, font, size), 1)),
        )


def novel(path: Path, *, pages: int = 6) -> list[str]:
    """One column in one typeface, with hyphens at the ends of some lines."""
    writer = Writer(3)
    document = pymupdf.open()
    paragraphs = []
    for number in range(pages):
        page = document.new_page(width=420, height=595)
        draw_line(page, 200, 570, str(number + 1), "tiro", 9, 0)
        y = 60.0
        for _ in range(4):
            paragraph = writer.text(4)
            paragraphs.append(paragraph)
            for line in textwrap.wrap(paragraph, 62, break_long_words=False):
                draw_line(page, 60, y, line, "tiro", 11, 0)
                y += 14
            y += 10
    document.save(path)
    return paragraphs
