# openoutsend/emails/contacts.py
"""The contact: one person, one product, and everything that passed between them.

A conversation is with a person about what is being sold to them, not inside a thread
or a machine. Every message is tied to the contact it concerns (``attach``), and their
``timeline`` is every turn with them about the product, on any box, in any thread, of
any machine, oldest first. That is what an agent writing to them reads
(``core/agents/history.py``), so a "not now, try in March" said in one sequence is read
by every other that sells the same thing.

**When their last message needs a reply, it gets one, written from the whole history**
(``waiting``). It needs one until a reply of ours follows it, in whatever thread, or until
it is closed as needing none (``close``). So a reply covers everything they wrote before
it. A step, an email that opens its own thread and a send the receiver refused are no
reply (``is_an_answer``). What came last is told by the order things were stored in, never
by the date an email carries: one written before our reply and read after it was not
read by whoever replied.

**Each contact has one answerer**, an entity of one machine, or nobody, and then a person
answers. A machine that answers replies claims a contact with its first email to them,
a host may take one over, and an entity that ends releases its own. Which thread they
wrote in decides nothing.

**An entity's contacts are the one at its address and any it answers at another**
(``contacts_of``): an address may be corrected while a message from the old one waits.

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

from collections.abc import Callable
from email.utils import parseaddr

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from openoutsend.core.config import current
from openoutsend.emails.models import Contact, DeliveryEvent, Direction, Kind, Message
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


def contacts_of(address: str, *, answered_by: tuple | None = None):
    """The contacts of the person at *address* about the product: the one there and, with
    *answered_by*, a machine's name and an entity, any other that entity answers, one at an
    address they had before it was corrected."""
    theirs = Q(address=normalize(address)) & ~Q(address="")
    if answered_by is not None:
        machine, entity = answered_by
        theirs |= Q(answerer_machine=machine, answerer_entity=str(entity))
    return Contact.objects.filter(theirs, product=current().product_key)


def timeline(address: str, *, answered_by: tuple | None = None) -> list[Message]:
    """Every turn with the person at *address* about the product (``contacts_of``), in the
    order it happened."""
    return list(
        Message.objects
        .filter(contact__in=contacts_of(address, answered_by=answered_by), kind__in=TURN_KINDS)
        .order_by("sent_at", "pk")
    )


# ── What waits for an answer ──

# What a send the receiver refused at the door records (``delivery_policy.record_failure``).
_REFUSED_AT_SEND = (
    DeliveryEvent.Status.DEFERRED, DeliveryEvent.Status.REJECTED, DeliveryEvent.Status.ERROR,
)


def waiting(address: str | None = None, *, answered_by: tuple | None = None):
    """The messages that wait for a reply about the product, at most one per contact, in the
    order they reached us: of the person at *address* (``contacts_of``), or everyone's when
    none is given.

    A contact's is the last thing they wrote, unless it was closed or a reply of ours
    followed it. A bounce or an out-of-office is nothing they wrote.
    """
    messages = _unanswered().filter(contact__product=current().product_key)
    if address is not None:
        messages = messages.filter(contact__in=contacts_of(address, answered_by=answered_by))
    return messages.select_related("contact", "thread__mailbox").order_by("pk")


def _unanswered():
    """The last message of each contact's, where it was not closed and no reply of ours
    followed it. One closed later covers it, an opt-out among them."""
    theirs = Q(direction=Direction.INBOUND, kind=Kind.HUMAN_REPLY)
    since = Message.objects.filter(contact=OuterRef("contact"), pk__gt=OuterRef("pk"))
    return (
        Message.objects
        .filter(theirs, closed_at__isnull=True)
        .exclude(Exists(since.filter(theirs | Q(closed_at__isnull=False))))
        .exclude(Exists(_replies(since)))
    )


def _replies(messages):
    """The ones among *messages* that are a reply of ours to what they wrote before it.

    A step of a sequence (a send that records its ``step``) is none: it was going on its
    day whoever wrote. Neither is an email that opens its own thread, which is about
    something else, nor a send the receiver refused at the door, whose row records an
    attempt nobody received.
    """
    events = DeliveryEvent.objects.filter(message=OuterRef("pk"))
    return messages.filter(
        Exists(Message.objects.filter(thread=OuterRef("thread"), pk__lt=OuterRef("pk"))),
        ~Exists(events.filter(status__in=_REFUSED_AT_SEND))
        | Exists(events.filter(status=DeliveryEvent.Status.ACCEPTED)),
        direction=Direction.OUTBOUND, step__isnull=True,
    )


def is_an_answer(ours: Message) -> bool:
    """Whether the send *ours* is a reply to what they wrote before it (``_replies``)."""
    return _replies(Message.objects.filter(pk=ours.pk)).exists()


def wrote_since(message: Message) -> Message | None:
    """What the same person wrote after *message* that waits for a reply, if anything: a
    reply to *message* would pass for one to it."""
    if message.contact_id is None:
        return None
    return _unanswered().filter(contact=message.contact_id, pk__gt=message.pk).first()


def owed_an_answer(address: str, *, answered_by: tuple | None = None) -> Message | None:
    """The message of the person at *address* (``contacts_of``) that waits for an answer, if
    any.

    This is what the guard on every automated send reads, across the product's machines:
    nobody owed an answer gets a follow-up, a step or a one-off.
    """
    return waiting(address, answered_by=answered_by).last()


def owed_addresses() -> set[str]:
    """The address of everyone owed an answer about the product."""
    return set(waiting().order_by().values_list("contact__address", flat=True).distinct())


def who_is_owed() -> Callable[..., bool]:
    """``owed_an_answer`` for a caller with many to check: one query now, and a function of
    the same arguments that says whether they are owed one."""
    owed = set(waiting().order_by().values_list(
        "contact__address", "contact__answerer_machine", "contact__answerer_entity").distinct())
    addresses = {address for address, _, _ in owed}
    answerers = {(machine, entity) for _, machine, entity in owed if machine}

    def is_owed(address: str, *, answered_by: tuple | None = None) -> bool:
        if normalize(address) in addresses:
            return True
        return answered_by is not None and (answered_by[0], str(answered_by[1])) in answerers

    return is_owed


def close(message: Message) -> None:
    """Say *message* of theirs needs no reply, nor anything they wrote before it: nobody is
    owed one, and no model is asked about it. One already closed keeps its time."""
    if message.closed_at is None:
        message.closed_at = timezone.now()
        message.save(update_fields=["closed_at"])


# ── Who answers them ──


def claim(address: str, machine: str, entity) -> bool:
    """Make *entity* of *machine* the one who answers the person at *address*, if nobody is.
    Whether it is now."""
    contact = ensure_contact(address)
    if contact is None:
        return False
    Contact.objects.filter(pk=contact.pk, answerer_machine="").update(
        answerer_machine=machine, answerer_entity=str(entity))
    return Contact.objects.filter(
        pk=contact.pk, answerer_machine=machine, answerer_entity=str(entity)).exists()


def take_over(address: str, machine: str, entity) -> None:
    """Make *entity* of *machine* the one who answers the person at *address*, whoever was."""
    contact = ensure_contact(address)
    if contact is not None:
        Contact.objects.filter(pk=contact.pk).update(answerer_machine=machine, answerer_entity=str(entity))


def release(machine: str, entity) -> None:
    """Leave nobody to answer whoever *entity* of *machine* answered: it is over."""
    (Contact.objects
     .filter(answerer_machine=machine, answerer_entity=str(entity))
     .update(answerer_machine="", answerer_entity=""))


def sender_is_answered(message: Message) -> bool:
    """Whether somebody answers whoever sent the received *message*, about the product of the
    box it came to: what they write there is part of the conversation, in a thread of their
    own too."""
    return (
        Contact.objects
        .filter(product=_product_of_box(message.mailbox_id), address=normalize(message.from_address))
        .exclude(answerer_machine="")
        .exists()
    )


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
