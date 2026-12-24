# PDF to Markdown

Convert the single PDF in a folder into compact Markdown, saved right next to it.

This is a small command-line tool for turning scientific papers, research
reports, and think-tank PDFs into Markdown that is easier to read, search, and
paste into LLM context windows.

## What It Does

- Finds the only `.pdf` file in the current folder.
- Converts it to Markdown with PyMuPDF's layout analysis (`pymupdf4llm`).
- Omits images and repeated page headers/footers by default to reduce noise.
- Puts note numbers, hyphens and split words right that the PDF garbles.
- Repairs characters that the PDF's fonts fail to identify, such as `e�forts`,
  `speci��c` or `Stra�e`, or identify wrongly, such as `signi!cant`.
- Reads scanned pages with RapidOCR, which runs locally.
- Saves the `.md` file next to the PDF, or in a folder of your choice.
- Can split a book into one file per chapter, each with its own notes.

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

If the folder contains several PDFs, name the one to convert:

```bash
uv run pdf-to-markdown "books to convert/Some Book.pdf"
```

The Markdown file appears next to the PDF, with the same name. If a file with that
name already exists, the new one gets a numbered suffix, such as `Paper 2.md`.

To put the file somewhere else, such as an Obsidian vault, name an existing folder:

```bash
uv run pdf-to-markdown --vault "/path/to/your/Obsidian Vault"
```

### One file per chapter

```bash
uv run pdf-to-markdown --split-chapters --author "Raap, C." --title "Wehrrecht"
```

This writes files such as `Raap, C. - Wehrrecht - Kapitel 01 - Amtshaftung.md` into a
folder named after the PDF. With `--vault`, that folder is created inside the folder
you name.

The chapters come from the PDF's bookmarks, which must name them like
`Kapitel 1 ...`, `Chapter 1 ...` or `1 ...`, also when they sit inside parts. If the
bookmark is just `Chapter 1`, the name comes from the entry below it. A PDF without
such bookmarks is split by its printed table of contents instead, if that numbers the
chapters and gives their pages. Each chapter must start on a new page. Everything that is not a numbered chapter is left
out: cover, preface, table of contents, part title pages, index. A list of sections
printed at the start of a chapter is left out as well. Chapter titles and the nesting
of headings follow the bookmarks. Headings that the bookmarks do not list are nested
below them by font size. Notes collected at the end of the book, under a bookmark such
as `Notes` or `Anmerkungen`, are added to the chapter they belong to. Without `--author` and `--title`, the PDF's own
metadata is used.

Unnumbered parts that you want too, such as an introduction or a glossary, can be
added by the start of their bookmark title. Their files get `00` instead of a chapter
number, so they sort first:

```bash
uv run pdf-to-markdown --split-chapters --include "Introduction" --include "Glossary"
```

## Options

```bash
uv run pdf-to-markdown --overwrite
uv run pdf-to-markdown --keep-page-headers
uv run pdf-to-markdown --force-ocr
uv run pdf-to-markdown --vault "/path/to/other/folder"
uv run pdf-to-markdown --split-chapters
```

- `--overwrite` replaces an existing Markdown file with the same name.
- `--keep-page-headers` keeps detected page headers and footers.
- `--force-ocr` runs OCR on every page and replaces text from earlier OCR. Use it
  for scans that came with a poor text layer. Native text is kept.
- `--vault` puts the Markdown file, or the chapter folder, in another existing
  folder instead.
- `--split-chapters` writes one file per chapter, as described above.
- `--include` adds an unnumbered part to `--split-chapters`, as described above.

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

Other PDFs name their glyphs correctly (`f_i`) but map them to the wrong text, so a
ligature comes out as punctuation: `signi!cant`, `di#cult`, `$ag`. Where a font's
map gives a glyph back its own code, the converter uses the glyph's name instead.

Some text is readable but in the wrong place or form. The converter corrects this
before the layout analysis writes the Markdown:

- Note numbers that are drawn after their line return to the word they belong to.
- A hyphen at the end of a line is only dropped if it is not part of the word. It stays
  in `Rechts- und Amtshilfe`, `al-Qaeda`, and in words that the document also hyphenates
  in the middle of a line.
- Spaces that the next letter is printed over are removed (`Ent wicklung`).
- Underlining is ignored. It mostly marks links, and Markdown has no equivalent.

Paragraphs that a page or column break splits are joined, and footnotes or captions in
between move behind them. Every footnote gets its own paragraph. A footnote or line of
text that layout analysis takes for a page footer is kept.

Text inside pictures is kept only where it is useful: boxes with whole sentences become
paragraphs, and the labels of a diagram become one line, `[Text in figure: ...]`. Labels
read by OCR and photo credits are left out.

A bullet symbol that comes out as a letter, as in `- r Text`, is removed.

PDF extraction is not perfect. Complex tables, mathematical notation, footnotes,
multi-column layouts, and malformed embedded fonts may still need manual cleanup.

## Licensing

This repository's own code is available under the MIT License. Dependencies are
licensed separately.

Important dependency note: `PyMuPDF`, which includes `pymupdf4llm` and the layout
analysis since version 2.0, is offered under AGPL and commercial licensing by
Artifex. Review the dependency licenses before using this in a proprietary or
commercial context.
