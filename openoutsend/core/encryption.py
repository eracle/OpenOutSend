"""Secrets kept in the store, encrypted: a mailbox's app password, a Resend API key.

A store can hold many boxes, and in Postgres it is shared with whatever else lives in
that database, so a credential is never written as plain text. ``EncryptedTextField``
encrypts on the way in and decrypts on the way out with Fernet (AES-128-CBC plus an
HMAC), so the code that logs in reads ``mailbox.password`` as it always has.

**The key.** The config's ``encryption_key`` names it, handed in or from
``OUTSEND_ENCRYPTION_KEY`` (a Fernet key: 32 url-safe base64 bytes,
``Fernet.generate_key()``). Left blank, the key is the file ``encryption.key``
in the state dir, written the first time a secret is stored, so a standalone install
needs nothing set. A host whose state dir does not outlive the process must hand the
key in. **A lost key is lost credentials**: what was stored with it can only be
entered again.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db import models

from openoutsend.core.config import ENV

KEY_ENV = ENV["encryption_key"]
KEY_FILE = "encryption.key"


# ── The key ───────────────────────────────────────────────────────


def key() -> bytes:
    """The Fernet key: the config's ``encryption_key`` (``OUTSEND_ENCRYPTION_KEY``), else
    the state dir's key file, made on first use."""
    from openoutsend.core.config import current
    from openoutsend.defaults import state_dir

    given = current().encryption_key.strip()
    if given:
        return given.encode()

    path = state_dir() / KEY_FILE
    if not path.exists():
        _write_new_key(path)
    return path.read_bytes().strip()


def _write_new_key(path: Path) -> None:
    """Write a fresh key to *path*, readable by its owner alone, unless another process
    wrote one first: theirs is kept, since secrets may already be stored with it.

    Written to a temporary file and linked into place, so no reader ever sees a half
    key, and the link fails rather than replacing a key already there.
    """
    from cryptography.fernet import Fernet

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".key-")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(Fernet.generate_key())
        os.chmod(temporary, 0o600)
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)


def _fernet():
    from cryptography.fernet import Fernet

    try:
        return Fernet(key())
    except ValueError as error:
        raise ImproperlyConfigured(
            f"{KEY_ENV} is not a Fernet key (32 url-safe base64 bytes): {error}") from None


# ── Encrypting and decrypting ─────────────────────────────────────


def encrypt(text: str) -> str:
    """*text* as a Fernet token."""
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    """The text *token* was made from. Raises ``ImproperlyConfigured`` when this key did
    not make it."""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise ImproperlyConfigured(
            f"a stored secret does not open with this install's key: {KEY_ENV} or the state "
            f"dir's {KEY_FILE} is not the one it was stored with") from None


class EncryptedTextField(models.TextField):
    """A text column stored as a Fernet token and read back as the text.

    Empty stays empty, so a blank is still a blank in the database. A token is new on
    every write, so the column can be stored but not looked up by value.
    """

    def from_db_value(self, value, expression, connection):
        return decrypt(value) if value else value

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value) if value else value
