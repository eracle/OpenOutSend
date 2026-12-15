"""What an `agentic_fsm` machine needs to write to people by email: a `Folder` whose files
are states, each an email that goes and moves them on, `Wait`, which rests for a time, and
`Reply`, the turn the machine takes in every state when they write.

    emails/request/
      reply.j2                        how whoever writes is answered, in any state
      1-which_country.prompt.j2       asked at once; the model writes it
      2-still_there-4d.txt.j2         four days later, sent as written

    from datetime import timedelta
    from agentic_fsm import FinalState, InitialState, State
    from openoutsend.machines import ON_REPLY, Folder, MailMachine, Person, Reply, Wait

    FOLDER = Folder(Path(__file__).parent / "emails/request")
    S = FOLDER.states(                                 # a state per file, plus these
        "Request",
        received=InitialState("Just arrived", handler=read_it),
        quiet=State("Every question has gone", handler=Wait(rests=timedelta(days=5))),
        accepted=FinalState("Their answer makes the request workable"),
        dropped=FinalState("They declined, withdrew, or never answered"),
    )

    EDGES = [
        ((S.which_country, S.still_there), S.dropped, withdrawn),            # a function says so
        (S.received, S.which_country),
        (S.which_country, S.still_there),                                     # its email was sent
        (S.still_there, S.quiet),
        (S.quiet, S.dropped),
        ((S.which_country, S.still_there, S.quiet), S.accepted, ON_REPLY),   # the model chose it
    ]

    class Asker(Person):
        variables = property(lambda self: {"country": self.entity.country})
        mailbox = property(lambda self: the_box())

    requests = MailMachine(S, EDGES, load=get_request, person=Asker, folder=FOLDER, reply=Reply())

**The folder is the machine's emails and prompts; the edges are code.** An edge is taken
because its state's email was sent, because a function says so, or because the model chose
it on a reply (``ON_REPLY``). No prompt is passed through code.

`agentic_fsm` keeps no clock and knows no channel: when a move is tried is its caller's
job. Scheduling and the thread are this package's, built from what the library has: a
handler that says "not now", an edge from a state to itself, a log whose newest row
says when the entity last moved, and one seam (`Machine.handler_of`) where the reply
turn goes ahead of every state's own handler.

**A reply is answered in whatever state they are**: they stay there (a move from the state
to itself), or the turn takes one of the state's ``ON_REPLY`` edges. Leaving them alone and
handing them to a person are states too (``Reply(suppresses=, hands_over=)``): where someone
is, is read from their state and nothing else. In the states ``Reply(silent=)`` names, a message
that needs no answer is closed and nothing is sent. An email moves them to the next state as it
goes, so whoever answers one writes from the state after it.

**No state is a conversation.** What ties the emails to one person together is their
contact, one per product: its timeline and its facts (`emails/contacts.py`,
`emails/facts.py`), which every model call about that product reads, whichever machine
makes it.

**One entity answers a person, whatever thread they write in**: the first to email them in a
machine with a ``Reply``, or the one a host names (``MailMachine.take_over``), until it
reaches a final state. When the last thing they wrote needs a reply, the turn is taken: it
reads everything that passed, and one reply answers it all (`contacts.waiting`).

**Nobody owed an answer gets anything else.** An email's state says "not now" for them, and
the machine refuses the send (`MailMachine._sendable_address`).

A wait and an email's days count from the entity's newest move, so an answered reply delays
what comes next.
"""
from openoutsend.machines.folder import Folder
from openoutsend.machines.handlers import ON_REPLY, Reply, Turn, Wait
from openoutsend.machines.machine import MailMachine
from openoutsend.machines.person import Person

__all__ = ["ON_REPLY", "Folder", "MailMachine", "Person", "Reply", "Turn", "Wait"]
