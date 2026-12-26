"""Turn the displayed equations of a page into LaTeX.

A typeset PDF knows each character of an equation, its size and its exact position. That
is enough to tell indices, exponents, fractions and limits apart without guessing. Where
anything is left unexplained, such as a root or a character without a known meaning, there
is no LaTeX: a wrong equation would be worse than none. Such an equation is saved as an
image instead, or at least marked.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from itertools import pairwise

import pymupdf

from .figures import Box, Figures
from .glyph_shapes import looks_right
from .shapes import drawn_shapes, drawn_slashes, is_scan
from .text_layer import is_slash_in_line, resolve_line_end

SYMBOLS = {
    **{character: character for character in "0123456789+=<>()[]/,.;:!?|'"},
    **dict.fromkeys("-−–", "-"),
    **dict.fromkeys("*∗", "*"),
    **dict.fromkeys("′’", "'"),
    **dict.fromkeys("·⋅", r"\cdot"),
    **dict.fromkeys("∣❘", "|"),
    **dict.fromkeys("∥‖", r"\|"),
    **dict.fromkeys("⟨〈", r"\langle"),
    **dict.fromkeys("⟩〉", r"\rangle"),
    **dict.fromkeys("∅⌀", r"\emptyset"),
    **dict.fromkeys("≤⩽", r"\le"),
    **dict.fromkeys("≥⩾", r"\ge"),
    "\N{INCREMENT}": r"\Delta",
    "Δ": r"\Delta",
    "∑": r"\sum",
    "∏": r"\prod",
    "\N{MICRO SIGN}": r"\mu",
    **dict.fromkeys("ϕφ", r"\phi"),
    "Ω": r"\Omega",
    "\N{OHM SIGN}": r"\Omega",
    "{": r"\{", "}": r"\}", "%": r"\%", "&": r"\&", "$": r"\$", "#": r"\#",
    "±": r"\pm", "∓": r"\mp", "×": r"\times", "÷": r"\div", "∘": r"\circ",
    "•": r"\bullet", "⊕": r"\oplus", "⊗": r"\otimes", "≠": r"\ne", "≈": r"\approx",
    "≡": r"\equiv", "∼": r"\sim", "≃": r"\simeq", "≅": r"\cong", "∝": r"\propto",
    "≪": r"\ll", "≫": r"\gg", "≺": r"\prec", "≻": r"\succ", "⪯": r"\preceq",
    "⪰": r"\succeq", "≼": r"\preccurlyeq", "≽": r"\succcurlyeq", "≿": r"\succsim",
    "≾": r"\precsim", "∈": r"\in", "∉": r"\notin", "∋": r"\ni", "⊂": r"\subset",
    "⊃": r"\supset", "⊆": r"\subseteq", "⊇": r"\supseteq", "∪": r"\cup",
    "∩": r"\cap", "∧": r"\wedge", "∨": r"\vee", "¬": r"\neg", "∀": r"\forall",
    "∃": r"\exists", "∞": r"\infty", "∂": r"\partial", "∇": r"\nabla",
    "→": r"\to", "←": r"\leftarrow", "↔": r"\leftrightarrow", "⇒": r"\Rightarrow",
    "⇐": r"\Leftarrow", "⇔": r"\Leftrightarrow", "↦": r"\mapsto", "∫": r"\int",
    "⋃": r"\bigcup", "⋂": r"\bigcap", "…": r"\ldots", "⋯": r"\cdots", "ℓ": r"\ell",
    "ε": r"\varepsilon", "ϵ": r"\epsilon", "ϑ": r"\vartheta", "ϱ": r"\varrho",
    "ς": r"\varsigma", "ℝ": r"\mathbb{R}", "ℕ": r"\mathbb{N}", "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}", "ℂ": r"\mathbb{C}", "≥": r"\ge", "≤": r"\le",
}  # fmt: skip
CAPITALS = {"gamma", "theta", "lambda", "xi", "pi", "sigma", "upsilon", "phi", "psi"}
ACCENTS = {
    "ˆ": r"\hat", "^": r"\hat", "˜": r"\tilde", "~": r"\tilde", "¯": r"\bar",
    "ˉ": r"\bar", "˙": r"\dot", "¨": r"\ddot", "\N{COMBINING LONG SOLIDUS OVERLAY}": r"\not",
}  # fmt: skip
NEGATED = {"=": r"\ne", r"\in": r"\notin", r"\equiv": r"\not\equiv"}
# Large brackets can consist of a top, a middle and a bottom. These are the middles, also
# by the codes that the Symbol font has for them.
BRACKET_MIDDLES = {
    **dict.fromkeys("⎜\uf8ec", "("), **dict.fromkeys("⎟\uf8f7", ")"),
    **dict.fromkeys("⎢\uf8ef", "["), **dict.fromkeys("⎥\uf8fa", "]"),
    **dict.fromkeys("⎨\uf8f2", r"\{"), **dict.fromkeys("⎬\uf8fd", r"\}"),
}  # fmt: skip
BRACKET_ENDS = {*"⎛⎝⎞⎠⎡⎣⎤⎦⎧⎩⎫⎭", *map(chr, (0xF8EB, 0xF8ED, 0xF8F6, 0xF8F8, 0xF8EE))}
BRACKET_ENDS |= set(map(chr, (0xF8F0, 0xF8F9, 0xF8FB, 0xF8F1, 0xF8F3, 0xF8FC, 0xF8FE)))
BIG_OPERATORS = {r"\sum", r"\prod", r"\int", r"\bigcup", r"\bigcap"}
LARGE = {*"()[]/|", r"\{", r"\}", r"\langle", r"\rangle"}
OPERATOR_NAMES = {
    "max", "min", "sup", "inf", "lim", "arg", "log", "ln", "exp", "sin", "cos", "tan",
    "det", "dim", "ker", "Pr", "gcd",
}  # fmt: skip
WITH_LIMITS = {rf"\{name}" for name in ("max", "min", "sup", "inf", "lim", "Pr")}
ROOT = "√"
SCRIPT_FONTS = re.compile(r"CMSY|MTSYN|MSYM|EUSM|RSFS|SCRIPT", re.IGNORECASE)
BLACKBOARD_FONTS = re.compile(r"MSBM|BBOLD|BBM|DSROM", re.IGNORECASE)
# In these, a letter stands for a symbol, unless the PDF says for which.
SYMBOL_FONTS = re.compile(r"SYMBOL|MATH.?PI|GREEK|WINGDING|DINGBAT", re.IGNORECASE)
FRAKTUR_FONTS = re.compile(r"EUFM|FRAKTUR", re.IGNORECASE)
TAG = re.compile(r"\(([A-Z]{0,2}\.?\d+(?:[.–-]\d+)*[a-z]?'?)\)")
EQUATION = re.compile(r"\$\$|\[Equation|!\[Equation")
PICTURE_MARKS = re.compile(r"<!-- (?:Start|End) of picture text -->(?:<br>)?")
NOT_TEXT = ("formula", "picture", "table", "page-footer", "page-header")
RELATION = re.compile(r"[=<>≤≥≡≈∈⊂⊆≫≪≻≽]")


def is_equation(block: str) -> bool:
    return bool(EQUATION.match(block.strip()))


class Unclear(Exception):
    """Something in the equation has no certain meaning."""


@dataclass(frozen=True)
class Item:
    """A character, or a part of the equation that is already LaTeX."""

    latex: str
    x0: float
    x1: float
    y: float  # the baseline
    size: float
    style: str = ""  # of a letter, such as "text" or "italic"
    floats: bool = False  # fonts for large symbols do not place them on the baseline
    built: bool = False  # a fraction or root, whose own size says little

    @property
    def width(self) -> float:
        return self.x1 - self.x0


# --- Characters -------------------------------------------------------------------


def letter_style(font: str, flags: int) -> str:
    if BLACKBOARD_FONTS.search(font):
        return "blackboard"
    if SCRIPT_FONTS.search(font):
        return "script"
    if FRAKTUR_FONTS.search(font):
        return "fraktur"
    if flags & pymupdf.TEXT_FONT_BOLD:
        return "bold"
    return "italic" if flags & pymupdf.TEXT_FONT_ITALIC else "text"


def symbol(character: str) -> str:
    if latex := SYMBOLS.get(character):
        return latex
    name = unicodedata.name(character, "")
    if match := re.fullmatch(r"GREEK (SMALL|CAPITAL) LETTER (\w+)", name):
        greek = match[2].lower().replace("lamda", "lambda")
        if match[1] == "SMALL" and greek != "omicron":
            return f"\\{greek}"
        if greek in CAPITALS:
            return f"\\{greek.capitalize()}"
    raise Unclear(f"character {character!r}")


def read_items(
    page: pymupdf.Page,
    area: pymupdf.Rect,
    paragraphs: list[pymupdf.Rect],
    trusted: set[tuple[str, str]],
) -> list[Item]:
    """The characters in the area of an equation.

    Trusted are the characters of each font that were already found to look right.
    """
    items: list[Item] = []
    wide = area + (-4, -3, 4, 3)
    # Extracted text cuts off long font names, where the end is what matters.
    names = [font[3].split("+")[-1] for font in page.get_fonts()]
    for block in page.get_text("rawdict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                font = next((n for n in names if n.startswith(span["font"])), "")
                for char in span["chars"]:
                    x0, _, x1, _ = char["bbox"]
                    base, character = char["origin"][1], char["c"]
                    middle = pymupdf.Point((x0 + x1) / 2, base - 0.25 * span["size"])
                    if middle not in wide or not character.strip():
                        continue
                    if any(middle in paragraph for paragraph in paragraphs):
                        continue
                    if abs(line["dir"][1]) > 0.01:
                        raise Unclear("rotated text")
                    if character in BRACKET_ENDS:
                        continue
                    if latex := BRACKET_MIDDLES.get(character):
                        # The middle can be drawn several times, one above the other.
                        if not any(i.latex == latex and i.x0 == x0 for i in items):
                            size = span["size"]
                            items.append(Item(latex, x0, x1, base, size, floats=True))
                        continue
                    name = font or span["font"]
                    if (name, character) not in trusted:
                        if not looks_right(page, char, span["size"]):
                            raise Unclear(f"{character!r} looks different")
                        trusted.add((name, character))
                    style = letter_style(name, span["flags"])
                    if character.isascii() and character.isalpha():
                        latex = character
                        if SYMBOL_FONTS.search(name):
                            raise Unclear("letter in a font for symbols")
                    elif character.isdigit() and style in ("bold", "blackboard"):
                        latex = character  # the zero vector is not the number zero
                    else:
                        latex = ROOT if character == ROOT else ACCENTS.get(character)
                        latex = latex or symbol(character)
                        if (
                            style == "bold"
                            and unicodedata.name(character)[:5] == "GREEK"
                        ):
                            latex = rf"\boldsymbol{{{latex}}}"
                        style = ""
                    large = latex in LARGE | BIG_OPERATORS
                    items.append(Item(latex, x0, x1, base, span["size"], style, large))
    return items


def take_slashes(
    items: list[Item], shapes: list[pymupdf.Rect], slashes: list[pymupdf.Rect]
) -> tuple[list[Item], list[pymupdf.Rect]]:
    """Turn slashes that are drawn as shapes into characters."""
    for slash in slashes:
        beside = [
            item
            for item in items
            if not item.floats
            and is_slash_in_line(slash, item.y, item.size)
            and -0.4 * item.size < item.x0 - slash.x1 < 0.5 * item.size
        ]
        if not beside:
            continue
        after = min(beside, key=lambda item: item.x0)
        items.append(Item("/", slash.x0, slash.x1, after.y, after.size))
        around = slash + (-1, -1, 1, 1)
        shapes = [shape for shape in shapes if shape not in around]
    return items, shapes


# --- Structure --------------------------------------------------------------------


def settle(items: list[Item]) -> list[Item]:
    """Find the large symbols that do stand on the baseline of the text beside them."""

    def is_settled(symbol: Item) -> bool:
        return any(
            abs(item.y - symbol.y) < 0.05 * symbol.size
            and item.x0 - symbol.x1 < 2 * symbol.size
            and symbol.x0 - item.x1 < 2 * symbol.size
            for item in items
            if not item.floats
            and item.latex != ROOT
            and abs(item.size - symbol.size) < 0.1 * symbol.size
        )

    return [
        replace(item, floats=False) if item.floats and is_settled(item) else item
        for item in items
    ]


def check_brackets(latex: str) -> None:
    """A bracket without a partner has slipped in from somewhere else."""
    opening = len(re.findall(r"[(\[]|\\\{|\\langle", latex))
    if opening != len(re.findall(r"[)\]]|\\\}|\\rangle", latex)):
        raise Unclear("brackets do not match")


def main_size(items: list[Item]) -> float:
    """The size of the characters that are neither indices nor enlarged."""
    plain = [i for i in items if not i.floats and not i.built] or items
    sizes = Counter(round(item.size, 1) for item in plain)
    return max(size for size, n in sizes.items() if n >= 0.1 * sizes.total())


def is_main(item: Item, size: float) -> bool:
    return item.size >= 0.85 * size


def text_beside(
    level: float, side: int, limit: float, items: list[Item]
) -> tuple[float, float]:
    """The baseline and size of the first line of text above or below a rule."""
    near = [i for i in items if side * (i.y - level) > 0 and not i.floats]
    if not near:
        raise Unclear("line without a meaning")
    first = min(near, key=lambda item: abs(item.y - level))
    for _ in range(2):  # an index can be closer to the rule than its letter
        larger = [
            item
            for item in near
            if item.size > 1.15 * first.size and abs(item.y - first.y) < 0.7 * item.size
        ]
        if larger:
            first = min(larger, key=lambda item: abs(item.y - level))
    line = [i for i in near if abs(i.y - first.y) < 0.2 * first.size]
    size = main_size(line)
    # A fraction or root takes up more room.
    reach = limit + 1 if any(item.built for item in line) else limit
    if abs(first.y - level) > reach * size:
        raise Unclear("line too far from the text")
    return first.y, size


def pair_roots(rules: list[pymupdf.Rect], items: list[Item]) -> dict[int, Item]:
    """The root sign that each rule belongs to, by the position of the rule."""
    pairs: dict[int, Item] = {}
    for root in (item for item in items if item.latex == ROOT):

        def distance(index: int, root: Item = root) -> float:
            return abs(root.x1 - rules[index].x0) + abs(root.y - rules[index].y0)

        nearest = min(range(len(rules)), key=distance, default=None)
        if (
            nearest is None
            or nearest in pairs
            or distance(nearest) > 0.5 * root.size
            or abs(root.x1 - rules[nearest].x0) > 2.5
        ):
            raise Unclear("root without a line")
        pairs[nearest] = root
    return pairs


def text_under_root(level: float, root: Item, items: list[Item]) -> tuple[float, float]:
    """The baseline and size of the text under a root.

    The limits of a sum may be closer to the line than the text itself.
    """
    near = [
        item
        for item in items
        if 0 < item.y - level < 2.8 * item.size
        and not item.floats
        and item.size < 1.15 * root.size
    ]
    if not near:
        raise Unclear("root without text")
    size = max(item.size for item in near)
    first = min((i for i in near if is_main(i, size)), key=lambda item: item.y)
    return first.y, size


def build_ruled(items: list[Item], rules: list[pymupdf.Rect]) -> list[Item]:
    """Replace each fraction and each root, which have a horizontal line, by one item."""
    rules = sorted(rules, key=lambda rule: rule.width)  # inner ones first
    roots = pair_roots(rules, items)
    for index, rule in enumerate(rules):
        level = (rule.y0 + rule.y1) / 2
        root = roots.get(index)
        covered = [
            item
            for item in items
            if item.x0 < rule.x1 - 1 and item.x1 > rule.x0 + 1 and item is not root
        ]
        if not covered:
            raise Unclear("line without a meaning")
        if root:
            x0 = root.x0
            y, size = text_under_root(level, root, covered)
            limits = any(
                item.latex in BIG_OPERATORS and level - 1 < item.y < y + size
                for item in covered
            )
            reach = 1.3 if limits else 0.6
            below = [i for i in covered if level - 1 < i.y < y + reach * size]
            latex, used = rf"\sqrt{{{build_row(below)}}}", [root, *below]
        else:
            x0 = rule.x0
            if any(
                other.width < 1.15 * rule.width
                and min(other.x1, rule.x1) - max(other.x0, rule.x0) > 0.7 * rule.width
                and abs(other.y0 - rule.y0) < 25
                for number, other in enumerate(rules[index + 1 :], index + 1)
                if number not in roots
            ):
                raise Unclear("two fractions of the same width")
            parts, sizes = [], []
            for side, limit in ((-1, 0.8), (1, 1.3)):
                y, size = text_beside(level, side, limit, covered)
                sizes.append(size)
                start = level - 0.2 * size if side > 0 else level
                parts.append(
                    [
                        item
                        for item in covered
                        if side * (item.y - (start if item.floats else level)) > 0
                        and abs(item.y - y) < (1.5 if item.floats else 0.7) * size
                    ]
                )
            latex = "".join(f"{{{build_row(part)}}}" for part in parts)
            latex, used = rf"\frac{latex}", parts[0] + parts[1]
            # The line stands a quarter of the font size above the baseline.
            size = max(sizes)
            y = level + 0.25 * size
        if any(item.x0 < x0 - 3 or item.x1 > rule.x1 + 3 for item in used):
            raise Unclear("text beyond the line")
        left = [item for item in covered if not any(item is other for other in used)]
        if any(-1.4 * (not root) < (i.y - level) / i.size < 1.4 for i in left):
            raise Unclear("text left beside the line")
        items = [item for item in items if not any(item is other for other in used)]
        items.append(Item(latex, x0, rule.x1, y, size, built=True))
    return items


def main_base(items: list[Item]) -> float:
    """The baseline of a line of text."""
    size = main_size(items)
    main = [item for item in items if is_main(item, size)] or items
    fixed = [i for i in main if not i.floats and not i.built] or main
    return Counter(round(item.y, 1) for item in fixed).most_common(1)[0][0]


def overlap(first: Item, second: Item) -> float:
    shared = min(first.x1, second.x1) - max(first.x0, second.x0)
    return shared / max(min(first.width, second.width), 0.1)


def styled(item: Item) -> str:
    """The LaTeX of letters in the style they are printed in."""
    if not item.style:
        return item.latex
    if item.style == "bold":
        return rf"\mathbf{{{item.latex}}}"
    if command := {
        "blackboard": "mathbb",
        "script": "mathcal",
        "fraktur": "mathfrak",
    }.get(item.style):
        return "".join(rf"\{command}{{{letter}}}" for letter in item.latex)
    if item.style == "italic":
        return rf"\textit{{{item.latex}}}" if len(item.latex) > 3 else item.latex
    if item.latex in OPERATOR_NAMES:
        return rf"\{item.latex}"
    return rf"\text{{{item.latex}}}"


def place_accents(items: list[Item]) -> list[Item]:
    """Join each accent with the letter that it is printed on."""
    for accent in [item for item in items if item.latex in ACCENTS.values()]:
        negation = accent.latex == r"\not"
        middle = (accent.x0 + accent.x1) / 2
        under = [
            item
            for item in items
            if item is not accent
            and abs(item.size - accent.size) < 0.1 * accent.size
            and (-0.4 if negation else -0.1) < (item.y - accent.y) / accent.size < 0.6
            and (
                accent.x0 - 1 < item.x1 and item.x0 < accent.x1 + 0.8 * accent.size
                if negation and item.latex in NEGATED
                else abs((item.x0 + item.x1) / 2 - middle) < 0.3 * accent.size
            )
        ]
        if negation:
            under = [item for item in under if item.latex in NEGATED]
        alone = not any(
            item.x0 < accent.x1 and item.x1 > accent.x0
            for item in items
            if item is not accent
        )
        if alone and accent.latex == r"\tilde":  # it means "proportional to"
            items = [item for item in items if item is not accent]
            items.append(replace(accent, latex=r"\sim", style=""))
            continue
        if len(under) != 1:
            raise Unclear("accent without a letter")
        letter = under[0]
        latex = (
            NEGATED[letter.latex] if negation else f"{accent.latex}{{{styled(letter)}}}"
        )
        items = [item for item in items if item is not accent and item is not letter]
        items.append(replace(letter, latex=latex, style=""))
    return items


def join_letters(items: list[Item]) -> list[Item]:
    """Make words of upright letters, and mark the style of the other letters."""
    result: list[Item] = []
    for item in items:
        last = result[-1] if result else None
        if not item.style:
            result.append(item)
            continue
        same = last and last.style == item.style and item.size == last.size
        if same and item.x0 - last.x1 < 0.12 * item.size:
            result[-1] = replace(last, latex=last.latex + item.latex, x1=item.x1)
        else:
            result.append(item)

    return [
        replace(item, latex=styled(item), style="") if item.style else item
        for item in result
    ]


def attach_limits(main: list[Item], small: list[Item], size: float) -> list[Item]:
    """Add what stands below or above "min" or a sum. Returns the other small items."""
    for index, operator in enumerate(main):
        if operator.latex not in WITH_LIMITS | BIG_OPERATORS:
            continue
        limits, end = [], operator.x1
        # The limits of a sum within a line of text stand beside it, like indices.
        least = 0.1 if operator.latex in BIG_OPERATORS else 0.45
        for side, mark in ((1, "_"), (-1, "^")):
            far = sorted(
                (i for i in small if side * (i.y - operator.y) > least * size),
                key=lambda item: item.x0,
            )
            groups: list[list[Item]] = []
            for item in far:
                if groups and item.x0 - groups[-1][-1].x1 < 0.4 * size:
                    groups[-1].append(item)
                else:
                    groups.append([item])
            reach = 0.7 if operator.latex == r"\int" else 0.3
            for group in groups:
                x0, x1 = group[0].x0, max(item.x1 for item in group)
                if x0 < operator.x1 + reach * size and x1 > operator.x0:
                    # The indices within a limit
                    group += [
                        item
                        for item in small
                        if item not in group
                        and side * (item.y - operator.y) > 0.2 * size
                        and x0 < item.x0 < x1 + 0.15 * size
                    ]
                    limits.append(f"{mark}{{{build_row(group)}}}")
                    if side * (group[0].y - operator.y) < 0.8 * size or (
                        operator.latex == r"\int"
                    ):
                        end = max(end, x1)  # it stands beside the symbol
                    used = {id(item) for item in group}
                    small = [item for item in small if id(item) not in used]
        main[index] = replace(operator, latex=operator.latex + "".join(limits), x1=end)
    return small


def spacing(before: Item, after: Item, size: float) -> str:
    gap = after.x0 - before.x1
    if gap > (0.5 if after.latex == r"\forall" else 1.3) * size:
        return r" \quad "
    if gap > 0.15 * size:
        # LaTeX ignores spaces, except next to words.
        words = before.latex.startswith(r"\text{"), after.latex.startswith(r"\text{")
        return r"\ " if any(words) else " "
    return " " if re.search(r"\\[A-Za-z]+$", before.latex) else ""


def build_row(items: list[Item]) -> str:
    """The LaTeX of characters that stand on one line, with their indices."""
    size = main_size(items)
    base = main_base(items)
    if any(item.latex == ROOT for item in items):
        raise Unclear("root without a line")
    if all(item.latex in LARGE for item in items):
        raise Unclear("only brackets")

    def on_line(item: Item) -> bool:
        if item.built:
            return abs(item.y - base) < 0.3 * size
        return is_main(item, size)

    main = sorted((i for i in items if on_line(i)), key=lambda item: item.x0)
    small = [item for item in items if not on_line(item)]
    if not main or any(item.built and is_main(item, size) for item in small):
        raise Unclear("nothing on the line")
    for index, item in enumerate(main):
        if item.floats and base - 3 * size < item.y < base + 0.5 * size:
            main[index] = replace(item, y=base)
        elif abs(item.y - base) > 0.2 * size:
            raise Unclear("more than one line")
    if any(overlap(a, b) > 0.4 for a, b in pairwise(main)):
        raise Unclear("characters on top of each other")

    main = join_letters(main)
    small = attach_limits(main, small, size)
    scripts: list[tuple[list[Item], list[Item]]] = [([], []) for _ in main]
    for item in small:
        # A slanted letter reaches a little over its index.
        if any(
            overlap(item, other) > 0.4
            and min(item.x1, other.x1) - max(item.x0, other.x0) > 0.15 * size
            for other in main
        ):
            raise Unclear("small characters above or below the line")
        owner = max((n for n, m in enumerate(main) if m.x0 < item.x0), default=None)
        offset = item.y - base
        if owner is None or not 0.05 * size < abs(offset) < 0.8 * size:
            raise Unclear("small character without a base")
        scripts[owner][offset < 0].append(item)

    latex, previous = "", None
    for item, (below, above) in zip(main, scripts, strict=True):
        if previous:
            latex += spacing(previous, item, size)
        latex += item.latex
        if below:
            latex += f"_{{{build_row(below)}}}"
        if above:
            raised = build_row(above)
            latex += raised if set(raised) == {"'"} else f"^{{{raised}}}"
        end = max(i.x1 for i in (item, *below, *above))
        previous = replace(item, x1=end)
    latex = re.sub(r"\.\s*\.\s*\.", lambda _: r"\ldots ", latex)
    latex = latex.replace(" | ", r" \mid ")
    latex = re.sub(r"\\text\{(\w)\}\.\s*\\text\{(\w)\}\.", r"\\text{\1.\2.}", latex)
    latex = latex.replace(r"\cdot \cdot \cdot", r"\cdots")
    # "then A will attack" is one text, not four.
    # Not so after the "}" of an exponent.
    latex = re.sub(
        r"(?<=\\text)\{([^{}]*)\}(?:\\ \\text\{([^{}]*)\})+", join_texts, latex
    )
    latex = re.sub(r" {2,}", " ", latex).strip()
    check_brackets(latex)
    return latex


def join_texts(match: re.Match[str]) -> str:
    return "{" + " ".join(re.findall(r"\{([^{}]*)\}", match[0])) + "}"


def split_rows(items: list[Item]) -> list[list[Item]]:
    """Separate the lines of an equation that runs over several."""
    size = main_size(items)
    bases: list[float] = []
    main = [i for i in items if is_main(i, size) and not i.floats and not i.built]
    main = main or [item for item in items if item.built]
    for item in sorted(main, key=lambda item: item.y):
        if not bases or item.y - bases[-1] > 0.2 * size:
            bases.append(item.y)
    if not bases:
        raise Unclear("only symbols")
    if any(b - a < 1.05 * size for a, b in pairwise(bases)):
        raise Unclear("lines too close to each other")
    rows: list[list[Item]] = [[] for _ in bases]
    for item in items:
        if item.floats and is_main(item, size):
            below = [n for n, base in enumerate(bases) if base > item.y - 0.5 * size]
            if not below:
                raise Unclear("symbol below the last line")
            rows[below[0]].append(item)
            continue
        distances = sorted((abs(item.y - base), n) for n, base in enumerate(bases))
        if len(distances) > 1 and distances[1][0] - distances[0][0] < 0.15 * size:
            raise Unclear("character between two lines")
        rows[distances[0][1]].append(item)
    return rows


def take_tag(row: list[Item], size: float) -> tuple[list[Item], str]:
    """Separate the number of an equation, as in "(1.4)", from the right of a line."""
    row = sorted(row, key=lambda item: item.x0)
    for index in range(len(row) - 1, -1, -1):
        gap = row[index].x0 - row[index - 1].x1 if index else 99
        if row[index].latex == "(" and gap > 1.3 * size:
            text = "".join(item.latex for item in row[index:])
            match = TAG.fullmatch(text)
            if not match and gap > 5 * size:
                match = re.fullmatch(r"\(([A-Z]{1,4}\d*|\*+)\)", text)
            if match:
                return row[:index], match[1]
            break
    return row, ""


def equation_latex(
    page: pymupdf.Page,
    area: pymupdf.Rect,
    paragraphs: list[pymupdf.Rect],
    trusted: set[tuple[str, str]],
) -> str:
    """The LaTeX of the equation in an area, one block for each line of it."""
    items = read_items(page, area, paragraphs, trusted)
    if not items:
        raise Unclear("no text")
    shapes = [shape for shape in drawn_shapes(page) if shape.intersects(area)]
    slashes = [slash for slash in drawn_slashes(page) if slash.intersects(area)]
    items, shapes = take_slashes(items, shapes, slashes)
    if any(shape.height > 2.5 for shape in shapes):
        raise Unclear("drawing")
    items = build_ruled(place_accents(settle(items)), shapes)
    size = main_size(items)
    blocks = []
    for row in split_rows(items):
        row, tag = take_tag(row, size)
        latex = build_row(row) if row else ""
        if tag:
            latex += rf" \tag{{{tag}}}"
        blocks.append(f"$${latex.strip()}$$")
    return "\n\n".join(blocks)


# --- The equations of a page ------------------------------------------------------


def split_around(
    area: pymupdf.Rect, paragraphs: list[pymupdf.Rect]
) -> list[pymupdf.Rect]:
    """Cut an area into the parts above and below the paragraphs inside it."""
    parts = [pymupdf.Rect(area)]
    for paragraph in sorted(paragraphs, key=lambda p: p.y0):
        last = parts[-1]
        inside = last.y0 + 5 < paragraph.y0 and paragraph.y1 < last.y1 - 5
        if inside and paragraph.intersects(last):
            parts[-1:] = [
                pymupdf.Rect(last.x0, last.y0, last.x1, paragraph.y0 - 1),
                pymupdf.Rect(last.x0, paragraph.y1 + 1, last.x1, last.y1),
            ]
    return parts


def is_prose_line(text: str) -> bool:
    """A line of a paragraph, which has several words and no relation sign."""
    words = re.findall(r"[^\W\d_]{3,}", text)
    letters = sum(map(len, words))
    return (
        len(words) >= 5
        and letters >= 0.6 * len(re.sub(r"\s", "", text))
        and not RELATION.search(text)
    )


def page_rows(page: pymupdf.Page, area: pymupdf.Rect) -> list[tuple[float, float, str]]:
    """The top, bottom and text of each line in an area, put together from its parts."""
    parts = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            spans = [span for span in line["spans"] if span["text"].strip()]
            box = pymupdf.Rect(line["bbox"])
            if spans and (box.tl + box.br) / 2 in area:
                base = max(spans, key=lambda span: span["size"])["origin"][1]
                parts.append((base, box, "".join(span["text"] for span in spans)))
    rows: list[list[tuple[float, pymupdf.Rect, str]]] = []
    for part in sorted(parts, key=lambda part: part[0]):
        if rows and part[0] - rows[-1][0][0] < 0.35 * part[1].height:
            rows[-1].append(part)
        else:
            rows.append([part])
    return [
        (
            min(box.y0 for _, box, _ in row),
            max(box.y1 for _, box, _ in row),
            " ".join(text for *_, text in sorted(row, key=lambda part: part[1].x0)),
        )
        for row in rows
    ]


def take_prose(
    page: pymupdf.Page, area: pymupdf.Rect, text: str
) -> tuple[str, pymupdf.Rect]:
    """Separate a paragraph above an equation that was taken for a part of it.

    The text is what the page's Markdown has for the area.
    """
    lines = PICTURE_MARKS.sub("", text).strip().split("<br>")
    rows = page_rows(page, area)
    prose = [n for n, line in enumerate(lines) if is_prose_line(line)]
    printed = [n for n, row in enumerate(rows) if is_prose_line(row[2])]
    if not prose or not printed or prose[0] != 0 or printed[0] != 0:
        return "", area
    result = ""
    for line in lines[: prose[-1] + 1]:
        result = resolve_line_end(result, " ".join(line.split()))
    top = rows[printed[-1]][1] + 1
    return result, pymupdf.Rect(area.x0, min(top, area.y1), area.x1, area.y1)


def rough_text(page: pymupdf.Page, area: pymupdf.Rect) -> str:
    return " ".join(page.get_textbox(area + (-2, -2, 2, 2)).split())


def mark_equations(
    page: pymupdf.Page,
    boxes: list[Box],
    diagrams: set[int],
    figures: Figures | None,
    trusted: set[tuple[str, str]],
    markdown: str,
    *,
    readable: bool,
) -> list[tuple[int, int, str]]:
    """What to put in the place of each equation in the text of a page.

    Equations without a certain LaTeX become images if figures are wanted, and are
    otherwise only marked. Text that was recognised by OCR is not reliable enough.
    """
    boxes = [box for box in boxes if box.number not in diagrams]
    paragraphs = [box.area for box in boxes if box.kind not in NOT_TEXT]
    readable = readable and not is_scan(page)
    edits = []
    for box in boxes:
        if box.kind != "formula":
            continue
        prose, area = "", box.area
        if readable:
            prose, area = take_prose(page, area, markdown[box.start : box.stop])
        if prose:
            edits.append((box.start, box.start, f"{prose}\n\n"))
            if area.height < 5:
                edits.append((box.start, box.stop, ""))
                continue
        for part in split_around(area, paragraphs):
            position = box.start
            if part.y0 > area.y0:  # it belongs behind the paragraph above it
                position = max(
                    other.stop
                    for other in boxes
                    if other is box
                    or other.area.intersects(box.area)
                    and other.area.y1 <= part.y0 + 1
                )
            mark = ""
            if readable:
                try:
                    mark = equation_latex(page, part, paragraphs, trusted)
                except Unclear:
                    pass
            text = rough_text(page, part) if readable else ""
            if not mark and figures:
                numbers = TAG.findall(text)
                number = numbers[-1] if numbers else ""
                mark = figures.equation(page, part, number, paragraphs)
            if not mark:
                known = text and "\N{REPLACEMENT CHARACTER}" not in text
                rough = f", roughly: {text}" if known else ""
                mark = f"[Equation on page {page.number + 1} of the PDF{rough}]"
            edits.append((position, position, f"{mark}\n\n"))
        edits.append((box.start, box.stop, ""))
    return edits


def correct_footers(page: pymupdf.Page, chunk: dict) -> None:
    """The last equation of a page can be taken for its footer."""
    for box in chunk["page_boxes"]:
        if box["class"] == "page-footer":
            text = " ".join(page.get_textbox(box["bbox"]).split())
            if RELATION.search(text) and TAG.search(text):
                box["class"] = "formula"


def apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Replace parts of a text, given as start, stop and the new text."""
    result, position = "", 0
    for start, stop, new in sorted(edits, key=lambda edit: edit[0]):
        if start > position:
            result += text[position:start]
        result += new
        position = max(position, stop)
    return result + text[position:]
