from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ('enreg', '0004_cargaison_certificate_verification_token'),
    ]

    operations = [
        migrations.CreateModel(
            name='DossierSequence',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('year', models.PositiveSmallIntegerField()),
                ('last_number', models.PositiveIntegerField(default=0)),
                ('ville', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='enreg.ville')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('ville', 'year'), name='unique_dossier_city_year')],
            },
        ),
    ]
