"""Text recognition with RapidOCR, which runs locally and needs no system packages."""

from __future__ import annotations

import contextlib
import io
import logging
from functools import cache

import numpy as np
import pymupdf


@cache
def _engine():
    from rapidocr import RapidOCR  # slow to import, and most PDFs never need it

    engine = RapidOCR()
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    return engine


def read_text(pixmap: pymupdf.Pixmap) -> str:
    """Recognise the text in an RGB pixmap."""
    image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, 3
    )
    return " ".join(_engine()(image).txts or ())


def ocr_page(page: pymupdf.Page, **options) -> None:
    """Add recognised text to a page. An `ocr_function` for `to_markdown`.

    Named explicitly because PyMuPDF otherwise lets Tesseract do the reading if it is
    installed, which is much less accurate without the matching language pack.
    """
    with contextlib.redirect_stdout(io.StringIO()):  # it announces its backend
        from pymupdf4llm.ocr import rapidocr_api

    rapidocr_api.exec_ocr(page, **options)
