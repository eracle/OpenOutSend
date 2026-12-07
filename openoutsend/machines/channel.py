"""The channel a machine sends and is answered over: the threads kept against one entity.

A thread carries the machine and the entity it belongs to (`Thread.machine`,
`Thread.entity`), written when the entity's first email opens it, so a reply finds
whoever is waiting for it. What is incoming is read off the mail log, never stored:
a thread's newest turn of theirs with no answer of ours after it.

The threads say who answers, not what is read: what a turn is written from is the
person's whole timeline, across every machine that sells the same product
(`emails/contacts.py`).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

# The models are imported where they are used: a host declares its machines when its
# modules load, before it has started Django (`openoutsend.setup()`).
if TYPE_CHECKING:
    from openoutsend.emails.models import Message


def threads_of(machine: str, entity: str):
    """The threads kept against *entity* of *machine*, oldest first."""
    from openoutsend.emails.models import Thread

    return Thread.objects.filter(machine=machine, entity=str(entity)).order_by("pk")


def incoming(machine: str, entity: str, *, left: frozenset = frozenset()) -> Message | None:
    """The message waiting for an answer: a thread's newest turn of theirs that nothing
    of ours has answered since.

    A step of a sequence (a send that records its ``step``) is not an answer: it was
    going on its day whoever wrote, so whoever wrote before it is still owed one.
    Turns only, so a bounce or an out-of-office is never one. With several threads
    waiting, the one stored first. *left* are the ids of the messages left for a
    person, which wait for that person and not for this.
    """
    waiting = []
    for thread in threads_of(machine, entity):
        unanswered = _unanswered(thread)
        if unanswered is not None and unanswered.pk not in left:
            waiting.append(unanswered)
    return min(waiting, key=lambda message: message.pk) if waiting else None


def has_written(machine: str, entity: str) -> bool:
    """Whether they ever wrote in a thread kept against *entity*, answered or not."""
    return any(not turn.is_outbound for thread in threads_of(machine, entity) for turn in thread.turns())


def opens_a_thread(machine: str, entity: str) -> bool:
    """Whether the next email to *entity* goes under a subject of its own: there is no
    thread kept against them, or the newest holds nothing we sent."""
    newest = threads_of(machine, entity).last()
    return newest is None or _our_first(newest) is None


def _unanswered(thread) -> Message | None:
    """*thread*'s newest turn of theirs, unless an answer of ours follows it."""
    from openoutsend.emails.contacts import is_an_answer

    unanswered = None
    for turn in thread.turns().select_related("thread__mailbox"):
        if not turn.is_outbound:
            unanswered = turn
        elif unanswered is not None and is_an_answer(turn):
            unanswered = None
    return unanswered


def open_thread(machine: str, entity: str, mailbox, to_address: str, subject: str, body: str,
                *, prompt: str = "", unsubscribe_url: str = "", step=None, sequence: str = "") -> Message:
    """Send the email that opens a thread kept against *entity*; returns its row.

    The thread is made first, so the send is in it from the row it writes. A refused
    send raises (`sender.Refused`) inside the caller's transaction, which takes the
    thread back with it. *step* and *sequence* are the file it is and its folder's name,
    for an email that is one.
    """
    from openoutsend.emails.models import Thread

    thread = Thread.objects.create(mailbox=mailbox, machine=machine, entity=str(entity))
    return _send(mailbox, to_address, subject, body, thread=thread, prompt=prompt,
                 unsubscribe_url=unsubscribe_url, step=step, sequence=sequence)


def answer(message: Message, body: str, *, prompt: str = "", unsubscribe_url: str = "") -> Message:
    """Send *body* as the answer to *message*, in its thread, from the box it reached."""
    from openoutsend.emails.threads import message_ids

    thread = message.thread
    chain = message_ids(thread)
    return _send(
        thread.mailbox, message.from_address, _reply_subject(thread), body,
        thread=thread, prompt=prompt, unsubscribe_url=unsubscribe_url,
        in_reply_to=chain[-1] if chain else None,
        references=" ".join(chain) or None,
    )


def follow_up(machine: str, entity: str, to_address: str, body: str, *, prompt: str = "",
              unsubscribe_url: str = "", subject: str = "", step=None, sequence: str = "") -> Message:
    """Send *body* to *to_address* in the newest thread kept against *entity*, from its box.

    A follow-up goes under a thread that exists: whoever puts an entity in a
    conversation opens one first (`open_thread`). *subject* is what it goes under
    when that thread holds nothing we sent. *step* and *sequence* are as for `open_thread`.
    """
    from openoutsend.emails.threads import message_ids
    from openoutsend.errors import OutsendError

    thread = threads_of(machine, entity).select_related("mailbox").last()
    if thread is None:
        raise OutsendError(f"{machine}:{entity} has no thread to follow up in")
    chain = message_ids(thread)
    return _send(
        thread.mailbox, to_address, _reply_subject(thread, subject), body,
        thread=thread, prompt=prompt, unsubscribe_url=unsubscribe_url, step=step, sequence=sequence,
        in_reply_to=chain[-1] if chain else None,
        references=" ".join(chain) or None,
    )


def _send(mailbox, to_address, subject, body, **options) -> Message:
    from openoutsend.core.operator import get_active_user
    from openoutsend.emails.sender import operator_bcc, send_email

    operator = get_active_user()
    return send_email(mailbox, to_address, subject, body,
                      bcc=operator_bcc(operator) if operator else None, **options)


def _reply_subject(thread, ours: str = "") -> str:
    """``Re:`` the subject the thread opened with, without stacking a second ``Re:``.

    The opener is our first send in it. A thread with none (they wrote first, or
    answered mail sent from outside the store) goes under *ours* when the caller has a
    subject of its own, since what they wrote under may be anything, a sign-in code
    included; with none it takes their first message's subject, decoded, since a
    received subject is stored as it came.
    """
    opener = _our_first(thread)
    if opener is None and ours:
        return ours
    if opener is None:
        opener = thread.messages.order_by("sent_at", "pk").first()
    subject = _decoded(opener.subject) if opener else ""
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _our_first(thread) -> Message | None:
    """The first email we sent in *thread*, or ``None``."""
    from openoutsend.emails.models import Direction

    return thread.turns().filter(direction=Direction.OUTBOUND).first()


def _decoded(subject: str) -> str:
    """*subject* with any RFC 2047 encoded words read back to text."""
    from email.header import decode_header, make_header

    return str(make_header(decode_header(subject)))
