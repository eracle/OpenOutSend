# openoutsend/emails/quoting.py
"""What a reply says itself, without the email it quotes. Pure text, no opinions.

A mail client copies the email being answered below the answer, and each one marks it its
own way, in the reader's language: ``On <date>, <name> <address> wrote:``, wrapped over two
or three lines by Gmail; ``-----Original Message-----``; a block of headers and nothing else
(Outlook, most phones). So a quote is told by its shape, a date beside an address ahead of a
colon or a run of headers opened by a *From*, and words are only listed where the shape
isn't enough.
"""
from __future__ import annotations

import re

# Characters a client adds to set the direction of a line, which show as nothing.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")

_ADDRESS = re.compile(r"[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+")
_DATE = re.compile(r"\b20\d\d\b|\b\d{1,2}[./]\d{1,2}[./]\d{2}\b|\d{1,2}:\d{2}")
_COLON_AT_THE_END = re.compile(r"[:：]\s*$")

# An attribution with no address in it, or no colon after it.
_ATTRIBUTION = re.compile(r"^\s*(on\s.+\swrote:|am\s.+\sschrieb\s.+)\s*$", re.IGNORECASE)
# How an attribution opens, for the date a client left alone on the line above the rest.
_OPENS_ATTRIBUTION = re.compile(r"^\s*(on|am|le|el|il|em|op)\s", re.IGNORECASE)
# Gmail wraps an attribution at 80 characters; a long name and address take three lines.
_ATTRIBUTION_LINES = 3
_ATTRIBUTION_CHARS = 320

# ``-----Original Message-----`` in any language, and Outlook's rule.
_DIVIDER = re.compile(
    r"^\s*(-{2,}\s*(original|forwarded) message\s*-{2,}|-{5,}\s*[^-\s][^-]{1,40}-{5,}|_{5,}\s*$)",
    re.IGNORECASE,
)

# The header block some clients put above the quote: its first line, then any other.
_FROM = re.compile(
    r"^\W*(from|de|von|da|van|från|fra|od|от|gönderen|发件人|寄件者|差出人|보낸 ?사람)\W*[:：]",
    re.IGNORECASE,
)
_HEADER = re.compile(r"^\W*\w[^:：@]{0,24}[:：]")
_HEADERS_AT_LEAST = 3


def own_words(text: str) -> str:
    """*text* up to the email it quotes, or whole where nothing marks one.

    Where they wrote below the quote instead, what follows its ``>`` lines.
    """
    lines = [_INVISIBLE.sub("", line) for line in text.splitlines()]
    start, end = _quote(lines)
    if start is None:
        return "\n".join(lines).strip()
    above = "\n".join(lines[:start]).strip()
    return above or _below(lines[end:])


def _quote(lines: list[str]) -> tuple[int | None, int]:
    """The line the quote starts on, ``None`` for no quote, and the first one after what
    announces it."""
    for i, line in enumerate(lines):
        if _DIVIDER.match(line) or _is_header_block(lines[i:]):
            return i, i + 1
        if (first := _attribution_ending_at(lines, i)) is not None:
            return first, i + 1
        if _is_marked(line) and all(_is_marked(rest) or not rest.strip() for rest in lines[i:]):
            return i, i
    return None, 0


def _is_marked(line: str) -> bool:
    return line.lstrip().startswith(">")


def _is_header_block(lines: list[str]) -> bool:
    """Whether *lines* open with a *From* and the headers that follow one."""
    if not _FROM.match(lines[0]):
        return False
    block = lines[:_HEADERS_AT_LEAST + 1]
    return sum(bool(_HEADER.match(line)) for line in block) >= _HEADERS_AT_LEAST


def _attribution_ending_at(lines: list[str], last: int) -> int | None:
    """The first line of the attribution that ends on line *last*, or ``None``.

    The shortest run of lines that reads as one, so the words above it stay theirs.
    """
    for first in range(last, max(last - _ATTRIBUTION_LINES, -1), -1):
        if not lines[first].strip():
            return None
        if _is_attribution(" ".join(lines[first:last + 1])):
            return first - 1 if first and _is_its_date(lines[first - 1]) else first
    return None


def _is_attribution(joined: str) -> bool:
    if len(joined) > _ATTRIBUTION_CHARS:
        return False
    if _ATTRIBUTION.match(joined):
        return True
    return bool(_COLON_AT_THE_END.search(joined) and _ADDRESS.search(joined)
                and _DATE.search(joined))


def _is_its_date(line: str) -> bool:
    """Whether *line* is the start of an attribution, wrapped after its date."""
    return bool(_OPENS_ATTRIBUTION.match(line) and _DATE.search(line))


def _below(lines: list[str]) -> str:
    """What follows the ``>`` lines at the top of *lines*; ``""`` where none are marked,
    since the quote can't then be told from their words."""
    if not any(_is_marked(line) for line in lines):
        return ""
    return "\n".join(line for line in lines if not _is_marked(line)).strip()
