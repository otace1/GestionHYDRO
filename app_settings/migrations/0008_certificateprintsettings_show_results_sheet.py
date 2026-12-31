from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_settings', '0007_certificateprintsettings_report_metadata_visibility'),
    ]

    operations = [
        migrations.AddField(
            model_name='certificateprintsettings',
            name='show_results_sheet',
            field=models.BooleanField(default=False),
        ),
    ]
