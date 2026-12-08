"""Why an address is suppressed is a cause a deal's ending can be read from. How a deal ended
is its state, so `Deal.outcome` loses its choices: it only says how the deals resting in
`completed` ended.

An address already on the list is taken for an opt-out: its reason is free text.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0012_profile_facts_to_the_contact"),
    ]

    operations = [
        migrations.AddField(
            model_name="suppression",
            name="cause",
            field=models.CharField(
                choices=[("unsubscribed", "They asked to stop"), ("undeliverable", "Nobody is at the address")],
                default="unsubscribed", max_length=20),
        ),
        migrations.AlterField(
            model_name="deal",
            name="outcome",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
    ]
