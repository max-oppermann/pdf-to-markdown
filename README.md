# PDF to Markdown

Convert the single PDF in a folder into compact Markdown, then move the result
into an Obsidian vault or any other notes folder.

This is a small command-line tool for turning scientific papers, research
reports, and think-tank PDFs into Markdown that is easier to read, search, and
paste into LLM context windows.

## What It Does

- Finds the only `.pdf` file in the current folder.
- Converts it to Markdown with `pymupdf4llm`.
- Omits images and repeated page headers/footers by default to reduce noise.
- Repairs common broken PDF ligature artifacts such as `e�forts` and
  `speci��c`.
- Moves the finished `.md` file into your target notes folder.

## Requirements

- Python 3.13+
- [`uv`](https://docs.astral.sh/uv/)

## Setup

```bash
git clone https://github.com/max-oppermann/pdf-to-markdown.git
cd pdf-to-markdown
uv sync
```

## Use

Move one PDF into this project folder, then run:

```bash
uv run pdf-to-markdown --vault "/path/to/your/Obsidian Vault"
```

You can also set a default destination folder:

```bash
export PDF_TO_MARKDOWN_VAULT="/path/to/your/Obsidian Vault"
uv run pdf-to-markdown
```

If neither `--vault` nor `PDF_TO_MARKDOWN_VAULT` is set, the tool defaults to
`~/Obsidian Vault/03 Notes/03.03 Processed PDFs`, which matches the author's
personal Obsidian folder structure.

The command writes a Markdown version of the PDF and moves it into the target
folder. If a note with the same name already exists, the new note gets a
numbered suffix, such as `Paper 2.md`.

## Options

```bash
uv run pdf-to-markdown --overwrite
uv run pdf-to-markdown --keep-page-headers
uv run pdf-to-markdown --force-ocr
uv run pdf-to-markdown --vault "/path/to/other/folder"
```

- `--overwrite` replaces an existing Markdown file with the same name.
- `--keep-page-headers` keeps detected page headers and footers.
- `--force-ocr` uses OCR for every page, which is slower but useful for scanned
  PDFs.
- `--vault` sends the Markdown file to a specific destination folder.

## PDF Extraction Notes

By default, the converter prefers the PDF's native text layer because it usually
preserves wording in scientific reports better than OCR. If the native text
layer is basically empty, it falls back to OCR automatically.

PDF extraction is not perfect. Complex tables, mathematical notation, footnotes,
multi-column layouts, and malformed embedded fonts may still need manual cleanup.

## Licensing

This repository's own code is available under the MIT License. Dependencies are
licensed separately.

Important dependency note: `pymupdf4llm` and `PyMuPDF` are offered under AGPL
and commercial licensing by Artifex. Recent versions of `pymupdf4llm` also
install `pymupdf-layout`, which PyPI lists as Polyform Noncommercial or Artifex
Commercial License. Review those dependency licenses before using this in a
proprietary or commercial context.
