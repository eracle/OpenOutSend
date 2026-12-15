# tests/emails/test_classify.py
"""**classify** — a pure reading of bytes we already hold.

The property that matters most is not any single rule: it is that a wrong rule is
*repairable*. Fix it, run ``classify`` over the stored rows, and history is
corrected — which is only possible because reading and deciding are no longer the
same act.
"""
from unittest.mock import patch

import pytest

from openoutsend.emails import contacts, parsing
from openoutsend.emails.classify import classify, classify_pending
from openoutsend.emails.models import Kind, Message
from openoutsend.emails.sync import mirror, record
from openoutsend.tests.emails import maillog
from openoutsend.tests.emails.fake_imap import FakeIMAP, auto_reply, bounce, message

SENDER = "s@infra.com"


def _box():
    return maillog.mailbox(SENDER)


def _mirror(box, *rows):
    with patch("openoutsend.emails.sync._connect", return_value=FakeIMAP(list(rows))):
        mirror(box)


def _kind_of(box, row) -> str:
    _mirror(box, row)
    classify_pending()
    return Message.objects.filter(direction="in").order_by("-pk").first().kind


@pytest.mark.django_db
class TestKinds:
    def test_a_reply_into_a_thread_we_opened_is_a_human_reply(self):
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")

        assert _kind_of(box, message(7, to=SENDER, sender="p@corp.com",
                                     references="<root@infra.com>")) == Kind.HUMAN_REPLY

    def test_a_bounce_is_never_a_reply(self):
        """It threads, it is auto-submitted, and it quotes our headers — asked first."""
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")

        assert _kind_of(box, bounce(7, to=SENDER,
                                    original="<root@infra.com>")) == Kind.BOUNCE

    def test_an_out_of_office_is_not_a_turn(self):
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")

        assert _kind_of(box, auto_reply(7, to=SENDER, sender="p@corp.com",
                                        original="<root@infra.com>")) == Kind.AUTO_REPLY

    def test_the_unsub_alias_is_an_opt_out(self):
        box = _box()

        assert _kind_of(box, message(7, to="s+unsub@infra.com",
                                     sender="p@corp.com")) == Kind.OPT_OUT

    def test_mail_naming_no_id_we_hold_is_a_reply_from_someone_we_wrote_to(self):
        """A provider put its own Message-ID on our send and their client kept only
        that one: the reply names nothing we hold, and is theirs all the same."""
        box = _box()
        ours = maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")

        fresh = message(7, to=SENDER, sender="p@corp.com", message_id="<brand-new@corp.com>",
                        in_reply_to="<0100019a-ses@email.amazonses.com>")
        assert _kind_of(box, fresh) == Kind.HUMAN_REPLY
        assert Message.objects.get(message_id="brand-new@corp.com").thread_id == ours.thread_id

    def test_mail_from_someone_we_never_wrote_to_is_unrelated(self):
        """A resend box keeps whatever reaches it; a stranger's mail is nobody's turn."""
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")
        _, raw = message(7, to=SENDER, sender="stranger@else.com")
        msg = parsing.parse(raw)
        row = record(box, msg, parsing.message_id_of(msg, raw), raw, folder="resend")

        assert classify(row) == Kind.UNRELATED
        assert row.thread.messages.count() == 1

    def test_our_own_message_arriving_back_is_not_a_reply(self):
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")

        assert _kind_of(box, message(7, to="p@corp.com", sender=SENDER,
                                     references="<root@infra.com>")) != Kind.HUMAN_REPLY

    def test_the_body_is_derived_with_the_quoted_history_stripped(self):
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")
        _mirror(box, message(7, to=SENDER, sender="p@corp.com", references="<root@infra.com>",
                             body="My answer.\r\n\r\nOn Mon, Eracle wrote:\r\n> the opener"))

        classify_pending()

        row = Message.objects.get(direction="in")
        assert row.body_text == "My answer."

    def test_an_html_only_reply_is_stored_with_its_words(self):
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")
        _mirror(box, message(7, to=SENDER, sender="p@corp.com", references="<root@infra.com>",
                             body="<div>A wider brief.</div>", content_type="text/html"))

        classify_pending()

        row = Message.objects.get(direction="in")
        assert (row.kind, row.body_text) == (Kind.HUMAN_REPLY, "A wider brief.")


@pytest.mark.django_db
class TestRereading:
    def test_a_classified_row_is_not_read_again(self):
        box = _box()
        maillog.outbound(box, to="x@y.com")
        _mirror(box, message(7, to=SENDER, sender="x@y.com"))

        assert classify_pending() == 1
        assert classify_pending() == 0

    def test_a_corrected_verdict_makes_the_projection_owed_again(self):
        """Repairing history, not only future mail: the row goes back to pending."""
        box = _box()
        maillog.outbound(box, to="p@corp.com", message_id="root@infra.com")
        _mirror(box, message(7, to=SENDER, sender="p@corp.com", references="<root@infra.com>"))
        classify_pending()

        row = Message.objects.get(direction="in")
        row.processed_at = row.classified_at
        row.kind = Kind.UNRELATED            # the wrong verdict of an older rule
        row.save(update_fields=["processed_at", "kind"])

        assert classify(row) == Kind.HUMAN_REPLY
        row.refresh_from_db()
        assert row.processed_at is None

    def test_mail_that_opened_a_thread_a_machine_keeps_is_a_reply(self):
        """The host knew the sender and kept their thread: no re-run files it away again."""
        box = _box()
        _, raw = message(7, to=SENDER, sender="customer@else.com")
        msg = parsing.parse(raw)
        row = record(box, msg, parsing.message_id_of(msg, raw), raw, folder="resend")
        assert classify(row) == Kind.UNRELATED

        row.thread.machine, row.thread.entity = "customer", "1"
        row.thread.save(update_fields=["machine", "entity"])

        assert classify(row) == Kind.HUMAN_REPLY

    def test_mail_in_a_thread_of_its_own_from_someone_a_machine_answers_is_a_reply(self):
        box = _box()
        _, raw = message(7, to=SENDER, sender="customer@else.com")
        msg = parsing.parse(raw)
        row = record(box, msg, parsing.message_id_of(msg, raw), raw, folder="resend")

        contacts.take_over("Customer@else.com", "customer", 1)

        assert classify(row) == Kind.HUMAN_REPLY
        assert contacts.owed_an_answer("customer@else.com") == row

    def test_a_row_with_no_bytes_keeps_the_verdict_it_was_written_with(self):
        """Backfilled history: you cannot re-read what was never kept."""
        box = _box()
        row = maillog.inbound(box, kind=Kind.HUMAN_REPLY)

        classify(row)

        row.refresh_from_db()
        assert row.kind == Kind.HUMAN_REPLY
