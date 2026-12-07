"""`MailMachine`: an `agentic_fsm.Machine` whose entities have an address, so its handlers
may wait and follow up, and the machine may answer whoever writes.

A `Wait` or a `Recheck` (`machines/handlers.py`) is given to a state as its handler, or
handed over to by a state's function. Either way it runs with nothing but the entity,
so it asks the machine that is running it (`running()`) for the rest: since when the
entity has rested where it is, what is waiting in its threads, and the send.

A machine given a `Reply` answers in every state: the handler it runs for a state
(`handler_of`) is the reply turn when a message of the entity's waits, and the state's
own otherwise.

**No automated email goes to someone owed an answer** (`_sendable_address`): a message
of theirs nothing of ours has answered, in any machine that sells the same product
(`emails/contacts.py`), one left for a person included. The answer to it is the one email that may go.

`progress` stops after a move back to a state it already left, so it makes at most one
turn or follow-up per call.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from agentic_fsm import Machine, MachineError, States
from django.utils import timezone

from openoutsend.errors import OutsendError
from openoutsend.machines import channel
from openoutsend.machines.handlers import READ, STOP_REASON, Recheck, Reply, Wait, left_for_a_person

DJANGO_BACKEND = "agentic_fsm.backends.django"

_RUNNING: ContextVar[MailMachine | None] = ContextVar("openoutsend_running_machine", default=None)


def now() -> datetime:
    """The time a wait is measured against."""
    return timezone.now()


def running() -> MailMachine:
    """The machine whose call is running the handler that asks."""
    machine = _RUNNING.get()
    if machine is None:
        raise OutsendError("a Wait or a Recheck runs only as a handler of a MailMachine")
    return machine


@dataclass(frozen=True)
class Rest:
    """Where an entity rests, read from its log."""

    state: States
    since: datetime
    """The time of its newest move: the clock every wait and follow-up counts from."""
    follow_ups_sent: int
    """The follow-ups sent since it entered the state."""


class MailMachine(Machine):
    """A machine whose entities each have an address, and may wait and converse.

    ``address`` gives an entity's email address and ``key`` its id (``entity.pk`` when
    left out). ``unsubscribe_url`` gives the opt-out link a resend box cannot send
    without. State is kept in this store, by the library's Django backend.

    Whatever the model writes to an entity, it writes inside the frame
    (``core/agents/prompt.py``). ``variables`` is what this machine adds to it: a
    function of the entity that returns the names its template uses, called at each
    render. ``frame`` is the source of a template that extends ``frame.j2`` with a
    block of the machine's own; left out, the library's frame is rendered.

    ``profile`` is what is known about an entity beside their messages: a function of the
    entity that returns text. The facts about them are extracted from it before the model
    first writes to them, and again when it changes (``emails/facts.py``), so it holds
    what describes the person and nothing that moves with each email. ``product_docs``
    and ``campaign_target``, where ``variables`` returns them, guide which facts matter.

    ``reply`` is how the machine answers whoever writes, in every state (``Reply``,
    `machines/handlers.py`). Each state that takes a reply turn gets an edge to itself.
    Left out, nobody is answered by the machine, and whoever wrote is owed an answer
    until a person gives it.
    """

    def __init__(
        self,
        states: type[States],
        edges: Iterable,
        *,
        load: Callable[[str], object],
        address: Callable[[object], str],
        key: Callable[[object], object] = lambda entity: entity.pk,
        unsubscribe_url: Callable[[object], str] = lambda entity: "",
        variables: Callable[[object], dict] = lambda entity: {},
        profile: Callable[[object], str] = lambda entity: "",
        frame: str | None = None,
        reply: Reply | None = None,
        backend=DJANGO_BACKEND,
        name: str | None = None,
    ):
        self.address = address
        self.key = key
        self.unsubscribe_url = unsubscribe_url
        self.variables = variables
        self.profile = profile
        self.frame_template = frame
        self.reply = reply
        edges = list(edges)
        if reply is not None:
            _check_reply(states, reply)
            edges += _missing_self_edges(states, edges, reply)
        super().__init__(states, edges, load=load, backend=backend, name=name)
        _check_mail_handlers(states, self._targets)

    def handler_of(self, state: States):
        """The reply turn ahead of the state's own handler, where the machine answers."""
        if self.reply is None or not self.reply.takes(state):
            return state.handler
        return self.reply.first(state)

    # ── Running ──

    @contextmanager
    def _as_running(self):
        token = _RUNNING.set(self)
        try:
            yield
        finally:
            _RUNNING.reset(token)

    def fire(self, entity_id, **options):
        with self._as_running():
            return super().fire(entity_id, **options)

    def brief(self, entity_id, **options):
        with self._as_running():
            return super().brief(entity_id, **options)

    def progress(self, entity_id):
        with self._as_running():
            return super().progress(entity_id)

    def progress_all(self, tag: str | None = None, **options):
        with self._as_running():
            return super().progress_all(tag, **options)

    def due(self, tag: str | None = None, **options):
        with self._as_running():
            return super().due(tag, **options)

    # ── The wait ──

    def entered_at(self, entity_id) -> datetime:
        """When the entity came to rest where it is: the time of its newest move."""
        return self.history(entity_id)[-1].at

    def rest_of(self, entity) -> Rest:
        """Where *entity* rests, since when, and the follow-ups sent since it got there."""
        moves = self.history(self.key(entity))
        newest = moves[-1]
        sent = 0
        for move in reversed(moves):
            if move.from_state != move.to_state:
                break
            sent += "follow_up" in (move.decision or {})
        return Rest(self.states(newest.to_state), newest.at, sent)

    # ── The channel ──

    def suppressed(self, entity) -> bool:
        """Whether *entity*'s address is on the suppression list."""
        from openoutsend.leads.suppression import is_suppressed

        return is_suppressed(self.address(entity))

    def incoming(self, entity):
        """The message of *entity*'s waiting for this machine's answer, or ``None``.

        Nobody on the suppression list is owed one, a message a turn left for a person
        waits for that person, and one a state's own handler read is not asked about.
        """
        if self.suppressed(entity):
            return None
        message = channel.incoming(self.name, self.key(entity))
        if message is None:
            return None
        taken = self._not_the_models(entity)
        return channel.incoming(self.name, self.key(entity), left=taken) if taken else message

    def _not_the_models(self, entity) -> frozenset:
        """The ids of the messages this machine's log says are not the model's to answer:
        each one a turn left for a person, and each one a state's own handler read (the
        ``read`` its move logged)."""
        taken = set()
        for move in self.history(self.key(entity)):
            decision = move.decision or {}
            if left_for_a_person(decision) and decision.get("answering"):
                taken.add(decision["answering"])
            taken.update(decision.get(READ) or ())
        return frozenset(taken)

    def owed_an_answer(self, entity) -> bool:
        """Whether *entity*'s address is owed an answer: a message of theirs, in any
        machine's thread, that nothing of ours has answered. Nobody suppressed is."""
        from openoutsend.emails.contacts import owed_an_answer

        return not self.suppressed(entity) and owed_an_answer(self.address(entity)) is not None

    def stop(self, entity) -> None:
        """Put *entity*'s address on the suppression list: they asked to be left alone.
        Every machine reads the list before a send."""
        from openoutsend.leads.suppression import suppress_email

        suppress_email(self.address(entity), reason=STOP_REASON, leaving=entity)

    def frame(self, entity) -> str:
        """The system prompt a message to *entity* is written inside: the library's
        variables for their address, then this machine's own for the entity."""
        from openoutsend.core.agents.prompt import frame_for

        return frame_for(self.address(entity), self.variables(entity), profile=self.profile(entity),
                         template=self.frame_template, now=now())

    def bring_facts_up_to_date(self, entity) -> None:
        """Read what is new about *entity* (their profile, their messages, what we sell
        them) into the facts about them, before the model writes to them."""
        from openoutsend.emails.facts import bring_up_to_date

        ours = self.variables(entity)
        bring_up_to_date(self.address(entity), profile=self.profile(entity),
                         product=ours.get("product_docs") or "", target=ours.get("campaign_target") or "")

    def conversation(self, entity) -> list:
        """Every turn with *entity*'s address, in any machine, as the model's message history."""
        from openoutsend.core.agents.history import messages
        from openoutsend.emails.contacts import timeline

        return messages(timeline(self.address(entity)), now())

    def transcript(self, entity) -> str:
        """Every turn with *entity*'s address, in any machine, as text, for a session reading a brief."""
        from openoutsend.core.agents.history import transcript
        from openoutsend.emails.contacts import timeline

        return transcript(timeline(self.address(entity)), now())

    def send(self, entity, subject: str, body: str, *, mailbox, prompt: str = ""):
        """Open a thread kept against *entity* with one email from *mailbox*; returns its row.

        For a handler to call, so the send commits with the handler's move. ``prompt`` is what
        the email was written from, recorded for the history a later turn reads.
        """
        to_address = self._sendable_address(entity)
        return channel.open_thread(
            self.name, self.key(entity), mailbox, to_address, subject, body,
            prompt=prompt, unsubscribe_url=self.unsubscribe_url(entity),
        )

    def answer(self, entity, body: str, *, prompt: str = ""):
        """Send *body* as the answer to *entity*'s incoming message, in its thread."""
        self._sendable_address(entity, answering=True)
        message = self.incoming(entity)
        if message is None:
            raise OutsendError(f"{self.name}:{self.key(entity)} has no message waiting for an answer")
        return channel.answer(message, body, prompt=prompt, unsubscribe_url=self.unsubscribe_url(entity))

    def follow_up(self, entity, body: str, *, prompt: str = "", subject: str | None = None, mailbox=None):
        """Send *body* in *entity*'s newest thread, with nothing of theirs to answer.

        With *subject* and *mailbox*, an entity that has no thread yet gets one opened
        by this email, and a thread holding only what they sent goes under *subject*
        too; without them a follow-up with no thread to go in raises.
        """
        to_address = self._sendable_address(entity)
        if subject is not None and not channel.threads_of(self.name, self.key(entity)).exists():
            return channel.open_thread(self.name, self.key(entity), mailbox, to_address, subject, body,
                                       prompt=prompt, unsubscribe_url=self.unsubscribe_url(entity))
        return channel.follow_up(self.name, self.key(entity), to_address, body, prompt=prompt,
                                 unsubscribe_url=self.unsubscribe_url(entity), subject=subject or "")

    def _sendable_address(self, entity, *, answering: bool = False) -> str:
        """*entity*'s address, once the guard lets an email go to it: never to someone
        suppressed, and only an answer to someone owed one."""
        to_address = self.address(entity)
        if self.suppressed(entity):
            raise OutsendError(f"{to_address} is on the suppression list")
        if not answering and self.owed_an_answer(entity):
            raise OutsendError(f"{to_address} is owed an answer: nothing else is sent to them until they have it")
        return to_address


# ── Build-time checks ──


def _check_reply(states: type[States], reply: Reply) -> None:
    """Every state a reply names (``ends``, ``leaves``) is one of the machine's."""
    for name in (*reply.ends, *reply.leaves):
        if not any(name in (state, state.value, state.name) for state in states):
            raise MachineError(f"reply= names {name!r}, which is not a state of {states.__name__}")


def _missing_self_edges(states: type[States], edges: list, reply: Reply) -> list:
    """An edge to itself for each state that takes a reply turn and has none: an
    answer is a move from the state to itself."""
    has_one = set()
    for pair in edges:
        if isinstance(pair, tuple) and len(pair) == 2:
            sources, target = pair
            if target in (sources if isinstance(sources, tuple) else (sources,)):
                has_one.add(target)
    return [(state, state) for state in states if reply.takes(state) and state not in has_one]


def _check_mail_handlers(states: type[States], targets: dict) -> None:
    """A wait must know where it runs out to; a conversation needs a way to stay.

    Only the handlers given to a state are seen here. One a function hands over to is
    checked when it runs.
    """
    for state in states:
        handler = state.handler
        if not isinstance(handler, Wait):
            continue
        if isinstance(handler, Recheck) and state not in targets[state]:
            raise MachineError(f"{state.name} holds a Recheck but has no edge back to itself")
        try:
            handler.target(state, targets[state])
        except OutsendError as error:
            raise MachineError(str(error)) from None
