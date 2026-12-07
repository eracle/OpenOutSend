"""A mailbox's password is kept encrypted (``core/encryption.py``), in a text column wide
enough for a Fernet token."""
from django.db import migrations

import openoutsend.core.encryption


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
    ]
