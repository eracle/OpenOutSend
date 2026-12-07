"""`Folder`: a folder of email files as a machine's states and prompts (``core/sequences.py``
has the file names)."""
from __future__ import annotations

import types
from collections.abc import Iterable
from pathlib import Path

from agentic_fsm import InitialState, State, States

from openoutsend.core.sequences import ReplyPrompt, Sequence, read
from openoutsend.machines.emailing import SendEmail


class Folder:
    """One folder's files, read and checked when it is made.

        FOLDER = Folder(Path(__file__).parent / "emails/request")
        Request = FOLDER.states("Request", received=InitialState("…", handler=read_it), …)

    ``MailMachine(folder=)`` answers from its ``reply.j2`` and its ``<state>.reply.j2``, and
    writes everything inside its ``frame.j2``.
    """

    def __init__(self, folder: Path | str | Sequence):
        self.sequence = folder if isinstance(folder, Sequence) else read(Path(folder), Path(folder).name)

    @property
    def name(self) -> str:
        """The folder's own name, kept on every email sent from a file of it."""
        return self.sequence.name

    @property
    def steps(self) -> dict:
        """Each step by the state it is, in number order."""
        return {step.name: step for step in self.sequence.steps}

    @property
    def state_replies(self) -> dict[str, ReplyPrompt]:
        """The states answered from a file of their own, each with it."""
        return dict(self.sequence.state_replies)

    def states(self, name: str, *, tags: Iterable[str] = (), **others: State) -> type[States]:
        """A ``States`` class called *name*: *others*, then a state per file, carrying *tags*.

        A file's state is called by the file's name and described by its opening comment. Its
        handler sends the email. With no ``InitialState`` among *others*, the first file is it.
        """
        clash = sorted(others.keys() & self.steps.keys())
        if clash:
            raise TypeError(f"{', '.join(clash)}: a state of {name} and a file of {self.name} both")
        started = any(isinstance(state, InitialState) for state in others.values())

        def declare(namespace):
            namespace.update(others)
            for index, step in enumerate(self.sequence.steps):
                kind = State if started or index else InitialState
                namespace[step.name] = kind(step.description, handler=SendEmail(step), tags=tags)

        return types.new_class(name, (States,), exec_body=declare)

    def reply_in(self, state) -> ReplyPrompt | None:
        """The prompt whoever writes in *state* is answered from: the state's own file, or the
        folder's."""
        return self.state_replies.get(state.value, self.sequence.reply)

    def render(self, file: str, **fields) -> str:
        """One of the folder's files with *fields* filled in: a partial a host reads itself."""
        return self.sequence.templates.render(file, **fields)

    def frame(self):
        """The template everything is written inside: the folder's ``frame.j2``, or the library's."""
        return self.sequence.templates.frame()
