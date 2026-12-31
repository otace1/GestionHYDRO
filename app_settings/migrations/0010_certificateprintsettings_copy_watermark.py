from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_settings', '0009_certificateprintsettings_report_copy_count'),
    ]

    operations = [
        migrations.AddField(
            model_name='certificateprintsettings',
            name='show_copy_watermark',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='certificateprintsettings',
            name='copy_watermark_text',
            field=models.CharField(blank=True, default='COPIE', max_length=32),
        ),
    ]
