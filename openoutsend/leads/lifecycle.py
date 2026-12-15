"""The deal machine: a sequence folder, read as a machine of waits and sends.

    agfsm --machine openoutsend.leads.lifecycle:cold show

Every folder becomes the same shape, built when it is asked for (`machine_for`), one
machine per folder under the folder's name (`leads/states.machine_name`):

    awaiting_E<k>   a wait: step k's gap, after the deal's newest move (the send of
                    step k-1, or an answer since), or after the deal's `start_at` for
                    the step it opens with, in business days
    sending_E<k>    step k is due and waits for a box the send guards say is free
    closing         after the last step, when the install answers replies
                    (``OUTSEND_CONVERSATIONS``, `core/conf.py`): a wait in which a
                    reply is still answered, and silence ends the deal

and a final state per way a deal ends (`ENDINGS`). Three things end one:

    a condition     from every open state: `unsubscribed` and `undeliverable` when the
                    address is on the suppression list, `stopped` when the line was
                    piped with `stop`
    a reply         from every open state: the model chooses the ending that fits what
                    they wrote, by its description
    the state       `missed` when every step was past its grace on arrival, `sent` after
                    the last step, `unresponsive` on silence in `closing`

A deal's state is kept by `agentic_fsm` (its Django backend's two tables, in this
store): one current-state row per deal and an append-only log of every move. Each state
has one handler, declared below, and nothing writes a deal's state except it, so a
folder's edges are its whole graph, and a move's time in the log is what the next wait
counts from. Nothing about timing is kept on the deal.

**A deal that must stop is ended before anything else is tried**: the conditions come
ahead of a reply's turn and of the state's handler.

**Neither half of a step decides.** The wait runs out, the send sends: an email
template as written, a prompt template through the model, and the deal moves on either
way.

**A reply is answered in whatever state the deal is**, in an install that answers
replies: the machine takes a reply turn ahead of every state's handler (`machines.Reply`,
`leads/conversing.py`). The model answers and the deal stays where it is, or it ends the
deal. An answer is a move, so the step that follows falls due its days
after the answer. One deal answers a lead who is in several, whichever sequence's email
they wrote under: the first that wrote to them, until it ends (`emails/contacts.claim`).
An install that answers none ends the deal `sent` with its last step;
a reply there is stored for a person, and holds the deal's steps until that person
answers.

**Nobody owed an answer is sent a step, and nobody who wrote gets the script as
written.** A send says "not now" for a lead with a message of theirs unanswered, in any
machine (`emails/contacts.owed_an_answer`). A step sent as written is skipped for a lead
who has written in the deal's threads: the deal moves on with nothing sent. A step
written from a prompt still goes, since the model reads everything that passed.

**Which box sends is chosen before the send runs.** The send guards (warm capacity,
pacing, the sending window) are the caller's: the send pass (`send_pass.py`) sets what
they chose on the deal as its `plan` and fires with the deal in hand. A fire with no
deal in hand (the `agfsm` CLI, `progress`) asks the planner for that one deal, so a
send made from the CLI is one the pass could have made right now, and no other.

**A send's handler saves the deal itself**, with the fields its send wrote, and the
fire runs in one transaction that holds the deal's state row from read to move, so the
send's row, the deal and the move commit together.
"""
from __future__ import annotations

import types
from dataclasses import replace
from functools import lru_cache

from agentic_fsm import FinalState, InitialState, Handler, State, States

from openoutsend.leads.states import (
    BAD_TIMING,
    CLOSING,
    CONVERTED,
    HAS_SOLUTION,
    MISSED,
    NO_BUDGET,
    NOT_INTERESTED,
    ON_A_REPLY,
    SENDING,
    SENT,
    STOPPED,
    UNDELIVERABLE,
    UNRESPONSIVE,
    UNSUBSCRIBED,
    WAITING,
    WRONG_FIT,
    awaiting,
    machine_name,
    sending,
)
from openoutsend.machines import ON_REPLY, MailMachine, Reply, Wait

ENDINGS = {
    CONVERTED: "They booked a meeting, agreed to a trial or committed to a next step; a \"thanks\" is not that",
    NOT_INTERESTED: "They declined",
    WRONG_FIT: "Their situation isn't one we solve",
    NO_BUDGET: "They have the problem but can't or won't pay",
    HAS_SOLUTION: "What they use works for them",
    BAD_TIMING: "Interested, but not now",
    UNRESPONSIVE: "Nothing is left to answer, or they stayed silent after the last email",
    UNSUBSCRIBED: "They ask to be left alone, or answer with an insult: their address is never written to again",
    UNDELIVERABLE: "The receiver says nobody is at the address",
    STOPPED: "The line was piped with `stop`: what the sequence was for has happened",
    MISSED: "Every step was past its grace when the lead arrived, so nothing was sent",
    SENT: "Every step has gone, and replies are left to a person",
}
"""How a deal ends: each final state, described by when it is chosen. The model reads the
descriptions of the ones a reply may lead to (``ON_A_REPLY``)."""

# ── Finding a deal's machine ──


def machine_of(deal):
    """The machine *deal* moves through: its sequence folder's."""
    from openoutsend.core.sequences import for_deal

    return machine_for(for_deal(deal))


def machine_for(sequence):
    """The machine a sequence folder is, built once per folder as it reads now."""
    from openoutsend.core.conf import conversations

    return _machine(sequence, conversations())


@lru_cache(maxsize=64)
def _machine(sequence, converses: bool):
    from openoutsend.core.sequences import BUILT_IN_REPLY
    from openoutsend.leads.person import DealPerson
    from openoutsend.machines import Folder

    states = _states(sequence, converses)
    return DealMachine(
        states, _edges(sequence, states, converses),
        load=load_deal,
        person=DealPerson,
        folder=Folder(replace(sequence, reply=sequence.reply or BUILT_IN_REPLY)),
        reply=Reply(suppresses=UNSUBSCRIBED) if converses else None,
        name=machine_name(sequence.name),
    )


class DealMachine(MailMachine):
    """A sequence's machine, whose runs over every deal look at the open ones alone.

    A deal may have ended in a state this machine does not have: `converted`, before the
    install stopped answering replies, or `completed`, before 3.0. It is over either way.
    """

    def progress_all(self, tag: str | None = None, *, entities=None, **options):
        return super().progress_all(tag, entities=self._still_open(entities), **options)

    def due(self, tag: str | None = None, *, entities=None):
        return super().due(tag, entities=self._still_open(entities))

    def _still_open(self, entities) -> set[str]:
        """The ids of the sequence's open deals, only those among *entities* when given."""
        from openoutsend.leads.models import Deal

        still_open = Deal.objects.filter(sequence=self.folder.name).open().values_list("pk", flat=True)
        ids = {str(pk) for pk in still_open}
        return ids if entities is None else ids & {str(entity) for entity in entities}


def __getattr__(name: str):
    """A sequence's machine as an attribute of this module, for ``agfsm --machine``.

    ``openoutsend.leads.lifecycle:cold`` is the built-in sequence's; any other name is
    a folder under the operator's sequences directory.
    """
    from openoutsend.core.sequences import SequenceError, named

    if name.startswith("__"):
        raise AttributeError(name)
    try:
        return machine_for(named(name))
    except SequenceError as error:
        raise AttributeError(str(error)) from error


def load_deal(deal_id: str):
    """The deal with its lead and box, as every handler reads it."""
    from openoutsend.leads.models import Deal

    return Deal.objects.select_related("lead", "mailbox", "thread").get(pk=deal_id)


# ── When a step is due ──


def opening_step(deal, sequence) -> tuple | None:
    """The step a deal not yet written to opens with, and when it is due — or ``None``.

    Step 0 is due its days after ``start_at``, and each later step its days after the
    one before. A step already more than ``GRACE_DAYS`` overdue when the deal was
    enrolled is skipped (``core/conf.py`` says why), and the next counts from when the
    skipped one was due, so skipping never pushes the rest of the sequence later.
    ``None`` when every step was past its grace on arrival. Days are the lead's
    (``core/business_time.py``).
    """
    from openoutsend.core.business_time import add_business_days, business_days_between
    from openoutsend.core.conf import GRACE_DAYS
    from openoutsend.core.sending_window import lead_timezone

    zone = lead_timezone(deal.lead)
    due = deal.start_at
    for step in sequence.steps:
        due = add_business_days(due, step.days, zone)
        if business_days_between(due, deal.created_at, zone) <= GRACE_DAYS:
            return step, due
    return None


def _step_due(sequence, step):
    """When a deal resting in ``awaiting_E<k>`` is due *step*, as its wait asks it.

    A deal written to counts the step's days from the move that brought it here, which
    is the send of the step before. One not yet written to is waiting for the step it
    opens with, due where ``opening_step`` puts it.
    """

    def due_at(deal, entered_at):
        from openoutsend.core.business_time import add_business_days
        from openoutsend.core.sending_window import lead_timezone

        if deal.thread_id is None:
            opening = opening_step(deal, sequence)
            if opening is not None and opening[0].number == step.number:
                return opening[1]
        return add_business_days(entered_at, step.days, lead_timezone(deal.lead))

    return due_at


def _quiet_until(sequence):
    """When a deal whose last move was at *entered_at* closes for silence."""
    from openoutsend.core.conf import CONVERSATION_CLOSES_AFTER_BUSINESS_DAYS

    own = sequence.reply
    days = own.days if own and own.days else CONVERSATION_CLOSES_AFTER_BUSINESS_DAYS

    def closes_at(deal, entered_at):
        from openoutsend.core.business_time import add_business_days
        from openoutsend.core.sending_window import lead_timezone

        return add_business_days(entered_at, days, lead_timezone(deal.lead))

    return closes_at


# ── What ends a deal in any state ──


def unsubscribed(deal) -> bool:
    """Their address is on the suppression list because they asked to stop."""
    from openoutsend.leads.suppression import cause_of

    return cause_of(deal.lead.email) == UNSUBSCRIBED


def undeliverable(deal) -> bool:
    """Their address is on the suppression list because nobody is at it."""
    from openoutsend.leads.suppression import cause_of

    return cause_of(deal.lead.email) == UNDELIVERABLE


def piped_stop(deal) -> bool:
    """Their line was piped with `stop`."""
    return deal.stop


# ── The handlers ──


class Awaiting(Handler):
    """Waiting for a step's day. The first one also places a deal that arrived late:
    at the first step not past its grace, or at `missed` when every step was."""

    reads_only = True

    def __init__(self, sequence, step):
        self.sequence = sequence
        self.number = step.number
        self.wait = Wait(rests=_step_due(sequence, step), to=sending(step.number))

    def run(self, deal, targets: tuple):
        if self.number == 0:
            opening = opening_step(deal, self.sequence)
            if opening is None:
                return _target(targets, MISSED)
            if opening[0].number != 0:
                return _target(targets, awaiting(opening[0].number))
        return self.wait


class Sending(Handler):
    """Sending a step that is due: as written, or through the model when it is a prompt.

    ``file`` is the step of the sequence it sends, ``after`` the state it leads to. With no
    box free it says "not now".
    """

    def __init__(self, step, after: str):
        self.file = step
        self.after = after

    def run(self, deal, targets: tuple):
        from openoutsend.emails.steps.send import send_step
        from openoutsend.machines.machine import running
        from openoutsend.planner import plan_for

        if running().owed_an_answer(deal):
            return None
        if self.file.is_email and _has_written(deal):
            return _target(targets, self.after)
        plan = getattr(deal, "plan", None) or plan_for(deal)
        if plan is None or not send_step(deal, self.file, plan):
            return None
        running().claim(deal)
        deal.save()
        return _target(targets, self.after)


class Closing(Handler):
    """Every step has gone: the deal waits its quiet days, then closes on silence.
    Nobody owed an answer is closed, however long it takes to give it. The address is not
    suppressed: silence is not a request to stop, and a later approach might suit them."""

    reads_only = True

    def __init__(self, sequence):
        self.wait = Wait(rests=_quiet_until(sequence), to=UNRESPONSIVE)

    def run(self, deal, targets: tuple):
        from openoutsend.machines.machine import running

        return None if running().owed_an_answer(deal) else self.wait


def _has_written(deal) -> bool:
    """Whether *deal*'s lead ever wrote in the deal's own threads."""
    from openoutsend.machines import channel

    return channel.has_written(machine_name(deal.sequence), deal.pk)


def _target(targets: tuple, name: str):
    """The state called *name* among a handler's *targets*."""
    return next(target for target in targets if target == name)


# ── The states ──


def _states(sequence, converses: bool) -> type[States]:
    """The folder's states: a wait and a send per step, the closing wait, and the endings
    an install that answers replies, or one that doesn't, can reach."""
    last = CLOSING if converses else SENT
    endings = (*ON_A_REPLY, UNDELIVERABLE, STOPPED, MISSED) if converses \
        else (UNSUBSCRIBED, UNDELIVERABLE, STOPPED, MISSED, SENT)

    def declare(namespace):
        for step in sequence.steps:
            number = step.number
            following = sequence.after(number)
            kind = InitialState if number == 0 else State
            namespace[awaiting(number)] = kind(
                f"Waiting for the day {step.path.name} is due.",
                handler=Awaiting(sequence, step), tags={WAITING},
            )
            namespace[sending(number)] = State(
                f"{step.path.name} is due, and goes when the send guards have a box free. "
                "A deal with no address rests here until one arrives.",
                handler=Sending(step, awaiting(following.number) if following else last),
                tags={SENDING},
            )
        if converses:
            namespace[CLOSING] = State(
                "Every step has gone. A reply is still answered; silence closes the deal.",
                handler=Closing(sequence), tags={WAITING},
            )
        for ending in endings:
            namespace[ending] = FinalState(ENDINGS[ending])

    return types.new_class("DealState", (States,), exec_body=declare)


# ── The edges ──


def _edges(sequence, states, converses: bool) -> list:
    """The folder's graph: what ends a deal in any state, where each state's handler may
    send it, and, where replies are answered, the endings a reply's turn may choose."""
    steps = sequence.steps
    still_open = tuple(state for state in states if not state.is_final)
    # Tried in this order: someone who asked to stop is `unsubscribed`, `stop` piped or not.
    edges = [
        (still_open, states(UNSUBSCRIBED), unsubscribed),
        (still_open, states(UNDELIVERABLE), undeliverable),
        (still_open, states(STOPPED), piped_stop),
    ]
    for step in steps:
        due = states(sending(step.number))
        edges.append((states(awaiting(step.number)), due))
        edges.append((due, states(due.handler.after)))
    edges += [(states(awaiting(0)), states(awaiting(step.number))) for step in steps[1:]]
    edges.append((states(awaiting(0)), states(MISSED)))
    if converses:
        edges.append((states(CLOSING), states(UNRESPONSIVE)))
        edges += [(still_open, states(ending), ON_REPLY) for ending in ON_A_REPLY]
    return edges
