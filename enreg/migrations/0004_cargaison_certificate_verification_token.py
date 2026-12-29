from django.db import migrations, models
from hydrocarbures.migration_operations import AddFieldIfMissing


class Migration(migrations.Migration):

    dependencies = [
        ('enreg', '0003_cargaison_date_resultat'),
    ]

    operations = [
        AddFieldIfMissing(
            model_name='cargaison',
            name='certificate_verification_token',
            field=models.CharField(blank=True, db_index=True, max_length=64, null=True, unique=True),
        ),
    ]
