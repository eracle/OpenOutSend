"""The schema on the receiving end of the pipe.

Three tables, and each one answers a question the boundary contract asks:

- **Lead** — the person, keyed on the producer's own `lead_id`. Every field on it is
  a field of the record, so nothing here is derived and nothing is inferred.
- **Deal** — that person's conversation, one row per lead per sequence, carrying the finder's
  `reason` and where it is in its sequence (`core/sequences.py`). This is also the
  row the send path walks. (What a message is written
  from — `product_docs`, `campaign_target`, `booking_link` — is not stored at all: it
  comes from `OUTSEND_*` on every run (`core/config.py`), and this install has never
  run more than one campaign, so there is nothing per-deal to hold it against.)
- **Suppression** — the addresses that may never be written to again. Address-keyed,
  terminal, and the one thing an erasure must not remove: forgetting that somebody
  opted out is how they get mailed again.

**The states are this side's.** The finder's funnel ends at `RESOLVED` — an address
in hand — and sending starts after that, so nothing here mirrors a finder state.
"""
from __future__ import annotations

from django.db import models
from django.db.models import CharField, Exists, OuterRef, Subquery, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone

from openoutsend.leads.states import COMPLETED, machine_name


class Lead(models.Model):
    """A person the finder qualified, exactly as the record described them.

    **`lead_id` is the producer's key, and it is opaque here.** The finder emits its
    own primary key; this side never parses it, only joins on it — which is what lets
    a re-ingest be a correction rather than a duplicate, and what a bounce report would
    join back on the day an inbound endpoint exists.

    Every text field defaults to `""` rather than to null. The finder distinguishes
    *never told* from *empty* because it decides whether to go and find out; nothing
    on this side ever does, and a merge tag renders both the same way.
    """

    lead_id = models.CharField(max_length=64, unique=True)
    # The record's own field names — the importers', not ours, and kept unchanged
    # across the boundary so one vocabulary spans it.
    email = models.EmailField(blank=True, default="")
    first_name = models.CharField(max_length=100, blank=True, default="")
    last_name = models.CharField(max_length=100, blank=True, default="")
    company = models.CharField(max_length=200, blank=True, default="")
    title = models.CharField(max_length=200, blank=True, default="")
    website = models.CharField(max_length=500, blank=True, default="")
    linkedin_url = models.CharField(max_length=500, blank=True, default="")
    # The raw firmographic string the qualifier judged on — the facts a message is
    # written from. It crosses as text rather than as an extraction because
    # summarising *for a message* is this side's job: an opener wants the recent and
    # the specific where a verdict wants the durable, and one text derived twice with
    # no rule for which wins is drift waiting to happen.
    profile_text = models.TextField(blank=True, default="")
    # The facts extracted from that text — ``{"facts": [...]}``, built lazily on the
    # first touch and never rebuilt (`leads/summaries.py`). Deleting the blob is the
    # only way to ask for it again, and there is no reason to: the firmographics a
    # lead was discovered with do not change under us.
    #
    # **Per lead, not per deal.** The finder kept its version on the Deal and
    # conditioned the extraction on the campaign target, which is what made it tuned
    # for a verdict rather than for an opener. What an opener wants — the specific and
    # the distinguishing — is a property of the person, so it lives here.
    profile_summary = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Where this person reads the clock — an IANA name (`America/Chicago`), which
    # ingest only stores once `zoneinfo` can load it. The sending window and the
    # working days are read in it (`core/sending_window.lead_timezone`); blank means
    # the operator's. Nothing here maps a country to a zone: the producer chose this
    # one. Declared after `created_at`, whose default reads the `timezone` module
    # this name would shadow inside the class body.
    timezone = models.CharField(max_length=64, blank=True, default="")

    def __str__(self):
        return self.public_id

    @property
    def public_id(self) -> str:
        """How this person is named in a log line.

        The profile URL first, because it is the one identifier that is stable, unique
        and safe to print; the address only when there is no URL, and the producer's
        key when there is neither. A lead with no address is normal here — an
        exportable row is not a mailable one — so the fallback is not an edge case.
        """
        return self.linkedin_url or self.email or f"lead:{self.lead_id}"


class Outcome(models.TextChoices):
    """Why a conversation ended — the outreach agent's own vocabulary.

    These are *conversation* states, confounded by the sending skill, which is
    exactly why the boundary declines to send them back across the pipe. They are
    useful here, to the operator and to the learner over the send log, and nowhere
    else.

    **The last five are not the agent's**, which is why they are listed apart: the
    agent may choose any of the first seven, and these five are written by the code
    that learns the fact. They are outcomes all the same — a deal that ended because
    somebody asked to stop ended for a reason, and the reader of a funnel should not
    have to know that five of the twelve are kept in a different column.
    """

    CONVERTED = "converted"
    NOT_INTERESTED = "not_interested"
    WRONG_FIT = "wrong_fit"
    NO_BUDGET = "no_budget"
    HAS_SOLUTION = "has_solution"
    BAD_TIMING = "bad_timing"
    UNRESPONSIVE = "unresponsive"

    # Distinct from `not_interested`, which is a verdict on the offer: this one is a
    # verdict on being written to at all, and it is the only outcome carrying a duty —
    # the address goes on the account-wide list and stays there.
    UNSUBSCRIBED = "unsubscribed"
    # The receiver said there is nobody at that address. Deliberately not
    # `unsubscribed`: nobody asked for anything, and a row reading as withdrawn consent
    # when it is really a dead mailbox misstates what happened to whoever reads the
    # funnel later.
    UNDELIVERABLE = "undeliverable"
    # Every step of the sequence was already past its grace when the lead was
    # enrolled (`leads/lifecycle.opening_step`), so nothing was ever sent. Not
    # `unresponsive`: nobody was asked anything.
    MISSED = "missed"
    # The producer piped the line with `stop`: whatever the sequence was for has
    # happened by other means (a payment), and only the producer knows what.
    STOPPED = "stopped"
    # Every step went and the install holds no conversations (`core/conf.conversations`):
    # the sequence was a broadcast, and nobody was waited on.
    SENT = "sent"


def _current_state():
    """The library's current-state row of the deal a query is on.

    Each sequence is its own machine, so the row is found by the deal's sequence and
    its id, which the library stores as text.
    """
    from agentic_fsm.backends.django.models import CurrentState

    return CurrentState.objects.filter(
        machine=Concat(Value(machine_name("")), OuterRef("sequence")),
        entity=Cast(OuterRef("pk"), CharField()),
    )


class DealQuerySet(models.QuerySet):
    def in_state(self, *states: str) -> DealQuerySet:
        """The deals whose current state, kept by their machine, is one of *states*.

        A subquery on the library's current-state table rather than a list of ids, so it
        composes with every other filter in one query.
        """
        return self.filter(Exists(_current_state().filter(state__in=states)))

    def open(self) -> DealQuerySet:
        """The deals that have started and not reached `completed`."""
        return self.filter(Exists(_current_state().exclude(state=COMPLETED)))

    def with_state(self) -> DealQuerySet:
        """Each deal with ``current_state`` and ``entered_at``: where it rests, since when."""
        return self.annotate(
            current_state=Subquery(_current_state().values("state")[:1]),
            entered_at=Subquery(_current_state().values("updated_at")[:1]),
        )


class Deal(models.Model):
    """One lead's conversation in one sequence — the row ingest writes and the send path reads.

    `(lead, sequence)` is the identity key, because idempotency is the whole reason
    the pipe is allowed to be lossy: a re-ingest has to land on the same row or
    recovery-by-re-running is a way of mailing people twice. A lead enrolled in a
    second sequence gets a second deal; the history the model writes from already
    spans every deal of the lead (`core/agents/history.py`).

    **Its state is not a column.** Its sequence's machine (`leads/lifecycle.py`) keeps
    it in the library's table, and every move is logged there; `state` reads it, and
    `Deal.objects.in_state(...)` filters on it. Which step it is owed is that state.
    """

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["lead", "sequence"], name="deal_lead_sequence_uniq"),
        ]

    objects = DealQuerySet.as_manager()

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="deals")
    outcome = models.CharField(max_length=20, choices=Outcome.choices, blank=True, default="")
    # Why the LLM chose this lead, in its own words. **Operator-facing**: it is the
    # evidence for the person running this, third-person and evaluative, and it never
    # goes in a message. The mail is written from `Lead.profile_text` instead.
    reason = models.TextField(blank=True, default="")
    # When the finder wrote that verdict — the record's own provenance, kept so a row
    # can be told from a re-qualification of it later.
    qualified_at = models.DateTimeField(null=True, blank=True)

    # ── The conversation, once there is one ───────────────────────
    #
    # All four are written by the send step and stay empty until then. The deal points
    # at the thread rather than copying it: the mail log is the record of what left the
    # box, so nothing about a message is stored twice and nothing can disagree with
    # itself later.
    mailbox = models.ForeignKey(
        "outsend_emails.Mailbox", null=True, blank=True, on_delete=models.SET_NULL, related_name="deals",
    )
    thread = models.ForeignKey(
        "outsend_emails.Thread", null=True, blank=True, on_delete=models.SET_NULL, related_name="deals",
    )
    email_subject = models.CharField(max_length=500, blank=True, default="")
    email_sent_at = models.DateTimeField(null=True, blank=True)

    # ── Where it is in its sequence ───────────────────────────────
    #
    # The sequence by its folder's name (`core/sequences.key`), never its path: `cold`
    # for the built-in one.
    sequence = models.CharField(max_length=500, default="cold")

    # ── What the piped line carried for this sequence ─────────────
    #
    # `fields` is every key of the record that is not the lead's own column or one of
    # the two below: what the step prompts can name (`emails/steps/send.step_fields`).
    # It belongs to the enrolment, not the person, so it lives here and not on `Lead`.
    # `start_at` is what `E0`'s delay counts from, the ingest time when the line has
    # none. `stop` ends the deal's steps — a payment, exported as `"stop": true`.
    fields = models.JSONField(default=dict, blank=True)
    start_at = models.DateTimeField(default=timezone.now)
    stop = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.lead} [{self.state}]"

    @property
    def state(self) -> str | None:
        """Where the deal is now, as its machine stores it; ``None`` before it started.

        Read from the library's table by the machine's name, so it needs no sequence
        folder: a deal can be asked where it is by a run that was not handed its folder.
        """
        from agentic_fsm.backends.django.models import CurrentState

        return (CurrentState.objects
                .filter(machine=machine_name(self.sequence), entity=str(self.pk))
                .values_list("state", flat=True).first())


class PendingDraft(models.Model):
    """The one deal handed to a calling agent for a reply or a step written from a prompt, if any.

    Which of the two is not stored: it is read from the deal on resume. One with a
    message waiting is owed an answer (``send_pass._answer_drafted_reply``), one whose
    step is due is owed that step (``send_pass._send_agent_draft``), and one stopped,
    suppressed, closed or answered some other way meanwhile is dropped rather than
    written to.

    `send --agent-draft` stops the pass right before the call that would otherwise go
    to `AI_MODEL`, and the process exits — there is nobody left in memory to remember
    which deal that was. This row is what a second, separate invocation reads to
    resume exactly that deal.

    `subject`/`body` start blank and are filled in the moment an answer arrives
    (`--subject`/`--body`) — **not necessarily the same pass that sends them**: the
    mailbox that opens this conversation might not be free again for hours (the
    spacing clock, the daily ceiling, the sending window), so the answer is kept here
    rather than thrown away the instant it cannot be used immediately.

    At most one row ever exists — the underlying loop asks one draft at a time. A later
    step's answer leaves `subject` blank: it goes under the thread's.
    """

    deal = models.OneToOneField(Deal, on_delete=models.CASCADE)
    subject = models.CharField(max_length=500, blank=True, default="")
    body = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    @property
    def answered(self) -> bool:
        return bool(self.body)


class Suppression(models.Model):
    """An address that may never be written to again. Terminal, by design.

    Keyed on the address rather than on the lead, because that is what the duty
    attaches to. It is also why ingest re-checks suppression whenever an address
    *changes* — a corrected address is an unsuppressed one until something looks
    again.

    **Nothing deletes from this table.** An erasure request reaches every other store
    on this side; this one it must leave alone, since forgetting that somebody opted
    out is how they get mailed again.
    """

    email = models.EmailField(unique=True)
    # Where the opt-out came from — a worded reply, the `+unsub` alias, a bounce.
    # Free text: it is read by a person looking at a row, never branched on.
    reason = models.CharField(max_length=200, blank=True, default="")
    suppressed_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return self.email
