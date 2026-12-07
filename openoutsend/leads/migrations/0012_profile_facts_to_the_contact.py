"""The facts extracted from a lead's profile join the ones on their contact.

``Lead.profile_summary`` is added to ``Contact.facts`` at the lead's address, after any
the contact has, and the field goes. A lead with no contact yet loses its facts: they
are extracted again before the next email the model writes them.
"""
from email.utils import parseaddr

from django.db import migrations


def profile_facts_to_the_contact(apps, schema_editor):
    Lead = apps.get_model("outsend_leads", "Lead")
    Contact = apps.get_model("outsend_emails", "Contact")
    for lead in Lead.objects.exclude(profile_summary={}).exclude(email="").order_by("pk"):
        address = parseaddr(lead.email)[1].strip().lower()
        contact = Contact.objects.filter(address=address).first()
        if contact is None:
            continue
        known = {fact["text"] for fact in contact.facts}
        contact.facts = contact.facts + [
            {"text": text, "learned_at": lead.created_at.isoformat()}
            for text in (lead.profile_summary or {}).get("facts") or [] if text not in known
        ]
        contact.save(update_fields=["facts"])


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_leads", "0011_conversing_is_closing"),
        ("outsend_emails", "0012_contact_facts"),
    ]

    operations = [
        migrations.RunPython(profile_facts_to_the_contact),
        migrations.RemoveField(model_name="lead", name="profile_summary"),
    ]
