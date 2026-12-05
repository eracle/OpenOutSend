from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('outsend_emails', '0011_message_answers'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='message',
            name='answers',
        ),
    ]
