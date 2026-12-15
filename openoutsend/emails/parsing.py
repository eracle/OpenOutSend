# openoutsend/emails/parsing.py
"""Reading an RFC-5322 message. No database, no network, no opinions.

Everything here is a pure function of bytes, which is what makes the classifier
re-runnable: improve a rule and every message ever received can be read again from
the bytes we kept rather than from a mailbox that may no longer hold it.
"""
from __future__ import annotations

import email
import hashlib
import re
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message as EmailMessage
from html.parser import HTMLParser
from email.utils import parseaddr, parsedate_to_datetime

from django.utils import timezone

# Headers a plus-addressed alias can land in. Clients rewrite recipients freely and
# some providers only record the tagged address in a delivery header, so an opt-out
# is looked for in all of them rather than in ``To`` alone.
RECIPIENT_HEADERS = ("To", "Cc", "Delivered-To", "X-Original-To", "Envelope-To")

# Message-IDs as they appear inside References / In-Reply-To.
_MESSAGE_ID = re.compile(r"<[^<>@\s]+@[^<>@\s]+>")

# What a mail client puts ahead of the subject of an answer, however many times.
_REPLY_PREFIX = re.compile(r"\s*(?:re\s*:\s*)+", re.IGNORECASE)


def parse(raw: bytes) -> EmailMessage:
    """The message these bytes are."""
    return email.message_from_bytes(raw)


# ── Identity and threading ────────────────────────────────────────


def normalize_id(message_id: str) -> str:
    """One Message-ID, without its angle brackets and surrounding whitespace.

    Stored bare, always. Servers differ on whether they hand the brackets back at
    send time, and a store that keeps whichever form arrived makes every lookup
    ask for both — which is exactly the kind of near-match a threading bug hides in.
    """
    return (message_id or "").strip().strip("<>").strip()


def message_id_of(msg: EmailMessage, raw: bytes) -> str:
    """This message's identity: its ``Message-ID``, else a digest of its bytes.

    The fallback is a real identity rather than a guess, because it is derived
    from the thing itself — two fetches of the same message agree, two different
    messages do not collide, and the row stays idempotent under a re-walk.
    """
    header = normalize_id(msg.get("Message-ID", ""))
    return header or f"sha256:{hashlib.sha256(raw).hexdigest()}"


def referenced_ids(msg: EmailMessage) -> list[str]:
    """Every Message-ID this message names, normalized, oldest-first, deduplicated.

    ``References`` carries the chain and ``In-Reply-To`` the immediate parent —
    which is the **latest** message, not the root. A reply that carries only
    ``In-Reply-To`` is exactly the case root-matching drops on the floor.
    """
    raw = " ".join(filter(None, (msg.get("References"), msg.get("In-Reply-To"))))
    seen: dict[str, None] = {}
    for found in _MESSAGE_ID.findall(raw):
        seen.setdefault(normalize_id(found), None)
    return list(seen)


def in_reply_to(msg: EmailMessage) -> str:
    """The immediate parent's Message-ID, or ""."""
    found = _MESSAGE_ID.findall(msg.get("In-Reply-To") or "")
    return normalize_id(found[0]) if found else ""


# ── Addresses, subject, clock ─────────────────────────────────────


def sender_address(msg: EmailMessage) -> str:
    """The ``From`` address, lowercased, without the display name."""
    return parseaddr(msg.get("From", ""))[1].lower()


def recipient_address(msg: EmailMessage) -> str:
    """The first ``To`` address, lowercased."""
    return parseaddr(msg.get("To", ""))[1].lower()


def addressed_to(msg: EmailMessage, alias: str) -> bool:
    """True when *alias* appears in any recipient header."""
    alias = alias.lower()
    return any(alias in (msg.get(header) or "").lower() for header in RECIPIENT_HEADERS)


def subject_of(msg: EmailMessage) -> str:
    """The ``Subject`` header, collapsed to one line and trimmed for storage."""
    return " ".join((msg.get("Subject") or "").split())[:998]


def decoded_subject(subject: str) -> str:
    """A stored *subject* with any RFC 2047 encoded words read back to text, or as it came
    when they can't be: a charset nobody knows, bytes that aren't in the one they name."""
    try:
        return str(make_header(decode_header(subject)))
    except (HeaderParseError, LookupError, UnicodeError):
        return subject


def is_reply_subject(subject: str) -> bool:
    """Whether a decoded *subject* says it answers an email."""
    return bool(_REPLY_PREFIX.match(subject))


def bare_subject(subject: str) -> str:
    """A decoded *subject* as the email that opened its thread had it: no ``Re:``."""
    return _REPLY_PREFIX.sub("", subject).strip()


def sent_at(msg: EmailMessage):
    """Timezone-aware send time from the ``Date`` header, or None if unparseable."""
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else timezone.make_aware(parsed)


# ── Body ──────────────────────────────────────────────────────────


def body_text(msg: EmailMessage) -> str:
    """The body as plain text, stripped of the quoted reply history.

    Prefers the first ``text/plain`` part (skipping attachments). A message with
    none, as some webmail clients send, gives its first ``text/html`` part with
    the markup taken out: every reader of a reply (the classifier, the agent, a
    model judging it) sees only ``body_text``, so a body left empty here reaches
    them as a reply that says nothing. Quoted history is trimmed so the history
    the agent reads holds only the lead's new words.
    """
    return _strip_quoted(_body(msg))


def _body(msg: EmailMessage) -> str:
    """The decoded text/plain body, else the text/html one as text, else ""."""
    if not msg.is_multipart():
        return _as_text(msg)
    part = _first_part(msg, "text/plain") or _first_part(msg, "text/html")
    return _as_text(part) if part is not None else ""


def _first_part(msg: EmailMessage, content_type: str) -> EmailMessage | None:
    """The first part of *content_type* that isn't an attachment."""
    for part in msg.walk():
        if part.get_content_type() != content_type:
            continue
        if "attachment" in (part.get("Content-Disposition") or "").lower():
            continue
        return part
    return None


def _as_text(part: EmailMessage) -> str:
    """A part's payload as text: decoded, and without markup if it is HTML."""
    text = _decode(part)
    return html_to_text(text) if part.get_content_type() == "text/html" else text


def _decode(part: EmailMessage) -> str:
    """Decode a part's payload to text, tolerating a missing/wrong charset."""
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


# Tags that start a new line of text. Every other tag runs inline.
_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "footer",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "ol", "p", "pre",
    "section", "table", "td", "th", "tr", "ul",
})
# Tags whose content is never shown to a reader.
_HIDDEN_TAGS = frozenset({"head", "script", "style", "title"})


class _TextOfHTML(HTMLParser):
    """Collects the text a mail client shows, a line per block."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pieces: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag in _BLOCK_TAGS:
            self.pieces.append("\n")

    def handle_endtag(self, tag):
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCK_TAGS:
            self.pieces.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.pieces.append(data)


def html_to_text(markup: str) -> str:
    """The text an HTML body shows: a line per block, spaces collapsed, no empty lines."""
    parser = _TextOfHTML()
    parser.feed(markup)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.pieces).splitlines())
    return "\n".join(line for line in lines if line)


# Common reply-quote openers: "On <date>, <name> wrote:" and its localized kin,
# plus Outlook's "-----Original Message-----" divider.
_QUOTE_MARKERS = re.compile(
    r"^\s*(on .+wrote:|-{2,}\s*original message\s*-{2,}|_{5,})\s*$",
    re.IGNORECASE,
)


def _strip_quoted(text: str) -> str:
    """Drop everything from the first quote marker or the trailing ``>`` block.

    Conservative: cuts at the first recognized "On … wrote:" / "Original Message"
    divider, else at the first line of a contiguous run of ``>``-quoted lines that
    continues to the end. Leaves inline text untouched when there is no clear
    boundary.
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if _QUOTE_MARKERS.match(line):
            return "\n".join(lines[:i]).strip()
    for i, line in enumerate(lines):
        if line.lstrip().startswith(">") and all(
            rest.lstrip().startswith(">") or not rest.strip() for rest in lines[i:]
        ):
            return "\n".join(lines[:i]).strip()
    return text.strip()
