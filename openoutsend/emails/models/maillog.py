# openoutsend/emails/models/maillog.py
"""The mail log — what happened, kept apart from what it meant.

Every message our mailboxes emit or receive gets a row **before** anything
decides what it is, and every answer a receiving server gives about a send gets
its own row. That separation is the whole point of this module:

> the record is complete, factual and append-only; the interpretation is derived
> and recomputable.

While reading *was* deciding, a message the reader had no rule for left no trace:
*unread* and *nothing to read* were the same state, so nine days of lost mail
looked exactly like nine quiet days, and the only human reply an install ever
received is not in its CRM. Here the bytes land first, ``kind`` is written by a
pure pass over them (``emails/classify.py``), and a corrected rule can be run by
hand over every message ever received — history is repaired, not just future mail.

Nothing here knows about deals, campaigns or leads. A stranger cold-mailing the
box is a ``Thread`` with no deal: recorded, classified ``unrelated``, and not a
special case.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models


class Direction(models.TextChoices):
    INBOUND = "in", "Received"
    OUTBOUND = "out", "Sent"


class Kind(models.TextChoices):
    """What a message turned out to be. Blank until ``classify`` has run."""

    HUMAN_REPLY = "human_reply", "Human reply"
    BOUNCE = "bounce", "Non-delivery report"
    AUTO_REPLY = "auto_reply", "Automatic reply"
    OPT_OUT = "opt_out", "Opt-out"
    UNRELATED = "unrelated", "Unrelated"
    OUTBOUND = "outbound", "Sent by us"


# The kinds that are *turns in a conversation*. An NDR is a fact about delivery,
# never something anybody said, so it cannot reach the agent's history — closed
# here, structurally, rather than by a filter someone must remember to apply at
# each read site.
TURN_KINDS = (Kind.HUMAN_REPLY, Kind.OUTBOUND)


class Contact(models.Model):
    """One possible buyer of one product: a person this store exchanges mail with about
    it, keyed by the product and their address.

    The unit of a conversation. Every email to or from the address about the product, on
    any box, in any thread, of any machine, points here, and read oldest first they are
    the person's timeline (``emails/contacts.py``): what every agent that writes to them
    about it reads. Someone two products write to is two contacts, which share nothing
    but the suppression list. Threads stay what a mail client needs to place a message;
    they do not decide what an agent sees.
    """

    # The key of what is being sold to them (``SiteConfig.product_key``). What the product
    # is stays with whoever sells it, and is handed in with each run's config.
    product = models.CharField(max_length=100)
    # Bare and lowercased (``contacts.normalize``).
    address = models.CharField(max_length=320)
    # What we know about them, from their profile and their own messages: a list of
    # ``{"text", "learned_at"}``, oldest first, never something we said, asked or
    # offered. Reconciled whenever what it is read from changes (``emails/facts.py``),
    # which may reword a fact or delete it.
    facts = models.JSONField(default=list, blank=True)
    # A digest of the product, target and profile ``facts`` was last read from. Blank =
    # never made, which an empty list does not say: a thin profile gives no facts.
    facts_read_from = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "address"], name="uniq_product_address"),
        ]
        # Received mail is placed by its sender, whatever the product (``threads.py``).
        indexes = [models.Index(fields=["address"], name="outsend_contact_address")]

    def __str__(self):
        return self.address


class Thread(models.Model):
    """One conversation, as mail clients define it: a graph over Message-IDs.

    A thread is not a root pointer. On insert a message inherits the thread of
    anything its ``References``/``In-Reply-To`` names, and two threads that turn
    out to be joined by a later message are merged — union-find over Message-IDs.
    Matching on the *root* alone (the opener's id, which is all ``Deal`` used to
    carry) drops any reply from a client that sends only ``In-Reply-To``, because
    that header points at the **latest** message in the chain and not at the root.

    A thread belongs to a mailbox, so a message quoting an id we sent from a
    *different* box is never folded into the wrong conversation.

    ``machine`` and ``entity`` name whose conversation it is: an entity of an
    ``agentic_fsm`` machine, as that library's tables name one (``machines/``). Both
    are empty on a thread nobody opened through a machine. Nothing here knows what
    the entity is, a deal or anything else.
    """

    mailbox = models.ForeignKey(
        "outsend_emails.Mailbox", on_delete=models.CASCADE, related_name="threads",
    )
    machine = models.CharField(max_length=100, blank=True, default="")
    entity = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["machine", "entity"], name="outsend_thread_entity")]

    def __str__(self):
        return f"thread {self.pk} on {self.mailbox_id}"

    def turns(self):
        """The conversation, oldest first — what somebody actually said.

        Bounces, auto-replies and unrelated mail are in the thread but are not
        turns: they are facts about the thread, not contributions to it.
        """
        return self.messages.filter(kind__in=TURN_KINDS).order_by("sent_at", "pk")


class Message(models.Model):
    """One RFC-5322 message one of our mailboxes emitted or received.

    Identity is ``(mailbox, message_id)`` — never the UID. UIDs are per-folder,
    die on a ``UIDVALIDITY`` bump, and on Gmail a "folder" is a label a message
    can lose; they are kept as *provenance*, so a row can say where it was seen
    without anything being allowed to treat that as who it is. Because identity
    is the Message-ID, the fetch cursor is only an optimisation: reset it to 0 and
    the next walk re-reads the box and stores nothing new.
    """

    mailbox = models.ForeignKey(
        "outsend_emails.Mailbox", on_delete=models.CASCADE, related_name="messages",
    )
    thread = models.ForeignKey(
        Thread, null=True, blank=True, on_delete=models.SET_NULL, related_name="messages",
    )
    # Whose timeline this message is in (``emails/contacts.attach``): whoever its thread
    # was written to, else its recipient on a send and its sender on received mail.
    # Empty on a non-delivery report and on mail from the box itself.
    contact = models.ForeignKey(
        Contact, null=True, blank=True, on_delete=models.SET_NULL, related_name="messages",
    )
    direction = models.CharField(max_length=3, choices=Direction.choices)
    # Ours is minted at send time (``sender._mint_message_id``); theirs arrives in
    # the header. A message that carries none falls back to ``sha256:<digest>`` of
    # its raw bytes — a real identity rather than a guess, because we keep the
    # bytes that produced it.
    message_id = models.CharField(max_length=998)
    from_address = models.CharField(max_length=320, blank=True, default="")
    to_address = models.CharField(max_length=320, blank=True, default="")
    subject = models.CharField(max_length=998, blank=True, default="")
    # Threading headers, normalized once at insert: bare ids, no angle brackets,
    # so nothing downstream has to know that servers differ on the brackets.
    in_reply_to = models.CharField(max_length=998, blank=True, default="")
    references_ids = models.JSONField(default=list, blank=True)
    # Inbound: the bytes as fetched, subject to the retention rule in ``sync.py``
    # (a stranger's mail is recorded headers-only). Outbound: headers only — we
    # composed the body and it is already in ``body_text``.
    raw = models.BinaryField(null=True, blank=True)
    # Inbound: **derived** — the text/plain part with the quoted history stripped,
    # rewritten whenever the classifier reads the message. Outbound: **authoritative** — what
    # the agent composed, before the signature, opt-out and attribution lines,
    # which are identical on every send.
    body_text = models.TextField(blank=True, default="")
    # The message's own clock (its ``Date`` header, or the moment we sent it) and
    # ours. ``sent_at`` is what the conversation is ordered by; ``recorded_at`` is
    # the only timestamp nobody else can influence.
    sent_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True)
    # Outbound openers only: which prompt line wrote this, and a hash of that line's
    # text at the time (``core/prompt_lines.py``). Both, because an edited line keeps
    # its id and stops being the same message — pooling the two under one name would
    # quietly corrupt any later comparison, and the rows cannot be re-attributed once
    # they are ambiguous. Blank on replies, and on an install that has no lines.
    #
    # **This is the whole A/B apparatus.** The line is drawn at random and written down
    # here; whether a send got an answer is already derivable from the thread. So the
    # comparison is a query rather than an experiment somebody had to design in
    # advance — and it only works from the first send onward, which is why the columns
    # exist before anything reads them.
    prompt_line_id = models.CharField(max_length=64, blank=True, default="")
    prompt_line_digest = models.CharField(max_length=64, blank=True, default="")
    # Outbound only: the prompt this message was written from, **as rendered** when it
    # was sent, so the history the next message is written from replays what the model
    # was actually asked even after the step file has been edited
    # (`core/agents/history.py`). `step` and `prompt_path` say which step file it was;
    # both are empty on an answer in a conversation, whose prompt is not a step file.
    # `sequence` is the deal's sequence name (`core/sequences.key`) on every step a
    # deal sends, so which sequence sent what is read off the log alone, whatever
    # later happens to the thread or the deal.
    prompt = models.TextField(blank=True, default="")
    prompt_path = models.CharField(max_length=500, blank=True, default="")
    step = models.PositiveSmallIntegerField(null=True, blank=True)
    sequence = models.CharField(max_length=500, blank=True, default="")
    # Provenance, never identity — see the class docstring.
    folder = models.CharField(max_length=255, blank=True, default="")
    uid = models.PositiveBigIntegerField(null=True, blank=True)
    uidvalidity = models.PositiveBigIntegerField(null=True, blank=True)
    # The interpretation. ``classified_at`` NULL = not read yet: the mail pass reads it.
    kind = models.CharField(max_length=16, choices=Kind.choices, blank=True, default="")
    classified_at = models.DateTimeField(null=True, blank=True)
    # NULL = **pending**: the message is stored and classified, and nothing has yet
    # acted on what it means (``emails/project.py``). This is the state that did not
    # exist, and whose absence let loss read as silence.
    processed_at = models.DateTimeField(null=True, blank=True)
    # A turn of theirs only: when its contact's facts were brought up to date with it
    # (``emails/facts.py``). NULL = not read into them yet.
    facts_read_at = models.DateTimeField(null=True, blank=True)
    # A turn of theirs only: when it was settled with no answer (``contacts.close``), by a
    # person or by a reply turn that moved them on. NULL = an answer is what settles it.
    closed_at = models.DateTimeField(null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="messages",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["mailbox", "message_id"], name="uniq_mailbox_message_id",
            ),
        ]
        indexes = [
            # The pending queues: classify walks one, project the other.
            models.Index(fields=["classified_at"]),
            models.Index(fields=["processed_at"]),
            # The conversation read, and the send ledger.
            models.Index(fields=["thread", "sent_at"]),
            models.Index(fields=["contact", "sent_at"]),
            models.Index(fields=["mailbox", "direction", "sent_at"]),
        ]

    def __str__(self):
        return f"{self.get_direction_display()} {self.message_id}"

    @property
    def is_outbound(self) -> bool:
        return self.direction == Direction.OUTBOUND

    @property
    def opens_its_thread(self) -> bool:
        """Whether nothing came before this message in its thread, mail filed
        ``unrelated`` included."""
        if self.thread_id is None:
            return True
        return self.thread.messages.order_by("sent_at", "pk").values_list("pk", flat=True).first() == self.pk

    @property
    def never_left(self) -> bool:
        """Whether this send was refused at the door and never accepted: the row is the
        record of the attempt, and nobody received it, so it answers nothing."""
        statuses = set(self.delivery_events.values_list("status", flat=True))
        return bool(statuses & REFUSED_AT_SEND) and DeliveryEvent.Status.ACCEPTED not in statuses


class DeliveryEvent(models.Model):
    """One thing the world said about one of our sends.

    A message has many of these over time, and that is the point: an SMTP ``250``
    at send time and a bounce four hours later are the same conversation with the
    receiver, and only both of them together make bounce rate arithmetic possible.

    The predecessor of this table was written **only on failure, from inside an
    exception handler** — so a hard bounce, which arrives as ordinary mail rather
    than as an exception, produced nothing at all: 590 sends, 0 rows, and a
    capacity ramp compounding daily into a failure it had no way to perceive.

    ``status`` is the fact. ``response`` is how ``delivery_policy`` reads it, kept
    beside the fact for the same reason ``Message.kind`` is — so the pausing rule
    is one indexed query rather than a re-derivation over every row.
    """

    class Status(models.TextChoices):
        ACCEPTED = "accepted", "Accepted by the receiver"
        DEFERRED = "deferred", "Deferred (4xx)"
        REJECTED = "rejected", "Rejected (5xx)"
        BOUNCED = "bounced", "Bounced (non-delivery report)"
        # A recipient marked it as spam. Only a provider's feedback loop can say so,
        # which is why only a resend box ever records one (``emails/resend_events.py``).
        COMPLAINED = "complained", "Marked as spam by the recipient"
        ERROR = "error", "No answer from the receiver"

    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="delivery_events",
    )
    status = models.CharField(max_length=10, choices=Status.choices)
    # The reading of the event, from ``delivery_policy.Response``. Blank on an
    # ``accepted``, which is nobody objecting to anything.
    response = models.CharField(max_length=20, blank=True, default="")
    # The receiving server's own words: the SMTP code, the enhanced status
    # ("5.4.5" and "5.7.1" are both 550 and mean opposite things), and the text.
    smtp_code = models.PositiveSmallIntegerField(null=True, blank=True)
    enhanced_status = models.CharField(max_length=16, blank=True, default="")
    detail = models.CharField(max_length=255, blank=True, default="")
    # The ``250`` queue id — the receiver's own handle on this message, which is
    # what a provider asks for when a delivery is disputed. It was discarded.
    queue_id = models.CharField(max_length=128, blank=True, default="")
    # The inbound message that raised this event — set on a ``bounced``, so the
    # NDR that produced the verdict can always be read back.
    reported_by = models.ForeignKey(
        Message, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports",
    )
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["message", "occurred_at"])]

    def __str__(self):
        return f"{self.status} {self.smtp_code or ''} {self.enhanced_status}".strip()


#: What a send that failed at the door records (``delivery_policy.record_failure``).
REFUSED_AT_SEND = frozenset({
    DeliveryEvent.Status.DEFERRED, DeliveryEvent.Status.REJECTED, DeliveryEvent.Status.ERROR,
})


class FolderCoverage(models.Model):
    """How much of one ``(mailbox, folder)`` we have actually read.

    A claim about *our knowledge*, and the only thing a step may read as one.
    ``last_uid`` is **assigned from what we stored**, never ``max()``-ed over what
    we saw — the incident this replaces was a cursor no correct pass could walk
    back down, so a changed meaning could only ever skip mail. ``synced_at`` moves
    only on a walk that reached the end, so "we are current" and "we got partway"
    are distinguishable without a human opening an IMAP session.

    None of it is correctness machinery: identity is the Message-ID, so resetting
    a row to zero costs one re-walk and stores nothing new.
    """

    mailbox = models.ForeignKey(
        "outsend_emails.Mailbox", on_delete=models.CASCADE, related_name="coverage",
    )
    folder = models.CharField(max_length=255)
    # The server's declared UID epoch. When it changes the server has reissued its
    # UIDs and the stored cursor points at unrelated mail, so the walk restarts.
    uidvalidity = models.PositiveBigIntegerField(default=0)
    last_uid = models.PositiveBigIntegerField(default=0)
    # When a walk last ran to completion. NULL after a walk that stopped early —
    # a message that cannot be fetched is not stepped over.
    synced_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Folder coverage"
        constraints = [
            models.UniqueConstraint(
                fields=["mailbox", "folder"], name="uniq_mailbox_folder",
            ),
        ]

    def __str__(self):
        return f"{self.mailbox_id}:{self.folder}@{self.last_uid}"
