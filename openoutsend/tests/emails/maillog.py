# tests/emails/maillog.py
"""Builders for mail-log rows — what a test needs to stand a conversation up.

Kept out of the fake IMAP server on purpose: most tests about the log never go
near a mailbox, because the log is exactly the thing that no longer needs one.
"""
from __future__ import annotations

from django.utils import timezone

from openoutsend.emails.models import (
    DeliveryEvent,
    Direction,
    FolderCoverage,
    Kind,
    Mailbox,
    Message,
    Thread,
)


def mailbox(address: str = "sender@corp.com", *, watching: bool = True, **kwargs) -> Mailbox:
    """A connected mailbox.

    ``watching`` gives it INBOX coverage at UID 0 — a box that was connected
    *before* the mail a test is about arrived. Without it the first pass starts at
    the folder's high-water mark instead, which is the real first-sight rule (a
    connected Gmail box is not mirrored back through its history) and is tested on
    its own in ``test_sync.py``.
    """
    box = Mailbox.objects.create(
        username=address, password="pw", from_address=address, **kwargs,
    )
    if watching:
        FolderCoverage.objects.create(mailbox=box, folder="INBOX", uidvalidity=1)
    return box


def outbound(box, *, thread=None, to="lead@acme.com", message_id=None,
             body="Hi there", sent_at=None, subject="Quick question",
             step=None, prompt="") -> Message:
    """One send, as ``sender.py`` writes it: classified, processed, in a thread.

    ``step`` is the sequence step it sent — ``0`` for an opener — and ``None`` for a
    follow-up or a reply, which is what the planner counts follow-ups by.
    """
    now = sent_at or timezone.now()
    thread = thread or Thread.objects.create(mailbox=box)
    return _in_its_timeline(Message.objects.create(
        mailbox=box,
        thread=thread,
        direction=Direction.OUTBOUND,
        message_id=message_id or f"out-{Message.objects.count()}@corp.com",
        from_address=box.from_address,
        to_address=to,
        subject=subject,
        body_text=body,
        step=step,
        prompt=prompt,
        sent_at=now,
        kind=Kind.OUTBOUND,
        classified_at=now,
        processed_at=now,
    ))


def inbound(box, *, thread=None, sender="lead@acme.com", message_id=None,
            body="Sure, happy to chat.", kind=Kind.HUMAN_REPLY, sent_at=None,
            in_reply_to="", references=None, processed=True) -> Message:
    """One received message, already classified — the state after a mail pass."""
    now = sent_at or timezone.now()
    return _in_its_timeline(Message.objects.create(
        mailbox=box,
        thread=thread,
        direction=Direction.INBOUND,
        message_id=message_id or f"in-{Message.objects.count()}@acme.com",
        from_address=sender,
        to_address=box.from_address,
        body_text=body,
        sent_at=now,
        received_at=now,
        in_reply_to=in_reply_to,
        references_ids=references or [],
        kind=kind,
        classified_at=now,
        processed_at=now if processed else None,
    ))


def answer(theirs, **options) -> Message:
    """Our answer to *theirs*, sent in its thread."""
    options = {"to": theirs.from_address, "body": "Here is the answer.", **options}
    return outbound(theirs.mailbox, thread=theirs.thread, **options)


def _in_its_timeline(message: Message) -> Message:
    """*message*, tied to its contact as a send or a classification ties it."""
    from openoutsend.emails import contacts

    contacts.attach(message)
    return message


def accepted(message) -> DeliveryEvent:
    return DeliveryEvent.objects.create(
        message=message, status=DeliveryEvent.Status.ACCEPTED, smtp_code=250,
    )


def bounced(message, *, response="refused") -> DeliveryEvent:
    return DeliveryEvent.objects.create(
        message=message, status=DeliveryEvent.Status.BOUNCED, response=response,
        enhanced_status="5.1.1",
    )
