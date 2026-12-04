# tests/emails/test_facts.py
"""The fact sheet: what a contact's own messages taught about them, extracted from each
new message and reconciled against the sheet by mem0's events before a reply is written."""
import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from openoutsend.emails import facts
from openoutsend.emails.models import Fact, Message
from openoutsend.tests.emails import maillog

pytestmark = pytest.mark.django_db

LEAD = "lead@acme.com"


def _at(day: int):
    return datetime(2026, 3, day, 10, tzinfo=UTC)


@pytest.fixture
def box(operator):
    return maillog.mailbox()


class Model:
    """The install's model: answers an extraction with *extracted*, a reconciliation with
    *events*, and keeps what each call was asked."""

    def __init__(self, extracted=(), events=()):
        self.extracted, self.events = list(extracted), list(events)
        self.extractions, self.reconciliations = [], []

    def __call__(self, messages, info: AgentInfo):
        asked = "\n".join(str(part.content) for part in messages[0].parts)
        if info.output_tools:
            self.extractions.append(asked)
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"facts": self.extracted})])
        self.reconciliations.append(asked)
        return ModelResponse(parts=[TextPart(f"```json\n{json.dumps({'memory': self.events})}\n```")])

    def running(self):
        return patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(self))


def _add(text):
    return {"id": "new", "text": text, "event": "ADD"}


def _conversation(box):
    sent = maillog.outbound(box, body="How do you find leads today?", sent_at=_at(1))
    reply = maillog.inbound(box, thread=sent.thread, body="Hi Eracle, a list broker. We are 40.",
                            sent_at=_at(2))
    return sent, reply


def test_a_new_message_of_theirs_adds_what_it_taught(box):
    _, reply = _conversation(box)
    model = Model(extracted=["Team of 40."], events=[_add("Team of 40.")])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert facts.facts_about(LEAD) == ["Team of 40."]
    assert Fact.objects.get().learned_at == _at(2)
    reply.refresh_from_db()
    assert reply.facts_read_at is not None


def test_the_turns_before_are_context_and_only_the_new_message_is_extracted_from(box):
    sent, _ = _conversation(box)
    Message.objects.filter(direction="in").update(facts_read_at=_at(2))
    maillog.outbound(box, thread=sent.thread, body="Does budget allow a change?", sent_at=_at(3))
    maillog.inbound(box, thread=sent.thread, body="Yes.", sent_at=_at(4))
    model = Model()

    with model.running():
        facts.bring_up_to_date(LEAD)

    (asked,) = model.extractions
    earlier, new = asked.split(facts.NEW)
    assert "[Me] How do you find leads today?" in earlier and "[Lead] Hi Eracle, a list broker." in earlier
    assert "[Me] Does budget allow a change?" in earlier
    assert new.strip() == "[Lead] Yes."


def test_nothing_we_wrote_and_no_name_of_ours_can_be_taken_for_a_fact_about_them(box):
    """Both calls are told who [Me] is, and the extraction is told to read only the lead."""
    _conversation(box)
    model = Model(extracted=["Team of 40."], events=[_add("Team of 40.")])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert "[Me] is named Eracle" in model.extractions[0]
    assert "Never extract facts about what [Me] said, offered, or asked." in model.extractions[0]
    assert "[Me] is Eracle" in model.reconciliations[0]


def test_a_contradiction_leaves_only_the_newer_fact(box):
    sent, _ = _conversation(box)
    with Model(extracted=["No budget this year."], events=[_add("No budget this year.")]).running():
        facts.bring_up_to_date(LEAD)
    maillog.inbound(box, thread=sent.thread, body="Budget landed.", sent_at=_at(9))
    model = Model(extracted=["Budget landed."], events=[
        {"id": "0", "text": "Budget landed.", "event": "UPDATE", "old_memory": "No budget this year."}])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert facts.facts_about(LEAD) == ["Budget landed."]
    assert Fact.objects.get().learned_at == _at(9)
    assert '"id": "0", "text": "No budget this year."' in model.reconciliations[0].replace("'", '"')


def test_a_fact_that_no_longer_holds_is_deleted_and_the_rest_stay(box):
    sent, _ = _conversation(box)
    with Model(extracted=["a", "b"], events=[_add("Is called Eracle."), _add("Team of 40.")]).running():
        facts.bring_up_to_date(LEAD)
    maillog.inbound(box, thread=sent.thread, body="Still 40 of us.", sent_at=_at(9))
    events = [{"id": "0", "text": "Is called Eracle.", "event": "DELETE"},
              {"id": "1", "text": "Team of 40.", "event": "NONE"},
              {"id": "7", "text": "Nobody.", "event": "DELETE"}]

    with Model(extracted=["Team of 40."], events=events).running():
        facts.bring_up_to_date(LEAD)

    assert facts.facts_about(LEAD) == ["Team of 40."]


def test_the_ceiling_is_asked_of_the_reconciliation(box):
    _conversation(box)
    model = Model(extracted=["Team of 40."], events=[_add("Team of 40.")])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert "at most 30 facts" in model.reconciliations[0]


def test_a_message_that_taught_nothing_is_read_with_one_call(box):
    _, reply = _conversation(box)
    model = Model(extracted=[])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert (len(model.extractions), model.reconciliations) == (1, [])
    reply.refresh_from_db()
    assert reply.facts_read_at is not None and facts.facts_about(LEAD) == []


def test_with_nothing_new_from_them_no_call_is_made(box):
    maillog.outbound(box, sent_at=_at(1))
    model = Model()

    with model.running():
        facts.bring_up_to_date(LEAD)
        facts.bring_up_to_date("nobody@else.com")

    assert model.extractions == []


def test_several_unread_messages_are_read_in_one_pass(box):
    sent, _ = _conversation(box)
    maillog.inbound(box, thread=sent.thread, body="Also, we are in Milan.", sent_at=_at(3))
    model = Model(extracted=["Team of 40.", "Based in Milan."],
                  events=[_add("Team of 40."), _add("Based in Milan.")])

    with model.running():
        facts.bring_up_to_date(LEAD)

    assert (len(model.extractions), len(model.reconciliations)) == (1, 1)
    assert not Message.objects.filter(direction="in", facts_read_at__isnull=True).exists()


def test_a_failed_call_reads_nothing_so_the_next_run_tries_again(box):
    _, reply = _conversation(box)

    def broken(messages, info):
        raise RuntimeError("model down")

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(broken)):
        with pytest.raises(RuntimeError, match="model down"):
            facts.bring_up_to_date(LEAD)

    reply.refresh_from_db()
    assert reply.facts_read_at is None and facts.facts_about(LEAD) == []
