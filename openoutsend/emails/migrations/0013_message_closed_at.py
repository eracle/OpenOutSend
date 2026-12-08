"""A message of theirs can be settled with no answer: when it was."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_emails", "0012_contact_facts"),
    ]

    operations = [
        migrations.AddField(
            model_name="message",
            name="closed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
