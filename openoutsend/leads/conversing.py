"""A deal's reply turn: what the model answers from, and what a turn records.

In an install that answers replies (`core/conf.conversations`), a deal's machine takes
a reply turn in every state (`leads/lifecycle.py`, `machines.Reply`): whenever the lead
writes, the model reads everything that passed with them and answers, and the deal
stays where it is; or it ends the deal and says why; or it reads a request to be left
alone and stops.

**What it answers from** is the frame the deal's machine renders for every message to
this lead (`core/agents/prompt.py`: who is writing, the product, what we know about
them, the Mom Test strategy, how a message reads), then everything that passed, then
the sequence's own `reply.j2` (`core/sequences.py`), or the built-in one
(`core/templates/prompts/deal_reply.j2`) when the folder carries none.

**The built-in prompt says only when a deal ends and why.** How to hold the
conversation is the frame's, the same for every sequence.

**A turn that ends says why** (`DealTurn.outcome`), and that is written on the deal
with the move. A turn that stops writes `unsubscribed`; the machine has put the address
on the suppression list by then, which ends the lead's other open deals.

**One part of a pass takes the turns.** A reply is answered where the pass answers
(`send_pass._converse`), by the model or by a calling agent; everywhere else in a pass
the turns are held (`replies_held`), so moving the waits and sending the steps calls no
model for a reply.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import Field, model_validator

from openoutsend.leads.states import COMPLETED
from openoutsend.machines import Turn

logger = logging.getLogger(__name__)

_HELD: ContextVar[bool] = ContextVar("openoutsend_replies_held", default=False)


@contextmanager
def replies_held():
    """Around the parts of a pass that take no reply turn: inside, a deal with a
    message waiting is handled by its state's own handler, which holds every send to
    someone owed an answer."""
    token = _HELD.set(True)
    try:
        yield
    finally:
        _HELD.reset(token)


def takes_replies() -> bool:
    """Whether a reply turn may be taken now."""
    return not _HELD.get()


class DealTurn(Turn):
    """One turn of a deal: an answer, a stop, or its end with the reason."""

    outcome: Literal[
        "converted", "not_interested", "wrong_fit", "no_budget",
        "has_solution", "bad_timing", "unresponsive",
    ] | None = Field(
        default=None,
        description="Why the deal ended. Required when `to` ends it; leave empty when answering or stopping.",
    )

    @model_validator(mode="after")
    def _ending_says_why(self):
        if self.to == COMPLETED and not self.outcome and not self.stop:
            raise ValueError("outcome is required when the deal ends")
        return self


def record_turn(deal, turn: DealTurn) -> None:
    """Write on *deal* why its turn ended it, or that it stopped.

    Runs with the turn, before its move is written. An answer changes nothing here: the
    mail log holds it. A stop writes `unsubscribed`: the machine suppressed the address,
    and a deal the turn left open is ended by its state's handler the next time it runs.
    """
    from openoutsend.leads.models import Outcome

    if turn.stop:
        outcome = Outcome.UNSUBSCRIBED
    elif turn.to == COMPLETED:
        outcome = turn.outcome
    else:
        return
    logger.info("the turn with %s ended the deal: %s", deal.lead.public_id, outcome)
    deal.outcome = outcome
    deal.save(update_fields=["outcome", "updated_at"])
