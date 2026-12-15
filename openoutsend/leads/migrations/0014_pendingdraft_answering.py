"""A reply's draft names the newest message the agent writing it was shown."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0013_suppression_cause"),
    ]

    operations = [
        migrations.AddField(
            model_name="pendingdraft",
            name="answering",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
    ]
