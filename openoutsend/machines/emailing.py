"""`SendEmail`: the handler of a state that is a file. The email goes and the entity moves on."""
from __future__ import annotations

from agentic_fsm import Decision, Handler, States
from pydantic import Field
from pydantic_ai import Agent

from openoutsend.machines.handlers import ModelTurn


class Written(Decision):
    """What the model returns for an email: its text."""

    to: States
    message: str = Field(min_length=1)


class WrittenOpener(Written):
    """What the model returns for an email that opens a thread under no subject of the file's."""

    subject: str = Field(min_length=1)


class Sent(Decision):
    """An email that went, as its move keeps it: the text, and the file it came from."""

    to: States
    message: str
    file: str
    subject: str = Field(default="", exclude=True)
    """The subject the model wrote, for the send. The message's own row keeps it."""


class Skipped(Decision):
    """An email sent as written that did not go, since they have written to us."""

    to: States
    skipped: bool = True


class SendEmail(Handler):
    """Send a state's email, then move the entity to the one state its handler leads to.

    It says "not now" until the email may go: ``Person.may_email`` allows it, the file's days
    have passed since the entity's newest move (an answer is one, so it delays what comes
    next), it is inside the sending window on their clock, they are not on the suppression
    list, and they are not owed an answer (``MailMachine.owed_an_answer``).

    A file sent as written is skipped for somebody who has written in the entity's threads:
    the script no longer fits. A prompt still goes, since the model reads all that passed.

    It only reads, so ``due()`` asks it; the send is its effect, or the model's turn's. A
    session can write a prompt's email in the model's place (``brief``, ``fire(answer=)``).
    """

    reads_only = True

    def __init__(self, step):
        self.step = step
        self._writers: dict = {}

    @property
    def label(self) -> str:
        return self.step.path.name

    def run(self, entity, targets: tuple):
        from openoutsend.machines.machine import running

        machine = running()
        if not self._may_go(machine, entity):
            return None
        to = self.leads_to(machine.states(self.step.name), targets)
        if not self.step.is_email:
            return self._writer(to, machine.opens_a_thread(entity) and not self._written(entity)[0])
        if machine.has_written(entity):
            return Skipped(to=to)
        return Sent(to=to, message=self._written(entity)[1], file=self.step.path.name)

    @staticmethod
    def leads_to(state, targets: tuple):
        """The one other state among *targets*, which the machine checked when it was built."""
        (to,) = (target for target in targets if target is not state)
        return to

    def effect(self, entity, result) -> None:
        """Send an email as written. A skipped one sends nothing."""
        if isinstance(result, Sent):
            self._send(entity, result)

    def _may_go(self, machine, entity) -> bool:
        from openoutsend.core.business_time import add_business_days
        from openoutsend.core.sending_window import within_sending_window
        from openoutsend.machines.machine import now

        person = machine.person(entity)
        if not person.may_email:
            return False
        zone = person.timezone
        if now() < add_business_days(machine.rest_of(entity).since, self.step.days, zone):
            return False
        return (within_sending_window(now(), zone)
                and not machine.suppressed(entity) and not machine.owed_an_answer(entity))

    def _written(self, entity) -> tuple[str, str]:
        """The file rendered for *entity*: its subject, and the email or the prompt."""
        from openoutsend.machines.machine import running

        return self.step.written(**running().person(entity).variables)

    def _send(self, entity, sent: Sent) -> None:
        from openoutsend.machines.machine import running

        subject, text = self._written(entity)
        running().send_step(entity, self.step, sent.message, subject=subject or sent.subject,
                            prompt="" if self.step.is_email else text)

    # ── The model's part ──

    def _writer(self, to, subject: bool) -> ModelTurn:
        """The `Decide` that writes the email, and its *subject* when asked, on the way to *to*."""
        if (to, subject) not in self._writers:
            from openoutsend.core.agents.prompt import render

            asks = render("email_turn.j2", state=to.value, subject=subject)
            self._writers[to, subject] = ModelTurn(
                asks=asks,
                offers=lambda targets: (to,),
                logs=self._as_sent,
                prompt=lambda entity: f"## Write this email now\n\n{self._written(entity)[1]}",
                agent=Agent(None, output_type=WrittenOpener if subject else Written,
                            instructions=asks, defer_model_check=True),
                effect=self._send,
            )
        return self._writers[to, subject]

    def _as_sent(self, written: Written) -> Sent:
        return Sent(to=written.to, message=written.message, file=self.step.path.name,
                    subject=getattr(written, "subject", ""))
