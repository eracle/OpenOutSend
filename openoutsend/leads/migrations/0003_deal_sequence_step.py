from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0002_pendingdraft"),
        ("outsend_emails", "0003_message_prompt_step"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="deal",
            name="chat_summary",
        ),
        migrations.AddField(
            model_name="deal",
            name="sequence",
            field=models.CharField(default="cold", max_length=500),
        ),
        migrations.AddField(
            model_name="deal",
            name="step",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]
