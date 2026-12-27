"""Convert artificial books whose text is known, with the real command."""

from __future__ import annotations

import re
from pathlib import Path

import artificial
import pytest

from pdf_to_markdown import cli, scans, sidebars


def convert(pdf: Path) -> str:
    cli.run([str(pdf), "--no-progress", "--overwrite"])
    markdown = pdf.with_suffix(".md").read_text(encoding="utf-8")
    return re.sub(r"\A---\n.*?\n---\n+", "", markdown, flags=re.DOTALL)


def plain(markdown: str) -> str:
    return " ".join(re.sub(r"[*_\\]", "", markdown).split())


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("books")


@pytest.fixture(scope="module")
def textbook(folder: Path) -> artificial.Book:
    return artificial.textbook(folder / "textbook.pdf")


def check_textbook(book: artificial.Book, markdown: str) -> None:
    blocks = [block for block in markdown.split("\n\n") if block.strip()]
    main = [plain(block) for block in blocks if block[0] not in ">[#|"]
    # The main text runs on across columns, pages and the boxes in between.
    assert main == book.paragraphs

    boxes = [block.split("\n>\n") for block in blocks if block.startswith(">")]
    assert [box[0] for box in boxes] == [f"> **{title}**" for title, _ in book.boxes]
    texts = [plain(box[1].removeprefix("> ")) for box in boxes]
    assert texts == [text for _, text in book.boxes]

    captions = [plain(block)[1:-1] for block in blocks if block.startswith("[")]
    assert captions == book.captions
    headings = [plain(block.lstrip("# ")) for block in blocks if block.startswith("#")]
    assert headings == book.headings
    assert "Das Zeitalter der Reformen" not in markdown  # the running head


def test_textbook(textbook: artificial.Book) -> None:
    check_textbook(textbook, convert(textbook.path))


def test_scan_of_textbook(textbook: artificial.Book, folder: Path) -> None:
    path = folder / "scan.pdf"
    artificial.scan(textbook.path, path)
    check_textbook(textbook, convert(path))


def test_one_failing_page_does_not_stop_the_others(
    textbook: artificial.Book,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    arrange = sidebars.Arranger.arrange

    def fail_once(self, page, blocks):
        if page.number == 3:
            raise ValueError("odd page")
        return arrange(self, page, blocks)

    monkeypatch.setattr(sidebars.Arranger, "arrange", fail_once)
    markdown = convert(textbook.path)
    assert "Warning: Page 4 could not be arranged" in capsys.readouterr().err
    for title, _ in textbook.boxes:
        assert title in markdown
    # Only paragraphs on the page itself, or running on to it, may differ.
    found = [paragraph in plain(markdown) for paragraph in textbook.paragraphs]
    assert found.count(False) <= 3


def test_failing_page_of_a_scan(
    textbook: artificial.Book,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    path = folder / "odd scan.pdf"
    artificial.scan(textbook.path, path)
    rebuild = scans.Scan.rebuild

    def fail_once(self, page, blocks):
        if page.number == 3:
            raise ValueError("odd page")
        rebuild(self, page, blocks)

    monkeypatch.setattr(scans.Scan, "rebuild", fail_once)
    markdown = convert(path)
    assert capsys.readouterr().err.count("Warning: Page 4 could not be arranged") == 1
    for title, _ in textbook.boxes:
        assert title in markdown


def test_novel(folder: Path) -> None:
    path = folder / "novel.pdf"
    paragraphs = artificial.novel(path)
    blocks = [plain(b) for b in convert(path).split("\n\n") if b.strip()]
    assert blocks == paragraphs
