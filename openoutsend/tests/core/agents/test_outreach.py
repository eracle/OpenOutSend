"""The outreach agent: the frame, the conversation it is handed, and the email it writes.

Every message is the same call — the frame as the system prompt, then the history with
the lead, then the prompt for this email — so these tests check each part once rather
than one template per stage.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from openoutsend.emails.models import Thread
from openoutsend.tests.emails import maillog
from openoutsend.tests.factories import DealFactory, LeadFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def deal(site_config):
    """A deal whose lead's facts are up to date."""
    from openoutsend.emails import facts
    from openoutsend.tests.conftest import CAMPAIGN_TARGET, PRODUCT_DOCS

    lead = LeadFactory(email="lead@acme.com", first_name="Anna")
    with patch.object(facts, "extract_facts", return_value=[
            "Senior engineer at Acme Corp.", "Based in Berlin, Germany."]):
        facts.bring_up_to_date(lead.email, profile=lead.profile_text, product=PRODUCT_DOCS, target=CAMPAIGN_TARGET)
    return DealFactory(lead=lead)


# ── The frame ─────────────────────────────────────────────────────


class TestTheFrame:
    def test_it_carries_the_install_and_the_lead(self, deal):
        from openoutsend.core.agents.outreach import render_frame
        from openoutsend.tests.conftest import CAMPAIGN_TARGET, PRODUCT_DOCS

        frame = render_frame(deal)

        assert PRODUCT_DOCS in frame
        assert CAMPAIGN_TARGET in frame
        assert ("## What We Know About Them\n- Senior engineer at Acme Corp.\n- Based in Berlin, Germany.\n\n"
                "## Where the Conversation Stands") in frame
        assert deal.lead.profile_text not in frame
        assert f"Today is {timezone.now():%Y-%m-%d}" in frame

    def test_it_carries_the_rules_every_message_shares_and_no_step_rules(self, deal):
        """Mom Test and the honesty rules are the frame's; a step's own (cold's no-link
        rule) come with its prompt, so a step that needs a link can just say so."""
        from openoutsend.core.agents.outreach import render_frame

        frame = render_frame(deal)

        assert "You follow the Mom Test method." in frame
        assert "Never volunteer the product." in frame
        assert "never ask for a meeting" not in frame
        assert "Never claim to have done something outside this conversation" in frame
        assert "No link of any kind" not in frame

    def test_it_asks_for_a_short_message_as_on_linkedin_not_for_an_email(self, deal):
        from openoutsend.core.agents.outreach import Email, render_frame

        asked_for = "as you would write it on LinkedIn to someone you are getting to know: 1-3 sentences"

        assert asked_for in render_frame(deal)
        assert asked_for in Email.model_fields["message"].description

    def test_it_asks_every_message_for_something_genuine_and_sourced(self, deal):
        """A real thing from the past, never an invented one."""
        from openoutsend.core.agents.outreach import render_frame

        frame = render_frame(deal)

        assert "Carry one genuine thing from your past with this person" in frame
        assert "rather than fake familiarity" in frame

    def test_it_says_how_long_ago_we_wrote_and_how_many_went_unanswered(self, deal):
        from openoutsend.core.agents.outreach import render_frame

        assert "You last wrote to them" not in render_frame(deal)

        box = maillog.mailbox()
        thread = Thread.objects.create(mailbox=box)
        now = timezone.now()
        maillog.outbound(box, thread=thread, to=deal.lead.email, sent_at=now - timedelta(days=9))
        maillog.inbound(box, thread=thread, sender=deal.lead.email, sent_at=now - timedelta(days=8))
        maillog.outbound(box, thread=thread, to=deal.lead.email, sent_at=now - timedelta(days=7))
        maillog.outbound(box, thread=thread, to=deal.lead.email, sent_at=now - timedelta(days=3))

        assert ("You last wrote to them 3 day(s) ago. "
                "You have sent 2 email(s) in a row without a reply.") in render_frame(deal)

    def test_a_section_with_nothing_to_say_is_left_out(self, operator):
        """A machine that declares no product (not a deal's) gets a frame without one."""
        from openoutsend.core.agents.prompt import frame_for

        frame = frame_for("someone@example.com")

        assert "## Our Product/Service" not in frame and "## Campaign Target" not in frame
        assert "how they handle the problem we work on today" in frame
        assert "propose a couple of concrete times" in frame

    def test_a_lead_with_no_facts_yet_falls_back_to_the_raw_profile_text(self, site_config):
        """What a session reads in the model's place, which makes no extraction call."""
        from openoutsend.core.agents.outreach import render_frame

        deal = DealFactory(lead=LeadFactory(profile_text="cto at acme, milan, 50 employees"))

        assert "cto at acme, milan, 50 employees" in render_frame(deal)

    def test_a_piped_field_never_replaces_what_the_library_says(self, site_config):
        """A line may carry any key, `facts` and `today` included."""
        from openoutsend.core.agents.outreach import render_frame
        from openoutsend.tests.conftest import PRODUCT_DOCS

        deal = DealFactory(lead=LeadFactory(profile_text="cto at acme"), fields={
            "facts": ["Piped."], "today": "1999-01-01", "profile": "piped", "product_docs": "Piped."})

        frame = render_frame(deal)

        assert "Piped." not in frame and "1999-01-01" not in frame
        assert "## What We Know About Them\ncto at acme" in frame
        assert PRODUCT_DOCS in frame

    def test_a_sequences_own_frame_is_the_one_its_emails_are_written_inside(self, site_config, tmp_path):
        from openoutsend.core.agents.outreach import render_frame
        from openoutsend.tests.factories import sequence_folder

        name = sequence_folder(tmp_path, "after-a-demo", {
            "0-a.prompt.j2": "Write.",
            "frame.j2": '{% extends "outsend/frame.j2" %}{% block machine %}Their demo: {{ notes }}{% endblock %}'})

        assert "Their demo: six people." in render_frame(DealFactory(sequence=name, fields={"notes": "six people."}))

    def test_a_lead_with_nothing_on_file_still_renders(self, site_config):
        from openoutsend.core.agents.outreach import render_frame

        deal = DealFactory(lead=LeadFactory(profile_text=""))

        assert "## What We Know About Them\n(nothing yet)" in render_frame(deal)


# ── The conversation ──────────────────────────────────────────────


class TestTheConversation:
    def test_a_first_email_is_its_prompt_alone(self, deal):
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        seen = []

        def model(messages, info: AgentInfo):
            seen.extend(messages)
            return _email_call(info)

        with _the_model(FunctionModel(model)):
            write_email_to(deal, "Say hello.")

        (request,) = seen
        assert [part.content for part in request.parts if part.part_kind == "user-prompt"] == [
            "## Write this email now\n\nSay hello."]

    def test_the_prompt_comes_after_the_history_handed_as_messages_with_no_old_prompt(self, deal):
        from pydantic_ai.messages import ModelResponse
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        box = maillog.mailbox()
        deal.thread = Thread.objects.create(mailbox=box)
        deal.save()
        maillog.outbound(box, thread=deal.thread, body="Hello Anna.", step=0,
                         prompt="Say hello, and name the price.", sent_at=timezone.now() - timedelta(days=1))
        maillog.inbound(box, thread=deal.thread, body="Hi, who is this?")
        seen = []

        def model(messages, info: AgentInfo):
            seen.extend(messages)
            return _email_call(info)

        with _the_model(FunctionModel(model)), patch("openoutsend.core.agents.outreach.bring_up_to_date"):
            write_email_to(deal, "Answer them.")

        ours = [message for message in seen if isinstance(message, ModelResponse)]
        assert "Hello Anna." in ours[0].parts[0].content
        text = repr(seen)
        assert text.index("Hello Anna.") < text.index("Hi, who is this?") < text.index("Answer them.")
        assert "price" not in text

    def test_a_first_email_is_written_from_facts_extracted_just_before_it(self, site_config):
        """The lead's profile, what we sell and to whom go in; the frame carries what comes out."""
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        from openoutsend.tests.conftest import CAMPAIGN_TARGET, PRODUCT_DOCS

        deal = DealFactory(lead=LeadFactory(email="new@acme.com", profile_text="cto at acme"))
        frames = []

        def model(messages, info: AgentInfo):
            frames.append(messages[0].parts[0].content)
            return _email_call(info)

        with _the_model(FunctionModel(model)), patch(
                "openoutsend.emails.facts.extract_facts", return_value=["Runs tech at Acme."]) as extract:
            write_email_to(deal, "Say hello.")
            write_email_to(deal, "Say hello again.")

        extract.assert_called_once()
        assert all(part in extract.call_args.args[0] for part in ("cto at acme", PRODUCT_DOCS, CAMPAIGN_TARGET))
        assert all("## What We Know About Them\n- Runs tech at Acme." in frame for frame in frames)
        assert len(frames) == 2

    def test_no_email_is_written_when_the_facts_cannot_be_read(self, deal):
        from pydantic_ai.models.function import FunctionModel

        def model(messages, info):
            raise AssertionError("the email was written without the facts")

        with _the_model(FunctionModel(model)), patch(
                "openoutsend.core.agents.outreach.bring_up_to_date", side_effect=RuntimeError("model down")):
            with pytest.raises(RuntimeError, match="model down"):
                write_email_to(deal, "Answer them.")


def write_email_to(deal, prompt):
    from openoutsend.core.agents.outreach import write_email

    return write_email(deal, prompt)


def _email_call(info):
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    tool = info.output_tools[0]
    return ModelResponse(parts=[ToolCallPart(tool.name, {"message": "Hi."})])


def _the_model(model):
    from unittest.mock import patch

    return patch("openoutsend.core.agents.outreach.get_llm_model", return_value=model)


# ── The call ──────────────────────────────────────────────────────


def model_writing(**fields):
    """The install's model, answering every call with an email of *fields*."""
    from unittest.mock import patch

    from pydantic_ai.models.test import TestModel

    return patch("openoutsend.core.agents.outreach.get_llm_model",
                 return_value=TestModel(custom_output_args=fields))


class TestWriteEmail:
    def test_rejects_an_opener_without_a_subject(self, deal):
        from openoutsend.core.agents.outreach import write_email

        with model_writing(message="Hi."), pytest.raises(ValueError, match="no subject"):
            write_email(deal, "Say hello.", opener=True)

    def test_accepts_a_well_formed_opener(self, deal):
        from openoutsend.core.agents.outreach import Email, write_email

        with model_writing(subject="quick question", message="Hi."):
            email = write_email(deal, "Say hello.", opener=True)

        assert email == Email(subject="quick question", message="Hi.")

    def test_an_email_in_an_existing_thread_needs_no_subject(self, deal):
        from openoutsend.core.agents.outreach import Email, write_email

        with model_writing(message="Hi again."):
            email = write_email(deal, "Say hello again.")

        assert email == Email(subject=None, message="Hi again.")

    def test_it_only_writes(self):
        """Which step is owed and whether a conversation ends are never asked of it."""
        from openoutsend.core.agents.outreach import Email

        assert set(Email.model_fields) == {"subject", "message"}


# ── Cold's opener, rendered ───────────────────────────────────────


class TestTheColdOpener:
    """``sequences/cold/0-opener.prompt.j2``, the first-touch prompt."""

    def _render(self, deal, prompt_line):
        from openoutsend.core.sequences import cold
        from openoutsend.emails.steps.send import step_fields

        return cold().first.render(**step_fields(deal, prompt_line))

    def test_it_draws_a_prompt_line(self):
        from openoutsend.core.sequences import cold

        assert cold().first.uses_prompt_line

    def test_the_line_reaches_the_prompt(self, deal):
        from openoutsend.core.prompt_lines import choose

        line = choose("plain-ask")

        assert line.prompt in self._render(deal, line)

    def test_the_hard_rules_are_in_it_whatever_the_line_says(self, deal):
        """They live in the step file, so no prompt-line file has to remember them."""
        from openoutsend.core.prompt_lines import choose

        prompt = self._render(deal, choose("plain-ask"))

        assert "No link of any kind" in prompt
        assert "No meeting request" in prompt
        assert "At most 75 words" in prompt
        assert "A first email asks for no meeting either" in prompt

    def test_an_install_with_no_lines_still_renders_an_opener(self, deal):
        assert "one genuine discovery question" in self._render(deal, None)
