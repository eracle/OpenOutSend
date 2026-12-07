# tests/emails/test_contacts.py
"""The contact: every message tied to the person and the product it concerns, and their
timeline read across every box, thread and machine that sells it."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from openoutsend.core.config import configured
from openoutsend.emails import contacts
from openoutsend.emails.models import Contact, Kind, Thread
from openoutsend.leads.suppression import is_suppressed, suppress_email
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


# ── Two products ──────────────────────────────────────────────────

LEADS, PAYROLL = {"product_key": "leads"}, {"product_key": "payroll"}


@pytest.fixture
def two_products(box):
    """One person two products have written to from their own boxes, who answered one."""
    payroll_box = maillog.mailbox("desk@payroll.com")
    with configured(LEADS):
        about_leads = maillog.outbound(box, sent_at=_at(1))
    with configured(PAYROLL):
        about_payroll = maillog.outbound(payroll_box, sent_at=_at(2))
    # One pass reads every box, so the answer to one is stored while the other's config runs.
    with configured(PAYROLL):
        reply = maillog.inbound(box, thread=about_leads.thread, sent_at=_at(3))
    return SimpleNamespace(about_leads=about_leads, about_payroll=about_payroll, reply=reply,
                           payroll_box=payroll_box)


def test_two_products_writing_to_one_address_share_no_message(two_products):
    with configured(LEADS):
        assert contacts.timeline(LEAD) == [two_products.about_leads, two_products.reply]
    with configured(PAYROLL):
        assert contacts.timeline(LEAD) == [two_products.about_payroll]
    assert Contact.objects.filter(address=LEAD).count() == 2


def test_an_answer_is_owed_only_by_the_product_they_wrote_to(two_products):
    with configured(LEADS):
        assert contacts.owed_an_answer(LEAD) == two_products.reply
        assert contacts.owed_addresses() == {LEAD}
    with configured(PAYROLL):
        assert contacts.owed_an_answer(LEAD) is None
        assert contacts.owed_addresses() == set()


def test_a_stop_said_to_one_product_holds_for_every_other(two_products):
    with configured(LEADS):
        suppress_email(LEAD, reason="asked to stop")
    with configured(PAYROLL):
        assert is_suppressed(LEAD)


def test_our_answer_in_a_thread_stays_with_its_product_whatever_config_runs(box, two_products):
    with configured(PAYROLL):
        answer = maillog.outbound(box, thread=two_products.about_leads.thread, sent_at=_at(4))

    assert answer.contact == two_products.about_leads.contact


def test_a_strangers_mail_is_for_the_product_of_the_box_it_came_to(two_products):
    with configured(LEADS):
        mail = maillog.inbound(two_products.payroll_box, sender="stranger@else.com", kind=Kind.UNRELATED)

    assert mail.contact.product == "payroll"


def test_a_strangers_mail_to_a_box_that_wrote_to_nobody_is_for_the_configs_product(box):
    with configured(PAYROLL):
        mail = maillog.inbound(box, sender="stranger@else.com", kind=Kind.UNRELATED)

    assert mail.contact.product == "payroll"