"""The frame every message is written inside, and the Jinja plumbing that renders it.

The frame (``frame.j2``) is the system prompt of every call that writes to a person: an
email written from a file, or a reply's turn, in any machine. It is a template, rendered
fresh for each call from two sets of variables:

- **What the library knows about anybody it writes to**, read off the store by their
  address: who is writing, today's date, the facts about them (``emails/facts.py``), how
  many days ago we last wrote and how many of our emails in a row went unanswered
  (``emails/contacts.timeline``).
- **What the machine says about the person** (``machines.Person.variables``), read at each
  render and never stored. A deal's are the lead's fields, what its line was piped with,
  and the install's product, campaign and booking link (``emails/steps/send.step_fields``).
  They are not facts about the person and never enter the list.

What the machine knows about the person (``Person.profile``) is what their facts are
extracted from. The frame shows its text as it is while there are no facts: a session
writing in the model's place makes no extraction call.

A folder with a block of its own to add holds a ``frame.j2`` that extends this one
(``{% extends "outsend/frame.j2" %}``, ``core/sequences.py``) and fills
``{% block machine %}``.

The frame holds the rules every message shares: the Mom Test strategy, what the writer
can and cannot do, and how a message reads. What one message is for comes with its own
file (a step, ``reply.j2``), after the history.
"""
from __future__ import annotations

from datetime import datetime

import jinja2

from openoutsend.core.conf import PROMPTS_DIR

FRAME = "frame.j2"

_ENV = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(PROMPTS_DIR)),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=False,
)


def render(template_name: str, **context) -> str:
    """Render a prompt template by name from the shared prompts dir."""
    return _ENV.get_template(template_name).render(**context)


def frame_for(address: str, variables: dict | None = None, *, profile: str = "",
              template: jinja2.Template | None = None, now: datetime | None = None) -> str:
    """The system prompt a message to the person at *address* is written inside.

    *variables* are the person's own. The library's win over one of the same name: a deal's
    hold whatever its line was piped with, and a field called ``facts`` or ``today`` is not
    the frame's. *profile* is shown while there are no facts about them. *template* is a
    folder's own frame (``core/sequences.Templates.frame``); left out, the library's is rendered.
    """
    from django.utils import timezone

    context = {**(variables or {}), **library_variables(address, now or timezone.now()),
               "profile": profile.strip()}
    return (template or _ENV.get_template(FRAME)).render(**context).strip()


def library_variables(address: str, now: datetime) -> dict:
    """What the frame says about anybody: the writer, the date, their facts and the pace."""
    from openoutsend.emails.contacts import timeline
    from openoutsend.emails.facts import facts_about

    days, unanswered = pace(timeline(address), now)
    return {
        "self_name": _writer(),
        "today": now.strftime("%Y-%m-%d"),
        "facts": facts_about(address),
        "days_since_our_last_email": days,
        "unanswered_in_a_row": unanswered,
    }


def pace(turns: list, now: datetime) -> tuple[int | None, int]:
    """How many days ago we last wrote in *turns*, and how many of our emails in a row
    went unanswered since they last wrote. ``(None, 0)`` when we never wrote."""
    ours = [turn for turn in turns if turn.is_outbound]
    if not ours:
        return None, 0
    unanswered = 0
    for turn in reversed(turns):
        if not turn.is_outbound:
            break
        unanswered += 1
    return max((now - ours[-1].sent_at).days, 0), unanswered


def _writer() -> str:
    """The operator's full name, or ``""`` in a store with no operator."""
    from openoutsend.core.operator import get_active_user, seller_full_name

    return seller_full_name() if get_active_user() else ""
