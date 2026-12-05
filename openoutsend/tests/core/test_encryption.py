"""A mailbox's secret is stored encrypted and read back as itself."""
import importlib
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import connection

from openoutsend.core import encryption
from openoutsend.emails.models import Mailbox

migration = importlib.import_module("openoutsend.emails.migrations.0011_mailbox_password_encrypted")


@pytest.fixture
def given_key(monkeypatch):
    """A key in ``OUTSEND_ENCRYPTION_KEY``, as a host sets it."""
    key = Fernet.generate_key().decode()
    monkeypatch.setenv(encryption.KEY_ENV, key)
    return key


def _stored(box) -> str:
    """What the column holds for *box*, as the database has it."""
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT password FROM {Mailbox._meta.db_table} WHERE id = %s", [box.pk])
        return cursor.fetchone()[0]


# ── The key ───────────────────────────────────────────────────────


def test_the_variable_names_the_key(given_key):
    assert encryption.key() == given_key.encode()


def test_with_no_variable_a_key_file_is_made_once_and_kept(monkeypatch, tmp_path):
    monkeypatch.delenv(encryption.KEY_ENV, raising=False)
    monkeypatch.setenv("OUTSEND_HOME", str(tmp_path))

    first = encryption.key()

    path = tmp_path / encryption.KEY_FILE
    assert path.read_bytes().strip() == first
    assert path.stat().st_mode & 0o777 == 0o600
    assert encryption.key() == first
    assert [p.name for p in tmp_path.iterdir()] == [encryption.KEY_FILE]


def test_a_key_that_is_not_fernet_is_refused(monkeypatch):
    monkeypatch.setenv(encryption.KEY_ENV, "not-a-key")

    with pytest.raises(ImproperlyConfigured, match="not a Fernet key"):
        encryption.encrypt("secret")


# ── The field ─────────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_password_is_stored_encrypted_and_read_back(given_key):
    box = Mailbox.objects.create(username="a@corp.com", from_address="a@corp.com",
                                 password="app-password")

    assert "app-password" not in _stored(box)
    assert Fernet(given_key).decrypt(_stored(box).encode()) == b"app-password"
    assert Mailbox.objects.get(pk=box.pk).password == "app-password"


@pytest.mark.django_db
def test_a_password_stored_with_another_key_does_not_open(monkeypatch, given_key):
    box = Mailbox.objects.create(username="a@corp.com", from_address="a@corp.com",
                                 password="app-password")
    monkeypatch.setenv(encryption.KEY_ENV, Fernet.generate_key().decode())

    with pytest.raises(ImproperlyConfigured, match="does not open"):
        Mailbox.objects.get(pk=box.pk)


# ── The migration ─────────────────────────────────────────────────


@pytest.mark.django_db
def test_the_migration_encrypts_a_plain_password_where_it_lies(given_key):
    box = Mailbox.objects.create(username="a@corp.com", from_address="a@corp.com",
                                 password="placeholder")
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {Mailbox._meta.db_table} SET password = %s WHERE id = %s",
                       ["plain-password", box.pk])

    # The functions read only the editor's connection; SQLite opens no schema editor
    # inside the test's transaction.
    editor = SimpleNamespace(connection=connection)

    migration.encrypt_passwords(apps, editor)
    assert _stored(box) != "plain-password"
    assert Mailbox.objects.get(pk=box.pk).password == "plain-password"

    migration.decrypt_passwords(apps, editor)
    assert _stored(box) == "plain-password"


@pytest.mark.django_db
def test_the_migration_run_twice_encrypts_once(given_key):
    box = Mailbox.objects.create(username="a@corp.com", from_address="a@corp.com",
                                 password="placeholder")
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {Mailbox._meta.db_table} SET password = %s WHERE id = %s",
                       ["plain-password", box.pk])
    editor = SimpleNamespace(connection=connection)

    migration.encrypt_passwords(apps, editor)
    once = _stored(box)
    migration.encrypt_passwords(apps, editor)

    assert _stored(box) == once
    assert Mailbox.objects.get(pk=box.pk).password == "plain-password"
