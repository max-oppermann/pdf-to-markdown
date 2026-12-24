"""Footnotes at the bottom of pages, and endnotes collected at the end of a book."""

from __future__ import annotations

import re
from collections import Counter

import pymupdf

from .text_layer import SOFT_HYPHEN

CITED = re.compile(r"<sup>[*_]*(\d+)[*_]*</sup>")
NOTE_START = re.compile(r"(?:[>-] +)?(?:<sup>)?(\d+)(?:</sup>)?\s+(?=\S)")
# "no. 2. Title" does not start note 2.
ABBREVIATION = re.compile(
    r"\b(no|nos|nr|vol|vols|ser|pt|p|pp|chap|ch|sec|bk|art|bd|s|kap)\.?\s*$",
    re.IGNORECASE,
)


# --- Footnotes --------------------------------------------------------------------


def box_text(page: pymupdf.Page, box) -> str:
    text = page.get_textbox(box).replace(SOFT_HYPHEN, "-")
    return " ".join(re.sub(r"(?<=[^\W\d])-\s*\n(?=[a-zäöüß])", "", text).split())


def without_digits(text: str) -> str:
    return re.sub(r"[\W\d_]+", "", text).lower()


def text_taken_for_footers(document: pymupdf.Document, chunks: list[dict]) -> list[str]:
    """Recover text that layout analysis omits as page footers, for each page.

    This happens when a page has just one footnote, and to the last line of a page.
    Unlike a footer, a footnote starts with a number that is cited on the page, and a
    line of text is long and occurs only once in the document.
    """
    footers = [
        [
            box_text(page, box["bbox"])
            for box in chunk["page_boxes"]
            if box["class"] == "page-footer"
        ]
        for page, chunk in zip(document, chunks, strict=True)
    ]
    repeated = Counter(without_digits(text) for texts in footers for text in texts)
    recovered = []
    for texts, chunk in zip(footers, chunks, strict=True):
        cited = set(CITED.findall(chunk["text"]))
        result = ""
        for text in texts:
            number = re.match(r"(\d+) \S", text)
            if number and number[1] in cited:
                if re.search(rf"^> {number[1]} ", chunk["text"], re.MULTILINE):
                    continue  # layout analysis has seen it after all
                result += f"> {text}\n\n"
            elif len(text.split()) >= 8 and repeated[without_digits(text)] == 1:
                result += f"{text}\n\n"
        recovered.append(result)
    return recovered


def find_note(number: int, text: str) -> re.Match[str] | None:
    """Where a footnote starts that was run together with the one before it."""
    for match in re.finditer(rf"\s+{number}\s+(?=[\"“„‘_*(]*[^\W\d_])", text):
        if not ABBREVIATION.search(text[: match.start()]):
            return match
    return None


def tidy_footnotes(markdown: str) -> str:
    """Give each footnote of a page a paragraph of its own, as in "> 12 Text".

    Layout analysis writes some as list items or plain paragraphs, and runs others
    together. Only numbers that the page cites are taken for footnotes.
    """
    cited = {int(number) for number in CITED.findall(markdown)}
    if not cited:
        return markdown
    paragraphs = markdown.split("\n\n")
    starts = [NOTE_START.match(paragraph.strip()) for paragraph in paragraphs]
    separate = {int(start[1]) for start in starts if start}
    blocks: list[str] = []
    numbers: list[int | None] = []
    for block, start in zip(paragraphs, starts):
        if not start or int(start[1]) not in cited:
            blocks.append(block)
            numbers.append(None)
            continue
        number, text = int(start[1]), block.strip()[start.end() :]
        while number + 1 in cited - separate and (fused := find_note(number + 1, text)):
            blocks.append(f"> {number} {text[: fused.start()]}")
            numbers.append(number)
            number, text = number + 1, text[fused.end() :]
        blocks.append(f"> {number} {text}")
        numbers.append(number)

    # A recovered footnote stands last, but may belong between the others.
    start = 0
    while start < len(blocks):
        end = start
        while end < len(blocks) and numbers[end] is not None:
            end += 1
        if end - start > 1:
            run = sorted(zip(numbers[start:end], blocks[start:end]))
            blocks[start:end] = [block for _, block in run]
            # Layout analysis sometimes also finds the first words on their own.
            for index in range(end - 1, start, -1):
                if blocks[index].startswith(blocks[index - 1].rstrip()):
                    del blocks[index - 1], numbers[index - 1]
                    end -= 1
        start = end + 1
    return "\n\n".join(blocks)


# --- Endnotes ---------------------------------------------------------------------


def split_endnotes(text: str) -> list[str]:
    """Split running text such as "1. Text. 2. Text." into its numbered notes."""
    starts: list[tuple[int, int, int]] = []
    position = 0
    while True:
        number = len(starts) + 1
        for match in re.finditer(rf"(?<!\S){number}\.\s*(?=\S)", text[position:]):
            start = position + match.start()
            if not ABBREVIATION.search(text[:start]):
                starts.append((number, start, position + match.end()))
                position += match.end()
                break
        else:
            break
    notes = []
    for index, (number, _, begin) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else len(text)
        notes.append(f"> {number} {text[begin:end].strip()}")
    return notes


def collect_endnotes(blocks: list[str], find_owner) -> dict[int, list[str]]:
    """The notes for each chapter, from the blocks of the book's notes section.

    find_owner returns the index of the chapter that a heading names, or None.
    """
    texts: dict[int, list[str]] = {}
    owner = None
    for block in blocks:
        if block.startswith("#"):
            owner = find_owner(block)
        elif owner is not None:
            texts.setdefault(owner, []).append(re.sub(r"^[>-] +", "", block))
    return {
        owner: split_endnotes(
            re.sub(r"(?<=[a-z])- (?!and |or |und |oder )(?=[a-z])", "", " ".join(parts))
        )
        for owner, parts in texts.items()
    }
