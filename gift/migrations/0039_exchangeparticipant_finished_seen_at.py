from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('gift', '0038_changelog_exchange_curators'),
    ]

    operations = [
        migrations.AddField(
            model_name='exchangeparticipant',
            name='finished_seen_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
