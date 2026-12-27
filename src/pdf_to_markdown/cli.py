"""Convert one local PDF into compact Markdown."""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from unittest import mock

import pymupdf
import pymupdf4llm
from pymupdf4llm.helpers import document_layout
from pymupdf4llm.ocr import OCRMode
from pymupdf4llm.ocr.analyze_page import is_ocr_span

from . import ocr
from .chapters import Chapter, chapters_markdown, find_chapters, find_endnotes, plain
from .equations import apply_edits, correct_footers, mark_equations
from .figures import (
    Figures,
    demote_headings,
    find_diagrams,
    is_image,
    read_boxes,
    restore_captions,
    without_images,
)
from .glyph_repair import BAD_UNICODE, BASE_FLAGS, expand_ligatures, repair_glyphs
from .image_data import images_left_out
from .list_numbers import protect_list_numbers
from .notes import text_taken_for_footers, tidy_footnotes
from .paragraphs import join_split_paragraphs, tidy_picture_text
from .printed_contents import printed_outline
from .scans import Scan, is_scan
from .sidebars import arranged_pages, has_markers, join_streams, join_texts
from .streams import DOTS, find_streams, readable_text
from .text_layer import (
    WORD,
    corrected_text,
    count_words,
    finish_hyphens,
    finish_subscripts,
)

TABLE_START = ("|", "> |")  # also within a block quote
MAX_UNREADABLE_SHARE = 0.1
FLAGS_FOR_STYLE = BASE_FLAGS | pymupdf.TEXT_COLLECT_STYLES
OMITTED_PICTURE_PATTERN = re.compile(
    r"^\*\*==> picture \[[^\n]*\] intentionally omitted <==\*\*\s*$",
    re.MULTILINE,
)


class ConversionError(Exception):
    """An expected command-line failure that should be shown without a traceback."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Convert the single PDF in a folder into compact Markdown, saved next "
            "to the PDF unless --vault names another folder."
        )
    )
    parser.add_argument(
        "pdf",
        type=Path,
        nargs="?",
        help="The PDF to convert, if its folder contains more than one.",
    )
    parser.add_argument(
        "-d",
        "--directory",
        type=Path,
        default=Path.cwd(),
        help="Folder containing exactly one PDF. Defaults to the current folder.",
    )
    parser.add_argument(
        "-v",
        "--vault",
        type=Path,
        help=(
            "Existing folder to put the Markdown file in. Defaults to the folder "
            "that contains the PDF."
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing Markdown note with the same name.",
    )
    parser.add_argument(
        "--keep-page-headers",
        action="store_true",
        help="Keep detected page headers and footers instead of omitting them.",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Hide conversion progress while processing long PDFs.",
    )
    parser.add_argument(
        "--force-ocr",
        action="store_true",
        help="Use OCR for every page and replace text from earlier OCR. Slower.",
    )
    parser.add_argument(
        "--split-chapters",
        action="store_true",
        help=(
            "Write one Markdown file per chapter into a folder named after the PDF. "
            "Needs a PDF with bookmarks. Leaves out everything that is not a "
            "chapter, such as the table of contents and the index."
        ),
    )
    parser.add_argument(
        "--images",
        action="store_true",
        help=(
            "Also save the figures, tables and photos as image files, in a folder "
            "next to the Markdown, and refer to them where they belong in the text."
        ),
    )
    parser.add_argument(
        "--author",
        help="Author for the chapter files. Defaults to the PDF's metadata.",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="TITLE",
        help=(
            "With --split-chapters, also write an unnumbered part of the book whose "
            "bookmark starts with TITLE, such as Introduction. Can be repeated."
        ),
    )
    parser.add_argument(
        "--title",
        help="Book title for the chapter files. Defaults to the PDF's metadata.",
    )
    return parser


def discover_single_pdf(directory: Path) -> Path:
    if not directory.exists():
        raise ConversionError(f"Input folder does not exist: {directory}")
    if not directory.is_dir():
        raise ConversionError(f"Input path is not a folder: {directory}")

    pdfs = sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() == ".pdf"
        and not path.name.startswith(".")
    )

    if not pdfs:
        raise ConversionError(f"No PDF found in {directory}")
    if len(pdfs) > 1:
        names = ", ".join(path.name for path in pdfs)
        raise ConversionError(
            f"Expected exactly one PDF in {directory}, found: {names}"
        )

    return pdfs[0]


def next_available_note_path(folder: Path, note_name: str, overwrite: bool) -> Path:
    destination = folder / note_name
    if overwrite or not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix
    for index in range(2, 1000):
        candidate = folder / f"{stem} {index}{suffix}"
        if not candidate.exists():
            return candidate

    raise ConversionError(f"Could not find an unused note name for {note_name}")


def strip_bullet_glyphs(markdown: str) -> str:
    """Remove a bullet symbol that was extracted as a letter, as in "- r Text".

    A font without a Unicode map for its bullet can make the bullet come out as a
    letter. When list items keep starting with the same lone letter, it is not text.
    """
    markdown = re.sub(r"^(\s*- )[•▪●◦‣] +", r"\1", markdown, flags=re.MULTILINE)
    letters = re.findall(r"^\s*- ([a-z]) (?=\S)", markdown, re.MULTILINE)
    if not letters:
        return markdown
    letter, count = Counter(letters).most_common(1)[0]
    if count < 3 or count < 0.8 * len(letters):
        return markdown
    return re.sub(rf"^(\s*- ){letter} (?=\S)", r"\1", markdown, flags=re.MULTILINE)


def compact_markdown(markdown: str) -> str:
    markdown = OMITTED_PICTURE_PATTERN.sub("", markdown)
    markdown = strip_bullet_glyphs(markdown)
    # The mark that some books print at the end of an article.
    markdown = re.sub(
        r"[ \t]*(\*\*)?[■□◼](\*\*)?[ \t]*$", "", markdown, flags=re.MULTILINE
    )
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    compacted: list[str] = []
    blank_count = 0
    in_code = False

    for line in lines:
        clean_line = line.rstrip()
        in_code ^= clean_line.startswith("```")
        if not in_code:
            if clean_line.startswith(TABLE_START):  # dots that lead to a page number
                clean_line = DOTS.sub(" ", clean_line)
                clean_line = re.sub(r"(<br>)+(?=\|)|(?<=\|)(<br>)+", "", clean_line)
                clean_line = re.sub(r"(\|_[^_|]+_)(?=\(\w)", r"\1 ", clean_line)
            clean_line = re.sub(r"(?<=\S) {2,}(?=\S)", " ", clean_line)
        if clean_line:
            blank_count = 0
            compacted.append(clean_line)
            continue

        blank_count += 1
        if blank_count <= 2:
            compacted.append("")

    result = protect_list_numbers(join_words_in_tables(compacted))
    return "\n".join(result).strip() + "\n"


def join_words_in_tables(lines: list[str]) -> list[str]:
    """Join the words that a table has on two lines, or even in two of its rows."""
    split_word = re.compile(r"[^\W\d_]-(<br>|\|$)")
    tables = [line for line in lines if line.startswith(TABLE_START)]
    if not any(map(split_word.search, tables)):
        return lines
    words = Counter(word.lower() for line in lines for word in WORD.findall(line))
    result: list[str] = []
    for line in lines:
        above = result[-1] if result else ""
        rest = re.fullmatch(
            r"(?:> )?\|+([^\W\d_][^|]*)\|", line
        )  # only in the last column
        if rest and line.count("|") == above.count("|") > 2:
            last = above.split("|")[-2]
            in_brackets = last.count("(") > last.count(")") and ")" in rest[1]
            if in_brackets or (rest[1][0].islower() and re.search(r"[^\W\d_]-$", last)):
                result[-1] = join_texts(above[:-1], rest[1], words) + "|"
                continue
        if line.startswith(TABLE_START):
            cells = line.split("|")
            for number, cell in enumerate(cells):
                first, *others = cell.split("<br>")
                for other in others:
                    if re.search(r"<[^<>]*[^\W\d_]-$", first):
                        first += other  # a name in code, such as <create-item>
                    elif re.search(r"[^\W\d_]-$", first) and other[:1].islower():
                        first = join_texts(first, other, words)
                    else:
                        first += "<br>" + other
                cells[number] = first
            line = "|".join(cells)
        result.append(line)
    return result


def has_substantive_text(markdown: str) -> bool:
    text = without_images(markdown)
    return sum(1 for character in text if character.isalnum()) >= 80


def yaml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def add_frontmatter(
    markdown: str, pdf_path: Path, details: dict[str, str | int] | None = None
) -> str:
    converted_at = datetime.now().astimezone().isoformat(timespec="seconds")
    frontmatter = "\n".join(
        [
            "---",
            *(
                f"{key}: {yaml_string(value) if isinstance(value, str) else value}"
                for key, value in (details or {}).items()
            ),
            f"source_pdf: {yaml_string(pdf_path.name)}",
            f"converted_at: {yaml_string(converted_at)}",
            'converter: "pymupdf4llm"',
            "---",
            "",
        ]
    )
    return frontmatter + markdown


make_ocr_decision = document_layout.make_ocr_decision


def join_paragraphs(markdown: str) -> str:
    if has_markers(markdown):
        return join_streams(markdown)
    return join_split_paragraphs(markdown)


def convert_pdf_pages(
    pdf_path: Path,
    *,
    force_ocr: bool,
    keep_page_headers: bool,
    show_progress: bool,
    figures: Figures | None = None,
) -> list[str]:
    """The Markdown of each page."""
    ocr_pages: dict[int, str] = {}  # with the text that the page had before

    def needs_ocr(page: pymupdf.Page, text: str) -> bool:
        if streams and readable_text(page, streams):
            return False  # what cannot be read are the labels of maps
        garbled = text.count(BAD_UNICODE) > MAX_UNREADABLE_SHARE * len(text)
        return garbled or not has_substantive_text(text)

    def ocr_page_without_text(page: pymupdf.Page, **options) -> None:
        # Pages with text of their own can still contain figures. Reading those
        # would add stray labels and headings to the note.
        text = page.get_text(flags=BASE_FLAGS)
        if needs_ocr(page, text):
            ocr_pages[page.number] = plain(text)
            ocr.ocr_page(page, **options)

    def decide_ocr(page: pymupdf.Page, mode: OCRMode) -> tuple[bool, int, bool]:
        # Deciding takes long on a page with photos, and ocr_page_without_text() does
        # nothing on a page with text of its own.
        spans = [
            span
            for block in page.get_text("dict", flags=FLAGS_FOR_STYLE)["blocks"]
            for line in block.get("lines", [])
            for span in line["spans"]
            if span["text"].strip()
        ]
        visible = " ".join(span["text"] for span in spans if not is_ocr_span(span))
        if mode == OCRMode.SELECT_KEEP_OLD and not needs_ocr(page, visible):
            return False, 0, False
        return make_ocr_decision(page, mode)

    def tidy(number: int, markdown: str) -> str:
        markdown = tidy_picture_text(markdown, ocr=number in ocr_pages)
        own_text = ocr_pages.get(number)
        if own_text and not has_substantive_text(markdown):
            # A photo on a typeset page. What OCR read in it is not text of the book.
            blocks = markdown.split("\n\n")
            markdown = "\n\n".join(
                b for b in blocks if is_image(b) or plain(b) in own_text
            )
        return tidy_footnotes(markdown)

    def extract(document: pymupdf.Document, ocr_mode: OCRMode) -> list[str]:
        if figures:
            figures.cutouts.clear()
        forced = ocr_mode == OCRMode.FORCE_DROP_OLD
        words = count_words(document)
        with (
            images_left_out(),
            mock.patch.object(document_layout, "make_ocr_decision", decide_ocr),
            corrected_text(
                document,
                words,
                keep_details=streams is not None,
                keep_gaps=streams is not None and scan is None,
            ),
            arranged_pages(streams, words, scan) as arranged,
        ):
            chunks = pymupdf4llm.to_markdown(
                document,
                embed_images=False,
                footer=keep_page_headers,
                header=keep_page_headers,
                ignore_images=True,
                ocr_function=ocr.ocr_page if forced else ocr_page_without_text,
                page_chunks=True,
                show_progress=show_progress,
                use_ocr=ocr_mode,
                write_images=False,
            )
        trusted: set[tuple[str, str]] = set()
        for page, chunk in zip(document, chunks, strict=True):
            correct_footers(page, chunk)
            boxes = read_boxes(chunk)
            edits = [] if keep_page_headers else restore_captions(page, boxes, chunk)
            diagrams = find_diagrams(boxes)
            readable = not forced and page.number not in ocr_pages
            if figures:
                edits += figures.references(page, boxes, diagrams, ocr=not readable)
            edits += demote_headings(boxes, chunk["text"])
            edits += mark_equations(
                page,
                boxes,
                diagrams,
                figures,
                trusted,
                chunk["text"],
                readable=readable,
            )
            if markers := arranged.get(page.number):
                edits += [
                    (box["pos"][0], box["pos"][0], marker)
                    for box, marker in zip(chunk["page_boxes"], markers, strict=True)
                    if box["pos"][0] < box["pos"][1]
                ]
            chunk["text"] = apply_edits(chunk["text"], edits)
        texts = [chunk["text"] for chunk in chunks]
        if not keep_page_headers:
            footers = text_taken_for_footers(document, chunks)
            texts = [text + footer for text, footer in zip(texts, footers)]
        return [tidy(number, text) for number, text in enumerate(texts)]

    with pymupdf.open(pdf_path) as document, contextlib.ExitStack() as stack:
        repair = repair_glyphs(document)
        document = repair.document
        if repair.glyphs:
            found = ", ".join(sorted(set(repair.glyphs.values())))
            print(f"Repaired unreadable glyphs: {found}")
        scan = Scan(document) if not force_ocr and is_scan(document) else None
        if scan:
            stack.enter_context(scan.restyled())
        streams = find_streams(document, vocabulary=scan and scan.words)
        if scan and not streams:  # layout analysis does not need the look
            scan = None
            stack.close()

        if force_ocr:
            pages = extract(document, OCRMode.FORCE_DROP_OLD)
        else:
            # OCR runs only on pages that have no usable text of their own.
            pages = extract(document, OCRMode.SELECT_KEEP_OLD)
            if not has_substantive_text("".join(pages)):
                pages = extract(document, OCRMode.FORCE_DROP_OLD)

    return [finish_subscripts(finish_hyphens(expand_ligatures(page))) for page in pages]


def warn_about_unreadable(markdown: str) -> None:
    if unreadable := markdown.count(BAD_UNICODE):
        print(
            f"Warning: {unreadable} unreadable characters remain, marked as "
            f"{BAD_UNICODE} in the output. --force-ocr may recover them.",
            file=sys.stderr,
        )


def safe_file_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name)
    return " ".join(name.split())[:200].rstrip(" .")


def chapter_label(document: pymupdf.Document) -> str:
    """What to call a chapter that the book only numbers, going by its language."""
    middle = document.page_count // 2
    text = " ".join(page.get_text() for page in document.pages(middle // 2, middle + 1))
    words = Counter(re.findall(r"\w+", text.lower()))
    german = words["der"] + words["und"] + words["nicht"]
    return "Kapitel" if german > words["the"] + words["and"] else "Chapter"


@dataclass
class Book:
    chapters: list[Chapter]
    endnotes: tuple[str, range] | None  # title and pages
    author: str
    title: str


def read_book(pdf_path: Path, include: tuple[str, ...] = ()) -> Book:
    """The chapters, author and title that the PDF itself declares."""
    with pymupdf.open(pdf_path) as document:
        label = chapter_label(document)
        toc = document.get_toc()
        chapters = find_chapters(toc, document.page_count, include, label)
        if not any(chapter.number is not None for chapter in chapters):
            toc = printed_outline(document)
            chapters = find_chapters(toc, document.page_count, include, label)
        metadata = document.metadata or {}
        return Book(
            chapters,
            find_endnotes(toc, document.page_count),
            metadata.get("author") or "",
            metadata.get("title") or "",
        )


def write_then_move(markdown: str, source_dir: Path, destination: Path) -> None:
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=source_dir,
            prefix=".pdf-to-markdown-",
            suffix=".md",
            delete=False,
        ) as temp_file:
            temp_file.write(markdown)
            temp_path = Path(temp_file.name)

        shutil.move(str(temp_path), str(destination))
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def convert_with_options(
    pdf_path: Path, args: argparse.Namespace, figures: Figures | None
) -> list[str]:
    return convert_pdf_pages(
        pdf_path,
        force_ocr=args.force_ocr,
        keep_page_headers=args.keep_page_headers,
        show_progress=not args.no_progress,
        figures=figures,
    )


def write_chapters(pdf_path: Path, target_dir: Path, args: argparse.Namespace) -> int:
    book = read_book(pdf_path, tuple(args.include))
    chapters = book.chapters
    for wanted in args.include:
        if not any(
            chapter.number is None
            and chapter.name.casefold().startswith(wanted.casefold())
            for chapter in chapters
        ):
            raise ConversionError(
                f"No bookmark or entry of the table of contents outside the chapters "
                f"starts with {wanted!r}."
            )
    author = args.author or book.author
    title = args.title or book.title
    if not chapters:
        raise ConversionError(
            f"{pdf_path.name} has neither bookmarks nor a printed table of contents "
            "with numbered chapters, so it cannot be split."
        )
    if not author or not title:
        raise ConversionError(
            "The PDF does not name its author and title. Use --author and --title."
        )

    folder = target_dir / pdf_path.stem
    numbers = [chapter.number for chapter in chapters if chapter.number is not None]
    digits = max(2, len(str(max(numbers, default=0))))

    def file_name(chapter: Chapter) -> str:
        # Unnumbered parts sort first, before chapter 1.
        if chapter.number is None:
            return f"{author} - {title} - {'0' * digits} - {chapter.name}"
        number = f"{chapter.number:0{digits}}"
        return f"{author} - {title} - {chapter.label} {number} - {chapter.name}"

    names = [safe_file_name(file_name(chapter)) + ".md" for chapter in chapters]
    existing = [name for name in names if (folder / name).exists()]
    if existing and not args.overwrite:
        raise ConversionError(
            f"{len(existing)} chapter files already exist in {folder}. "
            "Use --overwrite to replace them."
        )

    figures = Figures(pdf_path, f"{author} {title}") if args.images else None
    pages = convert_with_options(pdf_path, args, figures)
    folder.mkdir(exist_ok=True)
    markdowns = [
        join_paragraphs(markdown)
        for markdown in chapters_markdown(chapters, pages, book.endnotes)
    ]
    warn_about_unreadable("".join(markdowns))
    for chapter, name, markdown in zip(chapters, names, markdowns):
        details: dict[str, str | int] = {"author": author, "book_title": title}
        if chapter.number is not None:
            details["chapter"] = chapter.number
        details["chapter_title"] = chapter.name
        note = add_frontmatter(compact_markdown(markdown), pdf_path, details)
        write_then_move(note, folder, folder / name)

    print(f"Converted {pdf_path.name}")
    print(f"{len(chapters)} chapter files: {folder}")
    if figures:
        figures.save("".join(markdowns), folder)
    return 0


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.pdf:
        pdf_path = args.pdf.expanduser().absolute()
        if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
            raise ConversionError(f"Not a PDF file: {pdf_path}")
        source_dir = pdf_path.parent
    else:
        source_dir = args.directory.expanduser().resolve()
        pdf_path = discover_single_pdf(source_dir)
    target_dir = args.vault.expanduser().resolve() if args.vault else source_dir
    if not target_dir.is_dir():
        raise ConversionError(f"Destination folder does not exist: {target_dir}")

    if args.split_chapters:
        return write_chapters(pdf_path, target_dir, args)

    note_name = f"{pdf_path.stem}.md"
    destination = next_available_note_path(target_dir, note_name, args.overwrite)

    figures = Figures(pdf_path, pdf_path.stem) if args.images else None
    pages = convert_with_options(pdf_path, args, figures)
    markdown = join_paragraphs("".join(pages))
    warn_about_unreadable(markdown)
    markdown = add_frontmatter(compact_markdown(markdown), pdf_path)
    write_then_move(markdown, source_dir, destination)

    print(f"Converted {pdf_path.name}")
    print(f"Markdown note: {destination}")
    if figures:
        figures.save(markdown, target_dir)
    return 0


def main() -> None:
    try:
        raise SystemExit(run())
    except ConversionError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
