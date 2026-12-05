"""What a host project must put in its settings for `openoutsend`'s apps to run.

This repo's own `settings.py` is one host; OpenOutreach, which installs these apps in
its registry next to OpenOutFind's, is another. Both take `APPS` from here. What the
apps run *with* is not a setting at all: it is the config a call is handed, or
`OUTSEND_*` (`core/config.py`), read on every call rather than once at import.

Only what the *apps* need belongs here. `SECRET_KEY`, `DATABASES` and the rest are the
host's own business — as is `AUTH_USER_MODEL`, which `emails/models/maillog.py` reads
but which every Django project already has; the requirement it does carry is that
`django.contrib.auth` be installed.
"""
from __future__ import annotations

import os
from pathlib import Path

#: The apps, in dependency order, for a host's `INSTALLED_APPS`. `django.contrib.auth`
#: must be installed too — `emails.Message` points at `AUTH_USER_MODEL`.
APPS = [
    # The deal machine's state and log (`leads/lifecycle.py`), before the apps that move it.
    "agentic_fsm.backends.django",
    "openoutsend.core",
    "openoutsend.leads",
    "openoutsend.emails",
]


def state_dir() -> Path:
    """The root everything this install writes hangs off.

    `OUTSEND_HOME` overrides it, which is what makes a throwaway store possible
    without a second copy of every path below it.
    """
    return Path(os.environ.get("OUTSEND_HOME") or Path.home() / ".openoutsend").expanduser()


def database_path() -> Path:
    """The SQLite file. `OUTSEND_DB` names another one — for a scratch run, or a second store."""
    override = os.environ.get("OUTSEND_DB")
    return Path(override).expanduser() if override else state_dir() / "data" / "db.sqlite3"


def database() -> dict:
    """The store, as Django's ``DATABASES["default"]``.

    The SQLite file by default. ``OUTSEND_DATABASE_URL`` (``postgres://user:pass@host:5432/name``,
    query parameters passed on as connection options, e.g. ``?sslmode=require``) puts it
    in Postgres instead — for an install whose mail history must outlive the machine it
    runs on. Postgres needs the ``postgres`` extra: ``openoutsend[postgres]``.
    """
    url = os.environ.get("OUTSEND_DATABASE_URL", "").strip()
    if url:
        return postgres_database(url)
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(path),
        # WAL, so `outsend` can read while a send pass writes.
        "OPTIONS": {"init_command": "PRAGMA journal_mode=WAL;"},
    }


def postgres_database(url: str) -> dict:
    """``DATABASES["default"]`` for a ``postgres://`` URL. Raises ``ImproperlyConfigured``."""
    from urllib.parse import parse_qsl, unquote, urlsplit

    from django.core.exceptions import ImproperlyConfigured

    parts = urlsplit(url)
    name = unquote(parts.path.lstrip("/"))
    if parts.scheme not in {"postgres", "postgresql"} or not parts.hostname or not name:
        raise ImproperlyConfigured(
            "OUTSEND_DATABASE_URL must be postgres://user:password@host[:port]/database")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name,
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname,
        "PORT": str(parts.port or ""),
        "OPTIONS": dict(parse_qsl(parts.query)),
    }
