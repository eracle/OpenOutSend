# openoutsend/emails/facts.py
"""The facts: what we know about a contact, from their profile and their own messages.

Short, self-contained assertions about the person ("team of 40", "buys leads from a
list broker today", "budget lands next quarter"), one list per contact
(``Contact.facts``), brought up to date **before any email the model writes them**
(``bring_up_to_date``), the first one included. What we said, asked or offered is never
a fact: the timeline holds it, and whoever writes reads the timeline whole
(``core/agents/history.py``). Nor is what we sell or who we sell it to: the two only
guide which facts about the person matter.

**Different inputs, updated facts.** What the list is read from is the product, the
target, the profile and the messages:

- The product, target or profile is not the one last read (``Contact.facts_read_from``,
  a digest, blank when the list was never made): the profile and every message of
  theirs are read, since a new product can make an old message matter.
- Only a message of theirs is new (``Message.facts_read_at``): the new messages are
  read, with the turns before them as context, so a "yes" is read against what it
  answers.
- Neither: no call is made. Nor is one with no profile and no message of theirs.

Two calls to the install's model at most:

1. **Extract** the facts, with one prompt whatever they are read from.
2. **Reconcile** them against the list with mem0's UPDATE prompt
   (``core/vendor/mem0``, the prompt and its JSON helpers without the package): the
   stored facts go in with ids, the model answers with ADD / UPDATE / DELETE / NONE
   events, and they are applied by id. A contradiction leaves only the newer fact. An
   empty list takes the extracted facts as they are.

Both calls bind ``[Me]`` to the operator's name, so "Hi Ercole" in a reply never
becomes a fact about the person who wrote it, and a stored fact that got it wrong is
deleted on the next pass.

A failed call raises and stores nothing, so the email that was about to be written
waits for the next run and the same inputs are read again.
"""
from __future__ import annotations

import hashlib
import json
import logging

from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, Field

from openoutsend.core.agents.prompt import render
from openoutsend.core.vendor.mem0.configs.prompts import get_update_memory_messages
from openoutsend.core.vendor.mem0.memory.utils import extract_json, remove_code_blocks
from openoutsend.emails import contacts
from openoutsend.emails.models import Message

logger = logging.getLogger(__name__)

# Enough to describe a person without turning the prompt into the transcript it
# summarises.
MAX_FACTS = 30
MAX_FACTS_PER_CALL = 15
MAX_FACT_LENGTH = 500

# The input the rules below describe: ``facts.j2``, each section left out when empty.
_INPUT_TEMPLATE = "facts.j2"

_FACT_EXTRACTION_PROMPT = f"""\
You are an information-extraction assistant. Your job is to read the input
and produce a flat list of atomic, self-contained factual statements about
the lead (the one person we are writing to).

The input has some of these sections:
- "What we sell" and "Who we sell to" describe US, not the lead. Use them
  only to judge which facts about the lead matter most. Never turn them into
  a fact, and never conclude from them that the lead needs, wants, uses or
  fits anything.
- "The lead's profile" is what is on record about the lead and their company.
- "Earlier in the conversation" and "New messages" hold messages from both
  sides, tagged [Me] and [Lead]. Extract only from the [Lead] messages under
  "New messages"; everything under "Earlier in the conversation" is context.
  Use [Me] messages solely to disambiguate the lead's replies (e.g. if the
  lead says "yes", use the preceding [Me] message to understand what they
  agreed to). Never extract facts about what [Me] said, offered, or asked.

Rules:
- Each fact must be a complete sentence that stands on its own, under ~25 words.
- Prefer what is specific and distinguishing: this company, this role, this
  market, the tools they use, where they are, what they are building or
  hiring for, stated goals, expressed concerns. A fact true of ten thousand
  people ("works in technology") is not worth a line.
- Prefer lasting facts over fleeting commentary. What the lead thinks of what
  [Me] offered or sent them is always worth a fact, however short the message:
  interest, a refusal, a verdict on it, an objection, a question about price.
- Keep the lead apart from the people and companies they talk about. When the
  lead describes someone else (a customer they want to reach, a contact, a
  colleague), the fact says whose description it is: "The lead wants to reach
  dentists in Ohio", never "The lead is a dentist in Ohio".
- Read an answer against the question it answers. When [Me] asked the lead to
  describe their buyer, the job title, industry, size and place in the answer
  are the buyer's, not the lead's.
- The lead's own name, role and company come from their signature, their
  profile or what they say of themselves, never from a name they mention.
- Do not invent or deduce facts. If the text does not assert it, do not
  include it.
- Nothing about the message itself: its language, its wording, how it is signed.
- Do not duplicate facts. Merge near-duplicates.
- Return between 0 and {MAX_FACTS_PER_CALL} facts, the most useful first. An empty list is
  a fine answer when there is nothing useful to extract.

Output a JSON object matching the schema you have been given.
"""


class FactList(BaseModel):
    """Structured LLM output for fact extraction."""

    facts: list[str] = Field(
        default_factory=list,
        description="Atomic, self-contained factual statements about the lead.",
    )


class _MemoryAction(BaseModel):
    """One entry of mem0's reconciliation answer."""

    id: str
    text: str
    event: str = Field(description='One of "ADD", "UPDATE", "DELETE", "NONE".')
    old_memory: str | None = None


class _ReconcileResponse(BaseModel):
    memory: list[_MemoryAction] = Field(default_factory=list)


# ── The list ──


def facts_about(address: str) -> list[str]:
    """What we know about the contact at *address*, in the order it was learned."""
    contact = contacts.contact_of(address)
    return [fact["text"] for fact in contact.facts] if contact else []


def bring_up_to_date(address: str, *, profile: str = "", product: str = "", target: str = "") -> None:
    """Read what is new about the person at *address* into the facts about them.

    Called before any email to them is written by the model. *profile* is what is known
    about them beside their messages; *product* and *target* are what we sell and to
    whom. No call is made when all of it was read before.
    """
    if not contacts.normalize(address):
        return
    contact = contacts.contact_of(address)
    turns = contacts.timeline(address)
    theirs = [turn for turn in turns if not turn.is_outbound]
    if not profile.strip() and not theirs:
        return

    read_from = _digest(profile, product, target)
    unread = [turn for turn in theirs if turn.facts_read_at is None]
    if contact is None or contact.facts_read_from != read_from:
        to_read = extraction_input(profile=profile, product=product, target=target,
                                   turns=turns if theirs else [])
        learned_at = timezone.now()
    elif unread:
        to_read = extraction_input(product=product, target=target, turns=turns, first_new=unread[0])
        learned_at = unread[-1].sent_at or timezone.now()
    else:
        return

    seller_name = _seller_name()
    new_facts = extract_facts(to_read, seller_name=seller_name)
    known = contact.facts if contact else []
    facts = _joined(known, new_facts, learned_at.isoformat(), seller_name)
    with transaction.atomic():
        contact = contacts.ensure_contact(address)
        contact.facts, contact.facts_read_from = facts, read_from
        contact.save(update_fields=["facts", "facts_read_from"])
        Message.objects.filter(pk__in=[turn.pk for turn in unread]).update(facts_read_at=timezone.now())
    logger.info("facts about %s: %d extracted, %d on the list", contact.address, len(new_facts), len(facts))


# ── What the facts are read from ──


def extraction_input(*, profile: str = "", product: str = "", target: str = "",
                     turns: list[Message] = (), first_new: Message | None = None) -> str:
    """What an extraction reads: *turns* before *first_new* are context, and every one
    is new when it is left out."""
    cut = turns.index(first_new) if first_new else 0
    return render(
        _INPUT_TEMPLATE,
        profile=profile.strip(), product=product.strip(), target=target.strip(),
        earlier=_tagged(turns[:cut]), new=_tagged(turns[cut:]),
    ).strip()


def _digest(profile: str, product: str, target: str) -> str:
    """The product, target and profile as the extraction reads them, in 64 characters.
    Messages stay out of it: each email would change it, and they keep their own mark."""
    return hashlib.sha256(
        extraction_input(profile=profile, product=product, target=target).encode()).hexdigest()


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


# ── The model's part ──


def extract_facts(text: str, *, seller_name: str) -> list[str]:
    """The facts about the lead in *text* (``extraction_input``)."""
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
    return [fact.strip() for fact in run.output.facts if fact.strip()][:MAX_FACTS_PER_CALL]


def _request_memory_actions(known: list[dict], new_facts: list[str], seller_name: str) -> list[_MemoryAction]:
    """Put *new_facts* and the *known* ones to mem0's UPDATE prompt; returns its events.

    The known facts are numbered from 0 for the call. The answer is read as text and
    cleaned as mem0 cleans it, so a model that wraps its JSON in a code block still
    parses.
    """
    from pydantic_ai import Agent

    from openoutsend.core.llm import get_llm_model, run_agent_sync

    old_memory = [{"id": str(number), "text": fact["text"]} for number, fact in enumerate(known)]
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


# ── Joining what was extracted to what was known ──


def _joined(known: list[dict], new_facts: list[str], learned_at: str, seller_name: str) -> list[dict]:
    """*known* with *new_facts* reconciled into it. Nothing new, or nothing known to
    reconcile with, takes no call."""
    if not new_facts:
        return known
    if not known:
        return [_fact(text, learned_at) for text in new_facts]
    return _applied(known, _request_memory_actions(known, new_facts, seller_name), learned_at)


def _applied(known: list[dict], actions: list[_MemoryAction], learned_at: str) -> list[dict]:
    """*known* after the ADD / UPDATE / DELETE events, by the numbers the call gave its
    facts. An event naming a fact the list does not hold is skipped."""
    by_number = {str(number): fact for number, fact in enumerate(known)}
    added = []
    for action in actions:
        text = (action.text or "").strip()
        if action.event == "ADD" and text:
            added.append(_fact(text, learned_at))
        elif action.event in ("UPDATE", "DELETE") and action.id not in by_number:
            logger.warning("facts: %s skipped, the list has no fact %r", action.event, action.id)
        elif action.event == "UPDATE" and text:
            by_number[action.id] = _fact(text, learned_at)
        elif action.event == "DELETE":
            del by_number[action.id]
    return [*by_number.values(), *added]


def _fact(text: str, learned_at: str) -> dict:
    return {"text": text[:MAX_FACT_LENGTH], "learned_at": learned_at}
