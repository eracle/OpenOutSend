"""Changes nothing: kept for its place in the migration graph."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0005_remove_deal_held_reply_reported_at"),
    ]

    operations = []
