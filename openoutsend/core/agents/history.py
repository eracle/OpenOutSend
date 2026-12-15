# openoutsend/core/agents/history.py
"""The history a message is written from: everything that passed with one person.

The model is handed the conversation as a conversation: Pydantic AI's
``message_history``, each email we sent one of its own turns and each email they sent
one of theirs, oldest first. The prompt for the message being written comes after it,
and the instructions it is written under are the system prompt of that one call::

    user        Every email with them so far, oldest first.
    assistant   the first email, as sent
    user        [no reply for 3 business days]
    assistant   the second email, as sent
    user        their reply
    user        the prompt for this message

**What was said, never what we were told.** Each of our emails was written from a prompt
of its own, and the mail log keeps it (``Message.prompt``), but the model never reads it
again: an old step's instructions (its language, its offer, a price that was next) would
sit beside today's and disagree with them. The model learns where things stand from what
was said.

**The whole timeline, verbatim and uncapped.** Every turn with the person about the
product in force, in any thread, of any machine or sequence that sells it
(``emails/contacts.timeline``), so what they said in one is read by whoever writes to
them from another.

**Which thread, where it changes.** The history spans several, and a reply means little
without what it is under. So the first turn of each run in one thread names it, and no
other does::

    [2026-12-01, new email "Want me to run your outreach?"]       ours, opens a thread
    [2026-12-01, they reply to "Want me to run your outreach?"]   theirs, in another thread than the turn before
    [2026-12-01]                                                  the same thread
    [2026-12-02, "Your marks on the ten"]                         ours, back in an earlier one

**Silence is part of it.** Between two of our sends with nothing from them, and after
our last one, the history says how long it has been, so the model knows it is writing
into silence rather than inferring it from timestamps.

**Turns only** (``TURN_KINDS``): a bounce or an out-of-office is a fact about the
thread, not something anybody said, so it never reaches the model to be answered.

``transcript`` is the same history as text, for a session that decides in the model's
place and reads it in a brief.
"""
from __future__ import annotations

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

from openoutsend.core.business_time import business_days_between
from openoutsend.emails.parsing import bare_subject, decoded_subject, is_reply_subject

OPENING = "Every email with them so far, oldest first."

# Who said a line of the history: they, or we.
THEM, US = "them", "us"


def history(lead, now) -> list[ModelMessage]:
    """Everything that passed with *lead*, oldest first, as the model's message history.

    Empty when nothing has: a first email is written from its prompt alone.
    """
    from openoutsend.core.sending_window import lead_timezone
    from openoutsend.emails.contacts import timeline

    return messages(timeline(lead.email), now, lead_timezone(lead))


def messages(turns: list, now, zone=None) -> list[ModelMessage]:
    """*turns*, oldest first, as Pydantic AI messages, with the silences between.

    Lines from the same side in a row are one message. Business days are counted in
    *zone* (UTC when left out).
    """
    grouped: list[tuple[str, list[str]]] = []
    for side, line, _ in _lines(turns, now, zone):
        if grouped and grouped[-1][0] == side:
            grouped[-1][1].append(line)
        else:
            grouped.append((side, [line]))
    return [_message(side, lines) for side, lines in grouped]


def transcript(turns: list, now, zone=None) -> str:
    """*turns* as text, oldest first, for a session reading them in a brief."""
    return "\n\n".join(
        f"{label}:\n{line}" if label else line
        for _, line, label in _lines(turns, now, zone)[1:]
    )


def _lines(turns: list, now, zone) -> list[tuple[str, str, str | None]]:
    """Each line of the history, who said it, and its label in a transcript (none for the
    opening line and a silence), starting with the opening line."""
    if not turns:
        return []
    lines = [(THEM, OPENING, None)]
    for index, (turn, thread) in enumerate(zip(turns, _thread_labels(turns), strict=True)):
        lines.append(_line_of(turn, thread))
        if turn.is_outbound:
            following = turns[index + 1] if index + 1 < len(turns) else None
            if following is None or following.is_outbound:
                gap = _silence(turn.sent_at, following.sent_at if following else now, zone)
                lines.append((THEM, gap, None))
    return lines


def _line_of(turn, thread: str) -> tuple[str, str, str]:
    """One turn as the model reads it: its date, what *thread* says of its thread, its text.

    An inbound ``Date`` header can be unparseable, so their side may carry no date;
    ours always does, because the send stamps it.
    """
    when = turn.sent_at.strftime("%Y-%m-%d") if turn.sent_at else "date unknown"
    head = f"[{when}, {thread}]" if thread else f"[{when}]"
    line = f"{head}\n{(turn.body_text or '').strip()}"
    return (US, line, "YOU SENT") if turn.is_outbound else (THEM, line, "THEY WROTE")


def _thread_labels(turns: list) -> list[str]:
    """For each of *turns*, oldest first, which thread it is in, where that changed from the
    turn before, and ``""`` where it did not.

    A thread goes by the subject of the first turn in it, which a later turn may carry
    with a ``Re:``, or on their side not at all.
    """
    labels, names, previous = [], {}, None
    for turn in turns:
        thread = turn.thread_id or f"message {turn.pk}"
        subject = decoded_subject(turn.subject)
        opens = thread not in names and not is_reply_subject(subject)
        name = names.setdefault(thread, bare_subject(subject))
        if thread == previous:
            labels.append("")
        elif opens:
            labels.append(f'new email "{name}"' if name else "new email, no subject")
        else:
            labels.append(f'"{name}"' if turn.is_outbound else f'they reply to "{name}"')
        previous = thread
    return labels


def _message(side: str, lines: list[str]) -> ModelMessage:
    if side == US:
        return ModelResponse(parts=[TextPart(content="\n\n".join(lines))])
    return ModelRequest(parts=[UserPromptPart(content=line) for line in lines])


def _silence(since, until, zone) -> str:
    """The gap after one of our sends that nobody answered, in the lead's working days.

    Our sends always carry ``sent_at``, and *until* is either the next of ours or now.
    """
    days = business_days_between(since, until, zone)
    return f"[no reply for {days} business day{'' if days == 1 else 's'}]"
