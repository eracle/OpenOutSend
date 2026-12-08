"""The names of a deal's states, and of the machine that keeps them.

A deal's state is kept by `agentic_fsm`'s Django backend (`agentic_fsm_currentstate`,
one row per deal, beside an append-only log of every move), not by a column on `Deal`.
Every sequence folder is its own machine (`leads/lifecycle.py`), named after the
folder, and every one has the same shape:

    awaiting_E<k>   waiting for step k's day            (a wait)
    sending_E<k>    step k is due, waiting for a box    (the send guards)
    closing         every step has gone                 (a wait: a reply in it is answered,
                                                         silence ends the deal; only in an
                                                         install that answers replies)

and then one final state per way a deal ends, so why it ended is its state.

This module holds only names, so the models can import it. The states themselves are
declared per folder, where the machine is built.
"""
from __future__ import annotations

CLOSING = "closing"

# ── The endings ──

# What the model reads in a reply.
CONVERTED = "converted"
NOT_INTERESTED = "not_interested"
WRONG_FIT = "wrong_fit"
NO_BUDGET = "no_budget"
HAS_SOLUTION = "has_solution"
BAD_TIMING = "bad_timing"
# The model's too, and silence after the last step.
UNRESPONSIVE = "unresponsive"

# The model's too, and the suppression list. Distinct from `not_interested`, which is a
# verdict on the offer: this one is a verdict on being written to at all, and the only
# ending carrying a duty: the address goes on the account-wide list and stays there.
UNSUBSCRIBED = "unsubscribed"
# The receiver said there is nobody at that address. Not `unsubscribed`: nobody asked for
# anything, and a dead mailbox must not read as withdrawn consent.
UNDELIVERABLE = "undeliverable"
# The producer piped the line with `stop`: whatever the sequence was for has happened by
# other means (a payment), and only the producer knows what.
STOPPED = "stopped"

# Every step was already past its grace when the lead was enrolled
# (`leads/lifecycle.opening_step`), so nothing was ever sent. Not `unresponsive`: nobody
# was asked anything.
MISSED = "missed"
# Every step went and the install answers no replies (`core/conf.conversations`): the
# sequence was a broadcast, and nobody was waited on.
SENT = "sent"

#: The endings a reply's turn may choose, in the order the model is shown them.
ON_A_REPLY = (CONVERTED, NOT_INTERESTED, WRONG_FIT, NO_BUDGET, HAS_SOLUTION, BAD_TIMING,
              UNRESPONSIVE, UNSUBSCRIBED)

#: Where a deal that ended before 3.0 may still rest, with why in `Deal.outcome`. No
#: machine has the state: it is named so such a deal is never taken for an open one.
COMPLETED = "completed"

#: Every stored state of a deal that is over.
ENDED = frozenset({*ON_A_REPLY, UNDELIVERABLE, STOPPED, MISSED, SENT, COMPLETED})

# ── The queues ──

#: The queues a pass works (`send_pass.py`): the tags of a deal machine's states.
WAITING = "waiting"
SENDING = "sending"


def awaiting(number: int) -> str:
    """The state of a deal waiting for step *number*'s day."""
    return f"awaiting_E{number}"


def sending(number: int) -> str:
    """The state of a deal whose step *number* is due and waits for a free box."""
    return f"sending_E{number}"


def is_sending(state: str | None) -> bool:
    """Whether *state* is one where a step is due."""
    return bool(state) and state.startswith("sending_E")


def machine_name(sequence: str) -> str:
    """The name the deals of *sequence* are stored under: the `machine` column of the
    library's tables, and the prefix of a deal at the CLI (`agfsm fire deal-cold:42 …`)."""
    return f"deal-{sequence}"
