# openoutsend/emails/facts.py
"""The fact sheet: what a contact's own messages have taught about them.

Short, self-contained assertions about the person ("team of 40", "buys leads from a
list broker today", "budget lands next quarter"), kept per contact and brought up to
date each time they write, **before the reply to that message is written**
(``bring_up_to_date``). What we said, asked or offered is never a fact: the timeline
holds it, and whoever writes reads the timeline whole (``core/agents/history.py``).

Two calls to the install's model for each batch of messages the sheet has not read:

1. **Extract** the facts in the new messages. The turns before them go in as context
   only, so a "yes" is read against what it answers.
2. **Reconcile** them against the sheet with mem0's UPDATE prompt
   (``core/vendor/mem0``, the prompt and its JSON helpers without the package): the
   stored facts go in with ids, the model answers with ADD / UPDATE / DELETE / NONE
   events, and they are applied by id. A contradiction leaves only the newer fact.

Both calls bind ``[Me]`` to the operator's name, so "Hi Ercole" in a reply never
becomes a fact about the person who wrote it, and a stored fact that got it wrong is
deleted on the next pass.

A failed call raises and marks nothing read, so the reply that was about to be written
waits for the next run and the same messages are read again.
"""
from __future__ import annotations

import json
import logging

from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, Field

from openoutsend.core.vendor.mem0.configs.prompts import get_update_memory_messages
from openoutsend.core.vendor.mem0.memory.utils import extract_json, remove_code_blocks
from openoutsend.emails import contacts
from openoutsend.emails.models import Contact, Fact, Message

logger = logging.getLogger(__name__)

# Enough to describe a person without turning the prompt into the transcript it
# summarises.
MAX_FACTS = 30

_FACT_EXTRACTION_PROMPT = """\
You are an information-extraction assistant. Your job is to read the input
text and produce a flat list of atomic, self-contained factual statements
about the lead (the person we are talking to).

Rules:
- Each fact must be a complete sentence that stands on its own.
- Prefer concrete, durable facts (identity, role, employer, location, career
  arc, stated goals, expressed concerns) over fleeting commentary.
- Do not invent facts. If the text does not assert it, do not include it.
- Do not duplicate facts. Merge near-duplicates.
- Keep each fact short (under ~25 words).
- Return between 0 and 30 facts. Empty list is acceptable when there is
  nothing useful to extract.
- The input may contain messages from both sides of a conversation, tagged
  [Me] and [Lead]. Extract facts about the LEAD only. Use [Me] messages
  solely as context to disambiguate the lead's replies (e.g. if the lead
  says "yes", use the preceding [Me] message to understand what they agreed
  to). Never extract facts about what [Me] said, offered, or asked.
- The input has two parts. Extract only from the [Lead] messages under
  "New messages"; everything under "Earlier in the conversation" is context.

Output a JSON object matching the schema you have been given.
"""

EARLIER = "Earlier in the conversation (context only, extract nothing from it):"
NEW = "New messages (extract facts from the [Lead] messages here):"


class FactList(BaseModel):
    """Structured LLM output for fact extraction."""

    facts: list[str] = Field(
        default_factory=list,
        description="Atomic, self-contained factual statements extracted from the input text.",
    )


class _MemoryAction(BaseModel):
    """One entry of mem0's reconciliation answer."""

    id: str
    text: str
    event: str = Field(description='One of "ADD", "UPDATE", "DELETE", "NONE".')
    old_memory: str | None = None


class _ReconcileResponse(BaseModel):
    memory: list[_MemoryAction] = Field(default_factory=list)


# ── The sheet ──


def facts_about(address: str) -> list[str]:
    """The fact sheet of the contact at *address*, in the order the facts were learned."""
    return list(
        Fact.objects.filter(contact__address=contacts.normalize(address))
        .order_by("pk").values_list("text", flat=True)
    )


def bring_up_to_date(address: str) -> None:
    """Read every message of theirs the sheet has not read into the facts about them.

    Called before a reply or any other email to them is written by the model. Nothing
    to do, and no call made, when they have written nothing new.
    """
    contact = contacts.contact_of(address)
    if contact is None:
        return
    turns = contacts.timeline(address)
    unread = [turn for turn in turns if not turn.is_outbound and turn.facts_read_at is None]
    if not unread:
        return

    seller_name = _seller_name()
    new_facts = extract_facts(_for_extraction(turns, unread[0]), seller_name=seller_name)
    learned_at = unread[-1].sent_at or timezone.now()
    actions = _request_memory_actions(_sheet(contact), new_facts, seller_name) if new_facts else []
    with transaction.atomic():
        _apply_memory_actions(contact, actions, learned_at)
        Message.objects.filter(pk__in=[turn.pk for turn in unread]).update(facts_read_at=timezone.now())
    logger.info("facts about %s: %d new, %d on the sheet", contact.address, len(new_facts),
                contact.facts.count())


# ── The model's part ──


def extract_facts(text: str, *, seller_name: str) -> list[str]:
    """The facts about the lead in the new messages of *text* (``_for_extraction``)."""
    from pydantic_ai import Agent

    from openoutsend.core.llm import get_llm_model, run_agent_sync

    agent = Agent(
        get_llm_model(),
        system_prompt=_FACT_EXTRACTION_PROMPT + _identity_binding(seller_name),
        output_type=FactList,
        # No temperature: the current Claude models reject one that isn't their default.
        model_settings={"timeout": 60},
    )
    run = run_agent_sync(agent.run(text))
    _log_usage("extract", run)
    return [fact.strip() for fact in run.output.facts if fact.strip()]


def _request_memory_actions(sheet: list[Fact], new_facts: list[str], seller_name: str) -> list[_MemoryAction]:
    """Put *new_facts* and the stored *sheet* to mem0's UPDATE prompt; returns its events.

    The sheet's rows are numbered from 0 for the call, since a model asked to copy
    long ids miscopies them. The answer is read as text and cleaned as mem0 cleans
    it, so a model that wraps its JSON in a code block still parses.
    """
    from pydantic_ai import Agent

    from openoutsend.core.llm import get_llm_model, run_agent_sync

    old_memory = [{"id": str(number), "text": fact.text} for number, fact in enumerate(sheet)]
    prompt = _reconcile_preamble(seller_name) + get_update_memory_messages(old_memory, new_facts, None)
    run = run_agent_sync(Agent(get_llm_model(), model_settings={"timeout": 60}).run(prompt))
    _log_usage("reconcile", run)
    return _ReconcileResponse.model_validate(_parse_memory_response(run.output)).memory


def _reconcile_preamble(seller_name: str) -> str:
    """What our use of mem0's prompt adds to it: who [Me] is, and the ceiling."""
    lines = [
        f"The memory holds at most {MAX_FACTS} facts about one person, the lead. When an "
        f"addition would take it past {MAX_FACTS}, DELETE the least specific facts to make room.",
    ]
    if seller_name:
        lines.append(
            f"In the source conversation, [Me] is {seller_name}. Existing facts that describe "
            f"`{seller_name}` as if they were the lead are contamination — issue a DELETE for them."
        )
    return "Context: " + " ".join(lines) + "\n\n"


def _identity_binding(seller_name: str) -> str:
    """The prompt fragment that binds [Me] to the operator's name.

    The [Me] and [Lead] tags carry no name on their own, so a reply that greets the
    operator by name would otherwise teach that the lead is called that.
    """
    if not seller_name:
        return ""
    return (
        f"\nIdentity binding (read carefully):\n"
        f"- [Me] is named {seller_name}.\n"
        f"- When a [Lead] message mentions `{seller_name}`, that is a reference "
        f"to [Me] — never attribute it as a fact about the lead."
    )


def _parse_memory_response(text: str) -> dict:
    """mem0's answer as a dict, by upstream's two-step fallback."""
    cleaned = remove_code_blocks(text)
    if not cleaned.strip():
        return {"memory": []}
    try:
        return json.loads(cleaned, strict=False)
    except json.JSONDecodeError:
        return json.loads(extract_json(text), strict=False)


def _log_usage(call: str, run) -> None:
    usage = run.usage
    logger.info("facts: %s call used %d input and %d output tokens",
                call, usage.input_tokens or 0, usage.output_tokens or 0)


# ── Helpers ──


def _sheet(contact: Contact) -> list[Fact]:
    return list(contact.facts.order_by("pk"))


def _apply_memory_actions(contact: Contact, actions: list[_MemoryAction], learned_at) -> None:
    """Apply the ADD / UPDATE / DELETE events to *contact*'s sheet, by the numbers the
    call gave its rows. An event naming a row the sheet does not hold is skipped."""
    by_number = {str(number): fact for number, fact in enumerate(_sheet(contact))}
    for action in actions:
        text = (action.text or "").strip()[:500]
        if action.event == "ADD" and text:
            Fact.objects.create(contact=contact, text=text, learned_at=learned_at)
        elif action.event in ("UPDATE", "DELETE") and action.id not in by_number:
            logger.warning("facts: %s skipped, the sheet has no row %r", action.event, action.id)
        elif action.event == "UPDATE" and text:
            fact = by_number[action.id]
            fact.text, fact.learned_at = text, learned_at
            fact.save(update_fields=["text", "learned_at"])
        elif action.event == "DELETE":
            by_number.pop(action.id).delete()


def _for_extraction(turns: list[Message], first_unread: Message) -> str:
    """The timeline as the extraction reads it: what came before the first message the
    sheet has not read as context, then everything from that message on."""
    cut = turns.index(first_unread)
    parts = []
    if cut:
        parts.append(f"{EARLIER}\n{_tagged(turns[:cut])}")
    parts.append(f"{NEW}\n{_tagged(turns[cut:])}")
    return "\n\n".join(parts)


def _tagged(turns: list[Message]) -> str:
    return "\n".join(
        f"{'[Me]' if turn.is_outbound else '[Lead]'} {(turn.body_text or '').strip()}"
        for turn in turns if (turn.body_text or "").strip()
    )


def _seller_name() -> str:
    """The operator's first name, as a reply would greet them, or ``""`` with no operator."""
    from openoutsend.core.operator import get_active_user

    user = get_active_user()
    if user is None:
        return ""
    return (user.first_name or "").strip() or user.username
