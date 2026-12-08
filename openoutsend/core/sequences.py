# openoutsend/core/sequences.py
"""**sequences** — a folder of email files: what a machine sends, and how it answers.

A folder holds one Jinja file per email. The filename carries everything the engine
reads::

    <number>-<name>[-<days>d].<kind>.j2

- ``<name>`` is the state of whoever waits for that email (``machines/folder.py``), so it
  is lowercase letters, digits and underscores.
- ``<days>d`` is how long after their last move the email is due, in business days
  (``core/business_time.py``). No segment means at once.
- ``<kind>`` is what the file renders to, and so whether a model is called: ``prompt`` is
  instructions the model writes the email from, ``txt`` is the email's own text, sent as
  written.
- ``<number>`` is how many moves from the start the email is. Where the transitions are
  code it is for the person reading the folder, and may repeat. A **sequence**, a folder
  with no code (``outsend --sequence``), runs in number order: ``0``, ``1``, ``2``…, with
  no gap and no repeat, ``0`` due its days after the deal's ``start_at``.

**A step file opens with a comment**, ``{# … #}``, which says what its state is. Then it may
carry a ``Subject: …`` line and a blank line: the subject the email goes under when it
opens a thread, and nothing otherwise. A prompt with none has the model write the subject;
an email that may open a thread needs one, and a sequence's first always does.

**Beside the steps**:

- ``reply[-<days>d].j2`` is the prompt whoever writes is answered from, in any state, and
  ``<state>.reply.j2`` the one for a single state. ``<days>d`` closes a sequence's deal after
  that many business days of silence (``conf.CONVERSATION_CLOSES_AFTER_BUSINESS_DAYS`` when
  left out). A sequence with no reply file answers from the built-in one
  (``core/templates/prompts/deal_reply.j2``).
- ``frame.j2`` is the system prompt everything is written inside, when the folder adds to
  the library's: ``{% extends "outsend/frame.j2" %}``. The library's own prompts
  (``core/templates/prompts/``) are under the prefix ``outsend/``.
- ``_<name>.j2`` is a partial, for another file to ``{% include %}``.

**Steps and replies are rendered by Jinja with ``StrictUndefined``.** A field the file names
and the person does not carry is an error for that person, never an empty string. The frame
tests what a machine may not give, so it is not strict. ``{{ prompt_line }}`` draws a move
from the prompt-line pool (``core/prompt_lines.py``), and only a prompt that names it gets
one drawn.

**A folder is checked when it loads, not when an email is due.** A bad name, a missing
comment, a Jinja syntax error, an include of a file that is not there, a gap in a sequence's
numbering, or a file still named the old way (``E0-4d-name.prompt.j2``,
``conversation.prompt.j2``) is a ``SequenceError`` naming the file: a typo is answered,
never guessed at. A file that is not a ``.j2`` is left alone, so a folder can carry its own
notes and fixtures.

**Cold outreach is the built-in sequence**, shipped as ``openoutsend/sequences/cold/``.
An operator changes it the way they override a prompt line: a copy at
``state_dir()/sequences/cold/`` wins over the shipped folder, whole.

**A deal knows its sequence by the folder's name**, not where the folder sits (``key``).
A run finds the folder from ``--sequence``, or under ``state_dir()/sequences/``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import jinja2
from jinja2 import meta

from openoutsend.core.conf import PROMPTS_DIR
from openoutsend.defaults import state_dir
from openoutsend.errors import OutsendError

SHIPPED_DIR = Path(__file__).resolve().parent.parent / "sequences"

COLD = "cold"

PROMPT = "prompt"
TEXT = "txt"

FRAME = "frame.j2"
# What a folder's files name the library's own prompts under.
LIBRARY = "outsend"

NAME = r"[a-z][a-z0-9_]*"
STEP_FILE = re.compile(
    rf"^(?P<number>\d+)-(?P<name>{NAME})(?:-(?P<days>\d+)d)?\.(?P<kind>{PROMPT}|{TEXT})\.j2$")
REPLY_FILE = re.compile(r"^reply(?:-(?P<days>\d+)d)?\.j2$")
STATE_REPLY_FILE = re.compile(rf"^(?P<state>{NAME})\.reply\.j2$")
PARTIAL_FILE = re.compile(r"^_.+\.j2$")

# The naming before ``<number>-<name>``: refused with the new name rather than skipped, so a
# folder that was never renamed fails loudly instead of losing its steps.
OLD_STEP_FILE = re.compile(
    r"^E(?P<number>\d+)(?:-(?P<days>\d+)d)?-(?P<name>.+)\.(?P<kind>prompt|email)\.j2$")
OLD_REPLY_FILE = re.compile(r"^conversation(?P<days>-\d+d)?\.prompt\.j2$")

DESCRIPTION = re.compile(r"^\s*\{#[-+]?(?P<text>.*?)[-+]?#\}", re.DOTALL)
SUBJECT = re.compile(r"^Subject:[ \t]*(?P<subject>\S.*?)[ \t]*\n[ \t]*\n(?P<body>.*)$", re.DOTALL)

# Jinja comments a step may open with, which render to nothing and so precede its subject.
LEADING_COMMENTS = re.compile(r"^\s*(?:\{#.*?#\}\s*)*", re.DOTALL)

# The folders this process was handed with ``--sequence``, by the name a deal records.
_FOLDERS: dict[str, Path] = {}


class SequenceError(OutsendError):
    """A folder is malformed, or a file of it cannot be rendered for someone.

    An ``OutsendError``, because a typo in a folder the operator named is an answer
    for them, not a traceback.
    """


# ── What a folder holds ───────────────────────────────────────────


@dataclass(frozen=True)
class Templates:
    """The ``.j2`` files of one folder as they read when it loaded, by name."""

    directory: Path
    sources: tuple[tuple[str, str], ...] = ()

    def render(self, name: str, **fields) -> str:
        """The file *name* with *fields* filled in.

        A field it names and *fields* lacks raises ``SequenceError`` naming both, because
        an email sent with a blank where the reader's name should be is worse than one
        not sent.
        """
        try:
            return _environment(self, strict=True).get_template(name).render(**fields).strip()
        except jinja2.UndefinedError as exc:
            raise SequenceError(f"{self.directory / name}: {exc.message}") from exc

    def frame(self) -> jinja2.Template:
        """The system prompt's template: the folder's own, or the library's."""
        own = FRAME in dict(self.sources)
        return _environment(self, strict=False).get_template(FRAME if own else f"{LIBRARY}/{FRAME}")

    def names_used(self, name: str) -> set[str]:
        """Every field the file *name* names, itself or in a file it includes."""
        environment = _environment(self, strict=True)
        tree = environment.parse(environment.loader.get_source(environment, name)[0])
        used = meta.find_undeclared_variables(tree)
        for included in meta.find_referenced_templates(tree):
            used |= self.names_used(included) if included else set()
        return used


@lru_cache(maxsize=128)
def _environment(templates: Templates, strict: bool) -> jinja2.Environment:
    """The Jinja environment of a folder. The frame's trims its block lines, as the
    library's own prompts do (``core/agents/prompt.py``)."""
    loader = jinja2.ChoiceLoader([
        jinja2.DictLoader(dict(templates.sources)),
        jinja2.PrefixLoader({LIBRARY: jinja2.FileSystemLoader(str(PROMPTS_DIR))}),
    ])
    if strict:
        return jinja2.Environment(loader=loader, undefined=jinja2.StrictUndefined, autoescape=False)
    return jinja2.Environment(loader=loader, trim_blocks=True, lstrip_blocks=True, autoescape=False)


@dataclass(frozen=True)
class Step:
    """One email of a folder: the state it is, when it is due, and what it renders to."""

    number: int
    days: int
    name: str
    path: Path
    templates: Templates
    description: str
    kind: str = PROMPT

    @property
    def is_email(self) -> bool:
        """Whether the file is the email itself, sent as written with no model call."""
        return self.kind == TEXT

    @property
    def uses_prompt_line(self) -> bool:
        """Whether a prompt names ``{{ prompt_line }}``, so the send draws one."""
        return not self.is_email and "prompt_line" in self.templates.names_used(self.path.name)

    def written(self, **fields) -> tuple[str, str]:
        """The file rendered, as ``(subject, text)``: its ``Subject:`` line, ``""`` with none,
        and the email, or the prompt the model reads."""
        return _split_subject(self.templates.render(self.path.name, **fields))

    def render(self, **fields) -> str:
        """The email, or the prompt the model reads, without the ``Subject:`` line."""
        return self.written(**fields)[1]

    def opening(self, **fields) -> tuple[str, str]:
        """``written``, for an email that opens a thread, so it must carry a subject."""
        subject, body = self.written(**fields)
        if not subject:
            raise SequenceError(f"{self.path}: opens a thread, so it needs a Subject: line")
        return subject, body


@dataclass(frozen=True)
class ReplyPrompt:
    """The prompt whoever writes is answered from, and the silence that closes a deal."""

    path: Path
    template: str
    templates: Templates
    days: int | None = None
    """Business days of silence that close a sequence's deal; ``None`` for the built-in gap."""

    def render(self, **fields) -> str:
        """The prompt with *fields* filled in, under a step's rule for a missing one."""
        return self.templates.render(self.template, **fields)


BUILT_IN_REPLY = ReplyPrompt(
    path=PROMPTS_DIR / "deal_reply.j2", template=f"{LIBRARY}/deal_reply.j2", templates=Templates(PROMPTS_DIR))
"""How a sequence with no reply file of its own answers. When each ending is chosen is in the
descriptions of the deal's final states (``leads/lifecycle.ENDINGS``)."""


@dataclass(frozen=True)
class Sequence:
    """One folder: its steps in number order, how it answers, and its templates."""

    name: str
    steps: tuple[Step, ...]
    templates: Templates
    reply: ReplyPrompt | None = None
    state_replies: tuple[tuple[str, ReplyPrompt], ...] = ()
    """The states answered from a file of their own, each with it."""

    @property
    def first(self) -> Step:
        return self.steps[0]

    def step(self, number: int) -> Step:
        """The step numbered *number*, of a folder that runs in number order."""
        return self.steps[number]

    def after(self, number: int) -> Step | None:
        """The step following *number*, or ``None`` after the last one."""
        following = number + 1
        return self.steps[following] if following < len(self.steps) else None


# ── Loading ───────────────────────────────────────────────────────


def load(directory: Path, name: str) -> Sequence:
    """The folder *directory* as a sequence, which runs in number order: ``read``, and its
    numbering checked. Raises ``SequenceError``."""
    sequence = read(directory, name)
    _check_numbering(sequence.steps)
    _check_opening_subject(sequence.first)
    return sequence


def read(directory: Path, name: str) -> Sequence:
    """Read and check every file in *directory*. Raises ``SequenceError``."""
    if not directory.is_dir():
        raise SequenceError(f"{directory}: no such sequence folder")
    paths = sorted(directory.glob("*.j2"))
    for path in paths:
        _check_name(path)
    templates = Templates(directory, tuple((path.name, _source(path)) for path in paths))
    for path in paths:
        _check_includes(path, templates)
    steps = [_step(path, templates) for path in paths if STEP_FILE.match(path.name)]
    if not steps:
        raise SequenceError(f"{directory}: no step files (expected 0-<name>.prompt.j2 "
                            f"or 0-<name>.txt.j2)")
    _check_one_state_each(steps)
    return Sequence(
        name=name,
        steps=tuple(sorted(steps, key=lambda step: (step.number, step.name))),
        templates=templates,
        reply=_reply(paths, templates),
        state_replies=tuple(
            (match["state"], ReplyPrompt(path, path.name, templates))
            for path in paths if (match := STATE_REPLY_FILE.match(path.name))),
    )


def cold() -> Sequence:
    """The built-in cold sequence — the operator's copy if there is one."""
    override = operator_dir() / COLD
    return load(override if override.is_dir() else SHIPPED_DIR / COLD, COLD)


def key(folder: str | None) -> str:
    """The name a deal records for the sequence in *folder* — ``cold`` when none is given.

    The folder's own name, never its path: a path is where this run found the folder,
    and the same sequence run from a moved checkout or a rebuilt image would otherwise
    be a new sequence, enrolling every lead in it again. The folder is remembered for
    this process (``for_deal``), and loaded here, so a bad one fails the command that
    named it, before a line is ingested or a mail sent.
    """
    if folder is None:
        return COLD
    path = Path(folder).expanduser().resolve()
    name = path.name
    if name == COLD:
        raise SequenceError(f"{path}: a sequence folder cannot be named {COLD!r}, "
                            f"the built-in sequence's name — copy it to "
                            f"{operator_dir() / COLD} to change the built-in one")
    known = _FOLDERS.get(name)
    if known is not None and known != path:
        raise SequenceError(f"{path}: this run already named {known}, and a deal knows "
                            f"its sequence by the folder's name, {name!r}")
    load(path, name)
    _FOLDERS[name] = path
    return name


def for_deal(deal) -> Sequence:
    """The sequence *deal* is enrolled in, found by its name (``named``)."""
    return named(deal.sequence)


def named(name: str) -> Sequence:
    """The sequence a deal records as *name*.

    The folder this run named with ``--sequence`` first, then the operator's own
    folder of that name (``operator_dir``), so a pass over every sequence finds the
    ones kept there without being told.
    """
    if name == COLD:
        return cold()
    folder = _FOLDERS.get(name, operator_dir() / name)
    if not folder.is_dir():
        raise SequenceError(f"sequence {name!r}: no folder of that name in {operator_dir()} "
                            f"— name it with --sequence")
    return load(folder, name)


def operator_dir() -> Path:
    """Where an operator's own copies live. Not created — absent simply means none."""
    return state_dir() / "sequences"


# ── One file ──────────────────────────────────────────────────────


def _source(path: Path) -> str:
    """A template's source, once it compiles, or a ``SequenceError`` naming the file."""
    try:
        source = path.read_text(encoding="utf-8")
        jinja2.Environment().parse(source)
    except OSError as exc:
        raise SequenceError(f"{path}: {exc}") from exc
    except jinja2.TemplateSyntaxError as exc:
        raise SequenceError(f"{path}:{exc.lineno}: {exc.message}") from exc
    return source


def _step(path: Path, templates: Templates) -> Step:
    """One step file, read from its name and its opening comment."""
    match = STEP_FILE.match(path.name)
    described = DESCRIPTION.match(dict(templates.sources)[path.name])
    description = " ".join(described["text"].split()) if described else ""
    if not description:
        raise SequenceError(f"{path}: opens with a comment that says what its state is, {{# … #}}")
    return Step(
        number=int(match["number"]),
        days=int(match["days"] or 0),
        name=match["name"],
        path=path,
        templates=templates,
        description=description,
        kind=match["kind"],
    )


def _reply(paths: list[Path], templates: Templates) -> ReplyPrompt | None:
    """The folder's reply file, or ``None``."""
    replies = [path for path in paths if REPLY_FILE.match(path.name)]
    if not replies:
        return None
    if len(replies) > 1:
        raise SequenceError(f"{replies[1]}: a second reply file")
    (path,) = replies
    days = REPLY_FILE.match(path.name)["days"]
    if days is not None and not int(days):
        raise SequenceError(f"{path}: a deal closes after at least 1d of silence")
    return ReplyPrompt(path, path.name, templates, days=int(days) if days else None)


def _split_subject(text: str) -> tuple[str, str]:
    """``(subject, body)`` of a rendered file; ``("", text)`` when it has no subject line."""
    match = SUBJECT.match(text)
    if match is None:
        return "", text
    return match["subject"], match["body"].strip()


# ── Checks ────────────────────────────────────────────────────────


def _check_name(path: Path) -> None:
    """*path* is named as one of a folder's files; one named the old way is told its new name."""
    if renamed := _new_name(path.name):
        raise SequenceError(f"{path}: rename it {renamed}")
    patterns = (STEP_FILE, REPLY_FILE, STATE_REPLY_FILE, PARTIAL_FILE)
    if path.name != FRAME and not any(pattern.match(path.name) for pattern in patterns):
        raise SequenceError(
            f"{path}: not a file name of a sequence folder (expected <number>-<name>[-<days>d].prompt.j2 or "
            f".txt.j2, the name in lowercase letters, digits and underscores; reply[-<days>d].j2; "
            f"<state>.reply.j2; {FRAME}; or _<name>.j2)")


def _new_name(name: str) -> str | None:
    """What a file named the old way is called now, or ``None`` for any other."""
    if reply := OLD_REPLY_FILE.match(name):
        return f"reply{reply['days'] or ''}.j2"
    step = OLD_STEP_FILE.match(name)
    if step is None:
        return None
    state = re.sub(r"[^a-z0-9]+", "_", step["name"].lower()).strip("_")
    days = f"-{step['days']}d" if step["days"] else ""
    kind = PROMPT if step["kind"] == PROMPT else TEXT
    return f"{step['number']}-{state}{days}.{kind}.j2"


def _check_includes(path: Path, templates: Templates) -> None:
    """Every file *path* includes or extends is there."""
    environment = _environment(templates, strict=True)
    tree = environment.parse(dict(templates.sources)[path.name])
    for included in meta.find_referenced_templates(tree):
        try:
            environment.get_template(included or "")
        except jinja2.TemplateNotFound as exc:
            raise SequenceError(f"{path}: includes {included!r}, which is not there") from exc


def _check_one_state_each(steps: list[Step]) -> None:
    """No two files are the same state."""
    seen: dict[str, Step] = {}
    for step in steps:
        if step.name in seen:
            raise SequenceError(f"{step.path}: {seen[step.name].path.name} is named {step.name!r} too")
        seen[step.name] = step


def _check_opening_subject(first: Step) -> None:
    """A sequence's first email opens the thread, so one sent as written needs a subject."""
    source = dict(first.templates.sources)[first.path.name]
    if first.is_email and not SUBJECT.match(LEADING_COMMENTS.sub("", source)):
        raise SequenceError(f"{first.path}: an opening email starts with a Subject: line, "
                            f"then a blank line")


def _check_numbering(steps: tuple[Step, ...]) -> None:
    """``0``, ``1``, … with no gap and no repeat, and a delay on every step after ``0``."""
    for expected, step in enumerate(steps):
        if step.number < expected:
            raise SequenceError(f"{step.path}: a second step {step.number}")
        if step.number > expected:
            raise SequenceError(f"{step.path}: step {expected} is missing before it")
        if step.number and not step.days:
            raise SequenceError(
                f"{step.path}: a step after 0 needs a delay of at least 1d ({step.number}-{step.name}-<days>d…)")
