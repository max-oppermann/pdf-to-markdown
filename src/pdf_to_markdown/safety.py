"""Let a single odd page not stop the conversion of a whole book."""

from __future__ import annotations

import sys


def warn_about_page(number: int, error: Exception) -> None:
    """Say that a page is only read like those of an ordinary book."""
    print(
        f"Warning: Page {number + 1} could not be arranged like the others "
        f"({type(error).__name__}: {error}). Its text is there, but boxes and captions "
        "can stand in the wrong place.",
        file=sys.stderr,
    )
