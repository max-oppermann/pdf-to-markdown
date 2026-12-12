"""Convert one local PDF into compact Markdown."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pymupdf
import pymupdf4llm
from pymupdf4llm.ocr import OCRMode

from . import ocr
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


def compact_markdown(markdown: str) -> str:
    markdown = OMITTED_PICTURE_PATTERN.sub("", markdown)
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


def add_frontmatter(markdown: str, pdf_path: Path) -> str:
    converted_at = datetime.now().astimezone().isoformat(timespec="seconds")
    frontmatter = "\n".join(
        [
            "---",
            f"source_pdf: {yaml_string(pdf_path.name)}",
            f"converted_at: {yaml_string(converted_at)}",
            'converter: "pymupdf4llm"',
            "---",
            "",
        ]
    )
    return frontmatter + markdown


def convert_pdf_to_markdown(
    pdf_path: Path,
    *,
    force_ocr: bool,
    keep_page_headers: bool,
    show_progress: bool,
) -> str:
    def ocr_page_without_text(page: pymupdf.Page, **options) -> None:
        # Pages with text of their own can still contain figures. Reading those
        # would add stray labels and headings to the note.
        text = page.get_text(flags=BASE_FLAGS)
        garbled = text.count(BAD_UNICODE) > MAX_UNREADABLE_SHARE * len(text)
        if garbled or not has_substantive_text(text):
            ocr.ocr_page(page, **options)

    def extract(document: pymupdf.Document, ocr_mode: OCRMode) -> str:
        forced = ocr_mode == OCRMode.FORCE_DROP_OLD
        return pymupdf4llm.to_markdown(
            document,
            embed_images=False,
            footer=keep_page_headers,
            header=keep_page_headers,
            ignore_images=True,
            ocr_function=ocr.ocr_page if forced else ocr_page_without_text,
            show_progress=show_progress,
            use_ocr=ocr_mode,
            write_images=False,
        )

    with pymupdf.open(pdf_path) as document:
        repair = repair_glyphs(document)
        document = repair.document
        if repair.glyphs:
            found = ", ".join(sorted(set(repair.glyphs.values())))
            print(f"Repaired unreadable glyphs: {found}")

        if force_ocr:
            markdown = extract(document, OCRMode.FORCE_DROP_OLD)
        else:
            # OCR runs only on pages that have no usable text of their own.
            markdown = extract(document, OCRMode.SELECT_KEEP_OLD)
            if not has_substantive_text(markdown):
                markdown = extract(document, OCRMode.FORCE_DROP_OLD)

    markdown = expand_ligatures(markdown)
    if unreadable := markdown.count(BAD_UNICODE):
        print(
            f"Warning: {unreadable} unreadable characters remain, marked as "
            f"{BAD_UNICODE} in the note. --force-ocr may recover them.",
            file=sys.stderr,
        )
    return add_frontmatter(compact_markdown(markdown), pdf_path)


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


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    source_dir = args.directory.expanduser().resolve()
    target_dir = args.vault.expanduser().resolve() if args.vault else source_dir
    if not target_dir.is_dir():
        raise ConversionError(f"Destination folder does not exist: {target_dir}")

    pdf_path = discover_single_pdf(source_dir)
    note_name = f"{pdf_path.stem}.md"
    destination = next_available_note_path(target_dir, note_name, args.overwrite)

    markdown = convert_pdf_to_markdown(
        pdf_path,
        force_ocr=args.force_ocr,
        keep_page_headers=args.keep_page_headers,
        show_progress=not args.no_progress,
    )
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
