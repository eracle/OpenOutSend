# openoutsend/core/config.py
"""What this run sends with: one object, handed in by the caller or read from `OUTSEND_*`.

**Two ways in, one object.** A program that imports OpenOutSend hands its ``SiteConfig``
(or a dict of its fields) to ``openoutsend.setup(config=)``, and every call in the
process runs on it; a block that must run on another — a second campaign's — runs inside
``configured(other)``. The `outsend` CLI, a timer and OpenOutreach's wizard set
``OUTSEND_*`` instead, and with no config handed in, that is what every read sees
(``SiteConfig.from_env``). Inside, every read is ``current()``, so nothing below the
entry point knows which way it came.

**Handed in, never remembered.** There is no row: what an operator types is not this
program's to remember, and what makes that safe is `first_run.check_ready()`, which names
every missing value before any mail moves.

**What the pipeline *measures* still lives in the store** — the mailbox's spacing clock
and its learned capacity, the transport log, suppression. The line is who produced the
value, not whether it is a secret: a box's password is in the store, encrypted
(``core/encryption.py``), because connecting it is what produced the row.
"""
from __future__ import annotations

import dataclasses
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from openoutsend.core.conf import RESEND_DAILY_CAP, TRANSPORT_MAILBOX, TRANSPORTS

# What each field is read from when no config is handed in.
LLM_ENV = {
    "ai_model": "OUTSEND_AI_MODEL",
    "llm_api_key": "OUTSEND_LLM_API_KEY",
    "llm_api_base": "OUTSEND_LLM_API_BASE",
}

# `llm_api_base` is not among them: only the `openai_compatible` provider reads it, and
# that builder raises its own error naming it. Requiring it here would stop an Anthropic
# install over a value it never looks at.
REQUIRED_LLM_FIELDS = ("ai_model", "llm_api_key")

# What a message is written from.
MESSAGE_ENV = {
    "product_key": "OUTSEND_PRODUCT_KEY",
    "product_docs": "OUTSEND_PRODUCT_DOCS",
    "campaign_target": "OUTSEND_CAMPAIGN_TARGET",
    "booking_link": "OUTSEND_BOOKING_LINK",
}

# The product of an install that names none.
DEFAULT_PRODUCT_KEY = "default"

# `booking_link` is not among them: the prompt renders its whole block only when there
# is one, and an install that never offers a call is a normal install.
REQUIRED_MESSAGE_FIELDS = ("product_docs", "campaign_target")

# How it sends, and on whose clock.
SENDING_ENV = {
    "transport": "OUTSEND_TRANSPORT",
    "daily_cap": "OUTSEND_DAILY_CAP",
    "reply_to": "OUTSEND_REPLY_TO",
    "signature": "OUTSEND_SIGNATURE",
    "conversations": "OUTSEND_CONVERSATIONS",
    "enforce_warm_capacity": "OUTSEND_ENFORCE_WARM_CAPACITY",
    "enforce_work_hours": "OUTSEND_ENFORCE_WORK_HOURS",
    "enforce_weekend_pause": "OUTSEND_ENFORCE_WEEKEND_PAUSE",
    "operator_country": "OUTSEND_OPERATOR_COUNTRY",
    "operator_timezone": "OUTSEND_OPERATOR_TIMEZONE",
    "encryption_key": "OUTSEND_ENCRYPTION_KEY",
}

ENV = {**LLM_ENV, **MESSAGE_ENV, **SENDING_ENV}


@dataclass(frozen=True)
class SiteConfig:
    """The configuration this run was given.

    Frozen because nothing may write it: a value edited at runtime would live until the
    process ended and then be gone. Empty string rather than None for text — "unset" and
    "deliberately blank" are the same state to a prompt template.
    """

    # A pydantic-ai model identifier in `provider:model` form. The provider lives inside
    # this single string — there is no separate provider field to drift out of sync. A
    # bare name whose prefix is unambiguous (`gpt`/`o1`/`o3`→openai, `claude`→anthropic,
    # `gemini`→google) is also accepted; see core/llm.py:split_model_id.
    ai_model: str = ""
    llm_api_key: str = ""
    # Only consulted for the openai_compatible provider (OpenRouter / Together / Ollama / vLLM).
    llm_api_base: str = ""

    # Which product this run writes about. Contacts are kept per product
    # (`emails/contacts.py`), so it never changes once mail has gone out, while the
    # description below may be edited. An install that sells one thing needs none.
    product_key: str = DEFAULT_PRODUCT_KEY
    # What this install sells, and to whom — the two things the outreach agent cannot
    # write a message without.
    product_docs: str = ""
    campaign_target: str = ""
    # Never required: the prompt renders its whole booking block only when this is set.
    booking_link: str = ""

    # What the mail leaves through (`conf.py`, *Transport*): `mailbox` or `resend`.
    transport: str = TRANSPORT_MAILBOX
    # A resend box's first contacts a day; a mailbox's cap is measured instead.
    daily_cap: int = RESEND_DAILY_CAP
    # Where a resend install's mail is answered: an address on a domain whose MX is
    # Resend's Inbound. Blank: replies go to the From address and nothing reads them.
    reply_to: str = ""
    # The sign-off under every email, as many lines as it has (a name, a LinkedIn URL).
    # None: each box's own (`Mailbox.signature`). "": unsigned, whatever the box says. A
    # blank variable reads as unset, so only a config handed in can say "".
    signature: str | None = None
    # Whether a sequence ends in a conversation the model holds (`conf.py`, off).
    conversations: bool = False
    # The measured warmup ramp on a mailbox's first contacts (`emails/warmth.py`), off:
    # a mailbox may then make the rail, `conf.WARM_CEILING_SENDS`, a day.
    enforce_warm_capacity: bool = False
    # Two independent gates on a first email leaving, both on: the 08:00–20:00 hours,
    # and Saturday and Sunday shut. Split because an operator can want either alone.
    enforce_work_hours: bool = True
    enforce_weekend_pause: bool = True
    # ISO 3166 alpha-2: the local clock the sending window is measured in. Blank is UTC.
    operator_country: str = ""
    # An IANA zone that overrides the country's first zone (the Canary Islands are not
    # Madrid). Checked where it is read (`sending_window.operator_timezone`).
    operator_timezone: str = ""
    # The Fernet key a box's password is stored with (`core/encryption.py`). Blank: the
    # state dir's key file.
    encryption_key: str = ""

    def __post_init__(self):
        from openoutsend.errors import OutsendError

        transport = self.transport.strip().lower()
        if transport not in TRANSPORTS:
            raise OutsendError(f"transport ({ENV['transport']}) must be one of "
                               f"{', '.join(TRANSPORTS)}, not {self.transport!r}")
        reply_to = self.reply_to.strip().lower()
        if reply_to and "@" not in reply_to:
            raise OutsendError(f"reply_to ({ENV['reply_to']}) must be an email address, "
                               f"not {self.reply_to!r}")
        if self.daily_cap < 0:
            raise OutsendError(f"daily_cap ({ENV['daily_cap']}) must not be negative")
        product_key = self.product_key.strip()
        if not product_key:
            raise OutsendError(f"product_key ({ENV['product_key']}) must not be empty")
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "transport", transport)
        object.__setattr__(self, "reply_to", reply_to)

    @classmethod
    def from_env(cls) -> "SiteConfig":
        """This run's configuration, read from `OUTSEND_*`: what the CLI runs on."""
        given = {}
        for field in dataclasses.fields(cls):
            raw = os.environ.get(ENV[field.name])
            if raw is not None and raw.strip():
                given[field.name] = _parsed(field, raw.strip())
        return cls(**given)

    @classmethod
    def of(cls, config: "SiteConfig | Mapping") -> "SiteConfig":
        """*config* as a ``SiteConfig``: itself, or one built from a dict of its fields.
        An unknown key raises ``TypeError``, so a misspelled field is not ignored."""
        return config if isinstance(config, cls) else cls(**config)


def _parsed(field, raw: str):
    """One environment value as *field*'s type."""
    from openoutsend.errors import OutsendError

    if field.type == "bool":
        return raw.lower() not in {"0", "false", "no", "off"}
    if field.type == "int":
        if not raw.isdigit():
            raise OutsendError(f"{ENV[field.name]} must be a whole number, not {raw!r}")
        return int(raw)
    return raw


# ── The config in force ───────────────────────────────────────────

_process_default: SiteConfig | None = None
_active: ContextVar[SiteConfig | None] = ContextVar("openoutsend_config", default=None)


def current() -> SiteConfig:
    """The config this call runs on: the block's (``configured``), else the process's
    (``set_default``), else `OUTSEND_*`."""
    return _active.get() or _process_default or SiteConfig.from_env()


def set_default(config: SiteConfig | Mapping | None) -> None:
    """Make *config* what every call in this process runs on, outside a ``configured``
    block. ``None`` goes back to `OUTSEND_*`. ``openoutsend.setup(config=)`` calls it."""
    global _process_default
    _process_default = None if config is None else SiteConfig.of(config)


@contextmanager
def configured(config: SiteConfig | Mapping) -> Iterator[None]:
    """Run the block on *config* (a ``SiteConfig`` or a dict of its fields)."""
    token = _active.set(SiteConfig.of(config))
    try:
        yield
    finally:
        _active.reset(token)


def missing_llm_config(config: SiteConfig) -> list[str]:
    """The required model fields this run was not given."""
    return [field for field in REQUIRED_LLM_FIELDS if not getattr(config, field)]


def missing_message_config(config: SiteConfig) -> list[str]:
    """The fields a message cannot be written without, and that this run lacks."""
    return [field for field in REQUIRED_MESSAGE_FIELDS if not getattr(config, field)]
