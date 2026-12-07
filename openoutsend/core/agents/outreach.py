# openoutsend/core/agents/outreach.py
"""The outreach agent: one call that writes one email of a sequence.

Every step written from a prompt is the same call: the frame (``frame.j2``) as the
system prompt, the whole history with this lead as the call's message history
(``core/agents/history.py``: what was said, never the prompts earlier steps were written
from), then the step's prompt as rendered (``core/sequences.py``; cold's opener is
``sequences/cold/E0-opener.prompt.j2``). ``emails/steps/send.py`` sends what comes back.

**It writes and decides nothing.** Which step a deal is owed is its state and when it
is due is that state's wait (``leads/lifecycle.py``), so the model is only ever asked
for the words. Whether a deal goes on or ends is asked of the turn that answers a
reply (``leads/conversing.py``).

**The rules live in the prompts, not in a check after the fact.** The frame carries
the ones every message shares (the Mom Test strategy, what the writer can do, how a
message reads; ``core/agents/prompt.py``), and what one step is for sits in its own
prompt. There is no generator-side validation of content and no retry; a draft is sent
as written.

**The model is asked for a short message, not an email.** Asked for an email it writes
a business letter; asked for what it would write on LinkedIn it writes like a person.
The message is sent as the email's body.

Single LLM call with structured output — no tool-calling loop.
"""
from __future__ import annotations

import logging

from django.utils import timezone
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from openoutsend.core.agents.history import history
from openoutsend.core.agents.prompt import frame_for
from openoutsend.core.llm import get_llm_model, run_agent_sync
from openoutsend.emails.facts import bring_up_to_date

logger = logging.getLogger(__name__)


class Email(BaseModel):
    """One email of a sequence, as the model wrote it."""

    subject: str | None = Field(
        default=None,
        description=(
            "Subject line. Required on the first email of a thread — short and specific, "
            "like a real person wrote it, not salesy. Omit when writing in an existing thread."
        ),
    )
    message: str = Field(
        min_length=1,
        description=(
            "A short message, as you would write it on LinkedIn to someone you are getting "
            "to know: 1-3 sentences, casual, warm. No greeting or sign-off, no signature. "
            "It is sent as the email's body."
        ),
    )


def write_email(deal, prompt: str, *, opener: bool = False) -> Email:
    """Write the next email to ``deal``'s lead from ``prompt``, after the whole history,
    once the facts about them are up to date with their profile, what we sell and what
    they wrote (``emails/facts.py``).

    ``opener`` says this email opens a thread, so it must carry a subject of its own;
    the caller knows, because a deal with no thread has not been written to.
    """
    public_id = deal.lead.public_id
    ours = deal_variables(deal)
    bring_up_to_date(deal.lead.email, profile=deal_profile(deal),
                     product=ours["product_docs"], target=ours["campaign_target"])
    agent = Agent(
        get_llm_model(),
        system_prompt=render_frame(deal),
        output_type=Email,
        # No temperature: the current Claude models reject one that isn't their default.
        model_settings={"timeout": 60},
    )
    so_far = history(deal.lead, timezone.now())
    email = run_agent_sync(agent.run(asked(prompt), message_history=so_far or None)).output
    if email is None:
        raise RuntimeError(f"LLM returned unparseable response for outreach to {public_id}")
    if opener and not email.subject:
        raise ValueError(f"opener for {public_id} has no subject")
    logger.info("outreach agent wrote to %s", public_id)
    return email


def render_frame(deal) -> str:
    """The system prompt every message to *deal*'s lead is written inside."""
    return frame_for(deal.lead.email, deal_variables(deal), profile=deal_profile(deal))


def deal_profile(deal) -> str:
    """What is known about a deal's lead beside their messages: the raw text the pipe carried."""
    return deal.lead.profile_text


def deal_variables(deal) -> dict:
    """What a deal's machine adds to the frame: the install's product, campaign and
    booking link."""
    from openoutsend.core.config import current

    config = current()
    return {
        "product_docs": config.product_docs or "",
        "campaign_target": config.campaign_target or "",
        "booking_link": config.booking_link or "",
    }


def asked(prompt: str) -> str:
    """The user message that follows the history: the prompt for this email."""
    return f"## Write this email now\n\n{prompt}"
