# PDF to Markdown

Convert the single PDF in a folder into compact Markdown, saved right next to it.

This is a small command-line tool for turning scientific papers, research
reports, and think-tank PDFs into Markdown that is easier to read, search, and
paste into LLM context windows.

## What It Does

- Finds the only `.pdf` file in the current folder.
- Converts it to Markdown with PyMuPDF's layout analysis (`pymupdf4llm`).
- Omits images and repeated page headers/footers by default to reduce noise.
- Can save the figures, tables and photos as image files and refer to them in the text.
- Puts note numbers, hyphens and split words right that the PDF garbles.
- Writes displayed equations as LaTeX, and marks indices and exponents in the text.
- Finds slashes that are only drawn as shapes, so that `100 km/hour` stays that way.
- Keeps program code in code blocks, with its lines and indentation.
- Separates the main text of heavily illustrated textbooks from the boxes, captions and
  maps around it.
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

Create a folder called `books` in this project folder and put your PDFs there. Git
ignores it, so nothing in it can end up in the repository. Then name the PDF to convert:

```bash
uv run pdf-to-markdown "books/Some Book.pdf"
```

Without a name, the only PDF in the current folder is converted.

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

### Figures

```bash
uv run pdf-to-markdown --images "books/Some Book.pdf"
```

This also saves the figures, tables and photos as PNG files, in a folder next to the
Markdown. In the text, a line such as this stands where the figure belongs:

```markdown
![Figure 1.3](some-book-5553-images/some-book-5553-p008-figure-1-3.png)
```

The name contains the page of the PDF and the number that the caption gives the figure.
The caption may stand above or below the figure, or beside it in the margin.
The caption itself is only in the text, not in the image, so it cannot give away the
answer on a flashcard. The four characters after the title are derived from the PDF, which
keeps the names of two books apart. Works with `--split-chapters` as well.

In a scan, the whole page is one image, and layout analysis cannot tell where a figure
ends. A scanned page with a figure is therefore saved as a whole, to be cropped by hand. A
PDF made from an EPUB gives much better results.

### Books with boxes beside the text

Some textbooks surround their text with biographies, sources, definitions, photos and
maps, which can fill whole pages in the middle of a sentence. If such a book sets the
main text and the text around it in two different typefaces, the converter notices and
arranges the pages by itself. No option is needed:

```markdown
The main text runs on without interruption, also across pages full of boxes.

> **Theobald von Bethmann Hollweg (1856-1921)**
>
> Each box follows as a block quote behind the paragraph that it interrupts.

[035 Numbered captions stand in brackets.]
```

A term that a box explains is bold there. Running heads, page numbers and unreadable
labels of maps are left out. Timelines and lists of figures become tables, but those that
are part of a drawing, such as an organisation chart, are not included.

### Flashcards with images

A text file for Anki can use the images by name, in any field:

```
What does the game tree look like?<br>{{c1::<img src="some-book-5553-p008-figure-1-3.png">}}
```

The images themselves have to be in Anki's media folder. This copies those that the cards
use, and only those:

```bash
uv run copy-card-images "books/Some Book cards.txt"
```

It looks for them in the folder of the text file and the folders inside it, and finds the
Anki profile on its own. If an image is missing, nothing is copied. Then import the text
file in Anki as usual.

### Equations

A displayed equation becomes LaTeX, with its number if it has one:

```markdown
$$p_{\text{B}} < \frac{(a_{\text{DC}} - a_{\text{SQ}})}{(a_{\text{DC}} - a_{\text{DD}})} = a_{\text{m}}. \tag{1.4}$$
```

Nothing is guessed here. The PDF says which characters there are, how large they are and
where they stand, and the structure follows from that. If something remains unclear, such
as a matrix, or a symbol that does not look like what the PDF says it is, there is no
LaTeX. With `--images`, such an equation is saved as an image, and
the text refers to it with `![Equation (1.4)](...)`. Without `--images`, the text only
says where it is: `[Equation on page 3 of the PDF, roughly: ...]`.

The text of a scan comes from OCR, which is not reliable enough for equations. With
`--images`, a scanned page with an equation is saved as a whole.

Indices in the running text are written as `_a_<sub>DD</sub>`.

## Options

```bash
uv run pdf-to-markdown --overwrite
uv run pdf-to-markdown --keep-page-headers
uv run pdf-to-markdown --force-ocr
uv run pdf-to-markdown --vault "/path/to/other/folder"
uv run pdf-to-markdown --split-chapters
uv run pdf-to-markdown --images
```

- `--overwrite` replaces an existing Markdown file with the same name.
- `--keep-page-headers` keeps detected page headers and footers.
- `--force-ocr` runs OCR on every page and replaces text from earlier OCR. Use it
  for scans that came with a poor text layer. Native text is kept.
- `--vault` puts the Markdown file, or the chapter folder, in another existing
  folder instead.
- `--split-chapters` writes one file per chapter, as described above.
- `--include` adds an unnumbered part to `--split-chapters`, as described above.
- `--images` saves the figures, tables and photos, as described above.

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

This also works for scans of such books that carry the invisible text of an earlier OCR.
OCR only guesses typefaces and knows no colors, so the converter takes those, the box
icons, the coloured areas and the exact height of each line from the page images. It
drops what OCR read in pictures, corrects frequent slips such as `Osterreich` by the
other words of the book, and reads overlooked dates in timelines again. What the earlier
OCR misread beyond that stays wrong, so check numbers and names before relying on them.

If the same letter follows a ligature, as in `Gleichheit` or `Schifffahrt`, MuPDF can
take it for a double print and drop it. The converter puts it back. Some files also print
a space on top of each ligature, which would give `schritt weise` or `Offi ziere`. That
space is removed.

Names in small capitals, such as those of ships, can be unreadable altogether. OCR then
reads them as well, and they come out in ordinary letters: `Gorch Fock`.

A few fonts for mathematics even name their glyphs wrongly, so that `2.5 • 10` comes out
as `2.5 i 10`. A letter that is drawn as a filled circle is therefore read as `•`.

Some text is readable but in the wrong place or form. The converter corrects this
before the layout analysis writes the Markdown:

- Note numbers that are drawn after their line return to the word they belong to.
- A hyphen at the end of a line is only dropped if it is not part of the word. It stays
  in `Rechts- und Amtshilfe`, `al-Qaeda`, and in words that the document also hyphenates
  in the middle of a line.
- Spaces that the next letter is printed over are removed (`Ent wicklung`).
- Underlining and highlighting are ignored. They mostly mark links and headings, and
  Markdown has no equivalent.
- A slash that is drawn as a shape between two letters is written as `/`.
- Letters, indices and operators that the PDF stores apart from their line return to
  their place, as in `for all x, y, and z`.

Paragraphs that a page or column break splits are joined, and footnotes or captions in
between move behind them. Every footnote gets its own paragraph. A footnote or line of
text that layout analysis takes for a page footer is kept.

Text inside pictures is kept only where it is useful: boxes with whole sentences become
paragraphs, and the labels of a diagram become one line, `[Text in figure: ...]`. Labels
read by OCR and photo credits are left out.

Markdown counts a list on from its first number, so the points 1, 2 and 8 of a shortened
source would be shown as 1, 2 and 3, and the endnotes after a gap would all be wrong. Such
numbers are written as `8\.`, which looks the same but is left alone. A note that starts
with `*` is protected in the same way.

Small arrows that point to an explanation elsewhere in the book are removed. Dots that
lead to a page number are left out in tables, and written as `…` in the lists of contents
of books with boxes.

A bullet symbol that comes out as a letter, as in `- r Text`, is removed.

PDF extraction is not perfect. Complex tables, mathematical notation, footnotes,
multi-column layouts, and malformed embedded fonts may still need manual cleanup.
Mathematics in the running text can lose accents and spaces.

If a single page trips up the arranging of boxes, the conversion goes on. That page is then
read like one of an ordinary book, and a warning names its number.

## Tests

```bash
uv run pytest
```

This checks single rules, converts books that the tests draw themselves (a textbook with
boxes, a scan of it and a novel) and makes sure that a new version of PyMuPDF still has the
internal parts the converter replaces.

It also compares pages of real books with what the converter made of them before. These are
under copyright, so they are not in the repository: git ignores `tests/books`, and without
them this part is skipped. To add pages of your own:

```bash
uv run python tests/add_book.py some-book "books/Some Book.pdf" 5 17-19 140
```

If a change to the code makes a difference, the test shows it. When it is an improvement,
store the new result:

```bash
uv run pytest --accept
```

## Licensing

This repository's own code is available under the MIT License. Dependencies are
licensed separately.

Important dependency note: `PyMuPDF`, which includes `pymupdf4llm` and the layout
analysis since version 2.0, is offered under AGPL and commercial licensing by
Artifex. Review the dependency licenses before using this in a proprietary or
commercial context.
