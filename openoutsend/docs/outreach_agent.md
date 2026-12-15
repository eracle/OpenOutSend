# Outreach Agent

The model is asked for two things, and they are two different calls:

- **The words of a step.** A step written from a prompt (`.prompt.j2`) is one call that returns an email and nothing else. It decides nothing.
- **One turn when they write.** In an install that answers replies (`OUTSEND_CONVERSATIONS=on`), a reply is answered by a turn in whatever state the deal rests: the model reads everything that passed with the lead and answers, or moves the deal to the final state that says how it ended.

In cold outreach both are doing **Mom Test research, not selling**: the goal of a thread is a candid answer about how the lead works today, not a booked meeting.

**The model never decides *when*.** Which step a deal is owed is its state, and when it is due is that state's wait (`leads/lifecycle.py`). There is no clock the model owns and no `wait` action.

## Flow

```
awaiting_E<k>  ── the step's day comes ──▶  sending_E<k>  ── a box is free ──▶  awaiting_E<k+1> … closing ── silence ──▶ unresponsive
                                                 │
                                    send_step(deal, step, plan)
                                      ← emails/steps/send.py
                                                 │
                          .txt.j2: sent as written, no model call
                          .prompt.j2: write_email(deal, prompt, opener=)
                            ← core/agents/outreach.py
                            system: frame.j2
                            message_history: the history
                            user: "Write this email now" + prompt

  in any of those states, a message of theirs waits ──▶ a turn, ahead of the state's own handler
                                                          ← machines/handlers.py (Reply), leads/conversing.py
                          the model reads everything that passed and the folder's reply.j2, returns a Turn
                            to=<the state> + message: sent, the deal stays
                            to=<an ending>: nothing sent; unsubscribed also suppresses the address

  emails/mail_pass.py:run_mail_pass — on its own interval: sync mirrors each box into
  the mail log, classify reads the stored bytes, project acts on the reading.
```

`send_pass.py` runs out the waits, takes a turn for every deal with a message waiting, then sends the due steps as one queue, longest due first (`planner.sends_due`). An answer is exempt from the daily cap, the spacing and the sending window. Every step shares one budget, except that a Resend box's daily cap is spent per sequence. The turns are taken in that one part of the pass (`leads/conversing.replies_held` holds them everywhere else), so moving the waits and sending the steps never calls the model for a reply.

**A reply holds the steps until it is answered.** Nobody with a message of theirs about the product unanswered, in any sequence or machine, is sent a step (`emails/contacts.owed_an_answer`). Once answered, the deal goes on: an answer is a move, so the next step falls due its days after it. A step sent as written (`.txt.j2`) is skipped for a lead who has written in the deal's thread, and a step written from a prompt still goes. The opt-out in the footer's own word (`stop`) is honoured by code when the mail pass reads it (`emails/project.py`); any other wording is read by the turn, which chooses `unsubscribed`.

## The prompts

- **A sequence step**: a step file (`core/sequences.py`). A `.txt.j2` step never reaches the model: it is sent as written. Cold's only step is `sequences/cold/0-opener.prompt.j2`, which asks for one question, no link and no meeting request, and draws the move from the prompt-line pool with `{{ prompt_line }}`.
- **A reply's turn**: the folder's own `reply[-<days>d].j2`, rendered with the deal's fields. A folder without one gets the built-in `core/templates/prompts/deal_reply.j2`. When to choose each ending is in neither: it is the description of that final state (`leads/lifecycle.ENDINGS`), which the model is shown beside the choice. `<days>d` is how many business days of silence close the deal after its last step; without it, `CONVERSATION_CLOSES_AFTER_BUSINESS_DAYS`.

**The rules live in the prompts.** Both are written inside the frame, the system prompt of every call, which carries the rules every message shares: the Mom Test strategy (one question about something that happened, the product only when they ask), saying only what is true, and how a message reads (short, as on LinkedIn, with something only this person could get, or nothing). Keep them few: a small model given many rules follows none of them well. What one message is for sits in its own prompt. There is no validation of content after the fact and no retry; a draft is sent as written.

## The history

The model is handed the history as the conversation itself: Pydantic AI's `message_history` (`core/agents/history.py`), each email we sent one of its own turns and each email they sent one of theirs, oldest first and verbatim, with no cap. A step and a reply's turn alike are written after every turn with the lead about the product in force (`OUTSEND_PRODUCT_KEY`), in every thread of every sequence and machine that sells it (`emails/contacts.timeline`). The prompt for the email at hand comes after it:

```
user        Every email with them so far, oldest first.
assistant   the first email, as sent
user        [no reply for 3 business days]
assistant   the second email, as sent
user        their reply, quoted history stripped
user        the prompt for this message
```

**A turn names its thread where the thread changes**, since the history spans several: `[2026-12-01, new email "Your ten leads"]` on the one that opens it, `[2026-12-03, they reply to "Your ten leads"]` or `[2026-12-03, "Your ten leads"]` where the turn before was in another, and the date alone otherwise.

**What was said, never what we were told.** Each send records its rendered prompt on the `Message` (`prompt`, `prompt_path`, `step`), for whoever reads the mail log, but the model never reads it again: an old step's instructions would sit beside today's and disagree with them. Bounces and out-of-office mail are facts about the thread, not turns, and never reach the model. A session deciding in the model's place has no message history, so its brief carries the same history written out as text (`transcript`).

## What each call returns

**A step**: `write_email` makes one structured call returning an `Email` (`subject`, `message`). The email that opens a thread goes under its file's `Subject:` line, or under the subject the model writes when the file has none; a later one goes under the thread's.

**A turn**: a `Turn`, logged whole with its move.

| `to` | Carries | Effect |
|---|---|---|
| the deal's state | `message` | The message is sent in the thread of their newest message (`References` = every Message-ID in it, `In-Reply-To` = the last), and the turn is logged as a move from the state to itself. |
| `converted`, `not_interested`, `wrong_fit`, `no_budget`, `has_solution`, `bad_timing`, `unresponsive` | nothing | Nothing is sent. The deal is over, and their message is closed (`Message.closed_at`): nobody is owed an answer to it. |
| `unsubscribed` | nothing | The same, and the address goes on the account-wide list, which ends the lead's other open deals. |

**When the last thing they wrote needs a reply, a turn is taken, and it covers everything before it**, in whatever thread. It needs one until a reply of ours follows it or it is closed (`contacts.waiting`). When they write again while the model decides, what it decided is dropped and the next run reads that too. Each logged turn names the newest message it read (`answering`). A session that read the brief some time ago may give that id with its answer, which is refused if they have written again since.

**One deal answers a lead**, whichever sequence's email they wrote under: the first that wrote to them, until it ends (`Contact.answerer_machine`, `emails/contacts.py`). Once it has, or its row is gone, a pass gives whoever waits to the oldest open deal that has written to them (`planner.claim_the_unanswered`).

A session can take a turn in the model's place, with no model key: `outsend send --agent-draft` hands the reply over, and `agfsm fire deal-<sequence>:<id> --agent` then `--answer` does the same for one deal. Its message is sent the same way, and the move is logged as decided by `agent`.

## What the model knows about the lead

One list of facts per contact, which is one person and one product (`Contact.facts`), brought up to date before every email the model writes, the first one included (`emails/facts.py:bring_up_to_date`). It is read from the machine's profile of the person (`Person.profile`, `machines/person.py`; a deal's is the lead's stored `profile_text`) and from their own messages. The product and the campaign target guide which facts matter and are never facts themselves.

| What changed since the list was last read | What is read |
|---|---|
| The product, the target or the profile, or the list was never made | The profile and every message of theirs |
| Only a new message of theirs | The new messages, with the earlier turns as context |
| Nothing | No call is made |

What is extracted is reconciled into the list, so a newer fact replaces the one it contradicts and the rest stay. A failed call sends nothing and stores nothing, and the next run tries again. A step sent as written makes no call. The frame shows the facts, or the profile's own text while there are none, which is what a session writing in the model's place may read. The history holds the conversation itself, whole.

See [Template Variables](./template-variables.md).
