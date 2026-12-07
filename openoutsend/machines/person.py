"""`Person`: who an entity is, as a machine that writes to them needs to know it."""
from __future__ import annotations

from datetime import tzinfo


class Person:
    """The person behind one entity of a `MailMachine` (``person=``).

    A machine whose entities are not a plain row with a ``pk`` and an ``email`` declares a
    subclass. Each property is read only when the machine asks for it, so one that costs a
    query costs it when an email is written and not each time ``due()`` looks at somebody.
    """

    def __init__(self, entity):
        self.entity = entity

    @property
    def key(self):
        """The entity's id in its machine."""
        return self.entity.pk

    @property
    def address(self) -> str:
        """The address they are written to at."""
        return self.entity.email

    @property
    def timezone(self) -> tzinfo:
        """The clock their days and the sending window are read on: the operator's."""
        from openoutsend.core.sending_window import operator_timezone

        return operator_timezone()

    @property
    def unsubscribe_url(self) -> str:
        """The opt-out link, which a resend box cannot send without."""
        return ""

    @property
    def profile(self) -> str:
        """What is known about them beside their messages.

        The facts about them are extracted from it before the model first writes to them,
        and again when it changes (``emails/facts.py``), so it holds what describes the
        person and nothing that moves with each email.
        """
        return ""

    @property
    def variables(self) -> dict:
        """What the folder's files may name: its steps, its replies and its frame alike.

        Read at each render and never stored: these are not facts about the person.
        ``product_docs`` and ``campaign_target``, where given, also guide which facts matter.
        """
        return {}

    @property
    def mailbox(self):
        """The box an email that opens a thread leaves from. Later ones stay on the thread's."""
        return None

    @property
    def may_email(self) -> bool:
        """Whether an email state may write to them now. Asked before anything else is read."""
        return True

    @property
    def may_answer(self) -> bool:
        """Whether a reply of theirs may be answered now; when not, their state's own handler
        runs as if nobody had written."""
        return True
