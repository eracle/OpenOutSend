"""A deal's reply turn: what the model answers, how it ends a deal, and silence.

Most of these deals have had every step and rest in `closing`; the turn is the same in
any state, and the ones taken during the steps are at the end. The lead writes back,
and the model (or a session in its place) answers in the thread or ends the deal.
What every reply turn does (nothing incoming, a turn's validation, the guard) is tested
once, in ``machines/test_machines.py``; this is the deal's own.
Days are fixed dates of November 2026 (the 13th is a Friday) on a UTC clock with the
weekend pause on.
"""
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from agentic_fsm import TransitionError

from openoutsend.core.agents.outreach import render_frame
from openoutsend.core.sequences import BUILT_IN_REPLY, SequenceError
from openoutsend.emails.contacts import contact_of, owed_an_answer, take_over
from openoutsend.emails.models import Thread
from openoutsend.leads.lifecycle import ENDINGS, machine_of
from openoutsend.leads.models import Deal
from openoutsend.leads.states import CLOSING, CONVERTED, ON_A_REPLY, UNSUBSCRIBED, awaiting, machine_name
from openoutsend.leads.suppression import is_suppressed
from openoutsend.machines.handlers import ModelTurn, written_out
from openoutsend.planner import claim_the_unanswered, conversations_waiting
from openoutsend.tests.emails import maillog
from openoutsend.tests.factories import (
    DealFactory,
    LeadFactory,
    answering,
    model_saying,
    put_in_state,
    sequence_folder,
)

pytestmark = pytest.mark.django_db

LEAD = "asha@example.com"
OPENER = "Which of the ten leads was wrong?"
STEP = {"0-a.txt.j2": "Subject: Your ten leads\n\nThey are ready."}
OWN_PROMPT = "Answer {{ first_name }} about {{ product }}. End it once they name a country."


def _folder(tmp_path, name: str, **files) -> str:
    """A one-step sequence folder named *name*, with *files* beside the step, as its key."""
    return sequence_folder(tmp_path, name, {**STEP, **files})


@pytest.fixture(autouse=True)
def a_utc_clock_with_weekends_off_work(monkeypatch):
    monkeypatch.setenv("OUTSEND_OPERATOR_TIMEZONE", "UTC")
    monkeypatch.setenv("OUTSEND_ENFORCE_WEEKEND_PAUSE", "on")


@pytest.fixture(autouse=True)
def nothing_leaves_the_machine():
    with patch("openoutsend.emails.sender._deliver") as deliver:
        yield deliver


@pytest.fixture
def box(site_config):
    return maillog.mailbox("ada@corp.com")


@pytest.fixture
def lead():
    return LeadFactory(email=LEAD, first_name="Asha")


@pytest.fixture
def deal(box, lead):
    """A cold deal past its last step, its one email sent."""
    return in_conversation(box, lead)


def in_conversation(box, lead, sequence: str = "cold", state: str = CLOSING, **options) -> Deal:
    """A deal of *sequence* resting in *state*, with the thread its email opened."""
    deal = DealFactory(lead=lead, sequence=sequence, mailbox=box, email_subject="Your ten leads",
                       state=state, **options)
    deal.thread = Thread.objects.create(mailbox=box, machine=machine_name(sequence), entity=str(deal.pk))
    deal.save(update_fields=["thread"])
    maillog.outbound(box, thread=deal.thread, to=lead.email, subject="Your ten leads", body=OPENER, step=0)
    return answering(deal)


def they_wrote(deal, body="The third one, she left that company."):
    return maillog.inbound(deal.mailbox, thread=deal.thread, sender=deal.lead.email, body=body)


def november(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=UTC)


def on(moment: datetime):
    """The clock a wait is measured against, set to *moment*."""
    return patch("openoutsend.machines.machine.now", return_value=moment)


def sent_in(deal) -> list:
    """What we sent in the deal's thread, oldest first."""
    return list(deal.thread.messages.filter(direction="out").order_by("pk"))


def turn(theirs, **fields) -> dict:
    """A deal's turn as its move logs it: every field, and the message of theirs it is about."""
    return {"message": None, "answering": theirs.pk, **fields}


# ── A turn ──


def test_the_models_answer_is_sent_in_the_deals_thread(deal):
    reply = they_wrote(deal)

    with model_saying(to="closing", message="Thanks. Where did she go?"):
        machine_of(deal).fire(deal.pk)

    _, answer = sent_in(deal)
    assert answer.body_text == "Thanks. Where did she go?"
    assert (answer.to_address, answer.subject, answer.mailbox) == (LEAD, "Re: Your ten leads", deal.mailbox)
    assert answer.in_reply_to == reply.message_id
    assert answer.step is None
    assert machine_of(deal).incoming(deal) is None


def test_an_answer_is_logged_as_a_move_from_the_deals_state_to_itself(deal):
    reply = they_wrote(deal)

    with model_saying(to="closing", message="Thanks. Where did she go?"):
        (move,) = machine_of(deal).progress(deal.pk)

    deal.refresh_from_db()
    assert (move.from_state, move.to_state) == ("closing", "closing")
    assert move.decided_by == "llm:test:test"
    assert move.decision == turn(reply, to="closing", message="Thanks. Where did she go?")
    assert deal.state == CLOSING


@pytest.mark.parametrize("ending", ON_A_REPLY)
def test_each_ending_the_model_may_choose_is_a_final_state_reached_with_nothing_sent(deal, ending):
    reply = they_wrote(deal, body="We already use something for this, thanks.")

    with model_saying(to=ending):
        move = machine_of(deal).fire(deal.pk)

    assert (move.decided_by, move.from_state, move.to_state) == ("llm:test:test", "closing", ending)
    assert move.decision == turn(reply, to=ending)
    assert deal.state == ending
    assert not Deal.objects.open().exists()
    assert len(sent_in(deal)) == 1
    assert is_suppressed(LEAD) == (ending == UNSUBSCRIBED)


def test_a_deal_the_model_ended_leaves_nobody_owed_an_answer(deal):
    """So what they said "no thanks" to does not hold every later email to them."""
    reply = they_wrote(deal, body="Not now, thanks.")
    assert owed_an_answer(LEAD) == reply

    with model_saying(to="bad_timing"):
        machine_of(deal).fire(deal.pk)

    assert owed_an_answer(LEAD) is None


@pytest.mark.parametrize("ending", ["missed", "stopped", "undeliverable", "sent", "completed"])
def test_an_ending_that_is_not_the_models_to_choose_is_refused(deal, ending):
    """They are reached by the code that learns the fact."""
    they_wrote(deal)
    machine = machine_of(deal)
    moves_before = len(machine.history(deal.pk))

    with pytest.raises(TransitionError, match="doesn't validate"):
        machine.fire(deal.pk, answer={"to": ending})

    assert deal.state == CLOSING
    assert len(machine.history(deal.pk)) == moves_before


# ── A request to stop ──


def test_unsubscribed_suppresses_the_address_and_ends_the_leads_other_open_deals(deal, box, lead, tmp_path):
    other = DealFactory(lead=lead, sequence=_folder(tmp_path, "relaunch"))
    they_wrote(deal, body="Please don't email me again.")

    with model_saying(to="unsubscribed"):
        machine_of(deal).fire(deal.pk)

    assert is_suppressed(LEAD)
    assert (deal.state, other.state) == (UNSUBSCRIBED, UNSUBSCRIBED)
    assert machine_of(other).history(other.pk)[-1].decided_by == "code"
    assert len(sent_in(deal)) == 1


def test_the_deal_that_read_the_request_is_ended_once_by_the_turns_move(deal):
    they_wrote(deal, body="Take me off your list.")

    with model_saying(to="unsubscribed"):
        machine_of(deal).fire(deal.pk)

    ends = [move for move in machine_of(deal).history(deal.pk) if move.to_state == UNSUBSCRIBED]
    assert [(move.decided_by, move.from_state) for move in ends] == [("llm:test:test", "closing")]


def test_any_other_ending_leaves_the_leads_other_deals_open(deal, lead, tmp_path):
    other = DealFactory(lead=lead, sequence=_folder(tmp_path, "relaunch"))
    they_wrote(deal, body="Not for us.")

    with model_saying(to="not_interested"):
        machine_of(deal).fire(deal.pk)

    assert (deal.state, other.state) == ("not_interested", awaiting(0))
    assert not is_suppressed(LEAD)


# ── A lead in two sequences ──


def test_the_first_deal_to_write_to_them_answers_what_they_write_under_the_other(deal, box, lead, tmp_path):
    second = in_conversation(box, lead, _folder(tmp_path, "relaunch"))
    reply = they_wrote(second)

    assert machine_of(second).incoming(second) is None
    assert machine_of(deal).incoming(deal) == reply

    with model_saying(to="closing", message="Where did she go?"):
        machine_of(deal).fire(deal.pk)

    assert sent_in(second)[-1].body_text == "Where did she go?", "in the thread they wrote in"
    assert len(sent_in(deal)) == 1


def test_a_deal_that_ends_leaves_them_to_the_other_which_a_pass_finds(deal, box, lead, tmp_path):
    second = in_conversation(box, lead, _folder(tmp_path, "relaunch"))
    they_wrote(deal, body="Not now.")
    with model_saying(to="bad_timing"):
        machine_of(deal).fire(deal.pk)

    again = they_wrote(deal, body="Actually, tell me more.")
    assert conversations_waiting() == []

    claim_the_unanswered()
    assert conversations_waiting() == [second]
    assert machine_of(second).incoming(second) == again


def test_a_deal_whose_row_is_gone_leaves_them_to_the_other(deal, box, lead, tmp_path):
    second = in_conversation(box, lead, _folder(tmp_path, "relaunch"))
    theirs = they_wrote(deal)
    Deal.objects.filter(pk=deal.pk).delete()

    claim_the_unanswered()

    assert conversations_waiting() == [second]
    assert machine_of(second).incoming(second) == theirs


def test_a_deal_whose_row_is_gone_leaves_them_to_nobody_when_there_is_no_other(deal):
    theirs = they_wrote(deal)
    Deal.objects.filter(pk=deal.pk).delete()

    claim_the_unanswered()

    assert contact_of(LEAD).answerer_machine == ""
    assert owed_an_answer(LEAD) == theirs


def test_a_pass_takes_nobody_from_another_machine(deal):
    """Whether a host's entity still lives is the host's to know."""
    take_over(LEAD, "customers", "7")
    they_wrote(deal)

    claim_the_unanswered()

    assert (contact_of(LEAD).answerer_machine, contact_of(LEAD).answerer_entity) == ("customers", "7")


def test_a_pass_narrowed_to_a_sequence_takes_nobody_from_an_open_deal_of_another(deal, box, lead, tmp_path):
    second = in_conversation(box, lead, _folder(tmp_path, "relaunch"))
    theirs = they_wrote(deal)

    claim_the_unanswered(second.sequence)

    assert conversations_waiting(second.sequence) == []
    assert machine_of(deal).incoming(deal) == theirs


def test_a_deal_whose_install_answers_no_replies_is_never_the_one_who_answers(box, lead, monkeypatch):
    monkeypatch.setenv("OUTSEND_CONVERSATIONS", "off")
    deal = in_conversation(box, lead, state=awaiting(0))
    they_wrote(deal)

    claim_the_unanswered()

    assert contact_of(LEAD).answerer_machine == ""
    assert machine_of(deal).incoming(deal) is None


def test_a_message_outlives_a_corrected_address(deal):
    reply = they_wrote(deal)
    deal.lead.email = "asha@new.example.com"
    deal.lead.save()
    machine = machine_of(deal)

    assert machine.incoming(deal) == reply
    assert machine.owed_an_answer(deal)
    with model_saying(to="closing", message="Where did she go?"):
        machine.fire(deal.pk)

    assert sent_in(deal)[-1].in_reply_to == reply.message_id
    assert not machine.owed_an_answer(deal)


# ── A session in the model's place ──


def test_a_session_ends_the_conversation_as_the_model_would(deal):
    they_wrote(deal, body="Booked for Tuesday.")

    move = machine_of(deal).fire(deal.pk, answer="converted")

    assert (move.to_state, move.decided_by) == ("converted", "agent")
    assert deal.state == CONVERTED
    assert len(sent_in(deal)) == 1


# ── Silence ──


def test_silence_closes_it_unresponsive_after_the_built_in_gap(deal):
    """Five business days from Friday the 13th run out as Friday the 20th begins."""
    put_in_state(deal, CLOSING, at=november(13))
    machine = machine_of(deal)

    with on(november(19, 23)):
        assert machine.fire(deal.pk) is None
    with on(november(20, 1)):
        move = machine.fire(deal.pk)

    assert (move.from_state, move.to_state, move.decided_by) == ("closing", "unresponsive", "code")
    assert not is_suppressed(LEAD)
    assert len(sent_in(deal)) == 1


def test_a_folders_own_gap_closes_its_conversation(box, lead, tmp_path):
    """Seven business days from Friday the 13th run out as Tuesday the 24th begins."""
    name = _folder(tmp_path, "relaunch", **{"reply-7d.j2": "Answer them."})
    deal = in_conversation(box, lead, name)
    put_in_state(deal, CLOSING, at=november(13))
    machine = machine_of(deal)

    with on(november(23, 23)):
        assert machine.fire(deal.pk) is None
    with on(november(24, 1)):
        assert machine.fire(deal.pk).to_state == "unresponsive"


def test_a_folders_prompt_naming_no_gap_closes_after_the_built_in_one(box, lead, tmp_path):
    name = _folder(tmp_path, "relaunch", **{"reply.j2": "Answer them."})
    deal = in_conversation(box, lead, name)
    put_in_state(deal, CLOSING, at=november(13))
    machine = machine_of(deal)

    with on(november(19, 23)):
        assert machine.fire(deal.pk) is None
    with on(november(20, 1)):
        assert machine.fire(deal.pk).to_state == "unresponsive"


# ── What the model answers from ──


def given_to_the_model(deal) -> str:
    """The thread and the prompt the turn's model is given, written out, the model stubbed
    to answer. The thread reaches the model as its message history (``machines/test_machines.py``)."""
    given = []

    def answer(turn, prompt, entity, schema):
        given.append(written_out(entity, prompt))
        return schema.model_validate({"to": "closing", "message": "Noted."})

    with model_saying(), patch.object(ModelTurn, "ask", autospec=True, side_effect=answer):
        machine_of(deal).fire(deal.pk)
    (prompt,) = given
    return prompt


def test_the_model_is_given_the_frame_the_whole_thread_and_the_built_in_prompt(deal):
    they_wrote(deal, body="The third one, she left that company.")
    frame = render_frame(deal)

    prompt = given_to_the_model(deal)

    assert prompt.startswith(frame)
    assert "THEY WROTE:\n[" in prompt and "]\nThe third one, she left that company." in prompt
    assert prompt.endswith(BUILT_IN_REPLY.render())
    assert len(frame) < prompt.index(OPENER) < prompt.index("THEY WROTE:")


def test_a_folders_reply_file_is_rendered_with_the_deals_fields(box, lead, tmp_path):
    name = _folder(tmp_path, "relaunch", **{"reply-7d.j2": OWN_PROMPT})
    deal = in_conversation(box, lead, name, fields={"product": "payroll audits"})
    they_wrote(deal)
    frame = render_frame(deal)

    prompt = given_to_the_model(deal)

    assert prompt.startswith(frame)
    assert OPENER in prompt and "THEY WROTE:" in prompt
    assert prompt.endswith("Answer Asha about payroll audits. End it once they name a country.")
    assert BUILT_IN_REPLY.render() not in prompt


def test_a_session_is_briefed_with_what_the_model_would_be_given(deal):
    they_wrote(deal)

    brief = machine_of(deal).brief(deal.pk)

    assert brief.prompt == given_to_the_model(deal)
    assert [value for value, _ in brief.choices] == ["closing", *ON_A_REPLY]
    # The model reads when to choose each ending in the field it answers in.
    for ending in ON_A_REPLY:
        assert f"- {ending}: {ENDINGS[ending]}" in brief.schema["properties"]["to"]["description"]


def test_the_answer_records_the_prompt_it_was_written_from(deal):
    they_wrote(deal)

    with model_saying(to="closing", message="Where did she go?"):
        machine_of(deal).fire(deal.pk)

    assert sent_in(deal)[-1].prompt == BUILT_IN_REPLY.render()


def test_a_field_the_folders_prompt_names_and_the_deal_lacks_stops_the_turn(box, lead, tmp_path):
    name = _folder(tmp_path, "relaunch", **{"reply-7d.j2": OWN_PROMPT})
    deal = in_conversation(box, lead, name)
    they_wrote(deal)

    with model_saying(to="closing", message="Noted."), pytest.raises(SequenceError, match="product"):
        machine_of(deal).fire(deal.pk)

    assert deal.state == CLOSING
    assert len(sent_in(deal)) == 1
