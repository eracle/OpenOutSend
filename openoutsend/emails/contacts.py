# openoutsend/emails/contacts.py
"""The contact: one person, and everything that passed with them.

A conversation is with a person, not inside a thread or a machine. Every message is
tied to the contact it concerns (``attach``), and their ``timeline`` is every turn with
them, on any box, in any thread, of any machine, oldest first. That is what an agent
writing to them reads (``core/agents/history.py``), so a "not now, try in March" said
in one sequence is read by every other.

Whose a message is:

- **Anything in a thread we sent into** is whoever that thread was written to. A
  thread is with one person, so an answer from their second address, and our answer
  to it, stay in the conversation they belong to.
- **A send that opens a thread** is its recipient's.
- **Received mail in a thread we never sent into** is its sender's.

A non-delivery report is nobody's (a daemon wrote it), and neither is mail from the
box itself.
"""
from __future__ import annotations

from email.utils import parseaddr

from openoutsend.emails.models import Contact, Direction, Kind, Message
from openoutsend.emails.models.maillog import TURN_KINDS


def normalize(address: str) -> str:
    """*address* as a contact is keyed: bare, lowercased."""
    return parseaddr(address or "")[1].strip().lower()


def contact_of(address: str) -> Contact | None:
    """The contact at *address*, if this store has exchanged mail with them."""
    return Contact.objects.filter(address=normalize(address)).first()


def timeline(address: str) -> list[Message]:
    """Every turn with the person at *address*, in the order it happened."""
    address = normalize(address)
    if not address:
        return []
    return list(
        Message.objects
        .filter(contact__address=address, kind__in=TURN_KINDS)
        .order_by("sent_at", "pk")
    )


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
        return _written_to_in(message) or _at(message.to_address)
    if message.kind == Kind.BOUNCE:
        return None
    sender = normalize(message.from_address)
    if not sender or sender == normalize(message.mailbox.from_address):
        return None
    return _written_to_in(message) or _at(sender)


def _written_to_in(message: Message) -> Contact | None:
    """Whoever the thread *message* is in was written to: the contact of our newest
    other send in it."""
    if not message.thread_id:
        return None
    ours = (
        Message.objects
        .filter(thread_id=message.thread_id, direction=Direction.OUTBOUND, contact__isnull=False)
        .exclude(pk=message.pk)
        .select_related("contact")
        .order_by("-sent_at", "-pk")
        .first()
    )
    return ours.contact if ours else None


def _at(address: str) -> Contact | None:
    address = normalize(address)
    if not address:
        return None
    return Contact.objects.get_or_create(address=address)[0]
