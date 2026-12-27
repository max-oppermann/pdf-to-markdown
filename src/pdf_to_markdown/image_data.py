"""Keep PyMuPDF from copying the image files of a page along with its text.

pymupdf4llm asks for the text of each page several times, and always for the images as
well. PyMuPDF then converts every image on the page each time. In a book full of photos
in print quality, that takes several times as long as everything else together, although
only the places of the images are ever used, and one image where OCR is considered.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from unittest import mock

import pymupdf

IMAGE_BLOCK = pymupdf.mupdf.FZ_STEXT_BLOCK_IMAGE


class ImageBlock(dict):
    """A block that says where an image is. Its data is only read when asked for."""

    def __init__(self, textpage: pymupdf.TextPage, index: int, bbox: tuple) -> None:
        super().__init__(number=index, type=IMAGE_BLOCK, bbox=bbox)
        self.textpage = textpage

    def __missing__(self, key: str):
        self.update(read_everything(self.textpage, raw=False)["blocks"][self["number"]])
        return self[key]


get_textpage = pymupdf.Page.get_textpage
read_everything = pymupdf.TextPage._textpage_dict


def _get_textpage(page: pymupdf.Page, clip=None, flags=0, **options):
    textpage = get_textpage(page, clip=clip, flags=flags, **options)
    if flags & pymupdf.TEXT_PRESERVE_IMAGES:
        textpage.text_only = get_textpage(
            page, clip=clip, flags=flags & ~pymupdf.TEXT_PRESERVE_IMAGES, **options
        )
    return textpage


def _read_blocks(textpage: pymupdf.TextPage, raw: bool = False) -> dict:
    text_only = getattr(textpage, "text_only", None)
    if text_only is None:
        return read_everything(textpage, raw=raw)
    content = read_everything(text_only, raw=raw)
    others = content["blocks"]
    found = []
    for block in textpage.this:  # its iterator does not work in a comprehension
        found.append(block.m_internal)
    images = sum(inner.type == IMAGE_BLOCK for inner in found)
    if len(others) + images != len(found):  # the images divide the text differently
        return read_everything(textpage, raw=raw)
    position = 0
    blocks = []
    for index, inner in enumerate(found):
        if inner.type == IMAGE_BLOCK:
            box = inner.bbox
            blocks.append(ImageBlock(textpage, index, (box.x0, box.y0, box.x1, box.y1)))
        else:
            blocks.append(others[position] | {"number": index})
            position += 1
    content["blocks"] = blocks
    return content


@contextlib.contextmanager
def images_left_out() -> Iterator[None]:
    """While this context is active, extracted text comes without image data."""
    with (
        mock.patch.object(pymupdf.Page, "get_textpage", _get_textpage),
        mock.patch.object(pymupdf.TextPage, "_textpage_dict", _read_blocks),
    ):
        yield
