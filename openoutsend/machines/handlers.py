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
    """One turn taken when they write: answer and stay, stay with nothing sent where the
    machine allows it (``Reply(silent=)``), or move to another state.

    Where they are is said by ``to`` alone. A machine whose turn carries more (why
    nothing was sent) declares a subclass with the fields it adds (``Reply(schema=)``);
    the whole turn is logged with its move.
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
    answering: SkipJsonSchema[int | None] = None
    """The stored id of the message of theirs the turn is about, the newest it read, logged
    with the move. Set for the model as it is asked; a session that read them some time ago
    may name it. The turn is not taken once they have written again."""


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

    When the last thing they wrote, in whatever thread, needs a reply
    (``MailMachine.incoming``), the model reads everything that passed and takes one turn,
    ahead of the state's own handler and after the conditions of the state's edges:

    * it answers, and the entity stays where it is (a move from the state to itself,
      its message sent, in the thread of their newest);
    * it moves the entity along one of the state's ``ON_REPLY`` edges, with nothing sent.
      The model reads each state it may choose with its description, so when to choose
      one is written there. Nobody is owed an answer to what they wrote.

    Either way the turn covers everything they had written. When they write again while the
    model decides, what it decided is dropped, and the next run reads that too.

    How to answer is the folder's ``reply.j2``, or the state's own ``<state>.reply.j2``
    (``MailMachine(folder=)``), rendered with the person's variables. Whether a turn may be
    taken now is ``Person.may_answer``.

    A state is named here by its stored value or as the state itself:

    ``leaves`` are the states that take no reply turn (one nobody was written to from yet,
    or one whose own handler reads the reply, which then closes it).

    ``suppresses`` is the state for whoever asks to be left alone: choosing it puts their
    address on the suppression list, which every machine reads before a send.

    ``hands_over`` is the state in which a person answers them. Choosing it closes nothing:
    what they wrote goes on waiting, so no automated email goes to them until that person
    has answered or closed it. It takes no reply turn: what they write there joins the first.

    ``silent`` are the states where a turn may stay and send nothing, for a message that
    needs no answer (thanks, a thumbs up). It is closed, as by a move to another state. In
    any other state a turn that stays with no message is refused.

    ``schema`` is the turn's own ``Turn`` subclass, for one that says more than where
    it goes. ``refuses`` is a function of the entity and the turn that returns why this
    entity can't be given that turn, or ``None``: what a schema, which doesn't know the
    entity, can't check. The model is told why and decides again; nothing was sent. It is
    called while the model runs, in an event loop, where Django refuses a query: it reads
    what the entity already holds.
    ``effect`` is a function of the entity and the turn, run after its message is sent and
    before its move is written.

    The machine gives every state that takes a turn an ``ON_REPLY`` edge to itself.
    """

    def __init__(self, *, leaves: Iterable = (), suppresses=None, hands_over=None, silent: Iterable = (),
                 schema: type[Turn] = Turn, refuses: Callable[[object, Turn], str | None] | None = None,
                 effect: Callable[[object, Turn], None] | None = None):
        if not (isinstance(schema, type) and issubclass(schema, Turn)):
            raise TypeError(f"schema= must be a subclass of Turn, got {schema!r}")
        for name, function in (("refuses", refuses), ("effect", effect)):
            if function is not None and not callable(function):
                raise TypeError(f"{name}= must be a function, got {function!r}")
        self.leaves = tuple(leaves)
        self.suppresses = suppresses
        self.hands_over = hands_over
        self.silent = tuple(silent)
        self.schema = schema
        self.refuses = refuses
        self.effect = effect
        self._turns: dict = {}

    def takes(self, state) -> bool:
        """Whether an entity in *state* is answered by a turn."""
        return not state.is_final and not any(names(left, state) for left in (*self.leaves, self.hands_over))

    def may_stay_silent(self, state) -> bool:
        """Whether a turn in *state* may stay there with nothing sent."""
        return any(names(silent, state) for silent in self.silent)

    def turn(self, state, others: tuple) -> ModelTurn:
        """The `Decide` that takes the turn in *state*, which may move them to one of *others*."""
        if (state, others) not in self._turns:
            from openoutsend.core.agents.prompt import render

            silent = self.may_stay_silent(state)
            asks = render("reply_turn.j2", state=state.value, moves=bool(others), silent=silent)
            self._turns[state, others] = ModelTurn(
                asks=asks,
                offers=lambda targets: (state, *others),
                prompt=lambda entity: f"## Decide now\n\n{_how_to_answer(entity, state)}",
                agent=Agent(None, output_type=self.schema if silent else _answering(state, self.schema),
                            instructions=asks, defer_model_check=True),
                refuses=self.refuses,
                effect=lambda entity, turn: self._taken(entity, turn, state),
            )
        return self._turns[state, others]

    def _taken(self, entity, turn: Turn, state) -> None:
        """Do what *turn* says in *state*: name the message it is about, then answer it, or
        close it for the state the entity goes to."""
        from openoutsend.emails.contacts import close
        from openoutsend.machines.machine import running

        machine = running()
        message = machine.incoming(entity)
        if message is None and machine.suppressed(entity):
            # Suppressed in the seconds the model took: nobody on the list is owed an answer.
            raise OutsendError(f"{machine.person(entity).address} is on the suppression list")
        if message is None:
            raise OutsendError(f"{machine.entity_name(entity)} has no message waiting for an answer")
        if _is_unread(message, turn):
            raise OutsendError(f"{machine.entity_name(entity)} has written again since message {turn.answering}: "
                               "read everything and decide again")
        # The model's turn was checked as it was made; a session's is checked here.
        if self.refuses is not None and (why := self.refuses(entity, turn)):
            raise OutsendError(why)
        turn.answering = message.pk
        answers = turn.to == state and bool((turn.message or "").strip())
        if answers:
            machine.answer(entity, turn.message, prompt=_how_to_answer(entity, state))
        if self.effect is not None:
            self.effect(entity, turn)
        # After the effect: one that raises writes no move, and their message must still wait.
        if not answers and not names(self.hands_over, turn.to):
            close(message)
        if names(self.suppresses, turn.to):
            machine.stop(entity)


class ReplyFirst(Handler):
    """A state's handler with the machine's reply turn ahead of it: the turn when a
    message of the entity's waits and may be taken now, the state's own handler
    otherwise, "not now" in a state with none. It only reads, so ``due()`` and a
    session's ``brief`` ask it."""

    reads_only = True

    def __init__(self, reply: Reply, state, others: tuple):
        self.reply = reply
        self.state = state
        self.others = others

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import running

        machine = running()
        if not machine.person(entity).may_answer or machine.incoming(entity) is None:
            return self.state.handler
        return self.reply.turn(self.state, self.others)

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
    ``refuses`` is a function of the entity and what the model returned: why it is sent
    back to decide again, or ``None``.
    """

    def __init__(self, *, asks: str, offers: Callable[[tuple], tuple],
                 logs: Callable[[Decision], Decision] | None = None,
                 refuses: Callable[[object, Decision], str | None] | None = None, **options):
        super().__init__(**options)
        self.asks = asks
        self.offers = offers
        self.logs = logs
        self.refuses = refuses

    @property
    def decided_by(self) -> str:
        from openoutsend.core.llm import get_llm_model

        model = get_llm_model()
        return f"llm:{model.system}:{model.model_name}"

    def ask(self, prompt, entity, schema):
        """Put *prompt* to the install's model, inside the machine's frame for the entity and
        after everything that passed with them as its message history, once the facts about
        them are up to date. A reply's turn names the newest of their messages in it."""
        from openoutsend.core.agents.history import messages
        from openoutsend.core.llm import get_llm_model, run_agent_sync
        from openoutsend.machines.machine import now, running

        machine = running()
        machine.bring_facts_up_to_date(entity)
        if self.refuses is not None:
            schema = _refusing(schema, entity, self.refuses)
        # The frame goes ahead of the agent's own instructions, which say what the turn decides.
        framed = [machine.frame(entity), self.asks]
        turns = machine.timeline(entity)
        with self.agent.override(instructions=framed):
            run = self.agent.run(prompt, deps=entity, output_type=schema, model=get_llm_model(),
                                 message_history=messages(turns, now()) or None,
                                 model_settings={"timeout": 60})
            decision = run_agent_sync(run).output
        if isinstance(decision, Turn):
            # The highest id, not the last by date: a message may reach us after a later one.
            decision.answering = max((turn.pk for turn in turns if not turn.is_outbound), default=None)
        return decision

    def run(self, entity, targets: tuple):
        """What the model decides, or "not now" for a reply's turn when they wrote again while
        it was deciding: the next run reads that too."""
        from openoutsend.machines.machine import running

        decision = super().run(entity, self.offers(targets))
        if isinstance(decision, Turn):
            message = running().incoming(entity)
            if message is not None and _is_unread(message, decision):
                return None
        return self._logged(decision)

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


def names(name, state) -> bool:
    """Whether *name* (a state, its stored value or its name) is *state*."""
    return name in (state, state.value, state.name)


def _is_unread(message, turn: Turn) -> bool:
    """Whether *message* reached us after the newest one *turn* says it read. A turn that
    names none has read everything."""
    return turn.answering is not None and message.pk > turn.answering


def _how_to_answer(entity, state) -> str:
    """The folder's prompt for a reply in *state*, rendered for *entity*."""
    from openoutsend.machines.machine import running

    machine = running()
    return machine.folder.reply_in(state).render(**machine.person(entity).variables)


def _refusing(schema: type[Decision], entity, refuses: Callable[[object, Decision], str | None]) -> type[Decision]:
    """*schema* for a decision about *entity*, refusing one *refuses* gives a reason against."""

    def is_allowed(self):
        if why := refuses(entity, self):
            raise ValueError(why)
        return self

    return create_model(
        schema.__name__,
        __base__=schema,
        __validators__={"is_allowed": model_validator(mode="after")(is_allowed)},
    )


def _answering(state, schema: type[Turn]) -> type[Turn]:
    """*schema* for a turn taken in *state*, refusing one that stays with nothing to send."""

    def staying_sends(self):
        if self.to == state and not (self.message or "").strip():
            raise ValueError(f"message is required when `to` is {state.value}")
        return self

    return create_model(
        schema.__name__,
        __base__=schema,
        __validators__={"staying_sends": model_validator(mode="after")(staying_sends)},
    )
