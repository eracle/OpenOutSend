"""A deal's reply turn: what the model answers from, and when in a pass it is taken.

In an install that answers replies (`core/conf.conversations`), a deal's machine takes
a reply turn in every state (`leads/lifecycle.py`, `machines.Reply`): whenever the lead
writes, the model reads everything that passed with them and answers, and the deal
stays where it is; or it moves the deal to the final state that says how it ended.

**What it answers from** is the frame the deal's machine renders for every message to
this lead (`core/agents/prompt.py`: who is writing, the product, what we know about
them, the Mom Test strategy, how a message reads), then everything that passed, then
the sequence's own `reply.j2` (`core/sequences.py`), or the built-in one
(`core/templates/prompts/deal_reply.j2`) when the folder carries none.

**When a deal ends, and as what, is in the descriptions of its final states**, which
the model is shown beside the choice, whatever the prompt. How to hold the conversation
is the frame's, the same for every sequence.

**Choosing `unsubscribed` puts the address on the suppression list**, which ends the
lead's other open deals.

**One part of a pass takes the turns.** A reply is answered where the pass answers
(`send_pass._converse`), by the model or by a calling agent; everywhere else in a pass
the turns are held (`replies_held`), so moving the waits and sending the steps calls no
model for a reply.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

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
