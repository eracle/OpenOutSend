"""Changes nothing: kept for its place in the migration graph."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0010_outcome_sent"),
        ("agentic_fsm", "0003_no_step_name"),
    ]

    operations = []
