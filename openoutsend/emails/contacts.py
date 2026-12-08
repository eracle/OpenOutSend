# openoutsend/emails/contacts.py
"""The contact: one person, one product, and everything that passed between them.

A conversation is with a person about what is being sold to them, not inside a thread
or a machine. Every message is tied to the contact it concerns (``attach``), and their
``timeline`` is every turn with them about the product, on any box, in any thread, of
any machine, oldest first. That is what an agent writing to them reads
(``core/agents/history.py``), so a "not now, try in March" said in one sequence is read
by every other that sells the same thing.

**The product is the config's** (``SiteConfig.product_key``): every lookup by address
here is of the contact the run in force writes to. What someone told one seller is not
another's to read, so two products writing to one address share no message, no fact and
no owed answer. The suppression list is the one thing every product shares
(``leads/suppression.py``).

Whose a message is:

- **Anything in a thread we sent into** is whoever that thread was written to, about
  the product it was written about, whatever config is running. A thread is with one
  person, so an answer from their second address, and our answer to it, stay in the
  conversation they belong to.
- **A send that opens a thread** is its recipient's, for the config's product.
- **Received mail in a thread we never sent into** is its sender's, for the product of
  the box it came to (``_product_of_box``): one pass reads every box of the install.

A non-delivery report is nobody's (a daemon wrote it), and neither is mail from the
box itself.
"""
from __future__ import annotations

from email.utils import parseaddr

from django.utils import timezone

from openoutsend.core.config import current
from openoutsend.emails.models import Contact, Direction, Kind, Message
from openoutsend.emails.models.maillog import TURN_KINDS


def normalize(address: str) -> str:
    """*address* as a contact is keyed: bare, lowercased."""
    return parseaddr(address or "")[1].strip().lower()


# ── The contact at an address, for the product in force ──


def contact_of(address: str) -> Contact | None:
    """The contact at *address*, if this store has written to them about the product,
    heard from them, or is about to write."""
    return Contact.objects.filter(product=current().product_key, address=normalize(address)).first()


def ensure_contact(address: str) -> Contact | None:
    """The contact at *address*, made if there is none yet. ``None`` for no address."""
    address = normalize(address)
    if not address:
        return None
    return Contact.objects.get_or_create(product=current().product_key, address=address)[0]


def timeline(address: str) -> list[Message]:
    """Every turn with the person at *address* about the product, in the order it happened."""
    address = normalize(address)
    if not address:
        return []
    return list(
        Message.objects
        .filter(contact__product=current().product_key, contact__address=address,
                kind__in=TURN_KINDS)
        .order_by("sent_at", "pk")
    )


def owed_an_answer(address: str) -> Message | None:
    """The message of theirs the person at *address* is still owed an answer to, if any:
    their newest turn in the timeline, not closed, with no answer of ours after it.

    This is what the guard on every automated send reads, across the product's machines:
    nobody owed an answer gets a follow-up, a step or a one-off.
    """
    return unanswered(timeline(address))


def unanswered(turns) -> Message | None:
    """The newest of their messages among *turns*, oldest first, unless it was closed or
    an answer of ours follows it."""
    waiting = None
    for turn in turns:
        if not turn.is_outbound:
            waiting = turn if turn.closed_at is None else None
        elif waiting is not None and is_an_answer(turn):
            waiting = None
    return waiting


def is_an_answer(ours: Message) -> bool:
    """Whether a send of ours answers what they wrote before it.

    A step of a sequence (a send that records its ``step``) does not: it was going on
    its day whoever wrote. Neither does an email that opens its own thread, which is
    about something else, nor a send the receiver refused at the door, whose row records
    an attempt nobody received.
    """
    return ours.step is None and not ours.opens_its_thread and not ours.never_left


def close(message: Message) -> None:
    """Settle *message* of theirs with no answer: nobody is owed one for it, and no model
    is asked about it. One already closed keeps its time."""
    if message.closed_at is None:
        message.closed_at = timezone.now()
        message.save(update_fields=["closed_at"])


def owed_addresses() -> set[str]:
    """The address of everyone owed an answer about the product, for a caller with many
    to check."""
    wrote = (
        Contact.objects
        .filter(product=current().product_key,
                messages__direction=Direction.INBOUND, messages__kind=Kind.HUMAN_REPLY)
        .values_list("address", flat=True)
        .distinct()
    )
    return {address for address in wrote if owed_an_answer(address) is not None}


# ── Whose a message is ──


def attach(message: Message) -> Contact | None:
    """Tie *message* to the contact it concerns, once. Returns the contact, if it has one.

    Called when a send is recorded and when received mail is classified, after
    threading has placed it. A message already tied is left alone.
    """
    if message.contact_id:
        return message.contact
    contact = _contact_for(message)
    if contact is not None:
        message.contact = contact
        message.save(update_fields=["contact"])
    return contact


def _contact_for(message: Message) -> Contact | None:
    if message.direction == Direction.OUTBOUND:
        return _written_to_in(message) or ensure_contact(message.to_address)
    if message.kind == Kind.BOUNCE:
        return None
    sender = normalize(message.from_address)
    if not sender or sender == normalize(message.mailbox.from_address):
        return None
    return _written_to_in(message) or _stranger(sender, message.mailbox_id)


def _stranger(sender: str, mailbox_id: int) -> Contact:
    """The contact of someone who wrote to a box out of the blue."""
    return Contact.objects.get_or_create(product=_product_of_box(mailbox_id), address=sender)[0]


def _product_of_box(mailbox_id: int) -> str:
    """What a box sells: the product of the newest contact written to from it, or the
    config's for a box that has written to nobody."""
    contact = _last_written_to(Message.objects.filter(mailbox_id=mailbox_id))
    return contact.product if contact else current().product_key


def _written_to_in(message: Message) -> Contact | None:
    """Whoever the thread *message* is in was written to: the contact of our newest
    other send in it."""
    if not message.thread_id:
        return None
    return _last_written_to(Message.objects.filter(thread_id=message.thread_id).exclude(pk=message.pk))


def _last_written_to(messages) -> Contact | None:
    """The contact of our newest send among *messages*."""
    ours = (
        messages
        .filter(direction=Direction.OUTBOUND, contact__isnull=False)
        .select_related("contact")
        .order_by("-sent_at", "-pk")
        .first()
    )
    return ours.contact if ours else None
