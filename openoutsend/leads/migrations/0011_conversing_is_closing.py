"""Rename the deal machines' `conversing` state to `closing`.

A reply is answered in whatever state a deal rests, so the state after a sequence's
last step is a plain wait (`leads/lifecycle.py`). The name is a string in the deal
machines' rows: each deal's current state, the log's `from_state` and `to_state`, and
the `to` of a logged turn. Reversed, they are renamed back.
"""
from django.db import migrations

MACHINE_PREFIX = "deal-"


def rename(old: str, new: str):
    def run(apps, schema_editor):
        CurrentState = apps.get_model("agentic_fsm", "CurrentState")
        LogEntry = apps.get_model("agentic_fsm", "LogEntry")
        CurrentState.objects.filter(machine__startswith=MACHINE_PREFIX, state=old).update(state=new)
        log = LogEntry.objects.filter(machine__startswith=MACHINE_PREFIX)
        log.filter(from_state=old).update(from_state=new)
        for entry in log.filter(to_state=old):
            entry.to_state = new
            if isinstance(entry.decision, dict) and entry.decision.get("to") == old:
                entry.decision = {**entry.decision, "to": new}
            entry.save(update_fields=["to_state", "decision"])

    return run


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0010_outcome_sent"),
        ("agentic_fsm", "0003_no_step_name"),
    ]

    operations = [
        migrations.RunPython(rename("conversing", "closing"), rename("closing", "conversing")),
    ]
