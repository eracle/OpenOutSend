# openoutsend/emails/project.py
"""**project** — act on what a classified message means. No network, no bytes.

The third job, and the only one allowed to change anything outside the log: a
bounce becomes a ``DeliveryEvent`` against the send it killed, an opt-out
suppresses the person who asked. Everything it writes is derived from rows that
never move, so a corrected classification simply clears ``processed_at`` and the
projection is redone.

A ``human_reply`` is already a turn in its thread, and the deal it belongs to finds
it there (``machines/channel.py``): there is no second copy of the conversation to
keep in step. It is acted on in one case only: its own text carries the footer's
opt-out word (``asks_to_stop``), which suppresses the address like any other opt-out.

**A bounce that names a dead address ends the pursuit.** Only the receiver's own
explicit statement counts — the enhanced statuses in
``delivery_policy._DEAD_ADDRESS_STATUSES``, never the 5.7.x policy class, which is
about this box rather than the recipient. Everything else is recorded and left
alone, so a deferral and a full mailbox stay sendable. Whether a dead address may
later be *replaced* is untouched: suppression is keyed on the address, so a new one
found for the same person is sendable the moment it arrives.
"""
from __future__ import annotations

import logging
import re

from django.utils import timezone

from openoutsend.emails.models import DeliveryEvent, Direction, Kind, Message
from openoutsend.emails.sender import OPT_OUT_QUOTES, OPT_OUT_WORD, opt_out_line, opt_out_word

logger = logging.getLogger(__name__)

# "A word of its own", for a word that need not be Latin. ``\b`` cannot say this:
# it holds inside ``nonstop``, and in Chinese it matches nothing at all, so a
# ``\b退订\b`` footer would be honoured by no reply ever. Barring the Latin letters
# and digits either side instead covers both: it still refuses ``nonstop``, and
# ``请退订谢谢`` is read as the exit because a Chinese character is not one of them.
_EDGE_L = r"(?<![0-9A-Za-z])"
_EDGE_R = r"(?![0-9A-Za-z])"


def _opt_out_words() -> list[str]:
    """The words to honour, the configured one first.

    The built-in ``stop`` is always among them. A lead who has read English footers
    elsewhere answers ``stop`` out of habit, and reading one word too many costs a
    suppression nobody asked for; missing one costs a second unsolicited email and
    the complaint it earns. The two are not the same size.
    """
    configured = opt_out_word()
    words = [configured]
    if configured.lower() != OPT_OUT_WORD.lower():
        words.append(OPT_OUT_WORD)
    return words


def _word_pattern(word: str) -> re.Pattern:
    """*word* standing on its own, whatever the script it is written in."""
    return re.compile(rf"{_EDGE_L}{re.escape(word)}{_EDGE_R}", re.IGNORECASE)


def _invitation_pattern(word: str) -> re.Pattern:
    """Our own footer's invitation (``Reply "stop"``), as a client quotes it back.

    Only the quotes are required, not the ``reply`` that introduces them: the
    sentence is the operator's to reword, and a reworded one need not contain that
    word. What may not move is the pairing.
    """
    quote = re.escape(OPT_OUT_QUOTES)
    return re.compile(rf"[{quote}]{re.escape(word)}[{quote}]", re.IGNORECASE)


def _flatten(text: str) -> str:
    """Drop a client's ``> `` quote prefixes, then close every run of whitespace to one space.

    The collapsing is what lets the footer be matched as one sentence: a client wraps
    at 78 columns, so the spaces in what comes back are not in the places they went out
    in, and a reply that carries the footer unmarked would otherwise slip through.
    """
    text = re.sub(r"(?m)^\s*>+\s?", "", text)
    return re.sub(r"\s+", " ", text)


# Any Message-ID appearing anywhere in an NDR's bytes. A report quotes the failed
# message's headers in its own body parts, so the id we sent is in there even when
# the outer envelope carries no threading headers at all.
_ANY_MESSAGE_ID = re.compile(rb"<[^<>@\s]+@[^<>@\s]+>")

# The enhanced status inside a delivery-status part ("Status: 5.1.1").
_DSN_STATUS = re.compile(rb"^Status:\s*([245]\.\d{1,3}\.\d{1,3})", re.IGNORECASE | re.MULTILINE)


def project_pending(*, limit: int | None = None) -> int:
    """Act on every classified message nothing has acted on yet. Returns rows handled."""
    pending = (
        Message.objects.filter(processed_at__isnull=True)
        .exclude(kind="")
        .select_related("mailbox")
        .order_by("pk")
    )
    if limit is not None:
        pending = pending[:limit]

    handled = 0
    for message in pending:
        project(message)
        handled += 1
    if handled:
        logger.info("project: handled %d message(s)", handled)
    return handled


def project(message: Message) -> None:
    """Act on one message and stamp it processed."""
    if message.kind == Kind.BOUNCE:
        _record_bounce(message)
    elif message.kind == Kind.OPT_OUT:
        _honour_opt_out(message, "opt-out to the unsubscribe alias")
    elif message.kind == Kind.HUMAN_REPLY and asks_to_stop(message.body_text):
        _honour_opt_out(message, f'replied "{opt_out_word()}"')

    message.processed_at = timezone.now()
    message.save(update_fields=["processed_at"])


def _record_bounce(ndr: Message) -> None:
    """Raise a ``bounced`` event against the send this report is about, and stop
    mailing the address when the receiver says there is nobody there.

    An NDR whose original message cannot be identified still leaves its own row
    and is still counted as a bounce for the box; it just has no send to attach
    to. Losing the link is a gap in the arithmetic, not a reason to drop the fact.

    **Suppression hangs off the identified send, never off the report.** The address
    to stop mailing is the one *we wrote to*, which only the original message knows;
    a report arrives from a mailer-daemon, so suppressing its sender would put a
    postmaster on the list and leave the dead address live.
    """
    from openoutsend.emails.delivery_policy import Response, address_is_dead, stop_mailing

    original = _bounced_send(ndr)
    status = _dsn_status(ndr)
    if original is None:
        logger.warning("project: bounce %s on %s names no send we know",
                       ndr.message_id, ndr.mailbox.from_address)
        return

    DeliveryEvent.objects.create(
        message=original,
        status=DeliveryEvent.Status.BOUNCED,
        # A bounce is the receiver refusing the message, and it counts as pushback
        # for exactly that reason: it is the asynchronous half of a 5xx, and the
        # capacity ramp has to be able to feel it.
        response=Response.REFUSED,
        enhanced_status=status,
        detail=(ndr.subject or "")[:255],
        reported_by=ndr,
    )
    logger.warning("project: %s bounced (%s) — reported by %s",
                   original.to_address, status or "no status", ndr.message_id)

    if address_is_dead(status):
        ended = stop_mailing(original.to_address, status)
        logger.warning("project: %s is undeliverable (%s) — %d open deal(s) ended",
                       original.to_address, status, ended)


def _bounced_send(ndr: Message) -> Message | None:
    """The outbound message an NDR is reporting on, or None.

    Looks at every id the report names — in its threading headers *and* anywhere
    in its bytes, since a report quotes the failed message's headers in a body
    part — and keeps the one that is a send from this box.
    """
    named = list(ndr.references_ids or [])
    if ndr.in_reply_to:
        named.append(ndr.in_reply_to)
    if ndr.raw:
        named.extend(
            found.decode("utf-8", "replace").strip("<>")
            for found in _ANY_MESSAGE_ID.findall(bytes(ndr.raw))
        )
    if not named:
        return None
    return (
        Message.objects
        .filter(mailbox_id=ndr.mailbox_id, direction=Direction.OUTBOUND, message_id__in=named)
        .order_by("-sent_at")
        .first()
    )


def _dsn_status(ndr: Message) -> str:
    """The enhanced status the report carries ("5.1.1"), or ""."""
    if not ndr.raw:
        return ""
    match = _DSN_STATUS.search(bytes(ndr.raw))
    return match.group(1).decode() if match else ""


def asks_to_stop(own_text: str) -> bool:
    """Whether a reply's own text carries the word every email's footer offers as the exit.

    *own_text* is what they wrote, the quoted history already stripped
    (``parsing.body_text``). Not every client marks what it quotes, so our own footer
    can survive that. It is taken out here in two passes — the whole sentence, then
    the word alone between any quotes — before the word is looked for, so a reply
    that only quotes us back asks for nothing, whatever language the footer is in and
    whichever word it names. The word anywhere in what is left counts, as a word of
    its own: somebody who writes "please stop" is using the exit they were given. Any
    other wording of the same wish is read by the model once the deal is in its
    conversation.
    """
    text = _flatten(own_text or "")
    # 1) The whole footer, in a reply whose client did not mark it as a quote. Taken
    #    out first, so the word inside it is not read as the sender's own answer —
    #    and a reply that is nothing but our footer is an echo, not an answer.
    footer = _flatten(opt_out_line()).strip()
    if footer and footer in text:
        text = text.replace(footer, " ")
        if not text.strip():
            return False
    # 2) Only the word, back between the quotes the footer put it in. A reply that is
    #    nothing but that word is an answer: they typed the exit we offered, quote
    #    marks included, rather than pasting our sentence back at us.
    stripped = text
    for word in _opt_out_words():
        stripped = _invitation_pattern(word).sub(" ", stripped)
    if text.strip() and not stripped.strip():
        return True
    return any(_word_pattern(word).search(stripped) for word in _opt_out_words())


def _honour_opt_out(message: Message, reason: str) -> None:
    """Suppress the address this opt-out came from, for good.

    Enforcement is address-level and terminal: the list outlives the deals it ends,
    so no later ingest can resurrect somebody who asked to stop.
    """
    from openoutsend.leads.suppression import suppress_email

    if not message.from_address:
        return
    ended = suppress_email(message.from_address, reason=reason)
    logger.info("project: opt-out from %s — %d open deal(s) ended",
                message.from_address, ended)
