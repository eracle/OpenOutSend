"""The channel a machine sends over: the threads kept against one entity, and an answer.

A thread carries the machine and the entity that opened it (`Thread.machine`,
`Thread.entity`), so that entity's next follow-up goes in it and not under another's
subject. It gives an answer its subject and its headers, and nothing else: who answers a
person, what waits for an answer and what the answer is written from are the contact's
(`emails/contacts.py`), whichever thread they wrote in.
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


def has_written(machine: str, entity: str) -> bool:
    """Whether they ever wrote in a thread kept against *entity*, answered or not."""
    return any(not turn.is_outbound for thread in threads_of(machine, entity) for turn in thread.turns())


def opens_a_thread(machine: str, entity: str) -> bool:
    """Whether the next email to *entity* goes under a subject of its own: there is no
    thread kept against them, or the newest holds nothing we sent."""
    newest = threads_of(machine, entity).last()
    return newest is None or _our_first(newest) is None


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
    """Send *body* as the answer to *message*, in its thread, from the box it reached.

    It answers whatever they wrote before *message* too, in any thread. When they have
    written again since, nothing is sent and it raises: whoever wrote *body* had not read
    that. A refused send raises (`sender.Refused`), and *message* goes on waiting. Mail that
    was filed ``unrelated`` is a turn once it is answered.
    """
    from openoutsend.emails.contacts import wrote_since
    from openoutsend.emails.models import Kind
    from openoutsend.emails.threads import message_ids
    from openoutsend.errors import OutsendError

    if (newer := wrote_since(message)) is not None:
        raise OutsendError(f"{message.from_address} has written again since message {message.pk}: "
                           f"read message {newer.pk}, and answer that one")
    thread = message.thread
    chain = message_ids(thread)
    sent = _send(
        thread.mailbox, message.from_address, _reply_subject(thread), body,
        thread=thread, prompt=prompt, unsubscribe_url=unsubscribe_url,
        in_reply_to=chain[-1] if chain else None,
        references=" ".join(chain) or None,
    )
    if message.kind == Kind.UNRELATED:
        message.kind = Kind.HUMAN_REPLY
        message.save(update_fields=["kind"])
    return sent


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
    from openoutsend.emails.parsing import decoded_subject

    opener = _our_first(thread)
    if opener is None and ours:
        return ours
    if opener is None:
        opener = thread.messages.order_by("sent_at", "pk").first()
    subject = decoded_subject(opener.subject) if opener else ""
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _our_first(thread) -> Message | None:
    """The first email we sent in *thread*, or ``None``."""
    from openoutsend.emails.models import Direction

    return thread.turns().filter(direction=Direction.OUTBOUND).first()
