# tests/emails/test_facts.py
"""The facts about a contact: extracted from their profile and messages whenever what they
are read from changes, and reconciled against the list by mem0's events before an email
is written."""
import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from openoutsend.core.config import configured
from openoutsend.emails import facts
from openoutsend.emails.models import Contact, Message
from openoutsend.tests.emails import maillog

pytestmark = pytest.mark.django_db

LEAD = "lead@acme.com"
PROFILE = "cto at acme, milan, 50 employees"
PRODUCT = "A list of leads, each with a reason."
TARGET = "Founders of small agencies."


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
        asked = [str(part.content) for part in messages[0].parts]
        if info.output_tools:
            self.rules, read = asked
            self.extractions.append(read)
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"facts": self.extracted})])
        self.reconciliations.append("\n".join(asked))
        return ModelResponse(parts=[TextPart(f"```json\n{json.dumps({'memory': self.events})}\n```")])

    @property
    def calls(self) -> tuple[int, int]:
        return len(self.extractions), len(self.reconciliations)

    def running(self):
        return patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(self))


def _broken(messages, info):
    raise RuntimeError("model down")


def _add(text):
    return {"id": "new", "text": text, "event": "ADD"}


def _conversation(box):
    sent = maillog.outbound(box, body="How do you find leads today?", sent_at=_at(1))
    reply = maillog.inbound(box, thread=sent.thread, body="Hi Eracle, a list broker. We are 40.",
                            sent_at=_at(2))
    return sent, reply


def _read(model: Model, **inputs) -> Model:
    with model.running():
        facts.bring_up_to_date(LEAD, **inputs)
    return model


# ── The first email ───────────────────────────────────────────────


def test_someone_never_written_to_has_their_profile_read_into_a_new_contact(operator):
    model = _read(Model(extracted=["CTO at Acme.", "Based in Milan."]),
                  profile=PROFILE, product=PRODUCT, target=TARGET)

    assert facts.facts_about(LEAD) == ["CTO at Acme.", "Based in Milan."]
    assert model.calls == (1, 0), "an empty list has nothing to reconcile with"
    assert all(part in model.extractions[0] for part in (PROFILE, PRODUCT, TARGET))
    assert "essages" not in model.extractions[0]


def test_an_input_left_empty_is_left_out(operator):
    model = _read(Model(), profile=PROFILE)

    assert model.extractions == [f"## The lead's profile\n{PROFILE}"]


def test_what_we_sell_is_never_a_fact_about_them(operator):
    model = _read(Model(), profile=PROFILE, product=PRODUCT, target=TARGET)

    assert f"## What we sell (about us, extract nothing from it)\n{PRODUCT}" in model.extractions[0]
    assert f"## Who we sell to (about us, extract nothing from it)\n{TARGET}" in model.extractions[0]
    assert "describe US, not the lead" in model.rules


def test_with_no_profile_and_nothing_from_them_no_call_is_made(box):
    maillog.outbound(box, sent_at=_at(1))

    model = Model()
    with model.running():
        facts.bring_up_to_date(LEAD, product=PRODUCT, target=TARGET)
        facts.bring_up_to_date("nobody@else.com", product=PRODUCT)
        facts.bring_up_to_date("", profile=PROFILE)

    assert model.calls == (0, 0)
    assert not Contact.objects.filter(address="nobody@else.com").exists()


def test_someone_who_wrote_before_has_profile_and_messages_read_in_one_call(box):
    _, reply = _conversation(box)
    Message.objects.filter(direction="in").update(facts_read_at=_at(2))

    model = _read(Model(extracted=["Team of 40."]), profile=PROFILE)

    assert model.calls == (1, 0)
    assert PROFILE in model.extractions[0]
    assert "[Lead] Hi Eracle, a list broker." in model.extractions[0].split("## New messages")[1]


# ── The same inputs, and different ones ───────────────────────────


@pytest.mark.parametrize("extracted", [["CTO at Acme."], []])
def test_the_same_inputs_are_read_once_even_when_they_gave_no_facts(operator, extracted):
    model = Model(extracted=extracted)

    for _ in range(2):
        _read(model, profile=PROFILE, product=PRODUCT, target=TARGET)

    assert model.calls == (1, 0)


def test_an_email_of_ours_is_not_a_new_input(box):
    _read(Model(extracted=["CTO at Acme."]), profile=PROFILE)
    maillog.outbound(box, sent_at=_at(1))

    assert _read(Model(), profile=PROFILE).calls == (0, 0)


@pytest.mark.parametrize("changed", ["profile", "product", "target"])
def test_a_changed_input_is_read_and_its_facts_join_the_list(operator, changed):
    inputs = {"profile": PROFILE, "product": PRODUCT, "target": TARGET}
    _read(Model(extracted=["CTO at Acme.", "Based in Milan."]), **inputs)

    model = _read(Model(extracted=["Based in Rome.", "Hiring."], events=[
        {"id": "0", "text": "CTO at Acme.", "event": "NONE"},
        {"id": "1", "text": "Based in Rome.", "event": "UPDATE", "old_memory": "Based in Milan."},
        _add("Hiring."),
    ]), **{**inputs, changed: "Something else."})

    assert model.calls == (1, 1)
    assert "Something else." in model.extractions[0]
    assert facts.facts_about(LEAD) == ["CTO at Acme.", "Based in Rome.", "Hiring."]


# ── Two products ──────────────────────────────────────────────────


def test_each_product_has_its_own_facts_about_the_same_person(box):
    with configured({"product_key": "leads"}):
        _conversation(box)
        _read(Model(extracted=["Buys from a list broker."]), profile=PROFILE, product=PRODUCT)

    with configured({"product_key": "payroll"}):
        assert facts.facts_about(LEAD) == []
        model = _read(Model(extracted=["Employs 50."]), profile=PROFILE, product="Payroll software.")
        assert facts.facts_about(LEAD) == ["Employs 50."]

    assert model.calls == (1, 0)
    assert "list broker" not in model.extractions[0]
    with configured({"product_key": "leads"}):
        assert facts.facts_about(LEAD) == ["Buys from a list broker."]


def test_an_edited_description_keeps_the_contact_and_reads_its_facts_again(operator):
    edited = "Leads, each with a written reason."
    for description, calls in ((PRODUCT, (1, 0)), (edited, (1, 0)), (edited, (0, 0))):
        with configured({"product_key": "leads", "product_docs": description}):
            assert _read(Model(), profile=PROFILE, product=description).calls == calls

    assert Contact.objects.get().product == "leads"


# ── A new message ─────────────────────────────────────────────────


def test_a_new_message_of_theirs_adds_what_it_taught(box):
    _read(Model(extracted=["CTO at Acme."]), profile=PROFILE, product=PRODUCT)
    _, reply = _conversation(box)

    model = _read(Model(extracted=["Team of 40."], events=[_add("Team of 40.")]),
                  profile=PROFILE, product=PRODUCT)

    assert facts.facts_about(LEAD) == ["CTO at Acme.", "Team of 40."]
    assert Contact.objects.get().facts[1]["learned_at"] == _at(2).isoformat()
    assert PRODUCT in model.extractions[0] and PROFILE not in model.extractions[0]
    reply.refresh_from_db()
    assert reply.facts_read_at is not None


def test_the_turns_before_are_context_and_only_the_new_message_is_extracted_from(box):
    sent, _ = _conversation(box)
    _read(Model())
    maillog.outbound(box, thread=sent.thread, body="Does budget allow a change?", sent_at=_at(3))
    maillog.inbound(box, thread=sent.thread, body="Yes.", sent_at=_at(4))

    (asked,) = _read(Model()).extractions

    earlier, new = asked.split("## New messages (extract facts from the [Lead] messages here)")
    assert "## Earlier in the conversation (context only, extract nothing from it)" in earlier
    assert "[Me] How do you find leads today?" in earlier and "[Lead] Hi Eracle, a list broker." in earlier
    assert "[Me] Does budget allow a change?" in earlier
    assert new.strip() == "[Lead] Yes."


def test_several_unread_messages_are_read_in_one_pass(box):
    sent, _ = _conversation(box)
    maillog.inbound(box, thread=sent.thread, body="Also, we are in Milan.", sent_at=_at(3))

    assert _read(Model(extracted=["Team of 40.", "Based in Milan."])).calls == (1, 0)
    assert not Message.objects.filter(direction="in", facts_read_at__isnull=True).exists()


def test_a_message_that_taught_nothing_is_read_with_one_call(box):
    _, reply = _conversation(box)

    assert _read(Model()).calls == (1, 0)
    reply.refresh_from_db()
    assert reply.facts_read_at is not None and facts.facts_about(LEAD) == []


# ── The two calls ─────────────────────────────────────────────────


def test_nothing_we_wrote_and_no_name_of_ours_can_be_taken_for_a_fact_about_them(box):
    """Both calls are told who [Me] is, and the extraction is told to read only the lead."""
    _read(Model(extracted=["CTO at Acme."]), profile=PROFILE)
    _conversation(box)

    model = _read(Model(extracted=["Team of 40."], events=[_add("Team of 40.")]), profile=PROFILE)

    assert "[Me] is named Eracle" in model.rules
    assert "Never extract facts about what [Me] said, offered, or asked." in model.rules
    assert "[Me] is Eracle" in model.reconciliations[0]
    assert "at most 30 facts" in model.reconciliations[0]


def test_one_call_gives_at_most_fifteen_facts(operator):
    model = _read(Model(extracted=[f"Fact {number}." for number in range(20)]), profile=PROFILE)

    assert "between 0 and 15 facts" in model.rules
    assert len(facts.facts_about(LEAD)) == 15


def test_a_contradiction_leaves_only_the_newer_fact(box):
    sent, _ = _conversation(box)
    _read(Model(extracted=["No budget this year."]))
    maillog.inbound(box, thread=sent.thread, body="Budget landed.", sent_at=_at(9))

    model = _read(Model(extracted=["Budget landed."], events=[
        {"id": "0", "text": "Budget landed.", "event": "UPDATE", "old_memory": "No budget this year."}]))

    assert Contact.objects.get().facts == [{"text": "Budget landed.", "learned_at": _at(9).isoformat()}]
    assert '"id": "0", "text": "No budget this year."' in model.reconciliations[0].replace("'", '"')


def test_a_fact_that_no_longer_holds_is_deleted_and_the_rest_stay(box):
    sent, _ = _conversation(box)
    _read(Model(extracted=["Is called Eracle.", "Team of 40."]))
    maillog.inbound(box, thread=sent.thread, body="Still 40 of us.", sent_at=_at(9))

    _read(Model(extracted=["Team of 40."], events=[
        {"id": "0", "text": "Is called Eracle.", "event": "DELETE"},
        {"id": "1", "text": "Team of 40.", "event": "NONE"},
        {"id": "7", "text": "Nobody.", "event": "DELETE"}]))

    assert facts.facts_about(LEAD) == ["Team of 40."]


def test_a_failed_extraction_stores_nothing_so_the_next_run_tries_again(box):
    _, reply = _conversation(box)

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(_broken)):
        with pytest.raises(RuntimeError, match="model down"):
            facts.bring_up_to_date(LEAD, profile=PROFILE)
        with pytest.raises(RuntimeError, match="model down"):
            facts.bring_up_to_date("new@acme.com", profile=PROFILE)

    reply.refresh_from_db()
    contact = Contact.objects.get()
    assert (reply.facts_read_at, contact.facts, contact.facts_read_from) == (None, [], "")
    assert _read(Model(extracted=["Team of 40."]), profile=PROFILE).calls == (1, 0)


def test_a_failed_reconciliation_stores_nothing(box):
    _read(Model(extracted=["CTO at Acme."]), profile=PROFILE)
    before = Contact.objects.values().get()
    _, reply = _conversation(box)

    with patch.object(facts, "_request_memory_actions", side_effect=RuntimeError("model down")):
        with pytest.raises(RuntimeError, match="model down"):
            _read(Model(extracted=["Team of 40."]), profile=PROFILE)

    reply.refresh_from_db()
    assert Contact.objects.values().get() == before
    assert reply.facts_read_at is None
