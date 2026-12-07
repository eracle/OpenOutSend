"""The facts about a lead are kept on their contact, so the lead's own field goes."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0011_conversing_is_closing"),
        ("outsend_emails", "0012_contact_facts"),
    ]

    operations = [
        migrations.RemoveField(model_name="lead", name="profile_summary"),
    ]
