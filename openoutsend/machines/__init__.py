"""What an `agentic_fsm` machine needs to write to people by email: `Wait`, which rests
for a time, `Recheck`, which follows up while they are quiet and lets them go on
silence, and `Reply`, the turn the machine takes in every state when they write.

    from datetime import timedelta
    from agentic_fsm import FinalState, InitialState, State, States
    from openoutsend.machines import MailMachine, Recheck, Reply

    class Request(States):
        received = InitialState("Just arrived", handler=ask)    # calls requests.send(...)
        asked    = State("We asked them a question", handler=Recheck(
            follow_ups=[timedelta(days=2), timedelta(days=4)],   # written by the model
            prompt="They were asked to narrow the request. ...",
            rests=timedelta(days=5), to="dropped",               # silence after the last one
        ))
        accepted = FinalState("Their answer makes the request workable")
        dropped  = FinalState("They declined, withdrew, or never answered")

    EDGES = [
        (Request.received, Request.asked),
        (Request.asked,    Request.accepted),
        (Request.asked,    Request.dropped),
    ]
    requests = MailMachine(
        Request, EDGES, load=get_request, address=lambda r: r.email,
        reply=Reply(prompt="Answer what they ask. ...", ends=("accepted", "dropped")),
    )

`agentic_fsm` keeps no clock and knows no channel: when a move is tried is its caller's
job. Scheduling and the thread are this package's, built from what the library has: a
handler that says "not now", an edge from a state to itself, a log whose newest row
says when the entity last moved, and one seam (`Machine.handler_of`) where the reply
turn goes ahead of every state's own handler.

**Three words.** A reply is theirs, and the machine answers it in whatever state they
are: they stay there (a move from the state to itself), or the turn says stop, leaves
the message for a person, or ends them in a state the machine allows. A follow-up is
ours, sent in silence by a `Recheck`. A step is a sequence's email (`leads/`).

**No state is a conversation.** What ties the emails to one person together is their
contact, one per product: its timeline and its facts (`emails/contacts.py`,
`emails/facts.py`), which every model call about that product reads, whichever machine
makes it.

**Nobody owed an answer gets anything else.** A `Recheck` says "not now" for them, and
the machine refuses the send (`MailMachine._sendable_address`).

A wait counts from the entity's newest move, so an answered reply delays what comes
next and uses no follow-up up.
"""
from openoutsend.machines.handlers import FollowUp, FollowUpTurn, Recheck, Reply, Turn, Wait
from openoutsend.machines.machine import MailMachine

__all__ = ["FollowUp", "FollowUpTurn", "MailMachine", "Recheck", "Reply", "Turn", "Wait"]
