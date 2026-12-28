from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('enreg', '0003_cargaison_date_resultat'),
    ]

    operations = [
        migrations.AddField(
            model_name='cargaison',
            name='certificate_verification_token',
            field=models.CharField(blank=True, db_index=True, max_length=64, null=True, unique=True),
        ),
    ]
