"""A contact belongs to a product, and its facts become one list on it, in place of a table.

Every stored contact gets the product of the config the migration runs on
(``SiteConfig.product_key``, ``default`` when unset), and an address is unique per
product. Each contact's ``Fact`` rows are copied into ``Contact.facts`` in the order they
were learned. ``facts_read_from`` stays blank, so a profile is read into the list before
the next email the model writes them.
"""
import django.db.models.deletion
from django.db import migrations, models


def rows_to_list(apps, schema_editor):
    Contact = apps.get_model("outsend_emails", "Contact")
    Fact = apps.get_model("outsend_emails", "Fact")
    lists = {}
    for fact in Fact.objects.order_by("pk"):
        lists.setdefault(fact.contact_id, []).append(
            {"text": fact.text, "learned_at": fact.learned_at.isoformat()})
    for contact_id, facts in lists.items():
        Contact.objects.filter(pk=contact_id).update(facts=facts)


def give_contacts_the_product_in_force(apps, schema_editor):
    from openoutsend.core.config import current

    apps.get_model("outsend_emails", "Contact").objects.update(product=current().product_key)


class Migration(migrations.Migration):

    dependencies = [
        ("outsend_emails", "0011_mailbox_password_encrypted"),
    ]

    operations = [
        # The rows' way back to their contact was called ``facts`` too: give the name up
        # before the field takes it.
        migrations.AlterField(
            model_name="fact",
            name="contact",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+",
                                    to="outsend_emails.contact"),
        ),
        migrations.AddField(
            model_name="contact",
            name="facts",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="contact",
            name="facts_read_from",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.RunPython(rows_to_list),
        migrations.DeleteModel(name="Fact"),
        migrations.AddField(
            model_name="contact",
            name="product",
            field=models.CharField(default="", max_length=100),
            preserve_default=False,
        ),
        migrations.RunPython(give_contacts_the_product_in_force),
        migrations.AlterField(
            model_name="contact",
            name="address",
            field=models.CharField(max_length=320),
        ),
        migrations.AddIndex(
            model_name="contact",
            index=models.Index(fields=["address"], name="outsend_contact_address"),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.UniqueConstraint(fields=("product", "address"), name="uniq_product_address"),
        ),
    ]
