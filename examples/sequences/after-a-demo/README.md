# after-a-demo

Three emails after a product demo: a thank-you with one question, an honest answer to what they
asked, and a real last note. Copy the folder, rewrite the prompts for your product, and keep it in
your own git.

```
0-thanks_and_one_question-1d.prompt.j2  the business day after the demo
1-what_they_asked_about-3d.prompt.j2    3 business days after that
2-last_note-5d.prompt.j2                5 business days after that
leads.jsonl                             one lead, as your export would print it
```

- **Each file opens with a comment**, `{# … #}`, that says where the lead is when it is due. The
  model never reads it.
- **`{{ field }}` is filled in from the piped line** before the prompt reaches the model:
  `{{ demo_notes }}`, `{{ open_question }}`, `{{ booking_url }}`. A field the line lacks fails that
  lead.
- **`start_at` is the demo.** Step 0 counts its one business day from it. Set it to the demo's real
  date before you pipe the line: a `start_at` already past step 0's grace skips that step.
- **`"stop": true` ends it.** Re-pipe the line when the call is booked.

## The whole loop

```bash
outsend --sequence examples/sequences/after-a-demo < examples/sequences/after-a-demo/leads.jsonl
outsend send --sequence examples/sequences/after-a-demo --agent-draft   # read the first draft
outsend send --sequence examples/sequences/after-a-demo                 # send what is due
sed 's/"stop": false/"stop": true/' examples/sequences/after-a-demo/leads.jsonl \
  | outsend --sequence examples/sequences/after-a-demo                  # the call is booked: stop
```

`--agent-draft` hands the opener back to the calling agent as `draft_pending` instead of writing it
with `AI_MODEL`; answer it with `--subject` and `--body`, or drop the flag to let the model write.
