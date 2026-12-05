from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('outsend_emails', '0010_facts'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='answers',
            field=models.BooleanField(default=True),
        ),
    ]
