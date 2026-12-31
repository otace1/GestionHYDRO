from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_settings', '0006_certificateprintsettings_optional_decision_rule'),
    ]

    operations = [
        migrations.AddField(
            model_name='certificateprintsettings',
            name='show_report_issuance_place',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='certificateprintsettings',
            name='show_report_issuance_date',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='certificateprintsettings',
            name='show_test_date',
            field=models.BooleanField(default=True),
        ),
    ]
