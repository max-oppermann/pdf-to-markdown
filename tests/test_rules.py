"""Rules that once failed on a real book, each with the case that revealed it."""

from __future__ import annotations

from collections import Counter

import pymupdf
import pytest

from pdf_to_markdown.cli import compact_markdown
from pdf_to_markdown.columns import find_gutter, split_columns
from pdf_to_markdown.list_numbers import protect_list_numbers
from pdf_to_markdown.scans import find_shifts, ink_color
from pdf_to_markdown.sidebars import is_rectangle, is_running_text, join_streams
from pdf_to_markdown.streams import Line, Streams, Style
from pdf_to_markdown.text_layer import (
    KEPT_HYPHEN,
    resolve_hyphen,
    spaces_on_letters,
)


def line(text: str, x0: float, x1: float, base: float, font: str = "Serif") -> Line:
    box = (x0, base - 7, x1, base + 2)
    span = {"text": text, "font": font, "size": 9, "color": 0, "flags": 0}
    span |= {"char_flags": 0, "bbox": box, "origin": (x0, base)}
    return Line([{"spans": [span], "bbox": box}], 0)


# --- Lists and tables -------------------------------------------------------------


def protect(markdown: str) -> str:
    return "\n".join(protect_list_numbers(markdown.split("\n")))


def test_skipped_list_numbers_are_kept() -> None:
    # Markdown would show the points 1, 2 and 8 as 1, 2 and 3.
    assert protect("> 1. a\n>\n> 2. b\n>\n> 8. c") == "> 1. a\n>\n> 2. b\n>\n> 8\\. c"


def test_ordinary_lists_are_left_alone() -> None:
    for markdown in (
        "1. a\n2. b\n3. c",
        "7. a\n\n8. b",
        "- a\n- b",
        "1. a\n\ntext\n\n5. b",
    ):
        assert protect(markdown) == markdown


def test_note_with_asterisk_is_no_bullet() -> None:
    assert protect("> * Rounded") == "> \\* Rounded"


def test_protection_is_stable() -> None:
    once = protect("1. a\n3. b\n4. c\n\n* note")
    assert protect(once) == once


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ("|Zeittafel......... 2|\n|---|", "|Zeittafel 2|\n|---|"),
        ("> |Tipps........ 4|\n> |---|", "> |Tipps 4|\n> |---|"),
        ("|A|Trup-<br>pen|\n|---|---|", "|A|Truppen|\n|---|---|"),
        (
            "|a|b|\n|---|---|\n|G|Aserbaid-|\n||schan|",
            "|a|b|\n|---|---|\n|G|Aserbaidschan|",
        ),
        ("|<create-<br>item>|\n|---|", "|<create-item>|\n|---|"),
    ],
)
def test_tables_are_tidied(table: str, expected: str) -> None:
    assert compact_markdown(table) == expected + "\n"


# --- Words ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "following", "expected"),
    [
        ("Gesell-", "schaft", "Gesell-"),  # pymupdf4llm joins it
        ("Rechts-", "und Amtshilfe", "Rechts" + KEPT_HYPHEN),
        ("1914-", "1918", "1914" + KEPT_HYPHEN + "-"),
        ("Al-", "Qaida", "Al" + KEPT_HYPHEN + "-"),
    ],
)
def test_hyphens(text: str, following: str, expected: str) -> None:
    words = Counter({"gesellschaft": 5})
    assert resolve_hyphen(text, following, words) == expected


def test_space_printed_on_a_ligature_is_found() -> None:
    def char(c: str, x0: float, x1: float) -> dict:
        return {"c": c, "bbox": (x0, 0, x1, 9)}

    # "schritt weise": the space lies within the ligature, the next letter behind it
    chars = [char("t", 0, 5.6), char(" ", 2.8, 5), char("w", 5.6, 13)]
    assert spaces_on_letters(chars, 9) == {id(chars[1])}
    chars = [char("t", 0, 3), char(" ", 3, 5.2), char("w", 5.2, 12)]
    assert not spaces_on_letters(chars, 9)


# --- Columns ----------------------------------------------------------------------


def columns() -> list[Line]:
    left = [line(f"links {n}", 43, 227, 60 + 12 * n) for n in range(6)]
    right = [line(f"rechts {n}", 241, 427, 60 + 12 * n) for n in range(6)]
    return [part for pair in zip(left, right) for part in pair]


def test_columns_are_read_one_after_the_other() -> None:
    found = split_columns(columns())
    assert [[part.text.split()[0] for part in column] for column in found] == [
        ["links"] * 6,
        ["rechts"] * 6,
    ]


def test_wide_lines_below_do_not_hide_the_columns() -> None:
    below = [line(f"unten {n}", 43, 427, 160 + 12 * n) for n in range(8)]
    assert find_gutter([*columns(), *below]) == 241


def test_short_caption_beside_text_is_a_column() -> None:
    text = [line(f"Zeile {n}", 43, 227, 60 + 12 * n) for n in range(6)]
    caption = [line(f"Bild {n}", 241, 300, 75 + 9 * n) for n in range(3)]
    below = [line(f"unten {n}", 43, 427, 140 + 12 * n) for n in range(8)]
    assert find_gutter([*text, *caption, *below]) == 241


def test_loose_line_is_no_column() -> None:
    # "schnelle.  Militärische  Ordnung  und  1526", in a column of its own
    text = [line(f"Zeile {n}", 241, 427, 60 + 12 * n) for n in range(12)]
    ends = [(241, 275), (285, 330), (340, 374), (384, 399), (409, 427)]
    loose = [line("Wort", x0, x1, 210) for x0, x1 in ends]
    short = line("Schluss.", 241, 300, 222)
    after = [line(f"Zeile {n}", 241, 427, 60 + 12 * n) for n in range(14, 20)]
    assert find_gutter([*text, *loose, short, *after]) is None


def test_timeline_is_told_from_loose_text() -> None:
    timeline = [["1789", "", "Beginn der Revolution"], ["", "14. Juli", "Bastille"]] * 3
    assert not is_running_text(timeline)
    pieces = [["Wort" if n == row else "" for n in range(9)] for row in range(9)]
    assert is_running_text(pieces)


# --- Boxes ------------------------------------------------------------------------


def test_main_text_runs_on_across_a_box() -> None:
    pages = "Der Anfang eines Sat-\n\n\ue0c2**Kasten**\n\n\ue0c3Text.\n\n\ue0c1zes geht weiter."
    assert join_streams(pages) == (
        "Der Anfang eines Satzes geht weiter.\n\n> **Kasten**\n>\n> Text.\n"
    )


def test_rectangle_can_be_drawn_line_by_line() -> None:
    corners = [pymupdf.Point(*p) for p in ((0, 0), (12, 0), (12, 15), (0, 15), (0, 0))]
    items = [("l", a, b) for a, b in zip(corners, corners[1:])]
    assert is_rectangle({"rect": pymupdf.Rect(0, 0, 12, 15), "items": items})
    slanted = [*items[:2], ("l", pymupdf.Point(12, 15), pymupdf.Point(6, 9))]
    assert not is_rectangle({"rect": pymupdf.Rect(0, 0, 12, 15), "items": slanted})


# --- Scans ------------------------------------------------------------------------


def test_lines_move_to_where_they_are_printed() -> None:
    # OCR has put three dates 8 points too low, nearly at the height of the next ones.
    heights, printed = [108.0, 120.0, 132.0], [100.0, 112.0, 124.0]
    shifts = find_shifts(heights, [printed] * 3, [True, False, False])
    assert shifts == [-8.0, -8.0, -8.0]


def test_colors_of_words() -> None:
    np = pytest.importorskip("numpy")

    def word(paper: tuple, ink: tuple):
        pixels = np.full((20, 60, 3), paper, np.uint8)
        pixels[5:15, 10:20] = pixels[5:15, 30:40] = ink
        return pixels

    assert ink_color(word((255, 255, 255), (20, 20, 20))) == 0
    assert ink_color(word((255, 250, 225), (160, 105, 92))) == 0xFF0000
    assert ink_color(word((60, 80, 90), (255, 255, 255))) == 0xFFFFFF


@pytest.mark.parametrize(
    ("text", "font", "in_picture", "noise"),
    [
        ("Nationalgeschichtsschreibung des", "Serif", False, False),
        ("Um-", "Serif", False, False),
        ("a.D.", "Serif", False, False),
        ("V omc'»Hhcrtv/Mt γηηψ", "Sans", False, True),
        ("BERLINER MORGENPOST", "Serif", True, True),
        ("Die Soldaten der Armee standen lange", "Serif", True, False),
    ],
)
def test_text_read_in_pictures_is_dropped(
    text: str, font: str, in_picture: bool, noise: bool
) -> None:
    main = Style("Serif", 9)
    words = Counter(
        dict.fromkeys("Die Soldaten der Armee standen lange des".split(), 30)
    )
    streams = Streams(main, Style("Sans", 9), False, False, set(), set(), {})
    streams.scanned, streams.vocabulary = True, words
    assert streams.is_noise(line(text, 43, 227, 60, font), in_picture) is noise
