# Prompt Context Reference

This describes what the outreach agent is given. Every call has three parts: the **frame**, `core/templates/prompts/frame.j2`, as the system prompt, rendered by **`core/agents/prompt.py`** (`frame_for`); then the **history** with the person as the call's message history; and last the **user message**, the prompt for this email (a step: `core/agents/outreach.py`, `write_email`; a turn of any machine: `machines/handlers.py`, `ModelTurn.ask`).

There is **no Voyager profile dict**: the browser/scraping channel was removed. Lead context comes from the licensed Lead Finder payload that was stored at discovery, not from a live fetch.

## What the frame receives

**From the library, for anybody it writes to**, read off the store by their address and the product in force (`library_variables`):

- **Seller identity**: `self_name`, the operator's name (`core/operator.py:seller_full_name()`), used to keep the LLM from misattributing greetings in a reply.
- **`facts`**: what we know about them, from their profile and their own messages (`emails/facts.py`), brought up to date before the call. While there are none, the frame shows **`profile`** in their place: the text the machine knows about the person (`Person.profile`, `machines/person.py`), which the facts are extracted from. A deal's is the lead's stored `profile_text` (headline, company description, title, seniority, industry, location).
- **`today`**, the date the email is written.
- **`days_since_our_last_email`** and **`unanswered_in_a_row`**: how long ago we last wrote, and how many of our emails in a row they have not answered. Left out for someone we never wrote to.

**From the machine, for the person** (`Person.variables`, read at each render and never stored). The same names fill every file of the folder: its steps, its replies and its frame. One that shares a name with the library's (`facts`, `today`) gives way to it in the frame. A deal's are what a step file receives (below), among them:

- **Campaign context**: `product_docs`, `campaign_target` and `booking_link`, from the install's config (`OUTSEND_PRODUCT_DOCS`, `OUTSEND_CAMPAIGN_TARGET`, `OUTSEND_BOOKING_LINK`).

The product, target and booking link sections are left out when empty, so a machine that declares none gets a frame without them. A folder with a block of its own to add holds a `frame.j2` that extends the library's and fills `{% block machine %}`, which sits under the facts:

```jinja
{% extends "outsend/frame.j2" %}
{% block machine %}

## Their Request
They asked for {{ what_they_asked_for }}.
{% endblock %}
```

The frame carries the rules every message shares: the Mom Test strategy (discovery by default, one question per message, never volunteer the product, a call offered with the booking link next to the question), what the writer can do and must never claim, and how a message reads. The model is asked for a short message as it would write on LinkedIn, 1-3 sentences, which is sent as the email's body; asked for an email it writes a business letter. What one message is for comes with its own prompt.

## What a step file receives

A step file (`core/sequences.py`) is rendered before the model reads it, with the fields `emails/steps/send.step_fields` builds: the lead's fields, every other key the piped line carried for this sequence (`Deal.fields`, any JSON value: a link, a list of leads), the campaign context above, and `prompt_line`, the drawn move's text. The folder's `reply.j2` gets the same. A `{{ field }}` the deal does not carry is an error for that deal, never an empty string.

## The history

`core/agents/history.py:history(lead, now)`: every turn in every thread of every deal the lead is in, oldest first and verbatim, as Pydantic AI messages. Each of our sends is a turn of the model's own, the email as sent; each of theirs is their words; a `[no reply for N business days]` line follows each of our sends that went unanswered. The prompts our emails were written from are never in it. Empty on a first touch, so an opener is written from its prompt alone.

## Output

A step returns an `Email{subject?, message}` (`core/agents/outreach.py`): `subject` is required on an opener whose file has no `Subject:` line, and unused otherwise. The turn that answers a reply returns a `DealTurn{to, message?, stop?, outcome?}` (`leads/conversing.py`): `message` when it answers and the deal stays where it is, `stop` when they asked to be left alone, `outcome` when it ends the deal. Neither says when to speak next: nothing is scheduled by the model.
