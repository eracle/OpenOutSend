# tests/emails/test_contacts.py
"""The contact: every message tied to the person it concerns, and their timeline read
across every box, thread and machine."""
from datetime import UTC, datetime, timedelta

import pytest

from openoutsend.emails import contacts
from openoutsend.emails.models import Contact, Kind, Message, Thread
from openoutsend.tests.emails import maillog

pytestmark = pytest.mark.django_db

LEAD = "lead@acme.com"


def _at(day: int):
    return datetime(2026, 3, day, 10, tzinfo=UTC)


@pytest.fixture
def box():
    return maillog.mailbox()


def test_a_send_is_its_recipients_whatever_the_case_of_the_address(box):
    sent = maillog.outbound(box, to="Lead@Acme.com")

    assert sent.contact.address == LEAD
    assert contacts.contact_of(" LEAD@acme.com ") == sent.contact


def test_the_timeline_spans_every_thread_machine_and_box_oldest_first(box):
    other_box = maillog.mailbox("second@corp.com")
    recheck = Thread.objects.create(mailbox=box, machine="customers", entity="7")
    one_off = Thread.objects.create(mailbox=other_box, machine="deal-announcement", entity="3")
    first = maillog.outbound(box, thread=recheck, sent_at=_at(1))
    reply = maillog.inbound(box, thread=recheck, body="Not now, try in March.", sent_at=_at(2))
    later = maillog.outbound(other_box, thread=one_off, sent_at=_at(9))
    maillog.outbound(box, to="someone@else.com", sent_at=_at(3))

    assert contacts.timeline(LEAD) == [first, reply, later]
    assert Contact.objects.filter(address=LEAD).count() == 1


def test_only_turns_are_in_it(box):
    sent = maillog.outbound(box, sent_at=_at(1))
    maillog.inbound(box, thread=sent.thread, kind=Kind.AUTO_REPLY, sent_at=_at(2))
    maillog.inbound(box, thread=sent.thread, kind=Kind.OPT_OUT, sent_at=_at(3))

    assert contacts.timeline(LEAD) == [sent]


def test_someone_we_never_exchanged_mail_with_has_no_timeline(box):
    maillog.outbound(box)

    assert contacts.timeline("nobody@else.com") == []
    assert contacts.timeline("") == []
    assert contacts.contact_of("nobody@else.com") is None


def test_an_answer_from_another_address_is_in_the_timeline_of_whoever_we_wrote_to(box):
    sent = maillog.outbound(box, sent_at=_at(1))
    reply = maillog.inbound(box, thread=sent.thread, sender="assistant@acme.com", sent_at=_at(2))
    answer = maillog.outbound(box, thread=sent.thread, to="assistant@acme.com",
                              sent_at=_at(2) + timedelta(hours=1))

    assert contacts.timeline(LEAD) == [sent, reply, answer]
    assert contacts.contact_of("assistant@acme.com") is None


def test_a_bounce_and_mail_from_the_box_itself_are_nobodys(box):
    sent = maillog.outbound(box)
    bounce = maillog.inbound(box, thread=sent.thread, sender="mailer-daemon@acme.com",
                             kind=Kind.BOUNCE)
    own = maillog.inbound(box, thread=sent.thread, sender=box.from_address, kind=Kind.UNRELATED)

    assert bounce.contact is None and own.contact is None
    assert not Contact.objects.exclude(address=LEAD).exists()


def test_a_message_already_tied_is_left_alone(box):
    sent = maillog.outbound(box)
    sent.to_address = "changed@acme.com"

    assert contacts.attach(sent).address == LEAD


def test_the_mail_already_in_a_store_gets_its_contacts_when_the_table_arrives(box):
    """The migration ties stored mail by the rule every later message is tied by."""
    from importlib import import_module

    from django.apps import apps

    sent = maillog.outbound(box, sent_at=_at(1))
    reply = maillog.inbound(box, thread=sent.thread, sender="assistant@acme.com", sent_at=_at(2))
    answer = maillog.outbound(box, thread=sent.thread, to="assistant@acme.com", sent_at=_at(3))
    bounce = maillog.inbound(box, thread=sent.thread, sender="mailer-daemon@acme.com",
                             kind=Kind.BOUNCE)
    stranger = maillog.inbound(box, sender="Stranger@Else.com", kind=Kind.UNRELATED)
    Message.objects.update(contact=None)
    Contact.objects.all().delete()

    import_module("openoutsend.emails.migrations.0009_contact").tie_stored_mail_to_contacts(apps, None)

    assert contacts.timeline(LEAD) == [sent, reply, answer]
    bounce.refresh_from_db()
    stranger.refresh_from_db()
    assert bounce.contact is None
    assert stranger.contact.address == "stranger@else.com"
    assert Contact.objects.count() == 2
