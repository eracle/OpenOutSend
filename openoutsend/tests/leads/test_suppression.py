"""The list that outlives everything else on this side."""
import logging
from unittest.mock import patch

import pytest

from openoutsend.core import sequences
from openoutsend.leads.lifecycle import machine_of
from openoutsend.leads.models import Lead, Suppression
from openoutsend.leads.states import CLOSING, NOT_INTERESTED, UNDELIVERABLE, UNSUBSCRIBED, awaiting, sending
from openoutsend.leads.suppression import cause_of, is_suppressed, suppress_email
from openoutsend.tests.factories import DealFactory, put_in_state, sequence_folder

pytestmark = pytest.mark.django_db


@pytest.fixture
def deal():
    lead = Lead.objects.create(lead_id="7", email="anna@example.com")
    return DealFactory(lead=lead, state=CLOSING)


@pytest.fixture
def relaunch(tmp_path):
    """A second sequence folder, under the key `--sequence` gives it."""
    return sequence_folder(tmp_path, "relaunch", {"0-a.prompt.j2": "Write to them."})


def test_suppressing_ends_the_open_deals(deal):
    ended = suppress_email("anna@example.com", reason="asked to stop")

    deal.refresh_from_db()
    assert ended == 1
    assert deal.state == UNSUBSCRIBED
    assert is_suppressed("anna@example.com")


@pytest.mark.parametrize("state", [awaiting(0), sending(0), CLOSING])
def test_a_deal_is_ended_from_wherever_it_is_in_its_sequence(deal, state):
    put_in_state(deal, state)

    assert suppress_email("anna@example.com") == 1

    deal.refresh_from_db()
    assert deal.state == UNSUBSCRIBED


def test_each_deal_is_ended_by_its_own_logged_move(deal):
    suppress_email("anna@example.com", reason="asked to stop")

    move = machine_of(deal).history(deal.pk)[-1]
    assert (move.decided_by, move.from_state, move.to_state) == ("code", "closing", "unsubscribed")


def test_it_reaches_every_lead_holding_the_address(deal):
    other_lead = Lead.objects.create(lead_id="8", email="anna@example.com")
    other = DealFactory(lead=other_lead)

    assert suppress_email("anna@example.com") == 2

    other.refresh_from_db()
    assert other.state == UNSUBSCRIBED


def test_it_reaches_the_leads_deal_in_every_sequence(deal, relaunch):
    other = DealFactory(lead=deal.lead, sequence=relaunch)

    assert suppress_email("anna@example.com") == 2

    other.refresh_from_db()
    assert other.state == UNSUBSCRIBED
    assert machine_of(other).history(other.pk)[-1].decided_by == "code"


def test_a_dead_address_is_not_a_person_declining(deal):
    """Neither is sendable; the cause is the difference, so a dead mailbox never reads as
    withdrawn consent."""
    suppress_email("anna@example.com", reason="hard bounce", cause=Suppression.Cause.UNDELIVERABLE)

    assert deal.state == UNDELIVERABLE
    assert cause_of("Anna@example.com") == Suppression.Cause.UNDELIVERABLE


def test_a_finished_conversation_is_left_as_it_ended(deal):
    """An opt-out arriving after a conversation closed changes nothing about how it closed."""
    put_in_state(deal, NOT_INTERESTED)

    assert suppress_email("anna@example.com") == 0

    assert deal.state == NOT_INTERESTED
    assert is_suppressed("anna@example.com")


def test_addresses_compare_case_insensitively(deal):
    suppress_email("  ANNA@Example.com ")

    assert is_suppressed("anna@example.com")
    assert Suppression.objects.get().email == "anna@example.com"


def test_re_suppressing_keeps_the_first_answer(deal):
    suppress_email("anna@example.com", reason="the first time they asked")
    suppress_email("anna@example.com", reason="a bounce later", cause=Suppression.Cause.UNDELIVERABLE)

    kept = Suppression.objects.get()
    assert (kept.reason, kept.cause) == ("the first time they asked", Suppression.Cause.UNSUBSCRIBED)


def test_a_blank_address_is_not_a_suppression():
    """A row with no address has nothing to check — which is why send checks again."""
    assert suppress_email("") == 0
    assert suppress_email(None) == 0
    assert not is_suppressed("")
    assert not Suppression.objects.exists()


# ── The deal whose own step is suppressing ──


def test_the_deal_that_is_leaving_is_not_ended_by_the_suppression(deal, relaunch):
    """Its own step ends it by its own move, so it is not ended a second time here."""
    other = DealFactory(lead=deal.lead, sequence=relaunch)
    moves_before = len(machine_of(deal).history(deal.pk))

    ended = suppress_email("anna@example.com", reason="worded unsubscribe in a reply", leaving=deal)

    deal.refresh_from_db()
    other.refresh_from_db()
    assert ended == 1
    assert deal.state == CLOSING
    assert len(machine_of(deal).history(deal.pk)) == moves_before
    assert other.state == UNSUBSCRIBED
    assert is_suppressed("anna@example.com")


# ── A deal whose folder this run was not handed ──


def test_a_deal_whose_sequence_folder_cannot_be_found_is_left_open_and_said_so(
        deal, relaunch, tmp_path, caplog):
    """The address is on the list, so nothing can be sent to it; the deal is ended by the
    next pass that has its folder."""
    stranded = DealFactory(lead=deal.lead, sequence=relaunch)
    sequences._FOLDERS.clear()  # a later run, which was not handed the folder

    with patch.object(sequences, "operator_dir", return_value=tmp_path / "none-kept-here"), \
            caplog.at_level(logging.ERROR, logger="openoutsend.leads.suppression"):
        ended = suppress_email("anna@example.com", reason="asked to stop")

    deal.refresh_from_db()
    assert ended == 1
    assert is_suppressed("anna@example.com")
    assert deal.state == UNSUBSCRIBED
    stranded.refresh_from_db()
    assert stranded.state == awaiting(0)
    (complaint,) = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "anna@example.com is suppressed" in complaint
    assert "'relaunch' stays open" in complaint and "--sequence" in complaint
