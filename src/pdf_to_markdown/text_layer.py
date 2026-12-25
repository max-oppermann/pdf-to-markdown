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
- Subscripts are not marked, and after an index that is set below an exponent, the rest
  of the line counts as superscript and loses its spaces.
"""

from __future__ import annotations

import contextlib
import re
from collections import Counter
from collections.abc import Iterator
from unittest import mock

import pymupdf

SOFT_HYPHEN = "\N{SOFT HYPHEN}"
# Stands for a hyphen that must survive the joining of lines, until finish_hyphens().
KEPT_HYPHEN = "\ue0ad"
# Stand for <sub> and </sub> until finish_subscripts(), so that nothing takes the tags
# for letters.
SUBSCRIPT_START, SUBSCRIPT_END = "\ue0b1", "\ue0b2"
WHITE = 0xFFFFFF
CONJUNCTIONS = {"und", "oder", "bzw", "sowie", "and", "or"}
WORD = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
LAST_WORD = re.compile(r"([^\W_]+(?:-[^\W_]+)*)-$")
NOTE_NUMBER = re.compile(r"\s*\d{1,4}\s*")
FIRST_WORD = re.compile(r"[^\W_]+(?:-[^\W_]+)*")
UNDERLINE = pymupdf.mupdf.FZ_STEXT_UNDERLINE
SUPERSCRIPT = pymupdf.TEXT_FONT_SUPERSCRIPT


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
    joined = words[(start + end).lower()]
    if end in CONJUNCTIONS and not joined:
        return text[:-1] + KEPT_HYPHEN  # "Rechts- und", with a space
    new_capital = end[0].isupper() and not start.isupper()
    if new_capital or words[f"{start}-{end}".lower()] > joined:
        return text[:-1] + KEPT_HYPHEN + "-"  # "al-Qaeda", "case-law"
    return text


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
            if last["text"].rstrip().endswith("-") and index + 1 < len(lines):
                last["text"] = resolve_hyphen(
                    last["text"].rstrip(), line_text(lines[index + 1]), words
                )


# --- Letters ---------------------------------------------------------------------


def drop_overprinted_spaces(blocks: list[dict], raw_blocks: list[dict]) -> None:
    """Remove spaces without any width on the page. Corrects both forms of the text."""
    for block, raw_block in zip(blocks, raw_blocks, strict=True):
        lines = zip(block.get("lines", []), raw_block.get("lines", []), strict=True)
        for line, raw_line in lines:
            if not is_horizontal(line):
                continue
            chars = [char for span in raw_line["spans"] for char in span["chars"]]
            hidden = {
                id(char)
                for before, char, following in zip(chars, chars[1:], chars[2:])
                if char["c"] == " "
                and (
                    (before["c"].isalpha() and following["c"].islower())
                    or (before["c"] == "-" and following["c"].isalpha())
                )
                and char["bbox"][2] - char["bbox"][0] > 0.5
                and abs(following["bbox"][0] - char["bbox"][0]) < 0.3
            }
            if not hidden:
                continue
            for span, raw_span in zip(line["spans"], raw_line["spans"], strict=True):
                raw_span["chars"] = [
                    c for c in raw_span["chars"] if id(c) not in hidden
                ]
                span["text"] = "".join(c["c"] for c in raw_span["chars"])
    for line in text_lines(blocks):
        line["spans"] = [span for span in line["spans"] if span["text"]]
    for line in text_lines(raw_blocks):
        line["spans"] = [span for span in line["spans"] if span["chars"]]


def drop_curved_text(blocks: list[dict]) -> None:
    """Remove the single letters of text that follows a curve in a diagram."""
    for line in text_lines(blocks):
        slant = min(abs(line["dir"][0]), abs(line["dir"][1]))
        if slant > 0.05 and len(line_text(line).strip()) <= 3:
            line["spans"] = []


# --- Note numbers -----------------------------------------------------------------


def drop_white_numbers(blocks: list[dict]) -> None:
    """Remove white numbers that repeat a visible number on the page."""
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
            if span["color"] != WHITE or span["text"].strip() not in visible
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
    return markdown.replace(SUBSCRIPT_START, "<sub>").replace(SUBSCRIPT_END, "</sub>")


# --- Spans ------------------------------------------------------------------------


def merge_spans(blocks: list[dict]) -> None:
    """Join spans that differ only in underlining, which mostly marks links.

    Joining them in their given order also keeps the letters of a ligature together.
    """
    for line in text_lines(blocks):
        merged: list[dict] = []
        for span in line["spans"]:
            span["char_flags"] &= ~UNDERLINE
            previous = merged[-1] if merged else None
            if (
                previous
                and all(
                    previous[key] == span[key]
                    for key in ("font", "flags", "char_flags")
                )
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
    blocks: list[dict], raw_blocks: list[dict], words: Counter[str]
) -> None:
    drop_overprinted_spaces(blocks, raw_blocks)
    mark_numbers_in_lines(blocks)
    place_note_numbers(blocks, raw_blocks)
    drop_white_numbers(blocks)
    drop_curved_text(blocks)
    remove_empty_lines(blocks)
    clear_false_superscripts(blocks)
    mark_subscripts(blocks)
    merge_spans(blocks)
    clean_hyphens(blocks, words)


@contextlib.contextmanager
def corrected_text(document: pymupdf.Document) -> Iterator[None]:
    """Let pymupdf4llm see corrected text while this context is active."""
    words = count_words(document)
    extract = pymupdf.TextPage.extractDICT

    def extract_corrected(textpage, *args, **kwargs) -> dict:
        page = extract(textpage, *args, **kwargs)
        clean_blocks(page["blocks"], textpage.extractRAWDICT()["blocks"], words)
        return page

    with mock.patch.object(pymupdf.TextPage, "extractDICT", extract_corrected):
        yield
