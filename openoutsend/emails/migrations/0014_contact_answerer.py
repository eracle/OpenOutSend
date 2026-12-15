"""A contact names who answers them, in whatever thread they write."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_emails", "0013_message_closed_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="contact",
            name="answerer_machine",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="contact",
            name="answerer_entity",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddIndex(
            model_name="contact",
            index=models.Index(fields=["answerer_machine", "answerer_entity"], name="outsend_contact_answerer"),
        ),
    ]
