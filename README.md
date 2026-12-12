# PDF to Markdown

Convert the single PDF in a folder into compact Markdown, saved right next to it.

This is a small command-line tool for turning scientific papers, research
reports, and think-tank PDFs into Markdown that is easier to read, search, and
paste into LLM context windows.

## What It Does

- Finds the only `.pdf` file in the current folder.
- Converts it to Markdown with PyMuPDF's layout analysis (`pymupdf4llm`).
- Omits images and repeated page headers/footers by default to reduce noise.
- Repairs characters that the PDF's fonts fail to identify, such as `e�forts`,
  `speci��c` or `Stra�e`.
- Reads scanned pages with RapidOCR, which runs locally.
- Saves the `.md` file next to the PDF, or in a folder of your choice.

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
uv run pdf-to-markdown
```

The Markdown file appears next to the PDF, with the same name. If a file with that
name already exists, the new one gets a numbered suffix, such as `Paper 2.md`.

To put the file somewhere else, such as an Obsidian vault, name an existing folder:

```bash
uv run pdf-to-markdown --vault "/path/to/your/Obsidian Vault"
```

## Options

```bash
uv run pdf-to-markdown --overwrite
uv run pdf-to-markdown --keep-page-headers
uv run pdf-to-markdown --force-ocr
uv run pdf-to-markdown --vault "/path/to/other/folder"
```

- `--overwrite` replaces an existing Markdown file with the same name.
- `--keep-page-headers` keeps detected page headers and footers.
- `--force-ocr` runs OCR on every page and replaces text from earlier OCR. Use it
  for scans that came with a poor text layer. Native text is kept.
- `--vault` puts the Markdown file in another existing folder instead.

## PDF Extraction Notes

By default, the converter prefers the PDF's native text layer because it usually
preserves wording in scientific reports better than OCR. Only pages without usable
text are read with OCR, so a single scanned page in a normal PDF is included too.

Some PDFs draw a character correctly but do not say which letters it stands for.
The converter then reads the affected lines with OCR, uses the intact letters of
each word as anchors (`e?orts` + "efforts" = `ff`), lets all occurrences of the
character vote, and corrects the font's character map in memory. Readable text is
never replaced by OCR text. Characters without a clear answer stay marked as `�`,
and the command reports how many are left.

PDF extraction is not perfect. Complex tables, mathematical notation, footnotes,
multi-column layouts, and malformed embedded fonts may still need manual cleanup.

## Licensing

This repository's own code is available under the MIT License. Dependencies are
licensed separately.

Important dependency note: `PyMuPDF`, which includes `pymupdf4llm` and the layout
analysis since version 2.0, is offered under AGPL and commercial licensing by
Artifex. Review the dependency licenses before using this in a proprietary or
commercial context.
