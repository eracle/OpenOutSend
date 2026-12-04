"""A deal's conversation: what the model answers from, and what a turn records.

In an install that holds conversations (`core/conf.conversations`), a deal whose every
step has gone rests in `conversing` (`leads/lifecycle.py`), where a `Recheck`
(`machines/`) holds its thread. The model reads
everything that passed and takes one turn: it answers and the deal stays, or it ends
the conversation and says why.

**What it answers from** is the frame the deal's machine renders for every message to
this lead (`core/agents/prompt.py`: who is writing, the product, what we know about
them, the Mom Test strategy, how a message reads), then everything that passed, then
the sequence's own conversation prompt (`core/sequences.py`), or the built-in one below
when the folder carries none.

**The built-in prompt says only when a conversation ends and why.** How to hold it is
the frame's, the same for every sequence.

**A turn that ends says why** (`DealTurn.outcome`), and that is written on the deal
with the move. `unsubscribed` also puts the address on the suppression list for good,
which ends the lead's other open deals; nothing is sent to somebody who asked to stop.
"""
from __future__ import annotations

import logging
from typing import Literal

from pydantic import Field, model_validator

from openoutsend.leads.states import CONVERSING
from openoutsend.machines import Turn

logger = logging.getLogger(__name__)

BUILT_IN_PROMPT = """\
This lead has replied. You are here because their newest message has not been answered yet, so there is always something to respond to.

## Ending the conversation

Keep it open by answering. End it only when it has reached its end, and say why with `outcome`:
- `converted` — they explicitly booked a meeting, agreed to a trial, or committed to a concrete next step. A polite "thanks", an acknowledgment, or silence does NOT count as converted.
- `not_interested` — they heard us out and explicitly declined
- `wrong_fit` — their situation doesn't match what we solve
- `no_budget` — they have the problem but can't or won't pay
- `has_solution` — they're already using something that works for them
- `bad_timing` — interested but not now
- `unresponsive` — they replied once and then went quiet mid-thread with nothing left to answer
- `unsubscribed` — they asked to stop being contacted: "take me off your list", "stop emailing me", "remove me", "do not contact me again". Choose it whenever the request is to *stop being contacted*, not merely to decline this offer: "not interested, thanks" is `not_interested`, "not interested, please don't email me again" is `unsubscribed`. The request is honoured silently and this person is never emailed again from any campaign.

Do not end a conversation that is still teaching us something. A lead who answers questions is worth continuing even if they will never buy.

**Ending the thread is not how you stop emailing someone.** Silence already does that: if you reply and they never write back, nothing further is ever sent. So end a conversation that has genuinely reached its end, not one that might go quiet — when in doubt, reply and let the lead decide."""


class DealTurn(Turn):
    """One turn of a deal's conversation: an answer, or its end with the reason."""

    outcome: Literal[
        "converted", "not_interested", "wrong_fit", "no_budget",
        "has_solution", "bad_timing", "unresponsive", "unsubscribed",
    ] | None = Field(
        default=None,
        description="Why the conversation ended. Required when `to` ends it; leave empty when answering.",
    )

    @model_validator(mode="after")
    def _ending_says_why(self):
        if self.to != CONVERSING and not self.outcome:
            raise ValueError("outcome is required when the conversation ends")
        return self


def prompt_for(deal, sequence) -> str:
    """How to answer *deal*'s thread: the sequence's conversation prompt, or the built-in one."""
    from openoutsend.emails.steps.send import step_fields

    own = sequence.conversation
    return own.render(**step_fields(deal, None)) if own else BUILT_IN_PROMPT


def record_turn(deal, turn: DealTurn) -> None:
    """Write on *deal* why its conversation ended, and honour a request to stop.

    Runs with the turn, before its move is written. An answer changes nothing here: the
    mail log holds it. The lead's other open deals are ended by the suppression, each
    by its own move; this one is ended by the turn's.
    """
    from openoutsend.leads.models import Outcome
    from openoutsend.leads.suppression import suppress_email

    if turn.to == CONVERSING:
        return
    logger.info("conversation with %s ended: %s", deal.lead.public_id, turn.outcome)
    deal.outcome = turn.outcome
    deal.save(update_fields=["outcome", "updated_at"])
    if turn.outcome == Outcome.UNSUBSCRIBED:
        suppress_email(deal.lead.email, reason="worded unsubscribe in a reply", leaving=deal)
