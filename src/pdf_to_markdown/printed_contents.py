"""Read the outline of a book from its printed table of contents.

This is for PDFs without bookmarks. The result has the form of Document.get_toc(), so
the rest of the program does not notice the difference.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

import pymupdf

CONTENTS_TITLES = {"inhalt", "inhaltsverzeichnis", "contents", "tableofcontents"}
MAX_CONTENTS_PAGE = 40
MIN_ENTRIES = 3
ENUMERATOR = re.compile(r"(\d+(\.\d+)*[.)]?|[A-Z][.)]|[IVXLC]+[.)])(\s|$)")
# A dot leader, but not the period of a title such as "Wir. Dienen. Deutschland."
LEADER = re.compile(
    r"(?:[\s\x00-\x1f\ufffd…·_]|\.(?=[\s.]*\.)|(?<=\.)\.|(?<=\.\s)\.)+$"
)
PAGE_NUMBER = re.compile(r"(?:^|(?<=[\s\x00-\x1f\ufffd….·_]))(\d{1,4}|[ivxlc]+)$")


@dataclass
class Fragment:
    x0: float
    x1: float
    y: float  # baseline
    size: float
    font: str
    text: str


@dataclass
class Entry:
    title: str
    printed_page: int | None  # None for roman numerals
    style: tuple[str, int]


def plain(text: str) -> str:
    return re.sub(r"[\W_]", "", text).lower()


def page_fragments(page: pymupdf.Page) -> list[Fragment]:
    fragments = []
    for block in page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)[
        "blocks"
    ]:
        for line in block.get("lines", []):
            spans = [span for span in line["spans"] if span["text"].strip()]
            if spans:
                fragments.append(
                    Fragment(
                        spans[0]["bbox"][0],
                        spans[-1]["bbox"][2],
                        spans[0]["origin"][1],
                        spans[0]["size"],
                        spans[0]["font"],
                        "".join(span["text"] for span in line["spans"]).strip(),
                    )
                )
    return fragments


def split_columns(fragments: list[Fragment]) -> list[list[Fragment]]:
    """Group fragments by the right edge that their page numbers are aligned to."""
    edges = Counter(round(f.x1) for f in fragments if PAGE_NUMBER.search(f.text))
    columns: list[int] = []
    for edge, count in sorted(edges.items()):
        near = sum(edges[e] for e in range(edge - 3, edge + 4))
        if near >= MIN_ENTRIES and (not columns or edge - columns[-1] > 20):
            columns.append(edge)
    result: list[list[Fragment]] = [[] for _ in columns]
    for fragment in fragments:
        for column, edge in enumerate(columns):
            if fragment.x1 <= edge + 5:
                result[column].append(fragment)
                break
    return result


def column_rows(column: list[Fragment]) -> list[list[Fragment]]:
    """Fragments on the same baseline form a row, such as "1.", "Title" and "26"."""
    rows: list[list[Fragment]] = []
    for fragment in sorted(column, key=lambda f: f.y):
        if rows and abs(rows[-1][0].y - fragment.y) < 0.3 * fragment.size:
            rows[-1].append(fragment)
        else:
            rows.append([fragment])
    return [sorted(row, key=lambda f: f.x0) for row in rows]


def column_entries(column: list[Fragment]) -> list[Entry]:
    entries: list[Entry] = []
    pending: list[str] = []  # the earlier lines of a title that wraps
    previous_y = None
    for row in column_rows(column):
        text = " ".join(fragment.text for fragment in row)
        wide_gap = previous_y is not None and row[0].y - previous_y > 2 * row[0].size
        if wide_gap or ENUMERATOR.match(text):
            pending = []
        previous_y = row[0].y
        number = PAGE_NUMBER.search(text)
        if not number:
            pending.append(text)
            continue
        title = LEADER.sub("", text[: number.start()])
        title = " ".join([*pending, title])
        title = " ".join(re.sub(r"[\x00-\x1f\ufffd]", " ", title).split())
        pending = []
        if plain(title):
            words = [f for f in row if re.search(r"[^\W\d_]{2}", f.text)] or row
            entries.append(
                Entry(
                    title,
                    int(number[1]) if number[1].isdigit() else None,
                    (words[0].font, round(words[0].size)),
                )
            )
    return entries


def contents_entries(document: pymupdf.Document) -> tuple[list[Entry], set[int]]:
    """The entries of the table of contents, and the pages it is printed on."""
    entries: list[Entry] = []
    pages: set[int] = set()
    for page in document.pages(0, min(MAX_CONTENTS_PAGE, document.page_count)):
        fragments = page_fragments(page)
        titled = any(plain(fragment.text) in CONTENTS_TITLES for fragment in fragments)
        if not entries and not titled:
            continue
        found = [
            entry
            for column in split_columns(fragments)
            for entry in column_entries(column)
        ]
        if len(found) < MIN_ENTRIES:
            if entries:
                break
            continue
        entries += found
        pages.add(page.number)
    return entries, pages


def page_offset(
    document: pymupdf.Document, entries: list[Entry], contents_pages: set[int]
) -> int | None:
    """How far PDF pages are ahead of printed page numbers.

    Every entry votes for the pages that contain its title. The offset must hold for
    most of the entries.
    """
    texts = {
        page.number: plain(page.get_text())
        for page in document
        if page.number not in contents_pages
    }
    votes: Counter[int] = Counter()
    voters = 0
    for entry in entries:
        title = plain(ENUMERATOR.sub("", entry.title, count=1))
        if entry.printed_page is None or len(title) < 4:
            continue
        voters += 1
        for number, text in texts.items():
            if title in text:
                votes[number + 1 - entry.printed_page] += 1
    if not votes:
        return None
    offset, count = max(votes.items(), key=lambda vote: (vote[1], -abs(vote[0])))
    return offset if count >= max(MIN_ENTRIES, voters / 2) else None


def printed_outline(document: pymupdf.Document) -> list[list]:
    """The printed table of contents as [level, title, page] entries, if there is one.

    Entries that are set in the same type share a level. The type that occurs first
    is the highest level.
    """
    entries, contents_pages = contents_entries(document)
    offset = page_offset(document, entries, contents_pages)
    if offset is None:
        return []
    levels: dict[tuple[str, int], int] = {}
    outline = []
    for entry in entries:
        level = levels.setdefault(entry.style, len(levels) + 1)
        if entry.printed_page is not None:
            page = entry.printed_page + offset
            if 1 <= page <= document.page_count:
                outline.append([level, entry.title, page])
    return outline
