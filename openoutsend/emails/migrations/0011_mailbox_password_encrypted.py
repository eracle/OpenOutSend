"""A mailbox's password is kept encrypted (``core/encryption.py``).

The column becomes text, wide enough for a Fernet token, and every password already
stored is encrypted where it lies. Read and written with SQL of its own, because the
field reads every value back as a token and the stored ones are not tokens yet.
"""

from django.db import migrations

import openoutsend.core.encryption


def _rewrite(apps, schema_editor, convert):
    """Pass each stored password through *convert*, in place."""
    table = schema_editor.connection.ops.quote_name(
        apps.get_model("outsend_emails", "Mailbox")._meta.db_table)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"SELECT id, password FROM {table} WHERE password <> ''")
        rows = cursor.fetchall()
        for pk, password in rows:
            cursor.execute(f"UPDATE {table} SET password = %s WHERE id = %s",
                           [convert(password), pk])


def encrypt_passwords(apps, schema_editor):
    _rewrite(apps, schema_editor, openoutsend.core.encryption.encrypt)


def decrypt_passwords(apps, schema_editor):
    _rewrite(apps, schema_editor, openoutsend.core.encryption.decrypt)


class Migration(migrations.Migration):

    dependencies = [
        ('outsend_emails', '0010_facts'),
    ]

    operations = [
        migrations.AlterField(
            model_name='mailbox',
            name='password',
            field=openoutsend.core.encryption.EncryptedTextField(),
        ),
        migrations.RunPython(encrypt_passwords, decrypt_passwords),
    ]
