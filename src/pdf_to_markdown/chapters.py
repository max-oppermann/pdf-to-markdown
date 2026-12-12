"""Split a converted book into chapters, guided by the PDF's outline (bookmarks).

The outline says where each chapter starts and how its headings nest. Everything
outside a chapter, such as the table of contents or the index, is left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NAMED_CHAPTER = re.compile(r"(Kapitel|Chapter)\s+(\d+)\b[\s.:–-]*(.*)", re.IGNORECASE)
NUMBERED_CHAPTER = re.compile(r"()(\d+)[.:]?\s+(.+)")
ENUMERATOR = re.compile(r"(?:[IVXLC]+|\d+(?:\.\d+)*|[a-z])[.)]")
BOLD_START = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
FOOTNOTE_MARK = re.compile(r"<sup>.*?</sup>")


@dataclass
class OutlineEntry:
    level: int
    title: str
    page: int  # starts at 1


@dataclass
class Chapter:
    label: str  # "Kapitel" or "Chapter"
    number: int
    name: str
    level: int
    first_page: int
    last_page: int
    sections: list[OutlineEntry]

    @property
    def heading(self) -> str:
        return f"{self.label} {self.number} {self.name}".strip()


def find_chapters(toc: list[list], page_count: int) -> list[Chapter]:
    """Find the numbered chapters in an outline from Document.get_toc()."""
    outline = [OutlineEntry(level, " ".join(t.split()), page) for level, t, page in toc]
    matches = [(i, NAMED_CHAPTER.fullmatch(e.title)) for i, e in enumerate(outline)]
    if not any(match for _, match in matches):
        matches = [
            (i, NUMBERED_CHAPTER.fullmatch(e.title) if e.level == 1 else None)
            for i, e in enumerate(outline)
        ]

    chapters = []
    for index, match in matches:
        if not match:
            continue
        start = outline[index]
        # The chapter ends where the next entry of its rank, or higher, begins.
        end = next(
            (i for i in range(index + 1, len(outline)) if outline[i].level <= start.level),
            len(outline),
        )
        next_page = outline[end].page if end < len(outline) else page_count + 1
        chapters.append(
            Chapter(
                label=match[1] or "Chapter",
                number=int(match[2]),
                name=match[3],
                level=start.level,
                first_page=start.page,
                last_page=max(start.page, next_page - 1),
                sections=outline[index + 1 : end],
            )
        )
    return chapters


def plain(text: str) -> str:
    """Only the letters and digits, to compare headings despite their markup."""
    return re.sub(r"[\W_]", "", FOOTNOTE_MARK.sub("", text)).lower()


def is_heading(block: str) -> bool:
    return block.startswith("#")


def split_fused_heading(block: str, title: str) -> tuple[str, str] | None:
    """Separate a heading that was merged into the start of its paragraph.

    Headings that the book itself prints at the start of a paragraph end with a
    period ("**a) Scope.** Text"). They are left alone.
    """
    bold = BOLD_START.match(block)
    if not bold:
        return None
    target = plain(title)
    for end in range(1, len(bold[1]) + 1):
        if plain(bold[1][:end]) == target:
            break
    else:
        return None
    rest = bold[1][end:]
    if rest.startswith("."):
        return None
    rest = f"**{rest.strip()}**" if plain(rest) else ""
    return bold[1][:end], f"{rest}{block[bold.end() :]}".strip()


def restore_heading(blocks: list[str], start: int, title: str, marks: str) -> int:
    """Give one section heading its level. Returns where to look for the next one."""
    target = plain(title)
    for index in range(start, len(blocks)):
        block = blocks[index]
        if plain(block) == target:
            blocks[index] = f"{marks} {block.lstrip('# ')}"
            return index + 1
        if fused := split_fused_heading(block, title):
            heading, text = fused
            blocks[index : index + 1] = [f"{marks} **{heading}**", *([text] if text else [])]
            # The same heading can also occur on its own, without its number.
            previous = blocks[index - 1] if index else ""
            if is_heading(previous) and target.endswith(plain(previous)):
                del blocks[index - 1]
                return index
            return index + 1

    # The outline may word a heading slightly differently than the page.
    if enumerator := ENUMERATOR.match(title):
        for index in range(start, len(blocks)):
            text = blocks[index].lstrip("#* ")
            if is_heading(blocks[index]) and text.startswith(enumerator[0] + " "):
                blocks[index] = f"{marks} {blocks[index].lstrip('# ')}"
                return index + 1
    return start


def chapter_markdown(chapter: Chapter, pages: list[str]) -> str:
    """Join the pages of a chapter, with headings nested as in the outline."""
    result: list[str] = []
    for number in range(chapter.first_page, chapter.last_page + 1):
        blocks = [b.strip() for b in pages[number - 1].split("\n\n") if b.strip()]
        if number == chapter.first_page:
            # Layout analysis can miss the title, so it always comes from the outline.
            title = plain(chapter.heading)
            while blocks and is_heading(blocks[0]) and plain(blocks[0]) in title:
                del blocks[0]
            # A byline in italics is sometimes mistaken for a heading.
            if blocks and re.fullmatch(r"#+ _[^_]+_", blocks[0]):
                blocks[0] = blocks[0].lstrip("# ")
            blocks.insert(0, f"# {chapter.heading}")
        position = 0
        for section in chapter.sections:
            if section.page == number:
                marks = "#" * min(section.level - chapter.level + 1, 6)
                position = restore_heading(blocks, position, section.title, marks)
        result += blocks
    return "\n\n".join(result)
