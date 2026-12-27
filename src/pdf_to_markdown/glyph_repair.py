"""Repair characters that a PDF's fonts map to the wrong text, or to none.

Some PDFs draw a glyph correctly but do not say which letters it stands for, so
every extractor returns "e\N{REPLACEMENT CHARACTER}orts" for "efforts". Which
glyphs are affected differs from file to file, so instead of guessing we look:

1. Find the words that contain an unreadable glyph.
2. OCR the lines they are on. The readable letters of a word anchor the match, so
   only the gap is taken from OCR: e?orts + "efforts" -> "ff".
3. Let all occurrences of the same glyph in the same font vote.
4. Add the winner to the font's ToUnicode map. All later extraction (text,
   tables, words hyphenated across lines) then sees the right letters.

Names in small capitals can have several unreadable glyphs in a row. Each of them is one
letter then, and fonts usually store them in the order of the alphabet, which fills in
the ones that OCR misreads.

Readable text is never changed, and a glyph without a clear answer stays as it is.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from string import ascii_uppercase
from typing import NamedTuple

import pymupdf

from .glyph_shapes import is_disc
from .ocr import read_text

BAD_UNICODE = "\N{REPLACEMENT CHARACTER}"
OCR_DPI = 300
ENOUGH_VOTES = 7
MIN_VOTE_SHARE = 2 / 3
# A font with more letters than this is for text. In others, a letter can be a symbol.
MAX_LETTERS_OF_SYMBOL_FONT = 5
DISC_SAMPLES = 3
MIN_ALPHABET = 5  # small capitals that stand in the order of the alphabet
# A single glyph that stands for several letters is always a typographic ligature.
LIGATURES = {
    *("ff", "fi", "fl", "ffi", "ffl", "ft", "fft", "fb", "ffb", "fh", "ffh"),
    *("fj", "ffj", "fk", "ffk", "tt", "ti", "tti", "tf", "ttf", "ct", "st"),
    *("ch", "ck", "Th", "Qu"),
}
# Fonts that consist of pictures, such as arrows, so that no letters are missing.
PICTURE_FONT = re.compile(r"(web|wing)dings|dingbats")
BASE_FLAGS = pymupdf.TEXT_PRESERVE_LIGATURES | pymupdf.TEXT_PRESERVE_WHITESPACE
# With this flag, MuPDF returns the raw character code of an unmapped glyph.
CODE_FLAGS = BASE_FLAGS | pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE

# PyMuPDF raises either, depending on the call.
MALFORMED = (RuntimeError, pymupdf.mupdf.FzErrorBase)

# The names that TeX gives the symbols in its fonts for large characters. A size such as
# "Big" or "display" follows. No standard list of glyph names knows them.
LARGE_SYMBOLS = {
    "parenleft": "(", "parenright": ")", "bracketleft": "[", "bracketright": "]",
    "braceleft": "{", "braceright": "}", "angbracketleft": "⟨", "angbracketright": "⟩",
    "radical": "√", "summation": "∑", "product": "∏", "integral": "∫",
    "union": "⋃", "intersection": "⋂", "slash": "/",
}  # fmt: skip
LARGE_SYMBOL = re.compile(rf"({'|'.join(LARGE_SYMBOLS)})(?:[bB]igg?|text|display)")
# TeX's own font for large characters does not even name them in the PDF, but its codes
# are the same everywhere.
TEX_LARGE_FONT = re.compile(r"(cm|lm|mt|tx|px)ex(tension)?\d*(regular)?$")
TEX_LARGE_CODES = {
    **dict.fromkeys((0, 16, 18, 32), "("), **dict.fromkeys((1, 17, 19, 33), ")"),
    **dict.fromkeys((2, 20, 34, 104), "["), **dict.fromkeys((3, 21, 35, 105), "]"),
    **dict.fromkeys((8, 26, 40, 110), "{"), **dict.fromkeys((9, 27, 41, 111), "}"),
    **dict.fromkeys((10, 28, 42, 68), "⟨"), **dict.fromkeys((11, 29, 43, 69), "⟩"),
    **dict.fromkeys((80, 88), "∑"), **dict.fromkeys((81, 89), "∏"),
    **dict.fromkeys((82, 90), "∫"), **dict.fromkeys((83, 91), "⋃"),
    **dict.fromkeys((84, 92), "⋂"), **dict.fromkeys((112, 113, 114, 115), "√"),
}  # fmt: skip

Origin = tuple[float, float]


class GlyphKey(NamedTuple):
    font: str
    code: int


@dataclass
class Glyph:
    char: str
    key: GlyphKey | None  # set only if the glyph is unreadable


@dataclass
class Repair:
    document: pymupdf.Document
    glyphs: dict[GlyphKey, str]


def is_private_use(char: str) -> bool:
    return "\ue000" <= char <= "\uf8ff"


def is_unreadable(char: str) -> bool:
    return char == BAD_UNICODE or is_private_use(char)


def page_lines(page: pymupdf.Page, flags: int):
    """Yield (box, [(char, font, origin, width), ...]) for each line of text."""
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block.get("lines", []):
            yield (
                pymupdf.Rect(line["bbox"]),
                [
                    (
                        char["c"],
                        font_id(span["font"]),
                        (round(char["origin"][0], 2), round(char["origin"][1], 2)),
                        char["bbox"][2] - char["bbox"][0],
                    )
                    for span in line["spans"]
                    for char in span["chars"]
                ],
            )


def page_characters(page: pymupdf.Page) -> dict[Origin, str]:
    """The character at each position, as normal extraction sees it.

    MuPDF places the later letters of a ligature at the position of the glyph that
    follows, and lists them before it. So the last character is the actual glyph.
    """
    return {
        origin: char
        for _box, line in page_lines(page, BASE_FLAGS)
        for char, font, origin, _width in line
        if not PICTURE_FONT.search(font)
    }


# --- ToUnicode maps ---------------------------------------------------------------


def decode_utf16(hex_text: str) -> str:
    return bytes.fromhex(hex_text).decode("utf-16-be", errors="replace")


def parse_to_unicode(stream: bytes) -> dict[int, str]:
    text = stream.decode("latin-1")
    mapping: dict[int, str] = {}
    for section in re.findall(r"beginbfchar(.*?)endbfchar", text, re.DOTALL):
        for code, target in re.findall(
            r"<([0-9A-Fa-f]+)>\s*<((?:[0-9A-Fa-f]{4})+)>", section
        ):
            mapping[int(code, 16)] = decode_utf16(target)
    for section in re.findall(r"beginbfrange(.*?)endbfrange", text, re.DOTALL):
        for low, high, target, targets in re.findall(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*"
            r"(?:<((?:[0-9A-Fa-f]{4})+)>|\[(.*?)\])",
            section,
            re.DOTALL,
        ):
            codes = range(int(low, 16), min(int(high, 16), 0xFFFF) + 1)
            if target:
                first = decode_utf16(target)
                for offset, code in enumerate(codes):
                    last = ord(first[-1]) + offset
                    if last <= 0x10FFFF:
                        mapping[code] = first[:-1] + chr(last)
            else:
                items = re.findall(r"<((?:[0-9A-Fa-f]{4})+)>", targets)
                mapping.update(zip(codes, map(decode_utf16, items)))
    return mapping


@dataclass
class Font:
    xref: int
    code_digits: int  # hex digits of one character code
    stream: bytes | None
    mapping: dict[int, str]


def font_id(name: str) -> str:
    """Font resources and extracted text can spell the same name differently."""
    return re.sub(r"[^a-z0-9+]", "", name.lower())


def load_fonts(document: pymupdf.Document) -> dict[str, list[Font]]:
    """All fonts whose character codes we can address, by name."""
    fonts: dict[str, list[Font]] = defaultdict(list)
    seen: set[int] = set()
    for page in document:
        for xref, _ext, kind, name, _ref, encoding, *_ in page.get_fonts(full=True):
            if xref in seen or kind == "Type3":
                continue
            seen.add(xref)
            composite = kind == "Type0"
            if composite and not encoding.startswith("Identity"):
                continue  # codes and glyph numbers differ
            key_type, value = document.xref_get_key(xref, "ToUnicode")
            stream = (
                document.xref_stream(int(value.split()[0]))
                if key_type == "xref"
                else None
            )
            fonts[font_id(name)].append(
                Font(
                    xref,
                    4 if composite else 2,
                    stream,
                    parse_to_unicode(stream) if stream else {},
                )
            )
    return fonts


def find_fonts(fonts: dict[str, list[Font]], name: str) -> list[Font]:
    if name in fonts:
        return fonts[name]
    # One of the names may carry a style suffix, such as "Regular".
    return [
        font
        for other, same_named in fonts.items()
        if other.startswith(name) or name.startswith(other)
        for font in same_named
    ]


def add_mappings(
    document: pymupdf.Document, font: Font, repairs: dict[int, str]
) -> None:
    digits = font.code_digits
    targets = {
        code: text.encode("utf-16-be").hex().upper().encode()
        for code, text in repairs.items()
    }
    entries = b"\n".join(
        f"<{code:0{digits}X}> <".encode() + target + b">"
        for code, target in targets.items()
    )
    section = f"{len(targets)} beginbfchar\n".encode() + entries + b"\nendbfchar\n"
    if font.stream and b"endcmap" in font.stream:
        # Correct existing entries, then append all: a code may have had no entry.
        def correct_entry(match: re.Match[bytes]) -> bytes:
            target = targets.get(int(match[2], 16))
            return match[0] if target is None else match[1] + target + b">"

        stream = re.sub(
            rb"beginbfchar.*?endbfchar",
            lambda bfchar: re.sub(
                rb"(<([0-9A-Fa-f]+)>\s*<)[0-9A-Fa-f]+>", correct_entry, bfchar[0]
            ),
            font.stream,
            flags=re.DOTALL,
        )
        head, tail = stream.rsplit(b"endcmap", 1)
        stream = head + b"\n" + section + b"endcmap" + tail
    else:
        stream = (
            b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            b"/CMapName /Repaired def\n/CMapType 2 def\n1 begincodespacerange\n"
            + f"<{'0' * digits}> <{'F' * digits}>\n".encode()
            + b"endcodespacerange\n"
            + section
            + b"endcmap\nend\nend"
        )
    # Always a new stream: fonts may share one ToUnicode map.
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(xref, stream)
    document.xref_set_key(font.xref, "ToUnicode", f"{xref} 0 R")


# --- Finding and reading unreadable glyphs ----------------------------------------


def private_use_code(fonts: list[Font], char: str) -> int | None:
    codes = {
        code
        for font in fonts
        for code, text in font.mapping.items()
        if text.startswith(char)
    }
    return codes.pop() if len(codes) == 1 else None


def line_words(
    line: list[tuple[str, str, Origin, float]],
    normal: dict[Origin, str],
    fonts: dict[str, list[Font]],
) -> list[list[Glyph]]:
    """Split a line into words, with unreadable glyphs identified by font and code."""
    words: list[list[Glyph]] = [[]]
    after_unreadable = False
    for index, (char, font, origin, width) in enumerate(line):
        if PICTURE_FONT.search(font):
            words.append([])
            after_unreadable = False
            continue
        shares_position = index + 1 < len(line) and line[index + 1][2] == origin
        if after_unreadable and (shares_position or width == 0):
            continue  # the rest of a glyph that is mapped to several characters
        key = None
        if normal.get(origin) == BAD_UNICODE:
            # An unmappable code comes back as U+FFFD here as well.
            key = GlyphKey(font, ord(char) if char != BAD_UNICODE else -1)
        elif is_private_use(char):
            code = private_use_code(find_fonts(fonts, font), char)
            key = GlyphKey(font, -1 if code is None else code)
        after_unreadable = key is not None
        if key is None and char.isspace():
            words.append([])
        else:
            words[-1].append(Glyph(char, key))
    return [word for word in words if any(glyph.key for glyph in word)]


def render_upright(page: pymupdf.Page, clip: pymupdf.Rect) -> pymupdf.Pixmap:
    """Render an area in the coordinates of extracted text, which ignore rotation."""
    rotation = page.rotation
    page.set_rotation(0)
    try:
        return page.get_pixmap(clip=clip, dpi=OCR_DPI, alpha=False)
    finally:
        page.set_rotation(rotation)


def word_pattern(word: list[Glyph]) -> tuple[re.Pattern[str], list[GlyphKey]] | None:
    """A pattern that finds the word in OCR text and captures its gaps.

    Several gaps in a row are only clear if each stands for a single letter. That is so
    in the small capitals of a name, where all of them look like capitals.
    """

    def is_edge(glyph: Glyph) -> bool:
        return glyph.key is None and not glyph.char.isalnum()

    while word and is_edge(word[0]):
        word = word[1:]
    while word and is_edge(word[-1]):
        word = word[:-1]
    in_a_row = has_small_capitals(word)
    if len(word) < (4 if in_a_row else 2) or (
        sum(glyph.key is None and glyph.char.isalnum() for glyph in word)
        < (1 if in_a_row else 2)
    ):
        return None  # too little context, for example a bullet
    gap = r"([^\W\d_])" if in_a_row else r"(\S{1,3}?)"
    pattern = "".join(gap if glyph.key else re.escape(glyph.char) for glyph in word)
    keys = [glyph.key for glyph in word if glyph.key]
    return re.compile(rf"(?<!\w){pattern}(?!\w)"), keys


def has_small_capitals(word: list[Glyph]) -> bool:
    """Whether several unreadable glyphs stand in a row, which ligatures do not."""
    return any(a.key and b.key for a, b in zip(word, word[1:]))


def learn_glyphs(
    document: pymupdf.Document,
    fonts: dict[str, list[Font]],
) -> dict[GlyphKey, str]:
    votes: dict[GlyphKey, Counter[str]] = defaultdict(Counter)
    small: dict[GlyphKey, Counter[str]] = defaultdict(Counter)  # small capitals
    readable: dict[str, set[str]] = defaultdict(set)
    for page in document:
        normal = page_characters(page)
        if not any(map(is_unreadable, normal.values())):
            continue
        for box, line in page_lines(page, CODE_FLAGS):
            for char, font, origin, _width in line:
                if not is_unreadable(normal.get(origin, BAD_UNICODE)):
                    readable[font].add(char)
            patterns = []
            for word in line_words(line, normal, fonts):
                counts = small if has_small_capitals(word) else votes
                found = word_pattern(word)
                if found and any(
                    key.code >= 0 and counts[key].total() < ENOUGH_VOTES
                    for key in found[1]
                ):
                    patterns.append((*found, counts))
            if not patterns:
                continue
            # Margins keep edge letters intact without reaching the next line.
            clip = box + (-4, -1, 4, 1)
            text = expand_ligatures(read_text(render_upright(page, clip)))
            for pattern, keys, counts in patterns:
                answers = {match.groups() for match in pattern.finditer(text)}
                if len(answers) == 1:
                    answer_parts = answers.pop()
                    if counts is small:
                        # OCR takes some of them for lower case letters.
                        capitals = sum(map(str.isupper, answer_parts))
                        if capitals < 0.5 * len(answer_parts):
                            continue
                        answer_parts = [part.upper() for part in answer_parts]
                    for key, answer in zip(keys, answer_parts):
                        counts[key][answer] += 1

    learned = {
        key: answer
        for key, counter in votes.items()
        if (answer := elect(counter, readable[key.font])) is not None
    }
    return share_glyphs({**elect_small_capitals(small, readable), **learned})


def share_glyphs(learned: dict[GlyphKey, str]) -> dict[GlyphKey, str]:
    """Let the subsets of a font learn from each other, if they use the same codes."""
    subsets: dict[str, dict[str, dict[int, str]]] = defaultdict(dict)
    for (font, code), text in learned.items():
        _, _, name = font.rpartition("+")
        subsets[name].setdefault(font, {})[code] = text
    result = dict(learned)
    for fonts in subsets.values():
        for font, own in fonts.items():
            for other in fonts.values():
                shared = own.keys() & other.keys()
                if len(shared) >= 2 and all(own[c] == other[c] for c in shared):
                    for code in other.keys() - own.keys():
                        result.setdefault(GlyphKey(font, code), other[code])
    return result


def elect_small_capitals(
    votes: dict[GlyphKey, Counter[str]], readable: dict[str, set[str]]
) -> dict[GlyphKey, str]:
    """The lower case letters behind small capitals, as text usually has them.

    They look like the capitals of the font, but are glyphs of their own.
    """
    answers: dict[str, dict[GlyphKey, str]] = defaultdict(dict)
    for key, counter in votes.items():
        if not counter:
            continue
        answer, count = counter.most_common(1)[0]
        if key.code >= 0 and count / counter.total() >= MIN_VOTE_SHARE:
            answers[key.font][key] = answer
    result = {}
    for font, found in answers.items():
        doubles = sum(answer in readable[font] for answer in found.values())
        if doubles < 0.5 * len(found):
            continue  # just capitals that are unreadable
        # Fonts usually store them from A to Z, which gives those that OCR misread.
        shifts = Counter(key.code - ord(answer) for key, answer in found.items())
        shift, fitting = shifts.most_common(1)[0]
        if fitting >= MIN_ALPHABET and fitting > 0.7 * len(found):
            for letter in ascii_uppercase:
                key = GlyphKey(font, ord(letter) + shift)
                found.pop(key, None)
                result[key] = letter.lower()
        for key, answer in found.items():
            rivals = [k for k, other in found.items() if other == answer]
            if answer.lower() not in {v for k, v in result.items() if k.font == font}:
                if key == max(rivals, key=lambda k: votes[k][answer]):
                    result[key] = answer.lower()
    return result


def elect(votes: Counter[str], readable: set[str]) -> str | None:
    """The clear majority answer, if it is plausible for this font."""
    if not votes:
        return None
    answer, count = votes.most_common(1)[0]
    if count / votes.total() < MIN_VOTE_SHARE:
        return None
    if len(answer) > 1:
        return answer if answer in LIGATURES else None
    # A font has one glyph per letter. If it already has a readable "a", then an
    # unreadable "a" is more likely an "ä" that OCR misread.
    return None if answer in readable else answer


def expand_ligatures(text: str) -> str:
    """Turn single-character ligatures such as U+FB01 into plain letters."""
    return re.sub(
        "[\ufb00-\ufb06]", lambda match: unicodedata.normalize("NFKC", match[0]), text
    )


def reopen(document: pymupdf.Document) -> pymupdf.Document:
    """An independent in-memory copy, even if some objects in the file are malformed."""
    try:
        return pymupdf.open("pdf", document.tobytes())
    except MALFORMED:
        # MuPDF can read such files but not save them. Reading ignores the malformed
        # objects, so the copy can do without them.
        data = document.stream or Path(document.name).read_bytes()
    with pymupdf.open("pdf", data) as source:
        for xref in range(1, source.xref_length()):
            try:
                source.xref_object(xref)
            except MALFORMED:
                source.update_object(xref, "null")
        return pymupdf.open("pdf", source.tobytes())


def count_unreadable(pages: list[dict[Origin, str]]) -> int:
    return sum(is_unreadable(char) for page in pages for char in page.values())


# --- Glyph names that contradict the ToUnicode map --------------------------------


def glyph_name_text(name: str) -> str | None:
    """The text of a glyph name such as "f_i", "b.sc" or "uni2212", if it has one."""
    if large := LARGE_SYMBOL.fullmatch(name):
        return LARGE_SYMBOLS[large[1]]
    text = ""
    for part in name.split(".")[0].split("_"):
        if found := re.fullmatch(r"uni((?:[0-9A-F]{4})+)|u([0-9A-F]{4,6})", part):
            if found[1]:
                text += decode_utf16(found[1])
            elif int(found[2], 16) <= 0x10FFFF:
                text += chr(int(found[2], 16))
            else:
                return None
        elif code := pymupdf.mupdf.fz_unicode_from_glyph_name_strict(part):
            text += chr(code)
        else:
            return None
    return text or None


def differences(document: pymupdf.Document, xref: int) -> dict[int, str]:
    """The glyph names that a simple font's encoding assigns to its codes."""
    kind, value = document.xref_get_key(xref, "Encoding/Differences")
    names: dict[int, str] = {}
    if kind != "array":
        return names
    code = 0
    for token in re.findall(r"/[^\s/\[\]]+|\d+", value):
        if token.startswith("/"):
            names[code] = token[1:]
            code += 1
        else:
            code = int(token)
    return names


def standard_encoding_repairs(document: pymupdf.Document, font: Font) -> dict[int, str]:
    """Codes that the map calls unknown or a soft hyphen, against the encoding.

    WinAnsiEncoding says which character each code draws, so the map must not turn
    a period into U+FFFD or a visible hyphen into an invisible one. In a font for small
    capitals, it must not turn some capitals into small letters, and others not.
    """
    if document.xref_get_key(font.xref, "Encoding") != ("name", "/WinAnsiEncoding"):
        return {}
    repairs = {}
    for code, text in font.mapping.items():
        if 0x20 < code < 0x7F and text in (BAD_UNICODE, "\N{SOFT HYPHEN}"):
            repairs[code] = chr(code)
    capitals = [chr(code) for code in font.mapping if 0x41 <= code <= 0x5A]
    if len({font.mapping[ord(c)].isupper() for c in capitals}) == 2 and all(
        font.mapping[ord(c)].upper() == c for c in capitals
    ):
        repairs |= {ord(c): c for c in capitals if font.mapping[ord(c)] != c}
    return repairs


def contradicted_maps(
    document: pymupdf.Document, fonts: dict[str, list[Font]]
) -> dict[int, dict[int, str]]:
    """Codes whose ToUnicode entry is wrong according to the font's encoding.

    Some PDF producers reuse one ToUnicode map for a font's extra subset, so the
    ligature "f_i" at code 33 comes out as "!". The glyph name is right. Returns the
    right text for each code, by the xref of the font.
    """
    found = {}
    for name, font in ((name, f) for name, same in fonts.items() for f in same):
        if font.code_digits != 2:
            continue
        repairs = standard_encoding_repairs(document, font)
        has_encoding = document.xref_get_key(font.xref, "Encoding")[0] != "null"
        if TEX_LARGE_FONT.search(name) and not has_encoding:
            repairs |= {
                code: text
                for code, text in TEX_LARGE_CODES.items()
                if code not in font.mapping
            }
        for code, glyph in differences(document, font.xref).items():
            text = glyph_name_text(glyph)
            known = font.mapping.get(code)
            # MuPDF takes only the "T" of a ligature "T_h" that the map leaves out.
            wrong = known == chr(code) or (known is None and "_" in glyph)
            if LARGE_SYMBOL.fullmatch(glyph):
                wrong = wrong or known is None or is_unreadable(known[:1])
            if text and text != chr(code) and wrong:
                repairs[code] = text
        if repairs:
            found[font.xref] = repairs
    return found


def mislabeled_discs(
    document: pymupdf.Document, fonts: dict[str, list[Font]]
) -> dict[int, dict[int, str]]:
    """Codes that the PDF calls a letter, but that are drawn as a dot, by font.

    Some fonts for mathematics name their glyphs as they like, so that the dot in
    "2 • 10" comes out as "i". Only the shape gives that away.
    """
    places: dict[str, dict[str, list[tuple[int, dict, float]]]] = defaultdict(dict)
    for page in document:
        for block in page.get_text("rawdict", flags=BASE_FLAGS)["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    letters = places[font_id(span["font"])]
                    if len(letters) > MAX_LETTERS_OF_SYMBOL_FONT:
                        continue
                    for char in span["chars"]:
                        if char["c"].isalpha():
                            found = letters.setdefault(char["c"], [])
                            if len(found) < DISC_SAMPLES:
                                found.append((page.number, char, span["size"]))
    repairs: dict[int, dict[int, str]] = defaultdict(dict)
    for name, letters in places.items():
        if len(letters) > MAX_LETTERS_OF_SYMBOL_FONT:
            continue
        for letter, samples in letters.items():
            if not all(is_disc(document[n], char, size) for n, char, size in samples):
                continue
            for font in find_fonts(fonts, name):
                names = differences(document, font.xref)
                codes = {code for code, text in font.mapping.items() if text == letter}
                if not codes:
                    codes = {
                        c for c, n in names.items() if glyph_name_text(n) == letter
                    }
                if not codes and len(letter.encode("utf-8")) == 1:
                    codes = {ord(letter)} - set(names)
                repairs[font.xref] |= dict.fromkeys(codes, "•")
    return repairs


def correct_contradicted_maps(
    document: pymupdf.Document,
) -> tuple[pymupdf.Document, dict[GlyphKey, str]]:
    prefixes_were_on = pymupdf.TOOLS.set_subset_fontnames()
    pymupdf.TOOLS.set_subset_fontnames(True)
    try:
        fonts = load_fonts(document)
        repairs = contradicted_maps(document, fonts)
        for xref, dots in mislabeled_discs(document, fonts).items():
            repairs[xref] = repairs.get(xref, {}) | dots
    finally:
        pymupdf.TOOLS.set_subset_fontnames(prefixes_were_on)
    if not repairs:
        return document, {}
    try:
        copy = reopen(document)
    except MALFORMED:
        return document, {}
    glyphs = {}
    for name, same_named in fonts.items():
        for font in same_named:
            if font.xref in repairs:
                add_mappings(copy, font, repairs[font.xref])
                for code, text in repairs[font.xref].items():
                    glyphs[GlyphKey(name, code)] = text
    # MuPDF caches fonts, so the new maps only count after reopening.
    return reopen(copy), glyphs


# --- Entry point ------------------------------------------------------------------


def repair_glyphs(document: pymupdf.Document) -> Repair:
    """Return a repaired copy of the document, or the document itself if unchanged."""
    document, named = correct_contradicted_maps(document)
    repair = repair_unreadable(document)
    return Repair(repair.document, {**named, **repair.glyphs})


def repair_unreadable(document: pymupdf.Document) -> Repair:
    unchanged = Repair(document, {})
    before = [page_characters(page) for page in document]
    if not count_unreadable(before):
        return unchanged

    # Distinguish between the subsets of a font, which may use different codes.
    prefixes_were_on = pymupdf.TOOLS.set_subset_fontnames()
    pymupdf.TOOLS.set_subset_fontnames(True)
    try:
        fonts = load_fonts(document)
        glyphs = learn_glyphs(document, fonts)
    finally:
        pymupdf.TOOLS.set_subset_fontnames(prefixes_were_on)

    if not glyphs:
        return unchanged

    try:
        copy = reopen(document)
    except MALFORMED:
        return unchanged  # too damaged to copy, but still readable as it is

    repairs: dict[int, dict[int, str]] = defaultdict(dict)
    for key, text in glyphs.items():
        for font in find_fonts(fonts, key.font):
            # Same-named fonts can differ. Leave codes alone that already work.
            if is_unreadable(font.mapping.get(key.code, "")[:1] or BAD_UNICODE):
                repairs[font.xref][key.code] = text
    for font in (font for same_named in fonts.values() for font in same_named):
        if font.xref in repairs:
            add_mappings(copy, font, repairs[font.xref])

    # MuPDF caches fonts, so the new maps only count after reopening.
    repaired = reopen(copy)
    after = [page_characters(page) for page in repaired]
    for old, new in zip(before, after):
        if any(
            new.get(origin) != char
            for origin, char in old.items()
            if not is_unreadable(char) and not char.isspace()
        ):
            return unchanged  # the repair would damage readable text
    if count_unreadable(after) == count_unreadable(before):
        return unchanged  # the fonts could not be matched or patched
    return Repair(repaired, glyphs)
