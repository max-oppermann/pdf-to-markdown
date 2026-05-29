"""Convert one local PDF into compact Markdown and move it to Obsidian."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pymupdf4llm


DEFAULT_VAULT = Path(
    os.environ.get(
        "PDF_TO_MARKDOWN_VAULT",
        "~/Obsidian Vault/03 Notes/03.03 Processed PDFs",
    )
)
BAD_UNICODE = "\ufffd"
OMITTED_PICTURE_PATTERN = re.compile(
    r"^\*\*==> picture \[[^\n]*\] intentionally omitted <==\*\*\s*$",
    re.MULTILINE,
)
LIGATURE_TRANSLATIONS = {
    ord("\ufb00"): "ff",
    ord("\ufb01"): "fi",
    ord("\ufb02"): "fl",
    ord("\ufb03"): "ffi",
    ord("\ufb04"): "ffl",
}


class ConversionError(Exception):
    """An expected command-line failure that should be shown without a traceback."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Convert the single PDF in a folder into compact Markdown, then move "
            "the note into an Obsidian vault."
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
        default=DEFAULT_VAULT,
        help=(
            "Destination folder for Markdown notes. Defaults to "
            f"{DEFAULT_VAULT}; this can also be set with PDF_TO_MARKDOWN_VAULT."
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
        help="Use OCR for every page. Slower, but useful for scanned PDFs.",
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


def next_available_note_path(vault: Path, note_name: str, overwrite: bool) -> Path:
    destination = vault / note_name
    if overwrite or not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix
    for index in range(2, 1000):
        candidate = vault / f"{stem} {index}{suffix}"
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


def repair_ligature_artifacts(markdown: str) -> str:
    markdown = markdown.translate(LIGATURE_TRANSLATIONS)
    markdown = markdown.replace(BAD_UNICODE * 4, "ffl")
    markdown = markdown.replace(BAD_UNICODE * 3, "ffi")
    markdown = markdown.replace(BAD_UNICODE * 2, "fi")
    markdown = re.sub(f"{BAD_UNICODE}(?=i)", "ff", markdown)
    markdown = re.sub(f"{BAD_UNICODE}(?=[fl])", "f", markdown)
    return markdown.replace(BAD_UNICODE, "")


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
    def extract(*, use_ocr: bool, force_ocr_run: bool) -> str:
        return pymupdf4llm.to_markdown(
            str(pdf_path),
            embed_images=False,
            footer=keep_page_headers,
            force_ocr=force_ocr_run,
            header=keep_page_headers,
            ignore_images=True,
            show_progress=show_progress,
            use_ocr=use_ocr,
            write_images=False,
        )

    if force_ocr:
        markdown = extract(use_ocr=True, force_ocr_run=True)
    else:
        markdown = extract(use_ocr=False, force_ocr_run=False)
        if not has_substantive_text(markdown):
            markdown = extract(use_ocr=True, force_ocr_run=True)

    markdown = repair_ligature_artifacts(markdown)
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
    vault = args.vault.expanduser().resolve()
    if not vault.exists() or not vault.is_dir():
        raise ConversionError(f"Obsidian vault folder does not exist: {vault}")

    pdf_path = discover_single_pdf(source_dir)
    note_name = f"{pdf_path.stem}.md"
    destination = next_available_note_path(vault, note_name, args.overwrite)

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
