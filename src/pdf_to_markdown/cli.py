"""Convert one local PDF into compact Markdown."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pymupdf
import pymupdf4llm
from pymupdf4llm.ocr import OCRMode

from . import ocr
from .chapters import Chapter, chapter_markdown, find_chapters
from .glyph_repair import BAD_UNICODE, BASE_FLAGS, expand_ligatures, repair_glyphs

MAX_UNREADABLE_SHARE = 0.1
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
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    compacted: list[str] = []
    blank_count = 0

    for line in lines:
        clean_line = line.rstrip()
        if clean_line:
            blank_count = 0
            compacted.append(clean_line)
            continue

        blank_count += 1
        if blank_count <= 2:
            compacted.append("")

    return "\n".join(compacted).strip() + "\n"


def has_substantive_text(markdown: str) -> bool:
    return sum(1 for character in markdown if character.isalnum()) >= 80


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


def footnotes_taken_for_footers(page: pymupdf.Page, chunk: dict) -> str:
    """Recover footnotes that layout analysis omits as page footers.

    This happens when a page has just one footnote. Unlike a footer, it starts with
    a number that is cited in the text of the page.
    """
    notes = ""
    for box in chunk["page_boxes"]:
        if box["class"] != "page-footer":
            continue
        text = " ".join(page.get_textbox(box["bbox"]).split())
        number = re.match(r"(\d+) \S", text)
        if number and f"<sup>{number[1]}</sup>" in chunk["text"]:
            notes += f"> {text}\n\n"
    return notes


def convert_pdf_pages(
    pdf_path: Path,
    *,
    force_ocr: bool,
    keep_page_headers: bool,
    show_progress: bool,
) -> list[str]:
    """The Markdown of each page."""

    def ocr_page_without_text(page: pymupdf.Page, **options) -> None:
        # Pages with text of their own can still contain figures. Reading those
        # would add stray labels and headings to the note.
        text = page.get_text(flags=BASE_FLAGS)
        garbled = text.count(BAD_UNICODE) > MAX_UNREADABLE_SHARE * len(text)
        if garbled or not has_substantive_text(text):
            ocr.ocr_page(page, **options)

    def extract(document: pymupdf.Document, ocr_mode: OCRMode) -> list[str]:
        forced = ocr_mode == OCRMode.FORCE_DROP_OLD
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
        if keep_page_headers:
            return [chunk["text"] for chunk in chunks]
        return [
            chunk["text"] + footnotes_taken_for_footers(page, chunk)
            for page, chunk in zip(document, chunks, strict=True)
        ]

    with pymupdf.open(pdf_path) as document:
        repair = repair_glyphs(document)
        document = repair.document
        if repair.glyphs:
            found = ", ".join(sorted(set(repair.glyphs.values())))
            print(f"Repaired unreadable glyphs: {found}")

        if force_ocr:
            pages = extract(document, OCRMode.FORCE_DROP_OLD)
        else:
            # OCR runs only on pages that have no usable text of their own.
            pages = extract(document, OCRMode.SELECT_KEEP_OLD)
            if not has_substantive_text("".join(pages)):
                pages = extract(document, OCRMode.FORCE_DROP_OLD)

    return [expand_ligatures(page) for page in pages]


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


def read_book_details(
    pdf_path: Path, include: tuple[str, ...] = ()
) -> tuple[list[Chapter], str, str]:
    """The chapters, author and title that the PDF itself declares."""
    with pymupdf.open(pdf_path) as document:
        chapters = find_chapters(document.get_toc(), document.page_count, include)
        metadata = document.metadata or {}
    return chapters, metadata.get("author") or "", metadata.get("title") or ""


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


def convert_with_options(pdf_path: Path, args: argparse.Namespace) -> list[str]:
    return convert_pdf_pages(
        pdf_path,
        force_ocr=args.force_ocr,
        keep_page_headers=args.keep_page_headers,
        show_progress=not args.no_progress,
    )


def write_chapters(pdf_path: Path, target_dir: Path, args: argparse.Namespace) -> int:
    chapters, author, title = read_book_details(pdf_path, tuple(args.include))
    for wanted in args.include:
        if not any(
            chapter.number is None
            and chapter.name.casefold().startswith(wanted.casefold())
            for chapter in chapters
        ):
            raise ConversionError(
                f"No bookmark outside the chapters starts with {wanted!r}."
            )
    author = args.author or author
    title = args.title or title
    if not chapters:
        raise ConversionError(
            f"{pdf_path.name} has no bookmarks for numbered chapters, so it cannot "
            "be split."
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

    pages = convert_with_options(pdf_path, args)
    folder.mkdir(exist_ok=True)
    markdowns = [chapter_markdown(chapter, pages) for chapter in chapters]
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
    return 0


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    source_dir = args.directory.expanduser().resolve()
    target_dir = args.vault.expanduser().resolve() if args.vault else source_dir
    if not target_dir.is_dir():
        raise ConversionError(f"Destination folder does not exist: {target_dir}")

    pdf_path = discover_single_pdf(source_dir)
    if args.split_chapters:
        return write_chapters(pdf_path, target_dir, args)

    note_name = f"{pdf_path.stem}.md"
    destination = next_available_note_path(target_dir, note_name, args.overwrite)

    markdown = "".join(convert_with_options(pdf_path, args))
    warn_about_unreadable(markdown)
    markdown = add_frontmatter(compact_markdown(markdown), pdf_path)
    write_then_move(markdown, source_dir, destination)

    print(f"Converted {pdf_path.name}")
    print(f"Markdown note: {destination}")
    return 0


def main() -> None:
    try:
        raise SystemExit(run())
    except ConversionError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
