![OpenOutSend Logo](docs/logo.png)

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://www.apache.org/licenses/LICENSE-2.0)

# OpenOutSend

The **sending half** of OpenOutreach. [OpenOutFind](https://github.com/eracle/OpenOutFind) finds and
qualifies B2B leads and prints them; this is what sends them. Want both in one install, with one
wizard and one command? That is [OpenOutreach](https://github.com/eracle/OpenOutreach), which requires
both packages and hosts them in one process — this repo stays a program of its own underneath it. Want the leads without running anything? Ask for
ten at [openoutreach.app](https://openoutreach.app/?utm_source=github&utm_medium=readme&utm_campaign=openoutsend),
free.

The boundary between the two halves is a pipe, and nothing else crosses it:

```bash
outfind find 50 --json | outsend
```

`find` writes qualified leads as JSON Lines on stdout. `outsend` reads them, stores them in its own
database, and exits — it transmits nothing at that moment. Delivery, pacing and whatever step
structure it grows are its own business, on its own clock.

The pipe is **one-way by design**. Every consumer sees the same bytes, so a file dropped into Instantly
or Smartlead gets exactly what this receiver gets, and "our own sender has no privileged path" is held
by construction rather than by discipline.

## Legal notice

Every message this sends ends with one added line, `Sent with OpenOutreach`, appended after your
signature and any opt-out line (`openoutsend/emails/sender.py`). **It is always on — there is no setting to
remove it.** It carries no link, no pixel, and no per-install identifier; nothing reports back whether a
send happened or whether the line survived. This is how the project sustains itself with no
subscription fee, no promo campaign, and no markup on anything you buy through it.

Everything else about a send — the address you write from, what you write, and your compliance with
anti-spam law (CAN-SPAM, GDPR/ePrivacy, CASL, and others) — is yours: this tool provides the mechanism,
not legal cover.

## Status: it runs end to end — install, pipe, connect a box, send

**`outsend` is a command and the store is its own.** Install it, pipe leads in, and they land as rows;
a second, separate invocation is what mails them:

```bash
uv tool install openoutsend             # or pip install -e . from a checkout
outsend check                           # confirm the environment can send from a box
outfind find 50 --json | outsend        # store
outsend send                            # one pass: read, answer, send the steps that are due
outsend send 5                          # or: keep going until 5 are open
outsend send all                        # or: until nobody is left to email
```

The two invocations are separate on purpose: a pipe's right-hand side must not block on the network
while a producer is still writing, and the cadences differ — leads arrive when `find` runs, mail moves
on the mailbox's clock. So the cron line is two entries, not one command doing both.

It reads JSON Lines on stdin, upserts on `lead_id` within the sequence (cold, unless `--sequence`
names another; see *Sequences* below), checks every address against the
suppression list at the door, skips and counts a malformed line (a `timezone` that is not an IANA name
`zoneinfo` can load is one), prints the counts to **stderr**,
and exits 0 when every line became a row. Its database is
`~/.openoutsend/data/db.sqlite3` (`OUTSEND_HOME` / `OUTSEND_DB` override it, and
`OUTSEND_DATABASE_URL` puts it in Postgres) and it migrates itself on first run, so a fresh install
is an ingest that works rather than a traceback.

**`outsend send` is one pass**: it reads the mail, answers every lead with a reply waiting
(in an install that answers replies), sends every later step whose day has come, opens as many first
emails as the guards allow *right now*, and exits. Reading first is what makes the rest honest — an opt-out that arrived overnight suppresses the
person before anything is written to them. That is the form a timer wants, and it is what the cron
line fires.

**`outsend send 5` is a goal, and it waits.** Five means five new conversations, and the run keeps
passing until they are open — sleeping out the spacing clock between sends, the daily ceiling, and the
sending window, including overnight and across a weekend if that is what the guards say. Nothing
polls: the planner is asked *when* it could next open one (`planner.next_first_email_at`) and the
run sleeps until then, so the external cycler that used to check whether now was a good time has
nothing left to do. The wait is spent working — every five minutes it wakes for a full pass, so
replies are still answered on a mailbox's cadence while the openers are on hold. Only openers count
toward the goal; a busy inbox cannot satisfy it. It stops short, and says so, when the lead pool is
drained (waiting cannot refill it — ingest is a separate invocation), when no mailbox is connected, or
when two passes in a row fail a send and open nothing, which is a receiver's answer rather than a
clock. Ctrl-C hands back the conversations already opened.

**`outsend send all` makes the pool itself the goal** — everybody who has an address gets one, and the
run ends when nobody is left. It is the same run with one verdict inverted: the drained pool that
*fails* `send 5` at three of five is exactly what `all` asked for, so it exits 0 saying how many went.
Prefer it to typing a count you had to look up, since that number is stale by the time you type it.
The other endings stay failures — no mailbox, and a receiver refusing twice in a row.

**`outsend send --agent-draft` opts the opener and every later sequence step out of `AI_MODEL`**, for a
caller that is itself an LLM (Claude Code driving the CLI) and would otherwise pay for a second,
redundant model call to write what it could write itself. The pass stops at the deal whose opener or
next step has been due longest and exits non-zero with `error: draft_pending: <message>`
(`{"error": {"type": "draft_pending", ...}}` under `--json`), carrying the deal's own
`profile_text`/`company`/`title`, the step's file name as `step`, its rendered step file as `prompt` —
what `AI_MODEL` would have been asked — and, for a later step, the thread's `subject`. Write what the
prompt asks, then re-run with the answer:

```bash
outsend send --agent-draft --subject "Quick one" --body "Saw you're hiring for platform roles..."
outsend send --agent-draft --body "One more thought on the list..."   # a later step: the thread's subject
```

This resumes the same deal — no id to track, since at most one is ever pending — and sends it the
moment a mailbox is free (an answer already given is kept, not thrown away, if the spacing clock or the
sending window is holding every box right now). No count yet — it is one pass at a time, like a bare
`outsend send`. A deal stopped or suppressed while its draft waited is dropped, not written to.
Don't pass `--agent-draft` unless you intend to answer every `draft_pending` it raises; without it,
`AI_MODEL` writes every opener and step as before.

**Replies come first**, in an install that answers replies (`OUTSEND_CONVERSATIONS=on`). A lead
who wrote back, in whatever state their deal rests, is handed over before any step,
with `step: "reply"`, the line they were piped with as `fields`, and everything that passed with
them followed by how to answer it as `prompt`. Answer with `--body` alone: it goes in their thread
at once, whatever the send clocks say, and is logged as a turn decided by `agent`. Ending the deal
is not an answer `--agent-draft` takes: `agfsm fire deal-<sequence>:<id> --answer not_interested`
ends one deal, and `--answer unsubscribed` honours a request to be left alone.

**`--agent-draft` also drops the model out of
`outsend check`'s requirements for that run** — `OUTSEND_AI_MODEL`/`OUTSEND_LLM_API_KEY` are never
checked or pinged, since a key that will never be spent is not a reason to stop.

**A reply is placed by the ids it names, and with none the store holds, by who sent it**: it joins the
thread of the newest email this box sent them. A provider that replaces the Message-ID of a send and a
mail client that drops `References` no longer lose a reply.

**`outsend file --message ID --lead ID` places a reply nothing could**: an answer to mail this install
did not send, from an address it never wrote to, is read as `unrelated`. Whoever sent that mail knows
whose answer it is, and filing puts it, with its own thread, into that lead's newest conversation,
where it is answered. Only `unrelated` mail is filed, and only into a lead that has a thread. It sends
nothing.

So `find N emails --json | outsend && outsend send N` needs no cron entry at all: the second command
returns when the conversations are open, whether that takes four minutes or spans a weekend. A timer
firing a bare `outsend send` remains the other way to run it, and the two do not conflict — the pass is
the same either way, and nothing here is state a lost process would strand.

**Every email is written from the whole history with that person.** Each person the store exchanges
mail with about a product is a contact, and its timeline is every email to or from them about it, on
any box, in any thread, of any sequence or machine: what someone said to one is read by whoever writes
to them from another. An install that sells one thing has one product and names none. One that writes
for several gives each its `OUTSEND_PRODUCT_KEY`, and two products writing to the same address share no
email, no fact and no answer owed, only the suppression list: a stop said to one holds for all.
Each contact also has a list of facts, short statements about them taken from their profile and
their own messages ("team of 40", "budget lands next quarter"). Before the model writes to someone,
the first email included, the list is brought up to date if their profile, what you sell, who you
sell it to or what they wrote has changed since it was last read: one call extracts the facts, and a
second reconciles them with any already there, so a contradiction leaves only the newer fact.
The model is handed the history as the
conversation itself (Pydantic AI's `message_history`): every email sent as its own turn, every reply
and how long each silence lasted as theirs, verbatim, and then the prompt for the email at hand. The
prompts earlier emails were written from are kept in the mail log and never shown again, so an old
step's instructions never sit beside the current one's. The first email's prompt is a file, `openoutsend/sequences/cold/0-opener.prompt.j2`;
a copy of the `cold/` folder at `~/.openoutsend/sequences/cold/` replaces it whole.

**A sequence is a machine, and a deal's state is where it is in it.** Each step is two states: the
deal waits for the step's day (`awaiting_E<k>`), then for a box the guards say is free
(`sending_E<k>`). How a deal ended is its state too, one final state per way to end: `sent` after the
last step, `missed` when every step was past on arrival, `stopped` by a piped `stop`, `unsubscribed`
and `undeliverable` by the suppression list, from any state, before anything else is tried. `agfsm
--machine openoutsend.leads.lifecycle:cold show` prints the built-in sequence's graph, and any folder
under `~/.openoutsend/sequences/` by its name. A deal that ended before 3.0 rests in `completed`, with
why in its `outcome` column, and is left there.

**Answering replies is something an install turns on**, with `OUTSEND_CONVERSATIONS=on`. Without it
a sequence is a broadcast: a reply is stored and read by a person, and no model writes to anyone
unattended.

**A reply is answered in whatever state the deal rests.** The pass that reads it takes one turn: the
model reads everything that passed with the lead and answers, and the deal stays where it is; or it
moves the deal to the ending whose description fits what they wrote (`not_interested`,
`has_solution`, …). `unsubscribed` is for a request to be left alone, and puts the address on the
suppression list. An answer is a move, so the step that follows falls due its days after the
answer. After the last send the deal rests in `closing`, where a reply is still answered, and **five
working days of silence close it** as `unresponsive`, counted from the last move and never while a
message waits for an answer. Nothing nudges between steps: a second touch is a second step file.

**The conversation is with the person, not inside a thread.** A lead in two sequences is answered by
one deal, the first that wrote to them, until it ends or is deleted, and then by the other: whichever
email they press Reply on, or if they write a new one. When the last thing they wrote needs a reply, the
model reads everything that passed and one reply answers it all, in the thread of that message. It
needs one until we reply or a turn finds it needs none, and a step or an email about something else is
no reply. If they write again while the reply is being written, it is dropped and written again from
everything. An answer by hand (`machines.channel.answer`) covers everything they wrote before it too,
and is refused if they have written again since.

**Nobody owed an answer is sent anything else.** A lead with a message of theirs unanswered, in any
sequence, gets no step until they have their answer: the model's, or a person's in an install that
answers none. A step sent as written (`.txt.j2`) is skipped for a lead who has written in the
deal's thread, since the script was written for someone silent; a step written from a prompt still
goes, because the model reads the conversation.

**Asking to stop is honoured on any step.** Every email carries a `List-Unsubscribe` header, and the
footer of one sent as written names the way out. An email the model wrote has no such line, since it
reads as one person writing to another, unless nothing reads the replies (a resend install with no
`OUTSEND_REPLY_TO`). Some laws ask for a visible opt-out in commercial email: where yours does, put
one in your signature. A reply whose
own text carries the word `stop` suppresses the address when the mail pass reads it, and so does
mail to the unsubscribe alias. Any other wording, and an insult, is read by the model in the turn
that answers the reply.

Working days are Monday–Friday, and first emails wait for them too;
`OUTSEND_ENFORCE_WEEKEND_PAUSE=off` makes every day one, so the install sends at weekends and counts
every wait in calendar days (`OUTSEND_ENFORCE_WORK_HOURS=off` drops the 08:00–20:00 line on its
own). **Every step is cold volume**: they share one daily cap, one spacing clock and one sending
window. **The window and the working days are the lead's**: a line carrying `timezone`
(`America/Chicago`) is sent 08:00–20:00 there and its waits skip that lead's weekend; a line without
one reads the operator's clock. Turning a country into a zone is the producer's job. An answer in a
conversation obeys none of the three, because answering someone who wrote to you is not cold volume
and holding the answer until Monday is worse than sending it at 21:00.

### Sequences

Cold outreach is one sequence, built in. Any other is a folder of step files, one per email, kept
wherever its owner keeps it and named on the command line:

```
after-a-demo/
  0-thanks_and_one_question-1d.prompt.j2
  1-what_they_asked_about-3d.prompt.j2
  2-last_note-5d.prompt.j2
```

```bash
some-export --json | outsend --sequence after-a-demo    # enrol or update, exit
outsend send                                            # mail what is due, in every sequence
outsend send --sequence after-a-demo                    # or in this one alone
```

- **The filename is the schedule**: `<number>-<name>[-<days>d].<kind>.j2`, the name in lowercase
  letters, digits and underscores. Step `0` goes its days after the lead's `start_at` (the ingest time
  when the line has none); every later step goes its days after the previous step, in working days
  (every day with the weekend pause off), on the same thread and box. A bad name, a duplicate or missing
  number, a later step with no days or a Jinja syntax error fails the command that named the folder,
  and so does a file named as before 2.0 (`E1-3d-nudge.prompt.j2`), with the name to give it.
- **Each step opens with a comment**, `{# … #}`, that says where the lead is when it is due. It is
  required, and never sent or shown to the model.
- **The kind says whether a model writes it.** A `.prompt.j2` is instructions: the model reads it with
  the whole history and writes the email. A `.txt.j2` is the email's own text, sent as written with no
  model call — for a step with nothing about the reader to write from. After its comment, any step may
  start with `Subject: …` and a blank line: the subject it goes under when it opens the thread, unused
  otherwise. A first step sent as written needs one; a prompt without one has the model write it.
  One sequence can mix both, and `--agent-draft` never hands back an email step, because it is written.
- **The body is rendered by Jinja** with every key of the piped line that is not a lead column:
  `{{ first_name }}`, `{{ booking_url }}`, whatever the export carries. A field the line lacks is an
  error for that lead, never a blank.
- **One deal per lead per sequence.** The same `lead_id` piped into cold and into an event sequence is
  two deals. Re-piping into the same sequence is a correction, latest wins key by key, and a line with
  `"stop": true` ends the deal where it stands, as `stopped`.
- **A pass sends every sequence**, cold among them, in one queue, longest due first, because they all
  spend the same boxes' cap, spacing and window, and **at most one message per address**. `--sequence
  F` narrows a pass to `F`, its replies included: whoever an open deal of another sequence answers
  waits for a pass that names that one, or none, on the config that says whether it is answered,
  even if they wrote under an email of `F`. Reading the mail is never narrowed.
- **A folder can say how its replies are answered**, in one more file, `reply[-<days>d].j2`: the
  prompt the model answers replies from, in any state, rendered like a step, and the working days of
  silence that close the deal after its last step. Without it the built-in prompt, which says when a
  deal ends, and five days. It is read only by an install that answers replies
  (`OUTSEND_CONVERSATIONS=on`).
- **A folder can share text and add to the system prompt.** A `_<name>.j2` is a partial any other file
  takes in with `{% include %}`. A `frame.j2` that starts with `{% extends "outsend/frame.j2" %}` fills
  the frame's `{% block machine %}` with what the model should know beside the facts.
- **A step removed or renumbered while deals rest on it** leaves them in a state the folder no longer
  has. The pass names each such deal and stops, rather than guess where it belongs.
- **Every send records** its sequence, its step, the step file's path, the prompt as rendered and,
  when one was drawn, the prompt line's id.

[`examples/sequences/after-a-demo/`](examples/sequences/after-a-demo/) is a whole sequence to copy:
three emails after a product demo, with a piped date, `{{ field }}` and the `stop` field, and the
four commands that run it.
[`examples/sequences/buying-a-business/`](examples/sequences/buying-a-business/) is one for a buyer
rather than a seller: three emails to a company's owner, with a `frame.j2` that keeps price and guesses
out of every one, a `reply-20d.j2`, and the product and target texts that find the owners.

### Sending through Resend

`OUTSEND_TRANSPORT` picks one of two setups, and an install never mixes them:

| | `mailbox` (default) | `resend` |
| --- | --- | --- |
| Sends through | your box's SMTP | Resend's API |
| Connected by | `OUTSEND_MAILBOX_ADDRESS` + app password | `OUTSEND_MAILBOX_ADDRESS` + `OUTSEND_RESEND_API_KEY`, on a domain verified in Resend |
| Replies | read over IMAP and answered | with `OUTSEND_REPLY_TO`, polled from Resend Inbound and answered; without it, not read — they go wherever the domain forwards them |
| Bounces, complaints | read from the inbox | polled from Resend's email list every pass |
| Opt-out | a `mailto:` header, and *Reply "stop"* in the footer of an email sent as written | the line's `unsubscribe_url`, in a one-click `List-Unsubscribe` and in the footer of an email sent as written (of every email without `OUTSEND_REPLY_TO`) |
| Daily cap | 100; with `OUTSEND_ENFORCE_WARM_CAPACITY=on`, measured from the Sent folder, ramping from 5 | declared: `OUTSEND_DAILY_CAP`, 50 by default |

Spacing and the sending window apply to both.

- **The key must be full-access.** A sending-only key can post an email and read nothing back, so a
  resend install would never learn of a bounce. `outsend check` asks Resend for the domain list, which
  only a full-access key can read, and refuses the other kind by name.
- **Every line needs an `unsubscribe_url`.** With no mailbox to read, a link that takes a one-click
  POST is the only opt-out there is, so ingest skips a line without one (unless it says `"stop":
  true`). The link's owner records the opt-out, and its next export sends that line with `"stop":
  true`.
- **Replies need a domain Resend receives on.** Point a subdomain's MX at Resend Inbound and set
  `OUTSEND_REPLY_TO` to an address on it: every send carries it as `Reply-To`, and every pass stores
  what Resend received on that domain, whole, before classifying it like mail read over IMAP. Nobody
  reads that domain but the install, so everything that lands there is kept.
- **Threading rides on `References`.** Resend replaces the Message-ID it is given, so the opener names
  its own minted id in `References`, and every later step carries the chain that starts with it.
- **A bounce or a complaint suppresses the address**, as one read from an inbox would. A complaint ends
  the deal as `unsubscribed`. The poll looks back a week; Resend only reports each email's latest event.
- **One store is one setup.** A store whose box was connected the other way stops the run; point
  `OUTSEND_HOME` at a second store to run both.

**`outsend check` verifies what a run needs** — what this install sells and to whom, the name that
signs the mail, and a mailbox to send it from — and it runs implicitly on every send, so a setup step
is never something a timer discovers. **It comes from the environment and nothing is asked**, on a
terminal as much as headless: this is the right-hand side of a pipe, where a question has nobody to
answer it. Whatever is missing is one error naming every variable that would have satisfied it. The
mailbox is connected only once its credentials pass an SMTP login, because the provider has no health
API and that login is the only gate there is.

**Releases are every green push to `main`** (`.github/workflows/deploy.yml`): tests, then a build and a
PyPI upload over trusted publishing, with the version derived from the commit count rather than
committed — the finder's rule, for the reason it went there, since a release nobody has to remember
cannot drift. No token is stored anywhere; the publisher is registered against the workflow filename
and the `pypi` environment, so neither may be renamed.

The package is on PyPI as **`openoutsend`** — `uv tool install openoutsend`, or
`uvx --from openoutsend outsend check` to try it without installing anything. `openoutreach` pins it
exactly and installs it for you.

### 🤖 Use it from Claude Code

This repo ships a **Claude Code plugin**, so you can send without leaving your agent session:

```
/plugin marketplace add eracle/OpenOutSend
/plugin install openoutsend@openoutsend
```

The skill (`skills/send-mail/SKILL.md`) teaches Claude when `send` is safe to run and when it isn't
(never unasked — it puts mail in strangers' inboxes), how `--agent-draft` lets it write the openers
and steps itself instead of spending a second LLM key, and how to read the narration on stderr. Prefer skills to
plugins? Copy `skills/send-mail/` into `~/.claude/skills/` instead.

## Tests

```bash
pytest
```

pytest-django against a throwaway state dir (`conftest.py` redirects `OUTSEND_HOME` before Django
loads, so a test run never touches `~/.openoutsend`). Nothing is skipped or ignored: the files that
came across with the transport now assert against this side's own models.

## Layout

| Path | What it is |
| --- | --- |
| `openoutsend/leads/` | app `outsend_leads` — what comes through the pipe: the models, ingest, suppression |
| `openoutsend/emails/` | app `outsend_emails` — the transport: SMTP, IMAP sync, the mail pass, threads, delivery policy, warmth; and the contacts, with the facts about each |
| `openoutsend/core/` | app `outsend_core` — the outreach agent, its templates, the sending window, and the stored site configuration |
| `openoutsend/docs/` | how the agent and its templating work |
| `openoutsend/sequences/` | the built-in cold sequence, one prompt file per step |
| `openoutsend/leads/lifecycle.py` | the deal machine ([AgenticFSM](https://github.com/eracle/AgenticFSM)): a sequence folder read as a machine, one per folder, with a wait and a send per step, then a closing wait when the install answers replies, which it does in every state; the state and a log of each move live in the library's `agentic_fsm_*` tables under `deal-<sequence>`. `agfsm --machine openoutsend.leads.lifecycle:cold show` prints one |
| `openoutsend/leads/conversing.py` | a deal's reply turn: what the model may return, and what a turn records |
| `openoutsend/machines/` | what any AgenticFSM machine whose entities have an address, a deal or not, needs to write to them. A `Folder` of email files gives the machine a state per file: the email goes on its day, as written or written by the model from the file, and the entity moves to the next state. The edges are code, each taken because its state's email was sent, because a function says so, or because the model chose it on a reply (`ON_REPLY`). A `Person` subclass says who an entity is: the address, the clock, what is known about them and what the files may name. A `Wait` says "not now" for a time counted from the entity's newest move in the library's log, then moves it on. `MailMachine(reply=Reply())` answers whoever writes, in every state, ahead of the state's own handler, from the folder's `reply.j2` or the state's `<state>.reply.j2`: the model answers in the thread and the entity stays (a logged move from the state to itself), or takes one of the state's `ON_REPLY` edges, among them the state that suppresses the address in every machine and the one where a person answers. **One entity answers a person, whatever thread they write in**: the first to email them, or the one a host names (`MailMachine.take_over`), until it reaches a final state. **Nobody owed an answer gets anything else**: an email's state waits, and the machine refuses any send but the answer. `MailMachine` keeps each thread against the machine and entity that opened it, where that entity's next email goes. `openoutsend.setup()` starts Django for a program that calls any of this in its own process. The docstring of `machines/__init__.py` has an example |
| `openoutsend/planner.py` | the send guards: which box may carry a due send, and when the next can go |
| `openoutsend/settings.py` | this repo's own Django settings — one host of the apps, not the only one |
| `openoutsend/defaults.py` | what any host takes from it: `APPS`, `state_dir()`, `database()` |
| `openoutsend/send_pass.py` | one pass — read, run out the waits, answer, send — and the line saying what held it |
| `openoutsend/send_job.py` | `send N` — passes until the goal is open, waiting out the send clocks |
| `openoutsend/first_run.py` | what `check` verifies — the message fields, the model, the operator, the mailbox |
| `openoutsend/core/config.py` | `SiteConfig`, what a run sends with: handed to `setup` or `configured`, else read from `OUTSEND_*` on every call |
| `openoutsend/__main__.py` | the `outsend` console script |

This repo carries no `roadmap/` of its own — open work for it lives in the `openoutreach-docs` repo,
under [`roadmap/OpenOutSend/`](https://github.com/eracle/openoutreach-docs/tree/main/roadmap/OpenOutSend).

The app labels are namespaced `outsend_*` because these apps are hosted twice: by this
repo's `settings.py`, and by OpenOutreach, which installs them in one registry beside
OpenOutFind's — whose own engine app is also called `core`, and two apps cannot share a
label. So write cross-app model references label-first (`"outsend_emails.Mailbox"`), and
never write a table name as a literal — ask the model (`Mailbox._meta.db_table`).

## Configuration

**Two ways in, one object.** What a run sends with is one frozen `SiteConfig`
(`openoutsend/core/config.py`):

- **From the environment.** The `outsend` CLI, a timer, `outfind find --json | outsend` and
  OpenOutreach's wizard set the `OUTSEND_*` variables below. With no config handed in, that is
  what every read sees.
- **Passed in.** A program that imports OpenOutSend builds the object (or a dict of its
  fields) and hands it to `setup`, and every call in the process runs on it. Nothing is read
  from or written to `os.environ`. A block that must run on another config, such as a second
  campaign's, runs inside `openoutsend.configured(...)`:

  ```python
  import openoutsend
  from openoutsend.core.config import SiteConfig
  from openoutsend.send_pass import run_send_pass

  mine = SiteConfig(ai_model="anthropic:claude-haiku-5-5", llm_api_key=key,
                    product_docs=docs, campaign_target=target, encryption_key=fernet_key)
  openoutsend.setup(config=mine)
  run_send_pass(boxes=my_boxes)                 # on `mine`

  with openoutsend.configured(client_config):   # on the client's, for this block only
      run_send_pass(boxes=client_boxes)
  ```

  The object checks itself when it is built: an unknown transport, a negative cap, a reply
  address with no `@` or a misspelled field raise right there, before any mail moves.

A field's variable is `OUTSEND_` and its name in capitals. The box credentials and the operator
are not fields: a box is connected once and kept in the store, the operator is a row.

| | |
| --- | --- |
| `OUTSEND_OPERATOR_COUNTRY` | ISO 3166 alpha-2; resolves the operator's clock — the sending window for a lead with no `timezone` |
| `OUTSEND_OPERATOR_TIMEZONE` | an IANA zone (`Atlantic/Canary`) that overrides the country's first zone; a name the tz database doesn't know stops the run |
| `OUTSEND_AI_MODEL` | a pydantic-ai `provider:model` id, e.g. `anthropic:claude-haiku-5-5` |
| `OUTSEND_LLM_API_KEY` / `OUTSEND_LLM_API_BASE` | credentials for it; pinged once per run before any mail moves |
| `OUTSEND_PRODUCT_KEY` | which product this run writes about, `default` when unset; contacts are kept per product, so it never changes once mail has gone out, while the description may |
| `OUTSEND_PRODUCT_DOCS` / `OUTSEND_CAMPAIGN_TARGET` / `OUTSEND_BOOKING_LINK` | what a message is written from; the first two are required |
| `OUTSEND_OPERATOR_NAME` / `OUTSEND_OPERATOR_EMAIL` | who signs the mail, and the address every send is blind-copied to (blank for none) |
| `OUTSEND_MAILBOX_ADDRESS` / `OUTSEND_MAILBOX_PASSWORD` | the box to send from, and its **app password** — a Google box rejects the login password |
| `OUTSEND_SMTP_HOST` / `OUTSEND_SMTP_PORT` / `OUTSEND_IMAP_HOST` / `OUTSEND_IMAP_PORT` | only for a box that is not on Google Workspace; those four default to Gmail's and are never prompted for |
| `OUTSEND_SIGNATURE` | the sign-off under every email, as many lines as you like (`$'Ada\nlinkedin.com/in/ada'`); it signs every send of the run, whichever box it leaves from. Unset or blank, each box signs with the one it was connected with. A program hands it in as `SiteConfig(signature=...)`, where `""` sends unsigned |
| `OUTSEND_TRANSPORT` | `mailbox` (the default) or `resend` — see *Sending through Resend* |
| `OUTSEND_RESEND_API_KEY` | a resend install's **full-access** key, in place of `OUTSEND_MAILBOX_PASSWORD` |
| `OUTSEND_DAILY_CAP` | a resend install's first contacts in any 24 hours; 50 by default |
| `OUTSEND_ENFORCE_WARM_CAPACITY` | `on` holds a mailbox to the warmup ramp: 5 first contacts a day, then ×1.25 a day above what its Sent folder shows it carried; off by default, and a mailbox may then make 100 a day |
| `OUTSEND_REPLY_TO` | a resend install's reply address, on a domain whose MX is Resend Inbound; unset, replies are not read |
| `OUTSEND_CONVERSATIONS` | `on` has the model answer whoever writes back, in whatever state their deal rests, and keeps a deal open for a quiet period after its last step; off by default, and a sequence then ends with its last step and a reply waits for a person |
| `OUTSEND_HOME` / `OUTSEND_DB` | where the store lives |
| `OUTSEND_DATABASE_URL` | `postgres://user:pass@host:5432/name` puts the store in Postgres instead of the SQLite file; install `openoutsend[postgres]` |
| `OUTSEND_ENCRYPTION_KEY` | the Fernet key a box's password or API key is stored encrypted with (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`); unset, it is `encryption.key` in `OUTSEND_HOME`, made on first use. Set it wherever the state dir does not outlive the process; a lost key means entering each box's password again |

**These are read on every run, and none of them is remembered.** Remembering what
somebody typed is a convenience for somebody who types; this program is an agent's, and
an agent supplies its environment every time. So `outsend check` — which `outsend send`
runs implicitly before any mail moves — verifies them and stops with one error naming
every variable that is missing. Two are verified against the provider rather than merely
read: the mailbox by its SMTP login, the model by one ping, neither of which has a health
API. Changing a variable changes the next run, with nothing stale to clear out first.

**Two things are still rows, because neither is an answer somebody gave.** The operator
is a Django `User`, written once — identity, not configuration. And the mailbox keeps
what it *measured*: its spacing clock and the daily capacity it learned from the
provider. Its credentials are seeded from the environment on the run that connects it,
because a box is connected by an accepted SMTP login rather than by a variable.

The store therefore holds the mailbox's app password, encrypted with the config's
`encryption_key`. `~/.openoutsend/data/db.sqlite3` and the key are files to keep: back them up,
and do not copy them around.

## The contract it has to implement

The full design — what crosses, the record's field set, exit-code meaning, and why ingest is
idempotent — lives in
[`roadmap/p1-e2-find-send-boundary-contract.md`](https://github.com/eracle/openoutreach-docs/blob/main/roadmap/p1-e2-find-send-boundary-contract.md)
in the `openoutreach-docs` repo. The parts this side owes:

- **Ingest is idempotent**, keyed on `lead_id` and the sequence, so the pipe is allowed to be lossy and
  recovery is running it again.
- **Suppression is checked at the door and is terminal** — the legal duty came here with `emails/`, and
  a re-ingest must never resurrect somebody who opted out. An address that *changed* is re-checked,
  because ingest is lead-keyed while suppression is address-keyed.
- **Conflicts resolve latest-wins**, field by field: a re-ingest is a correction, not a duplicate.
- **A malformed line is skipped and counted**, named on stderr, with a non-zero exit — `find` spent
  real money on the rows behind it, so aborting the batch throws away paid work.
- **A blank `email` is stored, not rejected.** An exportable row is not a mailable one; the address is
  an enrichment that a later run fills in for free.

## License

Apache 2.0 — see [LICENSE](LICENSE).
