"""Changes nothing: kept for its place in the migration graph."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_emails", "0005_resend_transport"),
    ]

    operations = []
