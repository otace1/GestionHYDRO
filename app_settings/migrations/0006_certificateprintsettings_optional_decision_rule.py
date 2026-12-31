from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_settings', '0005_certificateprintsettings_inspection_arrival_heading_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='certificateprintsettings',
            name='decision_rule',
            field=models.CharField(
                blank=True,
                default='La règle de décision de conformité est celle dite de "simple acceptation (W=O)"',
                max_length=255,
            ),
        ),
    ]
