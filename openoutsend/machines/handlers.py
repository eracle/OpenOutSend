"""The handlers: `Wait`, which rests, `Recheck`, which follows up while they are quiet,
and `Reply`, the turn a machine takes ahead of every state when they write, with what a
turn and a follow-up log."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from agentic_fsm import Decide, Decision, Handler, States
from pydantic import Field, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_ai import Agent

from openoutsend.errors import OutsendError

# What a turn is asked for, after the frame every message is written inside
# (`core/agents/prompt.py`), which the machine renders for the entity at each call.
REPLY_INSTRUCTIONS = """\
## Your move

They wrote, and their newest message has no answer yet. Read the messages so far, then the instructions that come last, and decide the next move.

- To answer, set `to` to `{state}` and write `message`: a short message as described under How to Write, with no subject line and no signature. They stay where they are.
- When they ask to be left alone, or answer with an insult, set `stop` to true and write no message. Nothing is sent, and nothing is ever sent to them again."""

FOR_A_PERSON_INSTRUCTIONS = """
- To leave their message for a person to answer, set `for_a_person` to true, keep `to` at `{state}` and write no message. Nothing is sent to them until that person has answered."""

ENDING_INSTRUCTIONS = """
- To end it, set `to` to one of the other states. Nothing is sent then."""

FOLLOW_UP_INSTRUCTIONS = """\
## Your move

Nothing has arrived since the last message. Read the messages so far, then the instructions that come last, and write the next follow-up.

Set `to` to `{state}` and write `message`: a short message as described under How to Write, with no subject line and no signature."""

STOP_REASON = "asked to stop, or answered with an insult, in a reply"

# The field of a logged decision that names the messages of theirs a state's own handler
# read, by stored id: the model is never asked about those, in whatever state the entity
# is later (`MailMachine.incoming`).
READ = "read"


class Turn(Decision):
    """One turn taken when they write: answer and stay, stop, or leave.

    A machine whose turn carries more (why it ended) declares a subclass with the
    fields it adds (``Reply(schema=)``); the whole turn is logged with its move.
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


class Written(Decision):
    """What the model returns for a follow-up: its text."""

    to: States
    message: str


class FollowUpTurn(Decision):
    """A follow-up sent while nothing happened: its text and which one it was.

    Logged with its move from the state to itself, which is how the next one is counted.
    """

    to: States
    message: str
    follow_up: int


class FollowUp:
    """One follow-up: how long after the last move, and what it says.

    ``after`` is a ``timedelta``, or a function of the entity and the time of its last
    move that returns when the follow-up is due. ``text`` is the email as written, or a
    function of the entity that returns it; left out, the model writes it from the
    recheck's prompt and everything that passed.
    """

    def __init__(self, after, text: str | Callable[[object], str] | None = None):
        _check_gap("after", after)
        if text is not None and not callable(text) and not (isinstance(text, str) and text.strip()):
            raise TypeError(f"text= must be text or a function of the entity, got {text!r}")
        self.after = after
        self.text = text

    def text_for(self, entity) -> str:
        return self.text(entity) if callable(self.text) else self.text


class Wait(Handler):
    """A handler that leaves an entity resting for a time.

    ``rests`` is how long: a ``timedelta``, or a function of the entity and the moment
    it entered that returns when the wait runs out (business days, a date the entity
    carries). The moment it entered is the time of the entity's newest move, read from
    the machine's log; nothing is stored on the entity. An answer to a reply is a move,
    so the wait counts again from it.

    ``to`` is the state the entity goes to then, as its stored value or the state
    itself. It may be left out when the state has one edge to another state.

    ``then`` is a function of the entity, run with the move when the wait runs out,
    under the entity's lock: what the entity records about having waited in vain.

    The handler only reads, so ``due()`` asks it; ``then`` runs as its effect.
    """

    reads_only = True

    def __init__(self, *, rests: timedelta | Callable[[object, datetime], datetime],
                 to=None, then: Callable[[object], None] | None = None):
        _check_gap("rests", rests)
        if then is not None and not callable(then):
            raise TypeError(f"then= must be a function of the entity, got {then!r}")
        self.rests = rests
        self.to = to
        self.then = then

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import now, running

        rest = running().rest_of(entity)
        if now() < _due(self.rests, entity, rest.since):
            return None
        return self.target(rest.state, targets)

    def effect(self, entity, result) -> None:
        if self.then is not None:
            self.then(entity)

    def target(self, state, targets: tuple):
        """Where the entity goes from *state* when the time runs out."""
        if self.to is not None:
            for target in targets:
                if _names(self.to, target):
                    return target
            raise OutsendError(f"{state.value} has no edge to {self.to!r}, where its wait runs out")
        others = [target for target in targets if target is not state]
        if len(others) != 1:
            raise OutsendError(
                f"{state.value} has edges to {len(others)} other states: say where its wait runs out with to=")
        return others[0]


class Recheck(Wait):
    """A handler that comes back to the entity by email while they are quiet, then lets
    them go on silence. For a state that asks the person for something.

    In this order, each time it runs:

    1. They are owed an answer (a message of theirs nothing of ours has answered, in
       any machine, one left for a person included): "not now". Nobody owed an answer
       is followed up, and nobody is let go for a silence that is ours.
    2. A follow-up is due: it is sent in the entity's newest thread and logged as a
       move from the state to itself. Each of ``follow_ups`` is a ``FollowUp``, or its
       ``after`` alone for one the model writes. Which is next is counted from the log,
       and each is due its time after the entity's last move, so an answered reply
       delays the next follow-up and does not use one up.
    3. Every follow-up is sent and ``rests`` has run out since the last move: the
       entity leaves to ``to``, and ``then`` runs.

    It answers nobody: a reply is the machine's to answer, ahead of every state
    (``MailMachine(reply=)``).

    ``prompt`` says how to write a follow-up left to the model: text, or a function of
    the entity that returns it. It is needed only when one is.

    ``subject`` and ``mailbox`` let the first follow-up open the thread, for an entity
    nobody has written to through this store yet: the subject it opens under (text, or
    a function of the entity) and a function of the entity that returns the box it
    leaves from. Without them, a follow-up with no thread to go in raises.

    The state it is given to needs an edge to itself. A function may hand over to one
    (``return nudging``) after checking its facts; the function is then marked
    ``@check``, so a session can write the follow-up (``brief``, ``fire(answer=)``).
    """

    def __init__(self, *, rests, to=None, then=None, follow_ups: Iterable = (),
                 prompt: str | Callable[[object], str] | None = None,
                 subject: str | Callable[[object], str] | None = None,
                 mailbox: Callable[[object], object] | None = None):
        super().__init__(rests=rests, to=to, then=then)
        if (subject is None) != (mailbox is None):
            raise TypeError("subject= and mailbox= go together: what the first follow-up opens a thread with")
        if subject is not None and not callable(subject) and not (isinstance(subject, str) and subject.strip()):
            raise TypeError(f"subject= must be text or a function of the entity, got {subject!r}")
        if mailbox is not None and not callable(mailbox):
            raise TypeError(f"mailbox= must be a function of the entity, got {mailbox!r}")
        self.subject = subject
        self.mailbox = mailbox
        self.follow_ups = tuple(item if isinstance(item, FollowUp) else FollowUp(item) for item in follow_ups)
        if prompt is not None:
            _check_prompt(prompt)
        elif any(follow_up.text is None for follow_up in self.follow_ups):
            raise TypeError("prompt= is needed: a follow-up with no text is written by the model from it")
        self.prompt = prompt
        self._writers: dict = {}

    def prompt_for(self, entity) -> str:
        """How to write a follow-up to *entity*; empty when every one is sent as written."""
        if self.prompt is None:
            return ""
        return self.prompt(entity) if callable(self.prompt) else self.prompt

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import now, running

        machine = running()
        if machine.owed_an_answer(entity):
            return None
        rest = machine.rest_of(entity)
        sent = rest.follow_ups_sent
        if sent < len(self.follow_ups) and not machine.suppressed(entity):
            follow_up = self.follow_ups[sent]
            if now() < _due(follow_up.after, entity, rest.since):
                return None
            if follow_up.text is None:
                return self._writer(rest.state, sent + 1)
            return FollowUpTurn(to=rest.state, message=follow_up.text_for(entity), follow_up=sent + 1)
        if now() < _due(self.rests, entity, rest.since):
            return None
        return self.target(rest.state, targets)

    def effect(self, entity, result) -> None:
        """What goes with a result this handler returned itself: a written follow-up is
        sent, a wait that ran out runs ``then``."""
        if isinstance(result, FollowUpTurn):
            self._send(entity, result)
        elif self.then is not None:
            self.then(entity)

    # ── The model's part ──

    def _writer(self, state, follow_up: int) -> ModelTurn:
        """The `Decide` that writes follow-up number *follow_up* in *state*."""
        if (state, follow_up) not in self._writers:
            asks = FOLLOW_UP_INSTRUCTIONS.format(state=state.value)
            self._writers[state, follow_up] = ModelTurn(
                asks=asks,
                offers=lambda targets: (state,),
                logs=lambda written: FollowUpTurn(to=written.to, message=written.message, follow_up=follow_up),
                prompt=lambda entity: self._model_prompt(entity, follow_up),
                agent=Agent(None, output_type=Written, instructions=asks, defer_model_check=True),
                effect=self._send,
            )
        return self._writers[state, follow_up]

    def _model_prompt(self, entity, follow_up: int) -> str:
        """What the model is asked now, after everything that passed as its message history."""
        return (f"## Decide now\n\n{self.prompt_for(entity)}\n\n"
                f"Nothing has arrived since the last message above. "
                f"Write follow-up {follow_up} of {len(self.follow_ups)}.")

    def _send(self, entity, follow_up: FollowUpTurn) -> None:
        from openoutsend.machines.machine import running

        running().follow_up(entity, follow_up.message, prompt=self.prompt_for(entity), **self._opening(entity))

    def _opening(self, entity) -> dict:
        """What a follow-up opens a thread with, for an entity that has none."""
        if self.subject is None:
            return {}
        subject = self.subject(entity) if callable(self.subject) else self.subject
        return {"subject": subject, "mailbox": self.mailbox(entity)}


class Reply:
    """How a machine answers whoever writes, in every state (``MailMachine(reply=)``).

    When a message of an entity's waits for an answer, the model takes one turn ahead
    of the state's own handler:

    * it answers, and the entity stays where it is (a move from the state to itself,
      its message sent);
    * it says ``stop``, when they ask to be left alone or answer with an insult:
      nothing is sent and their address goes on the suppression list, which every
      machine reads before a send;
    * it leaves the message for a person (``for_a_person=True`` allows it): nothing is
      sent, the entity stays, and no automated email goes to them until a person has
      answered. The move names the message, so the model is not asked about it again;
    * it moves the entity to one of ``ends``, with nothing sent.

    ``prompt`` says how to answer: text, or a function of the entity that returns it.
    ``ends`` are the states a turn may end in, each offered only from a state that has
    an edge to it. ``leaves`` are the states that take no reply turn (one whose own
    handler reads the reply, one nobody was written to from yet). Both name states by
    their stored value, or are the states themselves. A handler that reads the reply
    itself logs the stored ids of what it read under ``read`` in its decision, so the
    turn is not taken on those messages once the entity is in a state that takes one.

    ``schema`` is the turn's own ``Turn`` subclass, for one that says more than where
    it goes. ``effect`` is a function of the entity and the turn, run after its message
    is sent and before its move is written. ``when`` is a function of the entity that
    says whether a turn may be taken now; when it says no, the state's own handler runs
    as if nobody had written.

    The machine gives every state that takes a turn an edge to itself.
    """

    def __init__(self, *, prompt: str | Callable[[object], str], ends: Iterable = (),
                 leaves: Iterable = (), schema: type[Turn] = Turn,
                 effect: Callable[[object, Turn], None] | None = None,
                 for_a_person: bool = False,
                 when: Callable[[object], bool] | None = None):
        _check_prompt(prompt)
        if not (isinstance(schema, type) and issubclass(schema, Turn)):
            raise TypeError(f"schema= must be a subclass of Turn, got {schema!r}")
        for name, function in (("effect", effect), ("when", when)):
            if function is not None and not callable(function):
                raise TypeError(f"{name}= must be a function, got {function!r}")
        self.prompt = prompt
        self.ends = tuple(ends)
        self.leaves = tuple(leaves)
        self.schema = schema
        self.effect = effect
        self.for_a_person = for_a_person
        self.when = when
        self._first: dict = {}
        self._turns: dict = {}

    def prompt_for(self, entity) -> str:
        """How to answer *entity*."""
        return self.prompt(entity) if callable(self.prompt) else self.prompt

    def takes(self, state) -> bool:
        """Whether an entity in *state* is answered by a turn."""
        return not state.is_final and not any(_names(left, state) for left in self.leaves)

    def first(self, state) -> ReplyFirst:
        """*state*'s handler with the reply turn ahead of it."""
        if state not in self._first:
            self._first[state] = ReplyFirst(self, state)
        return self._first[state]

    def offered(self, state, targets: tuple) -> tuple:
        """What a turn in *state* may choose: the state itself, and each end it has an edge to."""
        ends = tuple(target for target in targets
                     if target is not state and any(_names(end, target) for end in self.ends))
        return (state, *ends)

    def turn(self, state, targets: tuple) -> ModelTurn:
        """The `Decide` that takes the turn in *state*."""
        if state not in self._turns:
            asks = self._asks(state, targets)
            self._turns[state] = ModelTurn(
                asks=asks,
                offers=lambda targets: self.offered(state, targets),
                prompt=lambda entity: f"## Decide now\n\n{self.prompt_for(entity)}",
                agent=Agent(None, output_type=_turn_schema(state, self.schema, self.for_a_person),
                            instructions=asks, defer_model_check=True),
                effect=lambda entity, turn: self._taken(entity, turn, state),
            )
        return self._turns[state]

    def _asks(self, state, targets: tuple) -> str:
        asks = REPLY_INSTRUCTIONS
        if self.for_a_person:
            asks += FOR_A_PERSON_INSTRUCTIONS
        if len(self.offered(state, targets)) > 1:
            asks += ENDING_INSTRUCTIONS
        return asks.format(state=state.value)

    def _taken(self, entity, turn: Turn, state) -> None:
        """Do what *turn* says in *state*: name the message it is about, then stop,
        leave it for a person, answer, or let the entity go."""
        from openoutsend.machines.machine import running

        machine = running()
        message = machine.incoming(entity)
        if message is None and machine.suppressed(entity):
            # Suppressed in the seconds the model took: nobody on the list is owed an answer.
            raise OutsendError(f"{machine.address(entity)} is on the suppression list")
        if message is None:
            raise OutsendError(f"{machine.name}:{machine.key(entity)} has no message waiting for an answer")
        turn.answering = message.pk
        if turn.stop:
            machine.stop(entity)
        elif turn.to == state and not left_for_a_person(turn):
            machine.answer(entity, turn.message, prompt=self.prompt_for(entity))
        if self.effect is not None:
            self.effect(entity, turn)


class ReplyFirst(Handler):
    """A state's handler with the machine's reply turn ahead of it: the turn when a
    message of the entity's waits and may be taken now, the state's own handler
    otherwise. It only reads, so ``due()`` and a session's ``brief`` ask it."""

    reads_only = True

    def __init__(self, reply: Reply, state):
        self.reply = reply
        self.state = state

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import running

        if self.reply.when is not None and not self.reply.when(entity):
            return self.state.handler
        if running().incoming(entity) is None:
            return self.state.handler
        return self.reply.turn(self.state, targets)

    @property
    def label(self) -> str:
        return f"reply, then {self.state.handler.label}"


class ModelTurn(Decide):
    """A `Decide` asked of this install's own model (`core/llm.py`), chosen when it
    runs: a reply's turn, or a follow-up left to the model.

    ``asks`` is the agent's own instructions, which say what the turn decides.
    ``offers`` narrows the state's targets to what the turn may choose, and ``logs``
    turns what the model returned into what the move keeps.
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
        them are up to date with what they wrote."""
        from openoutsend.core.llm import get_llm_model, run_agent_sync
        from openoutsend.emails.facts import bring_up_to_date
        from openoutsend.machines.machine import running

        machine = running()
        bring_up_to_date(machine.address(entity))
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
        return bool(turn.get("for_a_person"))
    return bool(getattr(turn, "for_a_person", False))


def _names(name, state) -> bool:
    """Whether *name* (a state, its stored value or its name) is *state*."""
    return name in (state, state.value, state.name)


def _check_prompt(prompt) -> None:
    if not callable(prompt) and not (isinstance(prompt, str) and prompt.strip()):
        raise TypeError(f"prompt= must be text or a function of the entity, got {prompt!r}")


def _check_gap(name: str, gap) -> None:
    if not isinstance(gap, timedelta) and not callable(gap):
        raise TypeError(
            f"{name}= must be a timedelta or a function of the entity and when it last moved, got {gap!r}")


def _due(gap, entity, since: datetime) -> datetime:
    """When *gap* has passed for *entity*, resting since *since*."""
    return since + gap if isinstance(gap, timedelta) else gap(entity, since)


def _turn_schema(state, schema: type[Turn], for_a_person: bool) -> type[Turn]:
    """*schema* for a turn taken in *state*: with ``for_a_person`` when the machine
    allows it, and refusing one that stays with nothing to send and no reason for it."""

    def sends_or_says_why_not(self):
        left = left_for_a_person(self)
        if left and self.to != state:
            raise ValueError(f"`to` stays {state.value} when the message is left for a person")
        if self.to == state and not (self.stop or left) and not (self.message or "").strip():
            raise ValueError(f"message is required when `to` is {state.value}")
        return self

    fields = {}
    if for_a_person:
        fields["for_a_person"] = (bool, Field(
            default=False,
            description=(
                "True to leave their message for a person to answer. Nothing is sent, and "
                f"`to` stays {state.value}."
            ),
        ))
    return create_model(
        schema.__name__,
        __base__=schema,
        __validators__={"sends_or_says_why_not": model_validator(mode="after")(sends_or_says_why_not)},
        **fields,
    )
