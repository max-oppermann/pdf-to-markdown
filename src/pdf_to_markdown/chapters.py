"""Split a converted book into chapters, guided by the PDF's outline (bookmarks).

The outline says where each chapter starts and how its headings nest. Everything
outside a chapter, such as the table of contents or the index, is left out.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace

from .figures import is_image
from .notes import collect_endnotes

NAMED_CHAPTER = re.compile(r"(Kapitel|Chapter)\s+(\d+)\b[\s.:–-]*(.*)", re.IGNORECASE)
NUMBERED_CHAPTER = re.compile(r"()(\d+)[.:]?\s+(.+)")
ROMAN_SECTION = re.compile(r"([IVXLC]+)\.\s")
ENDNOTES = re.compile(r"(end)?notes|anmerkungen|endnoten", re.IGNORECASE)
# Headings of the list of sections that some books print at the start of a chapter.
CONTENTS_HEADINGS = {"contents", "inhalt", "structure", "gliederung", "übersicht"}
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
    number: int | None  # None for an unnumbered part, such as an introduction
    name: str
    level: int
    first_page: int
    last_page: int
    sections: list[OutlineEntry]

    @property
    def heading(self) -> str:
        if self.number is None:
            return self.name
        return f"{self.label} {self.number} {self.name}".strip()


class OutlineHeading(str):
    """A heading whose level comes from the outline, not from layout analysis."""


def read_outline(toc: list[list]) -> list[OutlineEntry]:
    """The entries of Document.get_toc(), without control characters and tabs."""
    return [
        OutlineEntry(level, " ".join(re.sub(r"[\x00-\x1f]", " ", title).split()), page)
        for level, title, page in toc
    ]


def level_siblings(sections: list[OutlineEntry]) -> list[OutlineEntry]:
    """Put "II." on the level of "I.", even if the outline nests it by mistake."""
    result: list[OutlineEntry] = []
    level = shift = 0
    for section in sections:
        if match := ROMAN_SECTION.match(section.title):
            if match[1] == "I" or not level:
                level = section.level
            shift = section.level - level
        result.append(replace(section, level=section.level - max(shift, 0)))
    return result


def name_from_first_section(chapter: Chapter) -> None:
    """Take the name from the entry below, if the chapter is just "Chapter 1"."""
    if chapter.name or not chapter.sections:
        return
    first = chapter.sections[0]
    if first.page != chapter.first_page or ENUMERATOR.match(first.title):
        return
    chapter.name = first.title
    rest = chapter.sections[1:]
    if all(section.level > first.level for section in rest):
        rest = [replace(section, level=section.level - 1) for section in rest]
    chapter.sections = rest


def find_endnotes(toc: list[list], page_count: int) -> tuple[str, range] | None:
    """The title and pages of the section that collects the notes of all chapters."""
    outline = read_outline(toc)
    for index, entry in enumerate(outline):
        if ENDNOTES.fullmatch(entry.title):
            following = [e.page for e in outline[index + 1 :] if e.level <= entry.level]
            end = following[0] if following else page_count + 1
            return entry.title, range(entry.page, max(end, entry.page + 1))
    return None


def find_chapters(
    toc: list[list],
    page_count: int,
    include: tuple[str, ...] = (),
    label: str = "Chapter",
) -> list[Chapter]:
    """Find the numbered chapters in an outline from Document.get_toc().

    Entries whose title starts with one of the include titles are added as
    unnumbered chapters, if they are not part of a chapter themselves. The label is
    for chapters that the outline only numbers.
    """
    outline = read_outline(toc)
    matches = [(i, NAMED_CHAPTER.fullmatch(e.title)) for i, e in enumerate(outline)]
    if not any(match for _, match in matches):
        # Chapters may sit inside parts. Deeper numbered entries are sections.
        numbered = [
            (i, NUMBERED_CHAPTER.fullmatch(e.title)) for i, e in enumerate(outline)
        ]
        levels = [outline[i].level for i, match in numbered if match] or [0]
        matches = [
            (i, match if match and outline[i].level == min(levels) else None)
            for i, match in numbered
        ]
    chapter_level = max((outline[i].level for i, match in matches if match), default=1)
    wanted = tuple(title.casefold() for title in include)
    matches = [
        (i, match)
        if match or not wanted
        else (
            i,
            ("", "", "", outline[i].title)
            if outline[i].level <= chapter_level
            and outline[i].title.casefold().startswith(wanted)
            else None,
        )
        for i, match in matches
    ]

    chapters = []
    for index, match in matches:
        if not match:
            continue
        start = outline[index]
        # The chapter ends where the next entry of its rank, or higher, begins.
        end = next(
            (
                i
                for i in range(index + 1, len(outline))
                if outline[i].level <= start.level
            ),
            len(outline),
        )
        next_page = outline[end].page if end < len(outline) else page_count + 1
        chapters.append(
            Chapter(
                label=match[1].capitalize() or label,
                number=int(match[2]) if match[2] else None,
                name=match[3],
                level=start.level,
                first_page=start.page,
                last_page=max(start.page, next_page - 1),
                sections=level_siblings(outline[index + 1 : end]),
            )
        )
        name_from_first_section(chapters[-1])
    return chapters


def plain(text: str) -> str:
    """Only the letters and digits, to compare headings despite their markup."""
    text = re.sub(r"</?sub>", "", FOOTNOTE_MARK.sub("", text))
    return re.sub(r"[\W_]", "", text).lower()


def is_heading(block: str) -> bool:
    return block.startswith("#")


def first_text(blocks: list[str]) -> int:
    """Where the text of a page starts, which may be below an image."""
    return next((i for i, b in enumerate(blocks) if not is_image(b)), len(blocks))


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
            blocks[index] = OutlineHeading(f"{marks} {block.lstrip('# ')}")
            return index + 1
        following = blocks[index + 1] if index + 1 < len(blocks) else ""
        two_lines = is_heading(block) and is_heading(following)
        if two_lines and plain(block + following) == target:
            text = f"{block.lstrip('# ')} {following.lstrip('# ')}"
            blocks[index : index + 2] = [
                OutlineHeading(f"{marks} {text}".replace("** **", " "))
            ]
            return index + 1
        if fused := split_fused_heading(block, title):
            heading, text = fused
            blocks[index : index + 1] = [
                OutlineHeading(f"{marks} **{heading}**"),
                *([text] if text else []),
            ]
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
                heading = blocks[index].lstrip("# ")
                blocks[index] = OutlineHeading(f"{marks} {heading}")
                return index + 1
    return start


def is_prose(block: str) -> bool:
    """A paragraph of sentences, unlike a list of section titles."""
    text = FOOTNOTE_MARK.sub("", block).strip()
    return len(text.split()) >= 25 and bool(re.search(r"[.?!:;…][\"”’)\]]*$", text))


def drop_chapter_contents(blocks: list[str]) -> None:
    """Remove a list of the chapter's sections printed at its start.

    It runs from a "Contents" heading to the next bold heading or paragraph of
    prose. Without either on the page, nothing is removed.
    """
    first = first_text(blocks)
    for start, block in enumerate(blocks[first : first + 3], first):
        if is_heading(block) and plain(block) in CONTENTS_HEADINGS:
            break
    else:
        return
    for end in range(start + 1, len(blocks)):
        if re.match(r"#+ \*\*", blocks[end]) or is_prose(blocks[end]):
            del blocks[start:end]
            return


def drop_printed_title(blocks: list[str], chapter: Chapter) -> bool:
    # The printed title may have the chapter number in the middle of it.
    title = re.sub(r"\d", "", plain(chapter.heading))
    found = False
    while (
        (first := first_text(blocks)) < len(blocks)
        and is_heading(blocks[first])
        and re.sub(r"\d", "", plain(blocks[first])) in title
    ):
        del blocks[first]
        found = True
    return found


def join_wrapped_headings(blocks: list[str]) -> None:
    """Join a heading with its second line, if that became a heading as well."""
    for index in range(len(blocks) - 1, 0, -1):
        first, second = blocks[index - 1], blocks[index]
        if is_heading(first) and is_heading(second):
            marks, _, text = second.partition(" ")
            if first.startswith(marks + " ") and text.lstrip("*_ ")[:1].islower():
                blocks[index - 1] = f"{first} {text}".replace("** **", " ")
                del blocks[index]


def chapter_blocks(chapter: Chapter, pages: list[str]) -> list[str]:
    """The paragraphs and headings of a chapter, with levels as in the outline."""
    result: list[str] = [OutlineHeading(f"# {chapter.heading}")]
    title_found = False
    for number in range(chapter.first_page, chapter.last_page + 1):
        blocks = [b.strip() for b in pages[number - 1].split("\n\n") if b.strip()]
        join_wrapped_headings(blocks)
        # Layout analysis can miss the title, so it always comes from the outline.
        # A photo may take up the page before the printed title.
        if number <= chapter.first_page + 1:
            if not title_found:
                title_found = drop_printed_title(blocks, chapter)
            drop_chapter_contents(blocks)
            # A byline in italics is sometimes mistaken for a heading.
            first = first_text(blocks)
            if first < len(blocks) and re.fullmatch(r"#+ _[^_]+_", blocks[first]):
                blocks[first] = blocks[first].lstrip("# ")
        position = 0
        for section in chapter.sections:
            if section.page == number:
                marks = "#" * min(section.level - chapter.level + 1, 6)
                position = restore_heading(blocks, position, section.title, marks)
        result += blocks
    return result


def heading_level(block: str) -> int:
    return len(block) - len(block.lstrip("#"))


def enumerator_shape(text: str) -> str | None:
    """The form of a heading's number: "4.2 Title" is "0.0", "(b) Title" is "(a)"."""
    match = re.match(r"(\d+(?:\.\d+)+|\d+\.|\([a-z]\))\s+\S", text.lstrip("#* "))
    if not match:
        return None
    return re.sub(r"[a-z]", "a", re.sub(r"\d+", "0", match[1]))


def promote_numbered_headings(chapters: list[list[str]]) -> None:
    """Make bold "4.2 Title" a heading if layout analysis found "4.1" and "4.4".

    It may stand at the start of its paragraph, but then without a period, which
    marks headings that the book itself prints there.
    """
    levels: dict[str, Counter[int]] = {}
    for block in (block for blocks in chapters for block in blocks):
        loose = is_heading(block) and not isinstance(block, OutlineHeading)
        if loose and (shape := enumerator_shape(block)):
            levels.setdefault(shape, Counter())[heading_level(block)] += 1
    for blocks in chapters:
        for index in range(len(blocks) - 1, -1, -1):
            match = re.match(r"((?:\*\*.+?\*\*\s*)+)(.*)", blocks[index], re.DOTALL)
            if not match:
                continue
            title, rest = match[1].strip(), match[2]
            counts = levels.get(enumerator_shape(title) or "")
            if (
                counts
                and counts.total() >= 3
                and len(title.split()) <= 20
                and not title.rstrip("* ").endswith(".")
                and not rest[:1].islower()
            ):
                marks = "#" * counts.most_common(1)[0][0]
                blocks[index : index + 1] = [
                    f"{marks} {title}",
                    *([rest] if rest else []),
                ]


def nest_loose_headings(chapters: list[list[str]]) -> None:
    """Fit the headings that the outline does not know under those it does.

    Layout analysis derives their level from the font size, so it starts at any
    number. A size that is rare in the book does not get a level of its own.
    """
    counts = Counter(
        heading_level(block)
        for blocks in chapters
        for block in blocks
        if is_heading(block) and not isinstance(block, OutlineHeading)
    )
    levels: list[int] = []  # deepest first
    merged: dict[int, int] = {}
    for level in sorted(counts, reverse=True):
        if levels and counts[level] < 0.1 * counts[levels[-1]]:
            merged[level] = levels[-1]
        else:
            levels.append(level)
            merged[level] = level
    ranks = {level: rank for rank, level in enumerate(reversed(levels), start=1)}
    for blocks in chapters:
        parent = 1
        for index, block in enumerate(blocks):
            if isinstance(block, OutlineHeading):
                parent = heading_level(block)
            elif is_heading(block):
                level = parent + ranks[merged[heading_level(block)]]
                blocks[index] = f"{'#' * min(level, 6)} {block.lstrip('# ')}"


def add_endnotes(
    chapters: list[Chapter],
    contents: list[list[str]],
    endnotes: tuple[str, range],
    pages: list[str],
) -> None:
    """Append to each chapter its notes from the end of the book."""
    title, page_range = endnotes
    names = [plain(re.sub(r"\d+", "", chapter.name)) for chapter in chapters]

    def find_owner(heading: str) -> int | None:
        text = re.sub(r"\d", "", plain(heading))
        exact = [i for i, name in enumerate(names) if name and name in text]
        if exact:
            return max(exact, key=lambda i: len(names[i]))
        # The heading may only say "Chapter 3".
        number = re.fullmatch(r"\D*(\d+)\W*", heading)
        return next(
            (
                i
                for i, c in enumerate(chapters)
                if number and c.number == int(number[1])
            ),
            None,
        )

    blocks = [
        block.strip()
        for number in page_range
        for block in pages[number - 1].split("\n\n")
        if block.strip()
    ]
    for owner, notes in collect_endnotes(blocks, find_owner).items():
        if notes:
            contents[owner] += [OutlineHeading(f"## {title}"), *notes]


def chapters_markdown(
    chapters: list[Chapter],
    pages: list[str],
    endnotes: tuple[str, range] | None = None,
) -> list[str]:
    contents = [chapter_blocks(chapter, pages) for chapter in chapters]
    promote_numbered_headings(contents)
    nest_loose_headings(contents)
    if endnotes:
        add_endnotes(chapters, contents, endnotes, pages)
    return ["\n\n".join(blocks) for blocks in contents]
