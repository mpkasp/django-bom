from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bom', '0074_apitoken_level_set_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='usermeta',
            name='email_verified_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
