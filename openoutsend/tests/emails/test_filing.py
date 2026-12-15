# tests/emails/test_filing.py
"""**file** — a message the headers could not place, put in the conversation it belongs to.

The caller knows whose answer it is (it sent the mail being answered); this side only
moves it, and the ordinary reading of a thread we sent into does the rest.
"""
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from openoutsend.emails import contacts, parsing
from openoutsend.emails.classify import classify, classify_pending
from openoutsend.emails.filing import file_message
from openoutsend.emails.models import Kind, Message, Thread
from openoutsend.emails.sync import record
from openoutsend.errors import OutsendError
from openoutsend.leads.lifecycle import machine_of
from openoutsend.leads.states import CLOSING, awaiting, machine_name
from openoutsend.planner import conversations_waiting
from openoutsend.tests.emails import maillog
from openoutsend.tests.emails.fake_imap import auto_reply, message
from openoutsend.tests.factories import DealFactory, LeadFactory, answering, sequence_folder

SENDER = "s@infra.com"
CUSTOMER = "p@corp.com"
# The address the customer answers from, which this install never wrote to.
ELSEWHERE = "p@home.com"


def _box():
    return maillog.mailbox(SENDER)


def _deal(box, *, lead=None, sequence="cold", created_at=None, state=CLOSING):
    """A deal we emailed before the customer's message arrived, its thread kept against it."""
    sent = maillog.outbound(box, to=CUSTOMER, subject="Hi",
                            sent_at=datetime(2026, 3, 1, tzinfo=UTC))
    deal = DealFactory(
        lead=lead or LeadFactory(lead_id="sample-7", email=CUSTOMER),
        state=state, mailbox=box, email_subject="Hi", thread=sent.thread,
        sequence=sequence, **({"created_at": created_at} if created_at else {}),
    )
    Thread.objects.filter(pk=sent.thread_id).update(
        machine=machine_name(deal.sequence), entity=str(deal.pk))
    return answering(deal)


@pytest.fixture
def sample_to_order(tmp_path):
    """A second sequence the same lead is enrolled in."""
    return sequence_folder(tmp_path, "sample-to-order", {
        "0-sample.txt.j2": "Subject: Ten leads\n\nHere they are.\n"})


def _received(box, *rows) -> Message:
    """Store *rows* as a resend box does, which keeps whatever reaches it, and read them."""
    for _, raw in rows:
        msg = parsing.parse(raw)
        record(box, msg, parsing.message_id_of(msg, raw), raw, folder="resend")
    classify_pending()
    return Message.objects.filter(direction="in").order_by("-pk").first()


@pytest.mark.django_db
class TestFiling:
    def test_an_answer_to_mail_we_did_not_send_joins_the_conversation(self):
        box = _box()
        deal = _deal(box)
        row = _received(box, message(7, to=SENDER, sender=ELSEWHERE,
                                     in_reply_to="<sample@resend.dev>"))
        assert row.kind == Kind.UNRELATED

        filed = file_message("<m7@corp.com>", "sample-7")

        assert filed.kind == Kind.HUMAN_REPLY
        assert filed.thread_id == deal.thread_id

    def test_it_joins_the_timeline_of_whoever_the_thread_was_written_to(self):
        box = _box()
        _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))
        assert contacts.timeline(ELSEWHERE) == []

        filed = file_message("m7@corp.com", "sample-7")

        assert contacts.timeline(CUSTOMER)[-1] == filed

    def test_the_deals_conversation_sees_it_waiting_for_an_answer(self):
        box = _box()
        deal = _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE,
                               in_reply_to="<sample@resend.dev>"))
        assert machine_of(deal).incoming(deal) is None

        filed = file_message("<m7@corp.com>", "sample-7")

        assert machine_of(deal).incoming(deal) == filed
        assert conversations_waiting() == [deal]

    def test_one_filed_during_the_steps_waits_for_its_answer_there(self):
        """Filing never moves the deal: the message is answered in the state it rests in."""
        box = _box()
        deal = _deal(box, state=awaiting(0))
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))

        filed = file_message("m7@corp.com", "sample-7")

        assert deal.state == awaiting(0)
        assert conversations_waiting() == [deal]
        assert machine_of(deal).incoming(deal) == filed

    def test_its_own_thread_moves_with_it(self):
        box = _box()
        deal = _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE,
                               in_reply_to="<sample@resend.dev>"),
                  message(8, to=SENDER, sender=ELSEWHERE, in_reply_to="<m7@corp.com>"))

        file_message("m8@corp.com", "sample-7")

        assert set(deal.thread.messages.filter(direction="in")
                   .values_list("kind", flat=True)) == {Kind.HUMAN_REPLY}
        assert deal.thread.messages.filter(direction="in").count() == 2

    def test_it_joins_the_newest_deal(self, sample_to_order):
        box = _box()
        older = _deal(box, created_at=datetime(2026, 3, 1, tzinfo=UTC))
        newer = _deal(box, lead=older.lead, sequence=sample_to_order)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))

        assert file_message("m7@corp.com", "sample-7").thread_id == newer.thread_id
        assert conversations_waiting() == [older], "the first to write to them answers, whatever the thread"

    def test_a_re_reading_keeps_it_in_place(self):
        box = _box()
        deal = _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))
        filed = file_message("m7@corp.com", "sample-7")

        classify(filed)

        filed.refresh_from_db()
        assert (filed.kind, filed.thread_id) == (Kind.HUMAN_REPLY, deal.thread_id)

    def test_the_answer_goes_in_reply_to_their_message(self, operator):
        box = _box()
        deal = _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))
        file_message("m7@corp.com", "sample-7")

        with patch("openoutsend.emails.sender._deliver"):
            move = machine_of(deal).fire(
                deal.pk, entity=deal,
                answer={"to": CLOSING, "message": "Thanks — here is your order link."},
            )

        assert (move.from_state, move.to_state) == (CLOSING, CLOSING)
        sent = Message.objects.filter(direction="out").latest("pk")
        assert (sent.to_address, sent.subject, sent.body_text) == (
            ELSEWHERE, "Re: Hi", "Thanks — here is your order link.")
        assert sent.in_reply_to == "m7@corp.com"


@pytest.mark.django_db
class TestRefusals:
    def test_an_auto_reply_is_not_filed(self):
        box = _box()
        _deal(box)
        _received(box, auto_reply(7, to=SENDER, sender=ELSEWHERE,
                                  original="<sample@resend.dev>"))

        with pytest.raises(OutsendError, match="auto_reply"):
            file_message("m7@corp.com", "sample-7")

    def test_an_opt_out_is_not_filed(self):
        box = _box()
        _deal(box)
        _received(box, message(7, to="s+unsub@infra.com", sender=ELSEWHERE))

        with pytest.raises(OutsendError, match="opt_out"):
            file_message("m7@corp.com", "sample-7")

    def test_a_reply_already_in_a_conversation_is_not_filed_again(self):
        box = _box()
        _deal(box)
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))
        file_message("m7@corp.com", "sample-7")

        with pytest.raises(OutsendError, match="human_reply"):
            file_message("m7@corp.com", "sample-7")

    def test_a_lead_with_no_thread_has_nowhere_to_file_it(self):
        box = _box()
        _deal(box, lead=LeadFactory(lead_id="other", email="o@corp.com"))
        DealFactory(lead=LeadFactory(lead_id="sample-7", email=CUSTOMER))
        _received(box, message(7, to=SENDER, sender=ELSEWHERE))

        with pytest.raises(OutsendError, match="no conversation"):
            file_message("m7@corp.com", "sample-7")

    def test_a_message_the_store_does_not_hold(self):
        with pytest.raises(OutsendError, match="no received message"):
            file_message("ghost@corp.com", "sample-7")
