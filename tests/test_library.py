"""The parts of PyMuPDF that the converter replaces must still be there.

They are internal, so a new version can rename them without notice. This test names the
missing part, where a conversion would only fail with a long traceback.
"""

from __future__ import annotations

import pymupdf
import pytest
from pymupdf4llm.helpers import document_layout


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (document_layout, "make_ocr_decision"),  # cli.py
        (document_layout, "get_layout_locked"),  # sidebars.py
        (document_layout, "get_raw_lines"),
        (document_layout.utils, "find_reading_order"),
        (pymupdf.Page, "get_textpage"),  # image_data.py
        (pymupdf.TextPage, "_textpage_dict"),
        (pymupdf.TextPage, "extractDICT"),  # text_layer.py and scans.py
        (pymupdf.TextPage, "extractRAWDICT"),
    ],
)
def test_replaced_part_exists(owner: object, name: str) -> None:
    assert callable(getattr(owner, name, None)), f"{name} is gone from {owner}"
