"""`MailMachine`: an `agentic_fsm.Machine` whose entities are people with an address, so its
states may be emails and waits, and the machine may answer whoever writes.

A handler runs with nothing but the entity, so it asks the machine that is running it
(`running()`) for the rest: who the entity is (`Person`), since when it has rested where it
is, what is waiting in its threads, the folder its emails are in, and the send.

A machine given a `Reply` answers in every state: the handler it runs for a state
(`handler_of`) is the reply turn when a message of the entity's waits, and the state's
own otherwise. The conditions of the state's edges are tried before either.

**No automated email goes to someone owed an answer** (`_sendable_address`): a message
of theirs nothing of ours has answered, in any machine that sells the same product
(`emails/contacts.py`), one that waits for a person included. The answer to it is the one
email that may go, and a message closed without one holds nothing.

`progress` stops after a move back to a state it already left, so it takes at most one
reply turn per call.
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
from openoutsend.machines.emailing import SendEmail
from openoutsend.machines.folder import Folder
from openoutsend.machines.handlers import ON_REPLY, STOP_REASON, Reply, ReplyFirst, Wait, names
from openoutsend.machines.person import Person

DJANGO_BACKEND = "agentic_fsm.backends.django"

_RUNNING: ContextVar[MailMachine | None] = ContextVar("openoutsend_running_machine", default=None)


def now() -> datetime:
    """The time a wait is measured against."""
    return timezone.now()


def running() -> MailMachine:
    """The machine whose call is running the handler that asks."""
    machine = _RUNNING.get()
    if machine is None:
        raise OutsendError("a Wait, an email's state or a reply turn runs only as a handler of a MailMachine")
    return machine


@dataclass(frozen=True)
class Rest:
    """Where an entity rests, read from its log."""

    state: States
    since: datetime
    """The time of its newest move: the clock every wait and every email counts from."""


class MailMachine(Machine):
    """A machine whose entities are people it writes to.

    ``person`` is the `Person` subclass that says who an entity is: its id, its address and
    clock, what is known about them and what the folder's files may name. State is kept in
    this store, by the library's Django backend.

    ``folder`` is the `Folder` its emails are in: each step file is a state
    (``Folder.states``), replies are answered from its ``reply.j2`` or the state's
    ``<state>.reply.j2``, and whatever the model writes, it writes inside its ``frame.j2``, or
    the library's when it has none (``core/agents/prompt.py``).

    ``reply`` is that the machine answers whoever writes, in every state (``Reply``,
    `machines/handlers.py`). Each state that takes a reply turn gets an ``ON_REPLY`` edge to
    itself, and the turn may also choose the targets of the state's other ``ON_REPLY``
    edges. Left out, nobody is answered by the machine, and whoever wrote is owed an
    answer until a person gives it.
    """

    def __init__(
        self,
        states: type[States],
        edges: Iterable,
        *,
        load: Callable[[str], object],
        person: type[Person] = Person,
        folder: Folder | None = None,
        reply: Reply | None = None,
        backend=DJANGO_BACKEND,
        name: str | None = None,
    ):
        self.person = person
        self.folder = folder
        self.reply = reply
        edges = list(edges)
        if reply is not None:
            _check_reply(states, reply, folder)
            edges += _missing_self_edges(states, edges, reply)
        super().__init__(states, edges, load=load, backend=backend, name=name)
        _check_replies_are_taken(self)
        _check_mail_handlers(self)
        self._reply_first = {
            state: ReplyFirst(reply, state, self.chosen_from(state))
            for state in states if reply is not None and reply.takes(state)
        }

    def handler_of(self, state: States):
        """The reply turn ahead of the state's own handler, where the machine answers."""
        return self._reply_first.get(state, state.handler)

    def chosen_from(self, state: States) -> tuple[States, ...]:
        """The other states a reply turn in *state* may choose: where its ``ON_REPLY`` edges lead."""
        return tuple(edge.to_state for edge in self.edges
                     if edge.from_state is state and edge.when is ON_REPLY and edge.to_state is not state)

    def entity_name(self, entity) -> str:
        """How *entity* is named in an error: the machine and its id."""
        return f"{self.name}:{self.person(entity).key}"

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
        """Where *entity* rests, and since when."""
        newest = self.history(self.person(entity).key)[-1]
        return Rest(self.states(newest.to_state), newest.at)

    # ── Their messages ──

    def suppressed(self, entity) -> bool:
        """Whether *entity*'s address is on the suppression list."""
        from openoutsend.leads.suppression import is_suppressed

        return is_suppressed(self.person(entity).address)

    def incoming(self, entity):
        """The message of *entity*'s waiting for this machine's answer, or ``None``.

        Nobody on the suppression list is owed one, and a message a logged move names in
        ``answering`` is settled for the model: it was answered, or it waits for a person.
        """
        if self.suppressed(entity):
            return None
        key = self.person(entity).key
        message = channel.incoming(self.name, key)
        if message is None:
            return None
        settled = self._settled(key)
        return channel.incoming(self.name, key, settled=settled) if settled else message

    def _settled(self, key) -> frozenset:
        """The ids of the messages the moves of the entity *key* were about."""
        about = ((move.decision or {}).get("answering") for move in self.history(key))
        return frozenset(message_id for message_id in about if message_id)

    def owed_an_answer(self, entity) -> bool:
        """Whether *entity*'s address is owed an answer: a message of theirs, in any
        machine's thread, that nothing of ours has answered. Nobody suppressed is."""
        from openoutsend.emails.contacts import owed_an_answer

        return not self.suppressed(entity) and owed_an_answer(self.person(entity).address) is not None

    def has_written(self, entity) -> bool:
        """Whether they ever wrote in a thread kept against *entity*, answered or not."""
        return channel.has_written(self.name, self.person(entity).key)

    def opens_a_thread(self, entity) -> bool:
        """Whether the next email to *entity* goes under a subject of its own: they have no
        thread, or their newest holds nothing we sent."""
        return channel.opens_a_thread(self.name, self.person(entity).key)

    def stop(self, entity) -> None:
        """Put *entity*'s address on the suppression list: they asked to be left alone.
        Every machine reads the list before a send."""
        from openoutsend.leads.suppression import suppress_email

        suppress_email(self.person(entity).address, reason=STOP_REASON, leaving=entity)

    # ── What the model reads ──

    def frame(self, entity) -> str:
        """The system prompt a message to *entity* is written inside: the folder's frame, or
        the library's, for the person."""
        from openoutsend.core.agents.prompt import frame_for

        person = self.person(entity)
        return frame_for(person.address, person.variables, profile=person.profile,
                         template=self.folder.frame() if self.folder else None, now=now())

    def bring_facts_up_to_date(self, entity) -> None:
        """Read what is new about *entity* (their profile, their messages, what we sell
        them) into the facts about them, before the model writes to them."""
        from openoutsend.emails.facts import bring_up_to_date

        person = self.person(entity)
        ours = person.variables
        bring_up_to_date(person.address, profile=person.profile,
                         product=ours.get("product_docs") or "", target=ours.get("campaign_target") or "")

    def conversation(self, entity) -> list:
        """Every turn with *entity*'s address, in any machine, as the model's message history."""
        from openoutsend.core.agents.history import messages
        from openoutsend.emails.contacts import timeline

        return messages(timeline(self.person(entity).address), now())

    def transcript(self, entity) -> str:
        """Every turn with *entity*'s address, in any machine, as text, for a session reading a brief."""
        from openoutsend.core.agents.history import transcript
        from openoutsend.emails.contacts import timeline

        return transcript(timeline(self.person(entity).address), now())

    # ── The sends ──

    def send(self, entity, subject: str, body: str, *, mailbox, prompt: str = ""):
        """Open a thread kept against *entity* with one email from *mailbox*; returns its row.

        For a handler to call, so the send commits with the handler's move. ``prompt`` is what
        the email was written from, recorded for the history a later turn reads.
        """
        to_address = self._sendable_address(entity)
        person = self.person(entity)
        return channel.open_thread(
            self.name, person.key, mailbox, to_address, subject, body,
            prompt=prompt, unsubscribe_url=person.unsubscribe_url,
        )

    def send_step(self, entity, step, message: str, *, subject: str = "", prompt: str = ""):
        """Send *message*, the email of the folder's file *step*, to *entity*; returns its row.

        It goes in their newest thread. Somebody with none gets one opened from
        ``Person.mailbox``; there, and in a thread that holds nothing we sent, it goes under
        *subject*. The row records the step and the folder's name.
        """
        if not subject and self.opens_a_thread(entity):
            raise OutsendError(f"{step.path}: opens a thread with {self.entity_name(entity)}, so it needs a Subject: line")
        mailbox = self.person(entity).mailbox
        return self._in_newest_thread(entity, message, subject=subject, mailbox=mailbox, prompt=prompt,
                                      step=step, sequence=self.folder.name)

    def answer(self, entity, body: str, *, prompt: str = ""):
        """Send *body* as the answer to *entity*'s incoming message, in its thread."""
        self._sendable_address(entity, answering=True)
        message = self.incoming(entity)
        if message is None:
            raise OutsendError(f"{self.entity_name(entity)} has no message waiting for an answer")
        return channel.answer(message, body, prompt=prompt, unsubscribe_url=self.person(entity).unsubscribe_url)

    def follow_up(self, entity, body: str, *, prompt: str = "", subject: str | None = None, mailbox=None):
        """Send *body* in *entity*'s newest thread, with nothing of theirs to answer.

        With *subject* and *mailbox*, an entity that has no thread yet gets one opened
        by this email, and a thread holding only what they sent goes under *subject*
        too; without them a follow-up with no thread to go in raises.
        """
        return self._in_newest_thread(entity, body, subject=subject or "", mailbox=mailbox, prompt=prompt)

    def _in_newest_thread(self, entity, body: str, *, subject: str, mailbox, **recorded):
        """Send *body* in *entity*'s newest thread, or open one from *mailbox* under *subject*."""
        to_address = self._sendable_address(entity)
        person = self.person(entity)
        recorded["unsubscribe_url"] = person.unsubscribe_url
        if mailbox is not None and subject and not channel.threads_of(self.name, person.key).exists():
            return channel.open_thread(self.name, person.key, mailbox, to_address, subject, body, **recorded)
        return channel.follow_up(self.name, person.key, to_address, body, subject=subject, **recorded)

    def _sendable_address(self, entity, *, answering: bool = False) -> str:
        """*entity*'s address, once the guard lets an email go to it: never to someone
        suppressed, and only an answer to someone owed one."""
        to_address = self.person(entity).address
        if self.suppressed(entity):
            raise OutsendError(f"{to_address} is on the suppression list")
        if not answering and self.owed_an_answer(entity):
            raise OutsendError(f"{to_address} is owed an answer: nothing else is sent to them until they have it")
        return to_address


# ── Build-time checks ──


def _check_reply(states: type[States], reply: Reply, folder: Folder | None) -> None:
    """Every state the reply names is the machine's, and each state that takes a turn has a
    file to answer from."""
    for named in (*reply.leaves, reply.suppresses, reply.hands_over, *reply.silent):
        if named is not None and not any(names(named, state) for state in states):
            raise MachineError(f"reply= names {named!r}, which is not a state of {states.__name__}")
    for state in states:
        if reply.may_stay_silent(state) and not reply.takes(state):
            raise MachineError(f"silent= names {state.name}, which takes no reply turn")
    for value in folder.state_replies if folder else ():
        if not any(state.value == value and reply.takes(state) for state in states):
            raise MachineError(f"{value}.reply.j2 answers in {value!r}, which is not a state of "
                               f"{states.__name__} that takes a reply turn")
    for state in states:
        if reply.takes(state) and (folder is None or folder.reply_in(state) is None):
            raise MachineError(f"nothing says how to answer in {state.name}: "
                               f"give the machine a folder= with a reply.j2 or a {state.value}.reply.j2")


def _missing_self_edges(states: type[States], edges: list, reply: Reply) -> list:
    """An ``ON_REPLY`` edge to itself for each state that takes a reply turn and has none:
    an answer is a move from the state to itself."""
    has_one = set()
    for edge in edges:
        if isinstance(edge, tuple) and len(edge) == 3 and edge[2] is ON_REPLY:
            sources, target = edge[:2]
            if target in (sources if isinstance(sources, tuple) else (sources,)):
                has_one.add(target)
    return [(state, state, ON_REPLY) for state in states if reply.takes(state) and state not in has_one]


def _check_replies_are_taken(machine: MailMachine) -> None:
    """An ``ON_REPLY`` edge leaves a state where the machine answers: nothing else takes it."""
    for edge in machine.edges:
        if edge.when is ON_REPLY and (machine.reply is None or not machine.reply.takes(edge.from_state)):
            raise MachineError(f"{edge.from_state.name} -> {edge.to_state.name} is taken on a reply, "
                               f"but {edge.from_state.name} takes no reply turn")


def _check_mail_handlers(machine: MailMachine) -> None:
    """A wait must know where it runs out to, and a file's state where its email leads.

    Only the handlers given to a state are seen here. One a function hands over to is
    checked when it runs.
    """
    for state in machine.states:
        handler, targets = state.handler, machine._offered_from(state)
        if isinstance(handler, Wait):
            try:
                handler.target(state, targets)
            except OutsendError as error:
                raise MachineError(str(error)) from None
        if isinstance(handler, SendEmail):
            _check_email_state(machine, state, handler, targets)


def _check_email_state(machine: MailMachine, state, handler: SendEmail, targets: tuple) -> None:
    """*state* sends a file of the machine's folder, and has one edge with no condition to
    another state: where its email takes the entity."""
    if machine.folder is None or machine.folder.steps.get(state.value) != handler.step:
        raise MachineError(f"{state.name} sends {handler.label}, which is not its file in the machine's folder=")
    others = [target for target in targets if target is not state]
    if len(others) != 1:
        raise MachineError(f"{state.name} sends {handler.label} and has {len(others)} edges with no condition to "
                           "another state: it needs exactly one, where its email leads")
