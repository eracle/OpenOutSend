"""A deal's state is kept in its machine's tables (`agentic_fsm`), so the column goes."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0007_lead_timezone"),
        ("agentic_fsm", "0001_initial"),
    ]
    run_before = [("agentic_fsm", "0002_only_real_moves")]

    operations = [
        migrations.RemoveIndex(model_name="deal", name="deal_state_idx"),
        migrations.RemoveField(model_name="deal", name="state"),
    ]
