"""A contact belongs to a product, and an address is unique per product. Its facts are one
list on it, in place of a table."""
import django.db.models.deletion
from django.db import migrations, models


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
        migrations.DeleteModel(name="Fact"),
        migrations.AddField(
            model_name="contact",
            name="product",
            field=models.CharField(default="", max_length=100),
            preserve_default=False,
        ),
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
