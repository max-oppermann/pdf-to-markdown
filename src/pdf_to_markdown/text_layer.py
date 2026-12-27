"""Correct the extracted text of a page before it is turned into Markdown.

pymupdf4llm builds its lines from TextPage.extractDICT(). Some PDFs confuse it there,
in ways that can no longer be repaired in the finished Markdown:

- A note number that is drawn after the rest of its line ends up behind the line's
  last word instead of the word it belongs to.
- A change of underlining inside a ligature moves its second letter: "The" becomes
  "Te ... h".
- Every hyphen at the end of a line is dropped, also in "Rechts- und Amtshilfe".
- Invisible white copies of note numbers appear in the text.
- A space that the next letter is printed over looks like a gap: "Ent wicklung".
- A space that is printed over a ligature does as well: "schritt weise".
- Text that also serves to cut out a picture counts as bold.
- A slash that is drawn as a shape is no text at all: "km/hour" becomes "km hour".
- An operator that forms a line of its own, such as "=", is moved out of its line.
- Letters that come from another part of the file than the line they stand in, such as
  the "x" and "y" in "for all x and y", end up behind the text that follows them.
- A coloured bar next to a heading counts as highlighting, which cuts its number in two.
- Program code only keeps its lines if the PDF says that its font is monospaced.
- The second letter of a ligature has no width, which puts it into every cell of a table
  row. If the same letter follows, as in "Gleichheit", MuPDF takes it for a second print
  of the first, which makes it bold and leaves a gap: "Gleic**h** eit".
- A hyphen that is borrowed from a typewriter font counts as code: "1914`-`1918".
- Arrows in front of words that the book explains elsewhere stand between the words.
- Subscripts are not marked, and after an index that is set below an exponent, the rest
  of the line counts as superscript and loses its spaces.
"""

from __future__ import annotations

import contextlib
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from functools import cache
from math import inf
from unittest import mock

import pymupdf

from .shapes import drawn_slashes

SOFT_HYPHEN = "\N{SOFT HYPHEN}"
# Stands for a hyphen that must survive the joining of lines, until finish_hyphens().
KEPT_HYPHEN = "\ue0ad"
# Stand for <sub> and </sub> until finish_subscripts(), so that nothing takes the tags
# for letters.
SUBSCRIPT_START, SUBSCRIPT_END = "\ue0b1", "\ue0b2"
WIDE_SPACE = "\N{EM SPACE}"
WHITE = 0xFFFFFF
CONJUNCTIONS = {"und", "oder", "bzw", "sowie", "and", "or"}
WORD = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
LAST_WORD = re.compile(r"([^\W_]+(?:-[^\W_]+)*)-$")
NOTE_NUMBER = re.compile(r"\s*\d{1,4}\s*")
BULLETS = {*"•▪●◦‣·■□–—-"}
EXPONENT = re.compile(r"\s*[-−–+]?[^\W_]{0,4}\s*")
SMALL_CAPITALS = re.compile(r"-SC\d*$|SmallCap", re.IGNORECASE)
FIRST_WORD = re.compile(r"[^\W_]+(?:-[^\W_]+)*")
NONBREAKING_HYPHEN = "\N{NON-BREAKING HYPHEN}"
# Triangles that point to a word. In the font Webdings, they have the codes of digits.
POINTERS = {*"▶►▸"}
WEBDINGS_POINTER = "\uf034"
# Neither has an equivalent in plain Markdown.
DECORATION = pymupdf.mupdf.FZ_STEXT_UNDERLINE | pymupdf.mupdf.FZ_STEXT_HIGHLIGHT
BOLD_PRINT = pymupdf.mupdf.FZ_STEXT_BOLD
CLIPPING = pymupdf.mupdf.FZ_STEXT_CLIPPED
SUPERSCRIPT = pymupdf.TEXT_FONT_SUPERSCRIPT
# "Monotype" is a manufacturer, not a style.
CODE_FONT = re.compile(
    r"courier|mono(?!type)|consol|typewriter|menlo|inconsolata|cmtt", re.IGNORECASE
)


def line_text(line: dict) -> str:
    return "".join(span["text"] for span in line["spans"])


def text_lines(blocks: list[dict]) -> list[dict]:
    return [line for block in blocks for line in block.get("lines", [])]


def is_horizontal(line: dict) -> bool:
    return abs(1 - line["dir"][0]) < 1e-3


# --- Hyphens ----------------------------------------------------------------------


def count_words(document: pymupdf.Document) -> Counter[str]:
    """How often each word occurs away from the end of a line, where it is intact."""
    words: Counter[str] = Counter()
    for page in document:
        for line in page.get_text(flags=pymupdf.TEXT_PRESERVE_WHITESPACE).split("\n"):
            line = line.rstrip().replace(SOFT_HYPHEN, "-")
            found = WORD.findall(line)
            words.update(
                word.lower() for word in (found[:-1] if line.endswith("-") else found)
            )
    return words


def resolve_hyphen(text: str, following: str, words: Counter[str]) -> str:
    """Decide whether the hyphen at the end of a line belongs to the word.

    A plain "-" is left for pymupdf4llm, which drops it and joins the two parts.
    """
    before = LAST_WORD.search(text)
    after = FIRST_WORD.match(following.lstrip())
    if not before or not after:
        return text
    start, end = before[1], after[0]
    if start[-1].isdigit() and end[0].isdigit():
        return text[:-1] + KEPT_HYPHEN + "-"  # "1914-1918"
    joined = words[(start + end).lower()]
    if end in CONJUNCTIONS and not joined:
        return text[:-1] + KEPT_HYPHEN  # "Rechts- und", with a space
    new_capital = end[0].isupper() and not start.isupper()
    if new_capital or words[f"{start}-{end}".lower()] > joined:
        return text[:-1] + KEPT_HYPHEN + "-"  # "al-Qaeda", "case-law"
    return text


def resolve_line_end(text: str, following: str) -> str:
    """Join two lines. A hyphen left by clean_hyphens() only splits its word."""
    if text.endswith(KEPT_HYPHEN + "-"):
        return text[:-1] + following
    if text.endswith("-") and following[:1].islower():
        return text[:-1] + following
    return f"{text} {following}".strip()


def finish_hyphens(markdown: str) -> str:
    return markdown.replace(KEPT_HYPHEN, "-")


def clean_hyphens(blocks: list[dict], words: Counter[str]) -> None:
    for block in blocks:
        lines = [line for line in block.get("lines", []) if line["spans"]]
        for index, line in enumerate(lines):
            for span in line["spans"]:
                # A soft hyphen only shows at the end of a line.
                body = span["text"].rstrip()
                is_last = span is line["spans"][-1]
                ends_soft = is_last and body.endswith(SOFT_HYPHEN)
                if SOFT_HYPHEN in body:
                    span["text"] = body.replace(SOFT_HYPHEN, "") + "-" * ends_soft
            last = line["spans"][-1]
            if last["text"].endswith(KEPT_HYPHEN + "-"):
                continue
            if last["text"].rstrip().endswith("-") and index + 1 < len(lines):
                last["text"] = resolve_hyphen(
                    last["text"].rstrip(), line_text(lines[index + 1]), words
                )


# --- Letters ---------------------------------------------------------------------


def drop_overprinted_spaces(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Remove spaces without any width on the page. Corrects both forms of the text.

    Some files print one on top of each ligature, as in "schritt weise".
    """
    for block, raw_block in zip(blocks, raw_blocks, strict=True):
        lines = zip(block.get("lines", []), raw_block.get("lines", []), strict=True)
        for line, raw_line in lines:
            if not is_horizontal(line) or not line["spans"]:
                continue
            chars = [char for span in raw_line["spans"] for char in span["chars"]]
            hidden = {
                id(char)
                for before, char, following in zip(chars, chars[1:], chars[2:])
                if char["c"] == " "
                and (
                    (
                        before["c"].isalpha()
                        and (following["c"].islower() or following["c"] == "-")
                    )
                    or (before["c"] == "-" and following["c"].isalpha())
                )
                and char["bbox"][2] - char["bbox"][0] > 0.5
                and abs(following["bbox"][0] - char["bbox"][0]) < 0.3
            }
            hidden |= spaces_on_letters(chars, raw_line["spans"][0]["size"])
            if not hidden:
                continue
            for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
                raw_span["chars"] = [
                    c for c in raw_span["chars"] if id(c) not in hidden
                ]
                span["text"] = "".join(c["c"] for c in raw_span["chars"])


def spaces_on_letters(chars: list[dict], size: float) -> set[int]:
    """The spaces within a letter that the next one follows without a gap, by identity."""
    found = set()
    end = -inf  # of the letters so far
    spaces: list[dict] = []
    for char in chars:
        if char["c"] == " ":
            spaces.append(char)
            continue
        if abs(char["bbox"][0] - end) < 0.08 * size:
            found |= {id(s) for s in spaces if s["bbox"][0] < end - 0.1 * size}
        spaces = []
        end = max(end, char["bbox"][2])
    return found


def restore_doubled_letters(raw_line: dict) -> bool:
    """Write the letter after a ligature that MuPDF left out, as in "Gleichheit".

    Returns whether anything has changed.
    """
    spans = [span for span in raw_line["spans"] if span["chars"]]
    changed = False
    for before, span, after in zip(spans, spans[1:], [*spans[2:], None]):
        if (
            not span["chars"]
            or not span["char_flags"] & BOLD_PRINT
            or before["char_flags"] & BOLD_PRINT
            or not all(map(is_ligature_end, span["chars"]))
        ):
            continue
        for key in ("flags", "char_flags"):
            span[key] = before[key]
        letter = span["chars"][0]
        end = letter["bbox"][2]
        if (
            after
            and len(after["chars"]) > 1
            and after["chars"][0]["c"] == " "
            and after["chars"][0]["bbox"][0] < letter["bbox"][0] - 0.1 * span["size"]
        ):  # a space that is printed on top of the ligature
            end = after["chars"][1]["bbox"][0]
            after["chars"] = after["chars"][1:]
        elif after and after["chars"][0]["c"] == " " and len(after["chars"]) == 1:
            if after["chars"][0].get("synthetic"):
                end = after["chars"][0]["bbox"][2]
                after["chars"] = []
        x0, y0, _, y1 = letter["bbox"]
        span["chars"].append(letter | {"bbox": (x0, y0, max(end, x0 + 0.1), y1)})
        changed = True
    return changed


def close_ligatures(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Restore the letters after ligatures in both forms of the text."""
    for line, raw_line in zip(text_lines(blocks), text_lines(raw_blocks), strict=True):
        if restore_doubled_letters(raw_line):
            for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
                span["text"] = "".join(c["c"] for c in raw_span["chars"])
                span["flags"] = raw_span["flags"]
                span["char_flags"] = raw_span["char_flags"]


def is_ligature_end(char: dict) -> bool:
    return char["c"].isalpha() and char["bbox"][2] - char["bbox"][0] < 0.01


def find_pointers(document: pymupdf.Document) -> bool:
    """Whether triangles in this document point to words, instead of being bullets."""
    inside = at_start = 0
    for page in document:
        blocks = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]
        for line in text_lines(blocks):
            before = ""
            for span in line["spans"]:
                if is_pointer(span):
                    inside += bool(before.strip())
                    at_start += not before.strip()
                before += span["text"]
    return inside > at_start


def is_pointer(span: dict) -> bool:
    text = span["text"].strip()
    webdings = "webdings" in span["font"].lower() and text == WEBDINGS_POINTER
    return webdings or text in POINTERS


def drop_pointers(blocks: list[dict]) -> None:
    for line in text_lines(blocks):
        for span in line["spans"]:
            if is_pointer(span):
                span["text"] = " "


def clean_table_text(raw_blocks: list[dict], *, pointers: bool) -> None:
    """Correct the letters that pymupdf4llm sorts into the cells of tables."""
    for line in text_lines(raw_blocks):
        restore_doubled_letters(line)
        for span in line["spans"]:
            chars: list[dict] = []
            for char in span["chars"]:
                if chars and is_ligature_end(char):
                    # On its own, it would count for every cell of the row.
                    chars[-1] = chars[-1] | {"c": chars[-1]["c"] + char["c"]}
                else:
                    chars.append(char)
            text = "".join(char["c"] for char in chars)
            if pointers and is_pointer(span | {"text": text}):
                chars = []
            span["chars"] = chars
    return_borrowed_signs(raw_blocks)


def mark_gaps(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Mark wide spaces, which can separate the cells of a table.

    Between two numbers they always do, which a tab stands for.
    """
    for line, raw_line in zip(text_lines(blocks), text_lines(raw_blocks), strict=True):
        for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
            chars = raw_span["chars"]
            for before, space, after in zip(chars, chars[1:], chars[2:]):
                gap = after["bbox"][0] - before["bbox"][2]
                if space["c"] == " " and gap > 0.6 * span["size"]:
                    numbers = before["c"].isdigit() and after["c"].isdigit()
                    space["c"] = "\t" if numbers else WIDE_SPACE
            span["text"] = "".join(char["c"] for char in chars)


def align_flat_lines(blocks: list[dict]) -> None:
    """Give an operator that forms a line of its own the height of the line it is in.

    The area of a letter is what is printed of it, so that of a "=" is only as high as
    its two strokes. pymupdf4llm goes by the height when it puts a line together, and
    would move the "=" out of its line.
    """
    lines = [
        line for line in text_lines(blocks) if line["spans"] and is_horizontal(line)
    ]
    for line in lines:
        first, box = line["spans"][0], line["bbox"]
        size = first["size"]
        if box[3] - box[1] >= 0.6 * size:
            continue
        beside = [
            other
            for other in lines
            if other["bbox"][3] - other["bbox"][1] >= 0.6 * size
            and any(
                abs(span["origin"][1] - first["origin"][1]) < 0.15 * size
                for span in other["spans"]
            )
            and other["bbox"][0] - box[2] < 3 * size
            and box[0] - other["bbox"][2] < 3 * size
        ]
        # A bullet starts a list item, which pymupdf4llm recognises by itself.
        starts = not any(other["bbox"][0] < box[0] for other in beside)
        if starts and line_text(line).strip() in BULLETS:
            continue
        if beside:
            top = min(other["bbox"][1] for other in beside)
            bottom = max(other["bbox"][3] for other in beside)
            line["bbox"] = (box[0], top, box[2], bottom)


def lower_small_capitals(blocks: list[dict]) -> None:
    """Write "Bismarck" if a font for small capitals draws a "B" and a small "ISMARCK"."""
    for line in text_lines(blocks):
        for before, span in zip(line["spans"], line["spans"][1:]):
            if (
                SMALL_CAPITALS.search(span["font"])
                and span["size"] < 0.85 * before["size"]
                and before["text"][-1:].isupper()
                and abs(before["origin"][1] - span["origin"][1]) < 0.1
            ):
                span["text"] = span["text"].lower()


def drop_curved_text(blocks: list[dict]) -> None:
    """Remove the single letters of text that follows a curve in a diagram."""
    for line in text_lines(blocks):
        slant = min(abs(line["dir"][0]), abs(line["dir"][1]))
        if slant > 0.05 and len(line_text(line).strip()) <= 3:
            line["spans"] = []


def write_slashes(
    blocks: list[dict], raw_blocks: list[dict], slashes: list[pymupdf.Rect]
) -> None:
    """Put slashes that are only drawn into the text. Corrects both forms of it."""
    spans = [
        (span, raw_span)
        for block, raw_block in zip(blocks, raw_blocks, strict=True)
        for line, raw_line in zip(
            block.get("lines", []), raw_block.get("lines", []), strict=True
        )
        if slashes and is_horizontal(line)
        for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True)
    ]
    changed: set[int] = set()
    for slash in slashes:
        middle, reach = (slash.x0 + slash.x1) / 2, 0.4 * slash.height
        # Letters beside it, on a line that a slash of this size would stand on
        near = [
            (char, raw_span)
            for _, raw_span in spans
            for char in raw_span["chars"]
            if is_slash_in_line(slash, char["origin"][1], raw_span["size"])
            and slash.x0 - reach < char["bbox"][2]
            and char["bbox"][0] < slash.x1 + reach
        ]
        letters = [place for place in near if not place[0]["c"].isspace()]
        before = [place for place in letters if center(place[0]) < middle]
        after = [place for place in letters if center(place[0]) > middle]
        if not after:
            continue  # in this place, it could be anything
        # The gap that the slash leaves in the text looks like a space.
        for char, raw_span in near:
            if char["c"].isspace() and slash.x0 - 1 < center(char) < slash.x1 + 1:
                raw_span["chars"].remove(char)
                changed.add(id(raw_span))
        if before:
            char, raw_span = max(before, key=lambda place: center(place[0]))
            index = raw_span["chars"].index(char) + 1
        else:  # there may be an exponent or a bracket of another size before it
            char, raw_span = min(after, key=lambda place: center(place[0]))
            index = raw_span["chars"].index(char)
        box = (slash.x0, char["bbox"][1], slash.x1, char["bbox"][3])
        new = {"c": "/", "bbox": box, "origin": (slash.x0, char["origin"][1])}
        raw_span["chars"].insert(index, new)
        changed.add(id(raw_span))
    for span, raw_span in spans:
        if id(raw_span) in changed:
            update_span(span, raw_span)


def is_slash_in_line(slash: pymupdf.Rect, base: float, size: float) -> bool:
    """Whether a shape has the height and position of a slash in a line of text."""
    return (
        0.8 * size < slash.height < 1.4 * size
        and 0.1 * size < slash.y1 - base < 0.5 * size
    )


def update_span(span: dict, raw_span: dict) -> None:
    """Make a span consist of the letters that its raw form has now."""
    chars = raw_span["chars"]
    span["text"] = "".join(char["c"] for char in chars)
    if chars:
        x0, x1 = chars[0]["bbox"][0], chars[-1]["bbox"][2]
        span["bbox"] = (x0, span["bbox"][1], x1, span["bbox"][3])
        span["origin"] = chars[0]["origin"]


def use_letter_origins(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Let a span stand where its first letter stands, not a space in front of it.

    The space before an index is still on the line, which makes the index look so too.
    """
    for line, raw_line in zip(text_lines(blocks), text_lines(raw_blocks), strict=True):
        for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
            for char in raw_span["chars"]:
                if not char["c"].isspace():
                    span["origin"] = char["origin"]
                    break


def open_gaps(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Split a line at each gap in which a letter of another line is printed.

    The spans of a line are put in order later, but a letter cannot get into a span.
    """
    lines = [
        (line, raw_line, line["spans"][0]["origin"][1], line["spans"][0]["size"])
        for line, raw_line in zip(
            text_lines(blocks), text_lines(raw_blocks), strict=True
        )
        if line["spans"] and is_horizontal(line)
    ]
    for line, raw_line, base, size in lines:
        x0, _, x1, _ = line["bbox"]
        centers = [
            center(char)
            for other, raw_other, other_base, _ in lines
            if other is not line
            and abs(other_base - base) < 0.6 * size
            and other["bbox"][0] < x1
            and other["bbox"][2] > x0
            for span in raw_other["spans"]
            for char in span["chars"]
            if not char["c"].isspace()
        ]
        if not centers:
            continue
        spans, raw_spans = [], []
        found: list[tuple[dict, dict, bool, list[dict]]] = []
        end = x0  # of the last letter
        for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
            first = True
            for char in raw_span["chars"]:
                left, _, right, _ = char["bbox"]
                if char["c"].isspace() and any(left < x < right for x in centers):
                    continue
                apart = not char["c"].isspace() and any(end < x < left for x in centers)
                if apart and found:  # the gap may have more than one space
                    while found[-1][3] and found[-1][3][-1]["c"].isspace():
                        found[-1][3].pop()
                if apart or first:
                    found.append((span, raw_span, apart, []))
                    first = False
                found[-1][3].append(char)
                if not char["c"].isspace():
                    end = right
        for span, raw_span, apart, chars in found:
            if chars:
                spans.append(cut_span(span, chars)[0] | {"apart": apart})
                raw_spans.append(raw_span | {"chars": chars})
        line["spans"], raw_line["spans"] = spans, raw_spans


def drop_empty_spans(blocks: list[dict], raw_blocks: list[dict]) -> None:
    for line in text_lines(blocks):
        line["spans"] = [span for span in line["spans"] if span["text"]]
    for line in text_lines(raw_blocks):
        line["spans"] = [span for span in line["spans"] if span["chars"]]


# --- Note numbers -----------------------------------------------------------------


def drop_white_numbers(blocks: list[dict]) -> None:
    """Remove white numbers that repeat a visible number on the page.

    Those that belong to a white caption on a photo are visible as well.
    """
    white = [
        span
        for line in text_lines(blocks)
        for span in line["spans"]
        if span["color"] == WHITE and span["text"].strip()
    ]

    def is_in_caption(number: dict) -> bool:
        return any(
            span is not number
            and abs(span["origin"][1] - number["origin"][1]) < 0.5
            and abs(span["bbox"][0] - number["bbox"][2]) < 0.1 * number["size"]
            for span in white
        )

    visible = {
        number
        for line in text_lines(blocks)
        for span in line["spans"]
        if span["color"] != WHITE
        for number in re.findall(r"\d+", span["text"])
    }
    for line in text_lines(blocks):
        line["spans"] = [
            span
            for span in line["spans"]
            if span["color"] != WHITE
            or span["text"].strip() not in visible
            or is_in_caption(span)
        ]


def remove_empty_lines(blocks: list[dict]) -> None:
    for block in blocks:
        if "lines" in block:
            block["lines"] = [line for line in block["lines"] if line["spans"]]
    blocks[:] = [block for block in blocks if block.get("lines", True)]


def is_raised(mark: dict, base: dict) -> bool:
    """Whether a small span stands above the baseline of a larger one, as notes do."""
    rise = base["origin"][1] - mark["origin"][1]
    return (
        mark["size"] <= 0.85 * base["size"]
        and 0.1 * base["size"] < rise < 0.7 * base["size"]
    )


def center(item: dict) -> float:
    return (item["bbox"][0] + item["bbox"][2]) / 2


def cut_span(span: dict, chars: list[dict]) -> tuple[dict, list[dict]]:
    """The part of a span that consists of the given letters."""
    x0, x1 = chars[0]["bbox"][0], chars[-1]["bbox"][2]
    part = span | {
        "text": "".join(char["c"] for char in chars),
        "bbox": (x0, span["bbox"][1], x1, span["bbox"][3]),
        "origin": chars[0]["origin"],
    }
    return part, chars


def insert_number(pieces: list[tuple[dict, list[dict]]], number: dict) -> None:
    """Insert a note number where it is printed, inside a span or between two."""
    number["flags"] |= SUPERSCRIPT
    x = center(number)
    for index, (span, chars) in enumerate(pieces):
        before = [char for char in chars if center(char) < x]
        after = chars[len(before) :]
        if after:
            pieces[index : index + 1] = [
                *([cut_span(span, before)] if before else []),
                (number, []),
                cut_span(span, after),
            ]
            return
    pieces.append((number, []))


def mark_numbers_in_lines(blocks: list[dict]) -> None:
    """Mark raised numbers that MuPDF does not recognise as superscript."""
    lines = [line for line in text_lines(blocks) if line["spans"]]
    for line in lines:
        spans = [span for span in line["spans"] if span["text"].strip()]
        for first, second in zip(spans, spans[1:]):
            if first["text"].strip().isdecimal() and is_raised(first, second):
                first["flags"] |= SUPERSCRIPT
    # A number can also be all that wraps to the last line of a paragraph.
    for above, line in zip(lines, lines[1:]):
        mark, base = line["spans"][0], above["spans"][0]
        distance = mark["origin"][1] - base["origin"][1]
        if (
            NOTE_NUMBER.fullmatch(line_text(line))
            and mark["size"] <= 0.85 * base["size"]
            and 0.5 * base["size"] < distance < 1.3 * base["size"]
            and abs(mark["bbox"][0] - above["bbox"][0]) < 2 * base["size"]
            and not any(
                other is not line
                and abs(other["spans"][0]["origin"][1] - mark["origin"][1]) < 2
                for other in lines
            )
        ):
            mark["flags"] |= SUPERSCRIPT


def place_note_numbers(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Put each note number that forms a line of its own back into its line."""
    lines = [
        (b, n, line)
        for b, block in enumerate(blocks)
        for n, line in enumerate(block.get("lines", []))
        if line["spans"] and is_horizontal(line)
    ]
    insertions: dict[tuple[int, int], list[dict]] = {}
    for _, _, mark_line in lines:
        if not NOTE_NUMBER.fullmatch(line_text(mark_line)):
            continue
        mark = mark_line["spans"][0]
        for b, n, line in lines:
            if line is mark_line or not line["spans"]:
                continue
            if not is_raised(mark, line["spans"][0]):
                continue
            if line["bbox"][0] < center(mark) < line["bbox"][2]:
                insertions.setdefault((b, n), []).append(mark)
                mark_line["spans"] = []
                break
            gap = min(
                abs(mark["bbox"][0] - line["bbox"][2]),
                abs(line["bbox"][0] - mark["bbox"][2]),
            )
            if gap < mark["size"]:
                mark["flags"] |= SUPERSCRIPT  # stands next to a part of the line
                break
    for (b, n), numbers in insertions.items():
        line = blocks[b]["lines"][n]
        raw_spans = raw_blocks[b]["lines"][n]["spans"]
        pieces = [
            (span, raw_span["chars"])
            for span, raw_span in zip(line["spans"], raw_spans, strict=True)
        ]
        for number in numbers:
            insert_number(pieces, number)
        line["spans"] = [span for span, _ in pieces]


# --- Indices ----------------------------------------------------------------------


def clear_false_superscripts(blocks: list[dict]) -> None:
    """Text on the baseline of its line is not superscript, whatever MuPDF says."""
    for line in text_lines(blocks):
        spans = [span for span in line["spans"] if span["text"].strip()]
        if not spans or not is_horizontal(line):
            continue
        largest = max(span["size"] for span in spans)
        baselines: Counter[float] = Counter()
        for span in spans:
            if span["size"] >= 0.85 * largest:
                baselines[round(span["origin"][1], 1)] += len(span["text"].strip())
        baseline = baselines.most_common(1)[0][0]
        for span in line["spans"]:
            on_baseline = abs(span["origin"][1] - baseline) < 0.1 * span["size"]
            regular = span["size"] >= 0.85 * largest and on_baseline
            if len(spans) > 1 and (regular or not span["text"].strip()):
                span["flags"] &= ~SUPERSCRIPT


def mark_superscripts(blocks: list[dict]) -> None:
    """Mark a sign or letter that starts an exponent, as in "10^-3" or "2^r".

    MuPDF only does so if the exponent follows its base within the same line.
    """
    spans = [
        span
        for line in text_lines(blocks)
        if is_horizontal(line)
        for span in line["spans"]
        if span["text"].strip()
    ]

    spans.sort(key=lambda span: span["bbox"][2])
    ends = [span["bbox"][2] for span in spans]

    def before(span: dict) -> list[dict]:
        """The spans that end where this one starts, on about the same level."""
        x, y, size = span["bbox"][0], span["origin"][1], span["size"]
        near = spans[
            bisect_right(ends, x - 0.5 * size) : bisect_left(ends, x + 0.3 * size)
        ]
        return [
            other
            for other in near
            if abs(other["origin"][1] - y) < size and other["text"][-1:].strip()
        ]

    def is_exponent(span: dict, base: dict) -> bool:
        rise = base["origin"][1] - span["origin"][1]
        return (
            1.15 * span["size"] < base["size"] < 2.2 * span["size"]
            and 0.2 * base["size"] < rise < 0.7 * base["size"]
        )

    for span in spans:
        if not EXPONENT.fullmatch(span["text"]) or span["flags"] & SUPERSCRIPT:
            continue
        for other in before(span):
            bases = [other]
            if abs(other["size"] - span["size"]) < 0.1:  # an index stands between
                bases = before(other)
            if any(is_exponent(span, base) for base in bases):
                span["flags"] |= SUPERSCRIPT
                break


def mark_subscripts(blocks: list[dict]) -> None:
    """Mark small text that stands a little below the letter in front of it."""
    spans = [
        span
        for line in text_lines(blocks)
        if is_horizontal(line)
        for span in line["spans"]
        if span["text"].strip()
    ]
    spans.sort(key=lambda span: span["bbox"][0])
    bases: dict[int, dict] = {}  # of the indices, which can consist of several spans
    for index, span in enumerate(spans):
        size, (x, y) = span["size"], span["origin"]
        for before in reversed(spans[max(0, index - 40) : index]):
            if not -0.5 * size < x - before["bbox"][2] < 0.35 * size:
                continue
            base = bases.get(id(before), before)
            if (
                1.15 * size < base["size"] < 2.2 * size
                and 0.1 * base["size"] < y - base["origin"][1] < 0.5 * base["size"]
                and base["text"][-1:].strip()
            ):
                bases[id(span)] = base
                span["text"] = f"{SUBSCRIPT_START}{span['text'].strip()}{SUBSCRIPT_END}"
                span["flags"] &= ~SUPERSCRIPT
                break
        else:
            # The rest of an index that did not fit on the line before
            following = spans[index + 1 : index + 40]
            if any(
                0 < after["bbox"][0] - span["bbox"][2] + 0.1 * size < 0.5 * size
                and 1.15 * size < after["size"] < 2.2 * size
                and 0.1 * after["size"] < y - after["origin"][1] < 0.5 * after["size"]
                for after in following
            ):
                span["text"] = f"{SUBSCRIPT_START}{span['text'].strip()}{SUBSCRIPT_END}"


def finish_subscripts(markdown: str) -> str:
    markdown = re.sub(rf"{SUBSCRIPT_END}\s*{SUBSCRIPT_START}", " ", markdown)
    markdown = re.sub(rf" +([*_]*){SUBSCRIPT_START}", rf"\1{SUBSCRIPT_START}", markdown)
    # An exponent in two fonts, such as a sign and a number
    markdown = re.sub(r"(<sup>[-−–+])</sup>\s*<sup>", r"\1", markdown)
    return markdown.replace(SUBSCRIPT_START, "<sub>").replace(SUBSCRIPT_END, "</sub>")


# --- Code ------------------------------------------------------------------------


def mark_code(blocks: list[dict]) -> None:
    """Mark fonts for program code by their name, as not every PDF declares them."""
    for line in text_lines(blocks):
        for span in line["spans"]:
            if CODE_FONT.search(span["font"]):
                span["flags"] |= pymupdf.TEXT_FONT_MONOSPACED


def span_text(span: dict) -> str:
    return "".join(c["c"] for c in span["chars"]) if "chars" in span else span["text"]


def clear_false_bold(blocks: list[dict]) -> None:
    """Text that also cuts out a picture is printed once, but MuPDF finds it twice."""
    for line in text_lines(blocks):
        for span in line["spans"]:
            if (
                span["char_flags"] & CLIPPING
                and not span["flags"] & pymupdf.TEXT_FONT_BOLD
            ):
                span["char_flags"] &= ~BOLD_PRINT


def return_borrowed_signs(blocks: list[dict]) -> None:
    """Let a sign from a typewriter font in ordinary text look like its neighbours."""
    for line in text_lines(blocks):
        spans = [span for span in line["spans"] if span_text(span).strip()]
        ordinary = [
            span
            for span in spans
            if not span["flags"] & pymupdf.TEXT_FONT_MONOSPACED
            and re.search(r"\w", span_text(span))
        ]
        for index, span in enumerate(spans):
            if NONBREAKING_HYPHEN in span_text(span):
                for char in span.get("chars", []):
                    char["c"] = char["c"].replace(NONBREAKING_HYPHEN, "-")
                if "text" in span:
                    text = span["text"].replace(NONBREAKING_HYPHEN, "-")
                    if index + 1 == len(spans) and text.rstrip().endswith("-"):
                        text = text.rstrip()[:-1] + KEPT_HYPHEN + "-"
                    span["text"] = text
            if (
                ordinary
                and span["flags"] & pymupdf.TEXT_FONT_MONOSPACED
                and not re.search(r"\w", span_text(span))
            ):
                near = spans[index - 1] if index else spans[1]
                if near in ordinary:
                    for key in ("font", "flags", "char_flags"):
                        span[key] = near[key]


# --- Spans ------------------------------------------------------------------------


def merge_spans(blocks: list[dict], *, keep_details: bool) -> None:
    """Join spans that differ only in underlining, highlighting or color.

    Joining them in their given order also keeps the letters of a ligature together.
    """
    for line in text_lines(blocks):
        merged: list[dict] = []
        for span in line["spans"]:
            span["char_flags"] &= ~DECORATION
            previous = merged[-1] if merged else None
            if (
                previous
                and not span.get("apart")
                and all(
                    previous[key] == span[key]
                    for key in ("font", "flags", "char_flags")
                )
                and (not keep_details or previous["color"] == span["color"])
                and abs(previous["size"] - span["size"]) < 0.1
                and span["bbox"][0] - previous["bbox"][2] < 0.5 * span["size"]
                and span["bbox"][0] >= previous["bbox"][0]
            ):
                previous["text"] += span["text"]
                a, b = previous["bbox"], span["bbox"]
                previous["bbox"] = (
                    min(a[0], b[0]),
                    min(a[1], b[1]),
                    max(a[2], b[2]),
                    max(a[3], b[3]),
                )
            else:
                merged.append(span)
        line["spans"] = merged


def clean_blocks(
    blocks: list[dict],
    raw_blocks: list[dict],
    words: Counter[str],
    slashes: list[pymupdf.Rect],
    *,
    pointers: bool,
    keep_details: bool,
    keep_gaps: bool,
) -> None:
    close_ligatures(blocks, raw_blocks)
    drop_overprinted_spaces(blocks, raw_blocks)
    write_slashes(blocks, raw_blocks, slashes)
    if keep_gaps:
        mark_gaps(blocks, raw_blocks)
    drop_empty_spans(blocks, raw_blocks)
    open_gaps(blocks, raw_blocks)
    use_letter_origins(blocks, raw_blocks)
    mark_numbers_in_lines(blocks)
    place_note_numbers(blocks, raw_blocks)
    drop_white_numbers(blocks)
    drop_curved_text(blocks)
    lower_small_capitals(blocks)
    remove_empty_lines(blocks)
    clear_false_bold(blocks)
    mark_code(blocks)
    return_borrowed_signs(blocks)
    if pointers:
        drop_pointers(blocks)
    align_flat_lines(blocks)
    clear_false_superscripts(blocks)
    mark_superscripts(blocks)
    mark_subscripts(blocks)
    merge_spans(blocks, keep_details=keep_details)
    clean_hyphens(blocks, words)


@contextlib.contextmanager
def corrected_text(
    document: pymupdf.Document,
    words: Counter[str],
    *,
    keep_details: bool = False,
    keep_gaps: bool = False,
) -> Iterator[None]:
    """Let pymupdf4llm see corrected text while this context is active.

    The words are those that count_words() finds in the document. If the details are
    kept, a change of color starts a new span. If the gaps are, wide ones are tabs.
    """
    pointers = find_pointers(document)
    extract = pymupdf.TextPage.extractDICT
    extract_letters = pymupdf.TextPage.extractRAWDICT
    slashes = cache(lambda number: drawn_slashes(document[number]))

    def extract_corrected(textpage, *args, **kwargs) -> dict:
        page = extract(textpage, *args, **kwargs)
        raw_blocks = extract_letters(textpage)["blocks"]
        number = getattr(getattr(textpage, "parent", None), "number", None)
        found = [] if number is None else slashes(number)
        clean_blocks(
            page["blocks"],
            raw_blocks,
            words,
            found,
            pointers=pointers,
            keep_details=keep_details,
            keep_gaps=keep_gaps,
        )
        return page

    def extract_letters_corrected(textpage, *args, **kwargs) -> dict:
        page = extract_letters(textpage, *args, **kwargs)
        clean_table_text(page["blocks"], pointers=pointers)
        return page

    with (
        mock.patch.object(pymupdf.TextPage, "extractDICT", extract_corrected),
        mock.patch.object(
            pymupdf.TextPage, "extractRAWDICT", extract_letters_corrected
        ),
    ):
        yield
