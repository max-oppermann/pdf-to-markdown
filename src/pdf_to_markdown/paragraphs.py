"""Clean up the paragraphs that layout analysis produces."""

from __future__ import annotations

import re
from collections import Counter
from itertools import islice

from .equations import is_equation
from .figures import LABEL, is_image
from .text_layer import WORD, finish_hyphens, resolve_hyphen

FOOTNOTE_MARK = re.compile(r"<sup>.*?</sup>")
PICTURE_TEXT = re.compile(
    r"<!-- Start of picture text -->\n(.*?)<!-- End of picture text -->\n?", re.DOTALL
)
NOT_PROSE = ("#", "|", "```", "<!--", ">", "![", "$$", "[Equation")
CAPTION_LENGTH = 60
MAX_BLOCKS_BETWEEN = 4


def tidy_picture_text(markdown: str, *, ocr: bool) -> str:
    """Keep the text of a picture only if it is worth reading.

    Text that is set in a box is kept as a paragraph. The labels of a diagram are kept
    as one line, unless they come from OCR, which garbles them. Photo credits go.
    """

    def tidy(match: re.Match[str]) -> str:
        lines = [" ".join(line.split()) for line in match[1].split("<br>")]
        lines = [line for line in lines if sum(map(str.isalpha, line)) >= 4]
        words = sum(len(line.split()) for line in lines)
        if not lines:
            return ""
        if words >= 8 and words / len(lines) >= 2.5 and lines[-1].endswith("."):
            text = "\n".join(lines)
            return re.sub(r"(?<=[^\W\d])-\n(?=[a-zäöüß])", "", text).replace("\n", " ")
        if ocr or len(lines) < 4:
            return ""
        return f"[Text in figure: {' / '.join(lines)}]\n"

    return PICTURE_TEXT.sub(tidy, markdown)


def is_caption(block: str) -> bool:
    """Whether a paragraph starts with a label in bold, as in "**Figure 1.3** Title"."""
    return block.startswith("**") and bool(LABEL.match(block.lstrip("*")))


def is_unfinished(block: str) -> bool:
    """A paragraph or list item that stops in the middle of a sentence."""
    if is_caption(block):  # which often has no period
        return False
    if block.startswith(NOT_PROSE) or block.startswith("[Text in figure"):
        return False
    text = FOOTNOTE_MARK.sub("", block).rstrip("*_ ")
    if text.endswith("-"):
        return True
    return len(text) >= CAPTION_LENGTH and bool(re.search(r"[\w,)–—]$", text))


def is_continuation(block: str) -> bool:
    text = block.lstrip("*_\"“„‚‘'(")
    return text[:1].islower() and not re.match(r"(\w{1,3}[.)]|https?:|www\.)", text)


def join_split_paragraphs(markdown: str) -> str:
    """Join paragraphs that a page or column break split in two.

    Footnotes and captions that stand between the two parts move behind them.
    """
    words = Counter(word.lower() for word in WORD.findall(markdown))
    blocks = [block for block in markdown.split("\n\n") if block.strip()]
    index = 0
    while index < len(blocks):
        block = blocks[index].strip()
        if not is_unfinished(block):
            index += 1
            continue
        text_blocks = (
            number
            for number in range(index + 1, len(blocks))
            if not is_image(blocks[number])
        )
        for later in islice(text_blocks, MAX_BLOCKS_BETWEEN + 1):
            between = blocks[later].strip()
            # What follows an equation continues the text before it, but stays there.
            if between.startswith("#") or is_equation(between):
                later = None
                break
            if not between.startswith((*NOT_PROSE, "- ")) and is_continuation(between):
                break
            if is_unfinished(between):
                later = None
                break
        else:
            later = None
        if later is None:
            index += 1
            continue
        text = blocks.pop(later).strip()
        if block.endswith("-"):
            block = resolve_hyphen(block, text, words)
        if block.endswith("-"):
            joined = block[:-1] + text
        else:
            joined = f"{block} {text}"
        # The joined paragraph may itself continue on the next page.
        blocks[index] = finish_hyphens(joined)
    return "\n\n".join(blocks) + "\n"
