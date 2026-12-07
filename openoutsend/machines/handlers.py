"""The handlers: `Wait`, which rests, and `Reply`, the turn a machine takes ahead of every
state when they write, with what a turn logs. The handler of a state that is a file is
`machines/emailing.py`'s."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from agentic_fsm import Decide, Decision, Handler, States
from pydantic import Field, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_ai import Agent

from openoutsend.errors import OutsendError

STOP_REASON = "asked to stop, or answered with an insult, in a reply"

# The field of a logged decision that names the messages of theirs a state's own handler
# read, by stored id: the model is never asked about those, in whatever state the entity
# is later (`MailMachine.incoming`).
READ = "read"

# The field of a `Turn` subclass that lets the model leave a message for a person.
FOR_A_PERSON = "for_a_person"


# ── An edge the model takes ──


class OnReply(Handler):
    """The condition of an edge only a reply's turn takes (``ON_REPLY``).

    It never holds by itself, so the edge is neither taken by code nor offered to the
    state's handler: `Reply` offers its target to the model when they write.
    """

    reads_only = True

    def run(self, entity, targets: tuple):
        return None

    @property
    def label(self) -> str:
        return "on a reply"


ON_REPLY = OnReply()
"""``(state, target, ON_REPLY)``: the model may choose *target* when it answers in *state*."""


# ── What a turn logs ──


class Turn(Decision):
    """One turn taken when they write: answer and stay, stop, or leave.

    A machine whose turn carries more (why it ended) declares a subclass with the
    fields it adds (``Reply(schema=)``); the whole turn is logged with its move. A
    subclass with a ``for_a_person: bool`` field lets the model leave their message for a
    person to answer.
    """

    to: States
    message: str | None = Field(
        default=None,
        description=(
            "The message to send, when you answer: 1-3 sentences, as you would write it on "
            "LinkedIn to someone you are getting to know. It is sent as the email's body. "
            "Leave empty when nothing is sent."
        ),
    )
    stop: bool = Field(
        default=False,
        description=(
            "True when they ask to be left alone, or answer with an insult. Nothing is sent, "
            "and their address is never written to again."
        ),
    )
    answering: SkipJsonSchema[int | None] = None
    """The stored id of the message of theirs the turn is about, set by the machine."""


# ── A wait ──


class Wait(Handler):
    """A handler that leaves an entity resting for a time.

    ``rests`` is how long: a ``timedelta``, or a function of the entity and the moment
    it entered that returns when the wait runs out (business days, a date the entity
    carries). The moment it entered is the time of the entity's newest move, read from
    the machine's log; nothing is stored on the entity. An answer to a reply is a move,
    so the wait counts again from it.

    ``to`` is the state the entity goes to then, as its stored value or the state
    itself. It may be left out when the state's handler has one edge to another state.

    ``then`` is a function of the entity, run with the move when the wait runs out,
    under the entity's lock: what the entity records about having waited in vain.

    The handler only reads, so ``due()`` asks it; ``then`` runs as its effect.
    """

    reads_only = True

    def __init__(self, *, rests: timedelta | Callable[[object, datetime], datetime],
                 to=None, then: Callable[[object], None] | None = None):
        if not isinstance(rests, timedelta) and not callable(rests):
            raise TypeError(
                f"rests= must be a timedelta or a function of the entity and when it last moved, got {rests!r}")
        if then is not None and not callable(then):
            raise TypeError(f"then= must be a function of the entity, got {then!r}")
        self.rests = rests
        self.to = to
        self.then = then

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import now, running

        rest = running().rest_of(entity)
        if now() < self.runs_out(entity, rest.since):
            return None
        return self.target(rest.state, targets)

    def runs_out(self, entity, since: datetime) -> datetime:
        """When the wait of *entity*, resting since *since*, is over."""
        return since + self.rests if isinstance(self.rests, timedelta) else self.rests(entity, since)

    def effect(self, entity, result) -> None:
        if self.then is not None:
            self.then(entity)

    def target(self, state, targets: tuple):
        """Where the entity goes from *state* when the time runs out."""
        if self.to is not None:
            for target in targets:
                if names(self.to, target):
                    return target
            raise OutsendError(f"{state.value} has no edge to {self.to!r}, where its wait runs out")
        others = [target for target in targets if target is not state]
        if len(others) != 1:
            raise OutsendError(
                f"{state.value} has edges to {len(others)} other states: say where its wait runs out with to=")
        return others[0]


# ── The reply turn ──


class Reply:
    """That a machine answers whoever writes, in every state (``MailMachine(reply=)``).

    When a message of an entity's waits for an answer, the model takes one turn ahead
    of the state's own handler, and after the conditions of the state's edges:

    * it answers, and the entity stays where it is (a move from the state to itself,
      its message sent);
    * it says ``stop``, when they ask to be left alone or answer with an insult:
      nothing is sent and their address goes on the suppression list, which every
      machine reads before a send;
    * it leaves the message for a person, where the schema has a ``for_a_person`` field:
      nothing is sent, the entity stays, and no automated email goes to them until a
      person has answered. The move names the message, so the model is not asked about
      it again;
    * it moves the entity along one of the state's ``ON_REPLY`` edges, with nothing sent.

    How to answer is the folder's ``reply.j2``, or the state's own ``<state>.reply.j2``
    (``MailMachine(folder=)``), rendered with the person's variables. Whether a turn may be
    taken now is ``Person.may_answer``.

    ``leaves`` are the states that take no reply turn (one whose own handler reads the
    reply, one nobody was written to from yet), by their stored value or as the states
    themselves. A handler that reads the reply itself logs the stored ids of what it read
    under ``read`` in its decision, so the turn is not taken on those messages once the
    entity is in a state that takes one.

    ``schema`` is the turn's own ``Turn`` subclass, for one that says more than where
    it goes. ``effect`` is a function of the entity and the turn, run after its message
    is sent and before its move is written.

    The machine gives every state that takes a turn an ``ON_REPLY`` edge to itself.
    """

    def __init__(self, *, leaves: Iterable = (), schema: type[Turn] = Turn,
                 effect: Callable[[object, Turn], None] | None = None):
        if not (isinstance(schema, type) and issubclass(schema, Turn)):
            raise TypeError(f"schema= must be a subclass of Turn, got {schema!r}")
        if effect is not None and not callable(effect):
            raise TypeError(f"effect= must be a function, got {effect!r}")
        self.leaves = tuple(leaves)
        self.schema = schema
        self.effect = effect
        self.for_a_person = FOR_A_PERSON in schema.model_fields
        self._turns: dict = {}

    def takes(self, state) -> bool:
        """Whether an entity in *state* is answered by a turn."""
        return not state.is_final and not any(names(left, state) for left in self.leaves)

    def turn(self, state, ends: tuple) -> ModelTurn:
        """The `Decide` that takes the turn in *state*, which may end in one of *ends*."""
        if (state, ends) not in self._turns:
            from openoutsend.core.agents.prompt import render

            asks = render("reply_turn.j2", state=state.value, for_a_person=self.for_a_person, ends=bool(ends))
            self._turns[state, ends] = ModelTurn(
                asks=asks,
                offers=lambda targets: (state, *ends),
                prompt=lambda entity: f"## Decide now\n\n{_how_to_answer(entity, state)}",
                agent=Agent(None, output_type=_turn_schema(state, self.schema),
                            instructions=asks, defer_model_check=True),
                effect=lambda entity, turn: self._taken(entity, turn, state),
            )
        return self._turns[state, ends]

    def _taken(self, entity, turn: Turn, state) -> None:
        """Do what *turn* says in *state*: name the message it is about, then stop,
        leave it for a person, answer, or let the entity go."""
        from openoutsend.machines.machine import running

        machine = running()
        message = machine.incoming(entity)
        if message is None and machine.suppressed(entity):
            # Suppressed in the seconds the model took: nobody on the list is owed an answer.
            raise OutsendError(f"{machine.person(entity).address} is on the suppression list")
        if message is None:
            raise OutsendError(f"{machine.entity_name(entity)} has no message waiting for an answer")
        turn.answering = message.pk
        if turn.stop:
            machine.stop(entity)
        elif turn.to == state and not left_for_a_person(turn):
            machine.answer(entity, turn.message, prompt=_how_to_answer(entity, state))
        if self.effect is not None:
            self.effect(entity, turn)


class ReplyFirst(Handler):
    """A state's handler with the machine's reply turn ahead of it: the turn when a
    message of the entity's waits and may be taken now, the state's own handler
    otherwise, "not now" in a state with none. It only reads, so ``due()`` and a
    session's ``brief`` ask it."""

    reads_only = True

    def __init__(self, reply: Reply, state, ends: tuple):
        self.reply = reply
        self.state = state
        self.ends = ends

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import running

        machine = running()
        if not machine.person(entity).may_answer or machine.incoming(entity) is None:
            return self.state.handler
        return self.reply.turn(self.state, self.ends)

    @property
    def label(self) -> str:
        own = self.state.handler
        return f"reply, then {own.label}" if own else "reply"


# ── The model ──


class ModelTurn(Decide):
    """A `Decide` asked of this install's own model (`core/llm.py`), chosen when it
    runs: a reply's turn, or an email written from a prompt.

    ``asks`` is the agent's own instructions, which say what the turn decides.
    ``offers`` is a function of the state's targets that returns what the turn may
    choose, and ``logs`` turns what the model returned into what the move keeps.
    """

    def __init__(self, *, asks: str, offers: Callable[[tuple], tuple],
                 logs: Callable[[Decision], Decision] | None = None, **options):
        super().__init__(**options)
        self.asks = asks
        self.offers = offers
        self.logs = logs

    @property
    def decided_by(self) -> str:
        from openoutsend.core.llm import get_llm_model

        model = get_llm_model()
        return f"llm:{model.system}:{model.model_name}"

    def ask(self, prompt, entity, schema):
        """Put *prompt* to the install's model, inside the machine's frame for the entity and
        after everything that passed with them as its message history, once the facts about
        them are up to date."""
        from openoutsend.core.llm import get_llm_model, run_agent_sync
        from openoutsend.machines.machine import running

        machine = running()
        machine.bring_facts_up_to_date(entity)
        # The frame goes ahead of the agent's own instructions, which say what the turn decides.
        framed = [machine.frame(entity), self.asks]
        with self.agent.override(instructions=framed):
            run = self.agent.run(prompt, deps=entity, output_type=schema, model=get_llm_model(),
                                 message_history=machine.conversation(entity) or None,
                                 model_settings={"timeout": 60})
            return run_agent_sync(run).output

    def run(self, entity, targets: tuple):
        return self._logged(super().run(entity, self.offers(targets)))

    def parse(self, answer, targets: tuple):
        return self._logged(super().parse(answer, self.offers(targets)))

    def brief(self, entity, state, targets: tuple):
        """The brief, with everything that passed written out before the prompt: a
        session has no message history."""
        from dataclasses import replace

        brief = super().brief(entity, state, self.offers(targets))
        if brief.prompt is None:
            return brief
        return replace(brief, prompt=written_out(entity, brief.prompt))

    def _logged(self, decision):
        if decision is None or self.logs is None:
            return decision
        return self.logs(decision)


# ── Helpers ──


def written_out(entity, prompt: str) -> str:
    """*prompt* after the machine's frame for the entity (the facts about them in it)
    and everything that passed with them, as text: what a session reads in the model's
    place."""
    from openoutsend.machines.machine import running

    machine = running()
    so_far = machine.transcript(entity) or "Nothing has passed with them yet."
    return f"{machine.frame(entity)}\n\n## Everything so far\n\n{so_far}\n\n{prompt}"


def left_for_a_person(turn) -> bool:
    """Whether *turn*, or a logged decision, left their message for a person."""
    if isinstance(turn, dict):
        return bool(turn.get(FOR_A_PERSON))
    return bool(getattr(turn, FOR_A_PERSON, False))


def names(name, state) -> bool:
    """Whether *name* (a state, its stored value or its name) is *state*."""
    return name in (state, state.value, state.name)


def _how_to_answer(entity, state) -> str:
    """The folder's prompt for a reply in *state*, rendered for *entity*."""
    from openoutsend.machines.machine import running

    machine = running()
    return machine.folder.reply_in(state).render(**machine.person(entity).variables)


def _turn_schema(state, schema: type[Turn]) -> type[Turn]:
    """*schema* for a turn taken in *state*, refusing one that stays with nothing to send
    and no reason for it."""

    def sends_or_says_why_not(self):
        left = left_for_a_person(self)
        if left and self.to != state:
            raise ValueError(f"`to` stays {state.value} when the message is left for a person")
        if self.to == state and not (self.stop or left) and not (self.message or "").strip():
            raise ValueError(f"message is required when `to` is {state.value}")
        return self

    return create_model(
        schema.__name__,
        __base__=schema,
        __validators__={"sends_or_says_why_not": model_validator(mode="after")(sends_or_says_why_not)},
    )
