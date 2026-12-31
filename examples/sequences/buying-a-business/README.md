# buying-a-business

For somebody who wants to buy a company rather than sell it something: three emails to an owner
over about a month, and a reply prompt that knows what a buyer must not say. Copy the folder, rewrite
`product.md`, `target.md` and the prompts, and keep it in your own git.

```
frame.j2                                what the model knows in every email: it is the buyer
0-who_is_asking.prompt.j2               at once: who you are, why them, how it came to be theirs
1-what_happens_after-7d.prompt.j2       7 business days after that
2-last_note-15d.prompt.j2               15 business days after that
reply-20d.j2                            how a reply is answered; 20 silent business days close it
product.md, target.md                   what the finder and the sender are told
leads.jsonl                             one lead, as OpenOutFind prints it
```

- **`product.md` is what you offer an owner**, not a product. The model takes what it says about you
  from there and nowhere else, so write only what you would put in a contract.
- **`target.md` is where companies are ruled out**: owned by a fund, part of a group, a franchise. The
  finder judges on a profile, which seldom says who owns the company, so check before you call.
- **`frame.j2` holds the rules every email keeps**: no price, no guess at why they would sell, no
  hint that anybody else knows. A prompt you rewrite is still written inside it.

## The whole loop

```bash
cd examples/sequences/buying-a-business
export OPENOUTFIND_PRODUCT_DOCS="$(cat product.md)" OPENOUTFIND_CAMPAIGN_TARGET="$(cat target.md)"
export OUTSEND_PRODUCT_DOCS="$(cat product.md)" OUTSEND_CAMPAIGN_TARGET="$(cat target.md)"

outfind find 20 emails --json | outsend --sequence .   # find owners with an address, and enrol them
outsend send --sequence . --agent-draft                # read the first draft
outsend send --sequence .                              # send what is due
```

Replies are answered only with `OUTSEND_CONVERSATIONS=on`. Without it they wait for you, which is the
better choice here for anything past the first answer.
