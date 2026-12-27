"""Keep the numbers and marks that Markdown would replace.

Markdown only looks at the first number of a list and counts on from there. A source that
is quoted in parts, with the points 1, 2 and 8, is therefore shown as 1, 2 and 3, and some
editors even write that into the file. Likewise, a note that starts with "*" becomes a
bullet. A backslash turns either into plain text, which looks the same as in the book.
"""

from __future__ import annotations

import re
from typing import NamedTuple

NUMBERED = re.compile(r"(\d{1,9})([.)])(?=\s+\S)")
BULLET = re.compile(r"[-+*]\s")
# Items of a list start with "-" in the output of pymupdf4llm.
NOTE = re.compile(r"\*(?=\s+[^\s*])")


class ListState(NamedTuple):
    sign: str  # behind the number
    number: int
    broken: bool  # whether an earlier number did not fit


def protect_list_numbers(lines: list[str]) -> list[str]:
    result: list[str] = []
    lists: dict[int, ListState] = {}  # the open lists, by their indent
    quoted = after_blank = in_code = False
    for line in lines:
        prefix = "> " if line.startswith("> ") else ">" if line == ">" else ""
        text = line[len(prefix) :]
        if text.startswith("```"):
            in_code = not in_code
            lists.clear()
        if bool(prefix) != quoted:
            lists.clear()
            quoted = bool(prefix)
        if in_code or not text.strip():
            after_blank = True
            result.append(line)
            continue
        body = text.lstrip()
        indent = len(text) - len(body)
        if match := NUMBERED.match(body):
            lists = {place: state for place, state in lists.items() if place <= indent}
            above = lists.get(indent)
            number, sign = int(match[1]), match[2]
            if above and above.sign != sign:
                above = None  # another list
            broken = bool(above) and (above.broken or number != above.number + 1)
            lists[indent] = ListState(sign, number, broken)
            if broken:
                body = f"{match[1]}\\{body[match.end(1) :]}"
        elif BULLET.match(body):
            if NOTE.match(body):
                body = "\\" + body
            lists = {place: state for place, state in lists.items() if place < indent}
        elif after_blank or body.startswith(("#", "|")):
            lists = {place: state for place, state in lists.items() if place < indent}
        after_blank = False
        result.append(prefix + text[:indent] + body)
    return separate(result)


def separate(lines: list[str]) -> list[str]:
    """Put a blank line around the protected numbers, which are paragraphs now."""
    result: list[str] = []
    for line in lines:
        above = result[-1] if result else ""
        if above.strip("> ") and (
            is_protected(line)
            or is_protected(above)
            and NUMBERED.match(line.lstrip("> "))
        ):
            result.append(">" if line.startswith(">") else "")
        result.append(line)
    return result


def is_protected(line: str) -> bool:
    return bool(re.match(r"(?:> )?\s*(?:\d{1,9}\\[.)]|\\\*)\s", line))
