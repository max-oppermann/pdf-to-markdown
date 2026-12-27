"""Take pages of a book into the comparison: add_book.py NAME BOOK.pdf 5 17-19 140

The excerpt stays on this computer, as git ignores tests/books. Choose pages that were
difficult, and enough ordinary ones: the converter finds out from the whole file which
typeface the main text has, what the running heads are, and so on. Afterwards,
"uv run pytest --accept" stores what the converter makes of the excerpt.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pymupdf

BOOKS = Path(__file__).parent / "books"


def page_numbers(ranges: list[str]) -> list[int]:
    numbers: set[int] = set()
    for item in ranges:
        first, _, last = item.partition("-")
        numbers |= set(range(int(first), int(last or first) + 1))
    return sorted(numbers)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Short name of the excerpt")
    parser.add_argument("pdf", type=Path)
    parser.add_argument("pages", nargs="+", help="Numbers from 1, or ranges: 17-19")
    args = parser.parse_args()
    BOOKS.mkdir(exist_ok=True)
    target = BOOKS / f"{args.name}.pdf"
    with pymupdf.open(args.pdf) as document:
        wanted = page_numbers(args.pages)
        document.select([number - 1 for number in wanted])
        document.save(target, garbage=3)
    size = target.stat().st_size / 1e6
    print(f"{target}: {len(wanted)} pages, {size:.0f} MB")


if __name__ == "__main__":
    main()
