"""Compare what the converter makes of real pages with what it made of them before.

The books are under copyright, so both stay on this computer; see add_book.py. Without
them, there is nothing to compare. A difference is not necessarily a mistake: read it, and
if it is an improvement, store it with "uv run pytest --accept".
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

import pytest

from pdf_to_markdown import cli

BOOKS = Path(__file__).parent / "books"
MAX_LINES = 60  # of a difference to show
MAX_LETTERS = 300  # of a line


def convert(pdf: Path, folder: Path, capsys: pytest.CaptureFixture) -> str:
    """The Markdown from the real command, with its warnings at the end."""
    cli.run([str(pdf), "--vault", str(folder), "--no-progress"])
    markdown = (folder / f"{pdf.stem}.md").read_text(encoding="utf-8")
    markdown = re.sub(r"\A---\n.*?\n---\n+", "", markdown, flags=re.DOTALL)
    warnings = re.findall(r"^Warning: .*$", capsys.readouterr().err, re.MULTILINE)
    return "\n".join([markdown, *warnings])


def shorten(line: str) -> str:
    if len(line) <= MAX_LETTERS:
        return line
    return f"{line[: MAX_LETTERS // 2]} […] {line[-MAX_LETTERS // 2 :]}"


@pytest.mark.parametrize("pdf", sorted(BOOKS.glob("*.pdf")), ids=lambda pdf: pdf.stem)
def test_book_is_unchanged(
    pdf: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    request: pytest.FixtureRequest,
) -> None:
    markdown = convert(pdf, tmp_path, capsys)
    stored = pdf.with_suffix(".md")
    if request.config.getoption("--accept"):
        stored.write_text(markdown, encoding="utf-8")
        return
    if not stored.exists():
        pytest.fail(f'{pdf.stem} is new. Store its result with "--accept".')
    before = stored.read_text(encoding="utf-8")
    if markdown == before:
        return
    changes = [
        shorten(line)
        for line in difflib.unified_diff(
            before.split("\n"), markdown.split("\n"), "before", "now", "", "", 0, ""
        )
    ]
    shown = "\n".join(changes[:MAX_LINES])
    more = len(changes) - MAX_LINES
    rest = f"\n… and {more} more lines" if more > 0 else ""
    pytest.fail(f"{pdf.stem} has changed:\n{shown}{rest}", pytrace=False)
