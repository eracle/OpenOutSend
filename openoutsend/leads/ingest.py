"""Ingest — JSON Lines on stdin become rows, and the door closes behind them.

The receiving end of `openoutreach find --json | outsend`. It reads, upserts, and
exits; it transmits nothing. Every rule here is the boundary contract's, and each one
exists because the pipe is **at-least-once into an idempotent receiver**: recovery is
running it again, so nothing may depend on a line arriving exactly once.

- **Keyed on `lead_id` and the sequence.** A re-ingest into the same sequence lands on
  the deal it landed on last time, or re-running the pipe is a way of mailing people
  twice. The same lead piped into another sequence gets a deal of its own there.
- **Latest wins, field by field** — a re-ingest is a *correction*: a lead re-qualified
  under a changed ICP has a new `reason`, and an address filled in by a later
  enrichment beats the blank it replaces. An empty value never overwrites a stored
  one, because "we were never told" is not a correction of anything.
- **Suppression is checked at the door and is terminal.** An opted-out address is
  stored — we still know who they are — and its deal is parked `UNSUBSCRIBED`, which
  no later ingest lifts. A blank address has nothing to check, which is why
  `emails/sender.suppressed` asks again at send.
- **Every other key is kept on the deal** as a field the step prompts can name, and
  merged the same way: latest wins key by key, a missing or null key changes nothing.
  `start_at` and `stop` are the two the engine reads itself, so a line carrying one it
  cannot read is malformed rather than half-stored.
- **`timezone` is the lead's, and only a name `zoneinfo` can load is taken.** A line
  with any other value is malformed. Nothing here turns a country into a zone.
- **An address that *changed* is re-checked**, because ingest is lead-keyed while
  suppression is address-keyed: a corrected address is an unsuppressed one until
  something looks again.
- **A malformed line is skipped and counted**, named on stderr, and makes the exit
  non-zero. `find` spent real money discovering the rows behind it, so aborting the
  batch throws away paid work — and a silent skip would be worse than either, because
  a producer emitting garbage has to be findable.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import IO

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from openoutsend.core.config import takes_config
from openoutsend.core.sequences import named
from openoutsend.leads.lifecycle import machine_for
from openoutsend.leads.models import Deal, Lead, Outcome
from openoutsend.leads.states import COMPLETED
from openoutsend.leads.suppression import is_suppressed, normalize

logger = logging.getLogger(__name__)

# The record's own field names, minus the two that are not the lead's own: `reason`
# and `qualified_at` are per-deal and live on the Deal.
LEAD_FIELDS = (
    "email",
    "first_name",
    "last_name",
    "company",
    "title",
    "website",
    "linkedin_url",
    "profile_text",
    "timezone",
)

# The keys that are not prompt fields: the lead's columns, the deal's own columns, and
# the two the engine reads.
NOT_PROMPT_FIELDS = frozenset({"lead_id", "reason", "qualified_at", "start_at", "stop", *LEAD_FIELDS})


@dataclass
class IngestResult:
    """What one run of the pipe did. Every number here is printed to stderr."""

    stored: int = 0
    suppressed: int = 0
    skipped: int = 0

    @property
    def ok(self) -> bool:
        """True when every line that arrived became a row."""
        return self.skipped == 0


@takes_config
def ingest(stream: IO[str], sequence: str = "cold") -> IngestResult:
    """Read JSON Lines from *stream* into *sequence*. Returns what happened. Takes
    ``config=`` (``core/config.py``).

    Line by line, so a stream that stops halfway has already delivered every complete
    record before the break — which is the property JSON Lines was chosen for, and the
    reason the rest is simply a re-run.
    """
    from openoutsend.core.conf import TRANSPORT_RESEND, transport

    needs_unsubscribe_url = transport() == TRANSPORT_RESEND
    # The sequence's machine, found before a line is read: a sequence with no folder
    # stops the run with nothing stored.
    machine = machine_for(named(sequence))
    result = IngestResult()
    for number, line in enumerate(stream, start=1):
        line = line.strip()
        if not line:
            continue
        record = _parse(line, number, needs_unsubscribe_url)
        if record is None:
            result.skipped += 1
            continue
        _store(record, sequence, machine, result)
    return result


def _parse(line: str, number: int, needs_unsubscribe_url: bool = False) -> dict | None:
    """One line as a record, or None with the reason named on stderr.

    A record without a `lead_id` is malformed rather than merely odd: the key is what
    makes a re-ingest idempotent, and a row that cannot be keyed would be a duplicate
    every time the pipe ran.

    A resend install (``needs_unsubscribe_url``) also refuses a line with no
    `unsubscribe_url`, because it could never be sent: with no mailbox to read, the
    link is the only opt-out there is (``emails/sender.py``). A line that says `stop`
    is still taken — it ends a deal rather than mailing anyone.

    Unknown keys are kept, not rejected — the compatibility rule is that a receiver
    ignores what it does not know and the finder only ever adds, so a record from a
    newer producer has to land here intact.
    """
    try:
        record = json.loads(line)
    except json.JSONDecodeError as exc:
        logger.error("line %d skipped: not JSON (%s)", number, exc.msg)
        return None
    if not isinstance(record, dict):
        logger.error("line %d skipped: not a JSON object", number)
        return None
    if not str(record.get("lead_id") or "").strip():
        logger.error("line %d skipped: no lead_id", number)
        return None
    if record.get("start_at") is not None and _start_at(record) is None:
        logger.error("line %d skipped: start_at is not an ISO datetime", number)
        return None
    if record.get("stop") is not None and not isinstance(record["stop"], bool):
        logger.error("line %d skipped: stop is not true or false", number)
        return None
    if not _readable_timezone(record.get("timezone")):
        logger.error("line %d skipped: timezone %r is not an IANA zone name", number,
                     record["timezone"])
        return None
    if needs_unsubscribe_url and not record.get("unsubscribe_url") and record.get("stop") is not True:
        logger.error("line %d skipped: no unsubscribe_url, which a resend install sends "
                     "every email with", number)
        return None
    return record


def _readable_timezone(value) -> bool:
    """Whether *value* is absent, blank, or an IANA name the tz database can load.

    Only the name is checked, never translated: a country or an offset is not a zone,
    and turning one into a zone is the producer's call (``core/sending_window.py``).
    """
    from openoutsend.core.sending_window import load_zone

    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    return isinstance(value, str) and load_zone(value.strip()) is not None


def _start_at(record: dict) -> datetime | None:
    """The record's `start_at` as an aware datetime, or None if absent or unreadable.

    A value with no offset is read as UTC, the zone every producer's timestamps are in.
    """
    value = record.get("start_at")
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def _store(record: dict, sequence: str, machine, result: IngestResult) -> None:
    """Upsert one record's lead and its deal in *sequence*, and count what it turned out to be."""
    lead, address_changed = _upsert_lead(record)
    suppressed = _check_the_door(lead, address_changed)
    _upsert_deal(lead, sequence, machine, record, suppressed)

    result.stored += 1
    if suppressed:
        result.suppressed += 1


def _upsert_lead(record: dict) -> tuple[Lead, bool]:
    """The lead this record is about, created or corrected. Says whether its address moved.

    Only non-empty values are written. The record carries `null` for a field the
    producer was never told about — a name it could not resolve, an address that has
    not been bought yet — and letting that overwrite a value we already hold would
    turn every later run into data loss.
    """
    lead, created = Lead.objects.get_or_create(lead_id=str(record["lead_id"]).strip())

    incoming = {
        field: value.strip()
        for field in LEAD_FIELDS
        if isinstance(value := record.get(field), str) and value.strip()
    }
    if "email" in incoming:
        incoming["email"] = normalize(incoming["email"])

    changed = [field for field, value in incoming.items() if getattr(lead, field) != value]
    address_changed = "email" in changed and not created
    for field in changed:
        setattr(lead, field, incoming[field])
    if changed or created:
        lead.save()
    return lead, address_changed


def _check_the_door(lead: Lead, address_changed: bool) -> bool:
    """Is this person on the suppression list? Log the re-check when the address moved.

    The re-check is not a separate query — the door is asked about every row anyway —
    but it is worth a line when it fires, because a corrected address walking somebody
    back into the sendable set is the exact failure this rule exists to prevent, and
    silence would make the save look like nothing happened.
    """
    suppressed = is_suppressed(lead.email)
    if address_changed and suppressed:
        logger.warning("%s changed address into a suppressed one — staying suppressed", lead.public_id)
    return suppressed


def _upsert_deal(lead: Lead, sequence: str, machine, record: dict, suppressed: bool) -> Deal:
    """This lead's row in *sequence*, created or corrected.

    `reason` is refreshed on every arrival — that is the correction a re-ingest most
    often *is*. The state is not: a conversation that has started or ended is this
    side's own business, and a producer re-printing its whole export every night
    must never reset it. The one state ingest sets is the terminal one, and only
    downwards — and a deal that already reached it keeps the outcome it reached it
    with, exactly as `suppress_email` leaves one alone. Ending is not sendable, so
    there is nothing to enforce and nothing to overwrite.

    A new deal is started in its sequence's machine in the same transaction as its row,
    so no deal exists without a state. A suppressed one, or one piped with `stop`, is
    then ended by its own move, which leaves a move to `completed` in the log rather
    than a deal born ended.
    """
    with transaction.atomic():
        deal, created = Deal.objects.get_or_create(lead=lead, sequence=sequence)
        if created:
            machine.start(deal.pk)

    updated = []
    reason = (record.get("reason") or "").strip()
    if reason and deal.reason != reason:
        deal.reason = reason
        updated.append("reason")
    qualified_at = parse_datetime(str(record.get("qualified_at") or "")) if record.get("qualified_at") else None
    if qualified_at and deal.qualified_at != qualified_at:
        deal.qualified_at = qualified_at
        updated.append("qualified_at")
    updated += _merge_sequence_fields(deal, record)

    if updated:
        deal.save(update_fields=[*updated, "updated_at"])
    if (suppressed or deal.stop) and deal.state != COMPLETED:
        if suppressed:
            deal.outcome = Outcome.UNSUBSCRIBED
        machine.fire(deal.pk, entity=deal)
    return deal


def _merge_sequence_fields(deal: Deal, record: dict) -> list[str]:
    """Write the record's prompt fields, `start_at` and `stop` onto *deal*. Returns the columns changed.

    Latest wins key by key, and a null or blank value is *never told*, as for the
    lead's columns. `stop` is latest-wins too: the exporter derives it from its own
    state, so a `false` after a `true` is that state changing back.
    """
    changed = []
    incoming = {
        key: value for key, value in record.items()
        if key not in NOT_PROMPT_FIELDS and value is not None and value != ""
    }
    merged = {**deal.fields, **incoming}
    if merged != deal.fields:
        deal.fields = merged
        changed.append("fields")
    start_at = _start_at(record)
    if start_at and deal.start_at != start_at:
        deal.start_at = start_at
        changed.append("start_at")
    if isinstance(record.get("stop"), bool) and deal.stop != record["stop"]:
        deal.stop = record["stop"]
        changed.append("stop")
    return changed
