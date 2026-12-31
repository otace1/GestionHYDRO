from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_settings', '0008_certificateprintsettings_show_results_sheet'),
    ]

    operations = [
        migrations.AddField(
            model_name='certificateprintsettings',
            name='report_copy_count',
            field=models.PositiveSmallIntegerField(
                default=1, validators=[MinValueValidator(1), MaxValueValidator(10)],
            ),
        ),
    ]
