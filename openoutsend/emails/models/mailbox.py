# openoutsend/emails/models/mailbox.py
"""Mailbox: one SMTP sending inbox, imported from the provider's creds export."""
from __future__ import annotations

from datetime import datetime, timedelta

from django.db import models
from django.utils import timezone

from openoutsend.core.conf import WARM_FLOOR_SENDS
from openoutsend.core.encryption import EncryptedTextField

# What "today" is to a box's cap and to a receiver's pause: the last 24 hours, whatever
# the clock says. A midnight would be somebody's, and one that falls inside a lead's
# sending window hands the box a second allowance in the same working day.
LEDGER_PERIOD = timedelta(hours=24)


class MailboxQuerySet(models.QuerySet):
    """Pool-level send pacing — the daily-cap accounting. Which box sends is the
    planner's question (``openoutsend/planner.py``).

    A queryset rather than a manager, so a pass scoped to some boxes
    (``run_send_pass(boxes=...)``) asks the same questions of its own pool.
    """

    def remaining_today(self, sequence: str | None = None) -> int:
        """Total sends left across these boxes today (Σ per-box headroom), for *sequence*
        where a box keeps one budget per sequence.

        0 when no boxes exist or every box is at its cap.
        """
        return sum(box.headroom_today(sequence) for box in self.all())

    def create_verified(
        self,
        *,
        from_address: str,
        password: str,
        host: str,
        port: int,
        imap_host: str,
        imap_port: int,
    ) -> tuple["Mailbox | None", str]:
        """Auth-check a mailbox over SMTP, then store it — the connect gate.

        The provider has no health API, so the SMTP login *is* the gate: nothing
        is stored unless auth succeeds, so a row always means working credentials.
        The SMTP username is the address itself (a mailbox you own logs in as
        itself; a distinct login is a relay case we don't support). Returns
        ``(mailbox, "")`` on success or ``(None, reason)`` when auth is rejected.
        Re-entering an address repairs that box in place (``update_or_create``).

        The new box keeps the floor capacity it is created with, and climbs from
        there: the first send pass of each day measures its Sent folder, and the
        step above yesterday's allowance is what a warmup *is*. A box with real
        history is not exempt — a Sent folder full of a human's own mail is not a
        demonstration that this box can carry cold volume.
        """
        from openoutsend.emails.smtp import verify_auth

        ok, reason = verify_auth(host, port, from_address, password)
        if not ok:
            return None, reason
        box, _ = self.update_or_create(
            username=from_address,
            defaults={
                "password": password,
                "from_address": from_address,
                "host": host,
                "port": port,
                "imap_host": imap_host,
                "imap_port": imap_port,
            },
        )
        return box, ""

    def create_resend(self, *, from_address: str, api_key: str) -> tuple["Mailbox | None", str]:
        """Check a Resend key and its From domain, then store the box — the same gate.

        The key is kept where a mailbox keeps its app password, and the host fields
        name the API rather than a server nobody connects to. No IMAP side is stored,
        because a resend box has none.
        """
        from openoutsend.emails import resend

        ok, reason = resend.verify(api_key, from_address)
        if not ok:
            return None, reason
        box, _ = self.update_or_create(
            username=from_address,
            defaults={
                "transport": Transport.RESEND,
                "password": api_key,
                "from_address": from_address,
                "host": resend.API_BASE.removeprefix("https://"),
                "port": 443,
                "imap_host": "",
                "imap_port": 0,
            },
        )
        return box, ""


class Transport(models.TextChoices):
    """What a box sends through — ``core/conf.py``, *Transport*."""

    MAILBOX = "mailbox", "Own mailbox (SMTP + IMAP)"
    RESEND = "resend", "Resend API (send-only)"


class Mailbox(models.Model):
    """One SMTP inbox, connected field-by-field at onboarding.

    A row exists only once its credentials pass the SMTP auth-check
    (``objects.create_verified``) — the provider has no health API, so the login
    is the gate. Send-time failures are not swallowed: a bad send fails its task
    and is retried, the box is left untouched (re-enter fixed credentials to
    repair it). host/port/imap default to IceMail's Google Workspace boxes; any
    other provider overrides them at entry.
    """

    # Which setup this box is. Everything that reads the box over IMAP — the mail pass,
    # the warm ramp — skips a resend box, and the send goes through the API instead.
    transport = models.CharField(max_length=16, choices=Transport.choices,
                                 default=Transport.MAILBOX)
    host = models.CharField(max_length=255, default="smtp.gmail.com")
    port = models.PositiveIntegerField(default=587)
    # IMAP read side, for the mail pass that reads replies
    # (emails/sync.py); authenticates with the same address + app password as SMTP.
    imap_host = models.CharField(max_length=255, default="imap.gmail.com")
    imap_port = models.PositiveIntegerField(default=993)
    # The SMTP login — always the address itself (a mailbox you own logs in as
    # itself), kept as its own column for the unique constraint.
    username = models.CharField(max_length=320, unique=True)
    # The app password, or a resend box's API key: encrypted in the store and read back
    # as the text (``core/encryption.py``).
    password = EncryptedTextField()
    from_address = models.EmailField(max_length=320)
    # Sign-off appended verbatim to every email sent from this box (steps and
    # answers alike) by a run whose config names none (``SiteConfig.signature``). The
    # email agent is told its signature is added after the body (prompts/frame.j2), so
    # this is the only sign-off.
    # NULL and "" are distinct: NULL means never asked (the onboarding signature
    # step backfills those), "" means the operator declined one and must stick —
    # collapsing them would re-ask a declining operator on every startup.
    signature = models.TextField(blank=True, null=True, default=None)
    # Warm-safe sends/day for this box — *measured*, not configured. Recomputed
    # daily by ``emails/warmth.py`` from the box's own Sent folder, and bounded by
    # its own previous value, so the number is a rung on a ramp rather than a
    # reading: a box connected an hour ago is not trusted with volume, and neither
    # is one whose Sent folder is full of a human's own mail. Enforced at send
    # time, per box (counts this box's first contacts over the last 24 hours).
    # Persisted rather than derived on demand because reading it costs an IMAP
    # round trip and the send path consults it constantly. The default is the
    # floor, not a working volume: it applies to a box that has never been
    # measured, and an unmeasured box is one we know nothing about.
    daily_limit = models.PositiveIntegerField(default=WARM_FLOOR_SENDS)
    # The local date this box's capacity was last measured — the measurement's own
    # cadence, kept on the row rather than in the process. `outsend send` is one
    # pass in a fresh process, so a process-held date would re-measure on every
    # invocation: hundreds of IMAP logins a day under a timer. NULL = never
    # measured, which is exactly the box sitting on the floor above.
    measured_on = models.DateField(null=True, blank=True, default=None)
    # The earliest this box may send its next *first* email — the send-spacing clock,
    # rewritten after every first contact as ``now + MIN_SEND_INTERVAL + jitter``.
    # Per box rather than pool-wide because the daily cap is per box too: two boxes
    # are two sending identities, and one receiver's rhythm says nothing about the
    # other's. Replies ignore it entirely (see ``sent_today``). Null = free now.
    next_send_at = models.DateTimeField(null=True, blank=True)

    objects = MailboxQuerySet.as_manager()

    class Meta:
        verbose_name_plural = "Mailboxes"

    def __str__(self):
        return self.from_address or self.username

    def paused_today(self) -> bool:
        """True when a receiver verdict has stopped this box in the last 24 hours.

        The receiver's own word beats our measurement: a ``550 5.4.5`` is Gmail
        stating the real ceiling, which no amount of Sent-folder history could
        have discovered. It holds the box for as long as the cap counts a send.
        """
        return self._last_pause() is not None

    def _last_pause(self) -> datetime | None:
        """When a receiver last paused this box, within the last 24 hours."""
        from openoutsend.emails.delivery_policy import PAUSING_RESPONSES
        from openoutsend.emails.models.maillog import DeliveryEvent

        return DeliveryEvent.objects.filter(
            message__mailbox=self,
            occurred_at__gt=timezone.now() - LEDGER_PERIOD,
            response__in=PAUSING_RESPONSES,
        ).aggregate(last=models.Max("occurred_at"))["last"]

    def sent_today(self, sequence: str | None = None) -> int:
        """People this box has *first contacted* in the last 24 hours — the cap ledger.
        See ``_first_contacts`` for what counts."""
        return len(self._first_contacts(sequence))

    def _first_contacts(self, sequence: str | None = None) -> list[datetime]:
        """When each of the last 24 hours' first contacts left this box, oldest first.

        With *sequence*, a resend box counts that sequence's first contacts alone: its
        cap is a budget each run declares (``OUTSEND_DAILY_CAP``), not a reputation the
        box earned, so two sequences sharing the box each spend their own. A mailbox's
        cap is measured off its own Sent folder, so it counts everything it sent.

        Counts each of the box's threads by its **first** outgoing message and keeps
        the ones that begin in the period. So a reply inside an older thread is free.
        Scoped to threads that actually belong to a deal — a message sent outside the
        cold-email flow (a test fixture, a future feature) must not spend the cap of a
        conversation that was never opened.

        Cold volume is what a receiver punishes, and answering someone who wrote to
        you is not cold volume — replying within minutes is more human, not less.

        It counts the **transport log**, not the conversation: a send-cap ledger is a
        statement about what left the box, so it belongs on the record of what left
        the box. Derived rather than incremented, so there is nothing to drift after
        a crash.
        """
        from openoutsend.emails.models.maillog import Direction, Message
        from openoutsend.leads.models import Deal

        opened_at = dict(
            Message.objects
            .filter(mailbox=self, direction=Direction.OUTBOUND, thread__isnull=False)
            .values("thread_id")
            .annotate(first_sent=models.Min("sent_at"))
            .filter(first_sent__gt=timezone.now() - LEDGER_PERIOD)
            .values_list("thread_id", "first_sent")
        )
        deals = Deal.objects.filter(thread_id__in=list(opened_at))
        if sequence is not None and self.is_resend:
            deals = deals.filter(sequence=sequence)
        return sorted(opened_at[thread] for thread in deals.values_list("thread_id", flat=True))

    def headroom_today(self, sequence: str | None = None) -> int:
        """Sends this box has left before hitting its capacity — for *sequence* alone on
        a resend box (``sent_today``).

        Zero once the receiver has paused the box, whatever the measurement says.
        """
        if self.paused_today():
            return 0
        return max(0, self.capacity() - self.sent_today(sequence))

    def headroom_at(self, sequence: str | None = None) -> datetime | None:
        """When this box next has headroom for *sequence*, or ``None`` when it has some now.

        A first contact is given back 24 hours after it left, and a pause lifts 24 hours
        after the verdict. A box whose capacity is zero has nothing to wait for but a new
        measurement, so it is asked about a day from now.
        """
        waits = []
        if (paused := self._last_pause()) is not None:
            waits.append(paused + LEDGER_PERIOD)
        capacity, sent = self.capacity(), self._first_contacts(sequence)
        if capacity <= 0:
            waits.append(timezone.now() + LEDGER_PERIOD)
        elif len(sent) >= capacity:
            # Over capacity (a cap that fell), one leaving is not enough: wait for the
            # contact whose leaving brings the count under it.
            waits.append(sent[len(sent) - capacity] + LEDGER_PERIOD)
        return max(waits, default=None)

    def capacity(self) -> int:
        """First contacts this box may make in 24 hours.

        A mailbox's is measured (``daily_limit``, ``emails/warmth.py``), or the rail
        when the ramp is off; a resend box has nothing to measure, so its cap is the
        declared one, read fresh each run.
        """
        from openoutsend.core.conf import WARM_CEILING_SENDS, resend_daily_cap
        from openoutsend.emails import warmth

        if self.is_resend:
            return resend_daily_cap()
        return self.daily_limit if warmth.enforced() else WARM_CEILING_SENDS

    @property
    def is_resend(self) -> bool:
        """True when this box sends through Resend's API and has no mailbox to read."""
        return self.transport == Transport.RESEND

    def free_now(self, now=None) -> bool:
        """True when this box's spacing clock has elapsed — cold volume may go.

        The per-box half of `planner.free_for_first_email`, split out because a
        later step cannot choose its box: the thread was opened from one, and writing
        from another would break the conversation. So the planner asks that box whether
        it is free instead of asking the pool for whichever box is freest.

        The window and the daily cap are **not** here. They are pool-level and
        per-day respectively, and both callers check them, so folding them in would
        make this method answer three questions and be reusable for none.
        """
        return self.next_send_at is None or self.next_send_at <= (now or timezone.now())


def has_mailbox() -> bool:
    """True when ≥1 mailbox is configured — i.e. email is a viable channel to
    send from. Gates the find-email leg: with no mailbox there's nothing to send,
    so resolving an address (and spending a credit) is pointless — the leg stays
    idle until a mailbox is connected."""
    return Mailbox.objects.exists()
