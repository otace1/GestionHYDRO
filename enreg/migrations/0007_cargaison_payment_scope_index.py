from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('enreg', '0006_impression_query_indexes'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='cargaison',
            index=models.Index(
                fields=['entrepot', 'controlLiquidation', 'partialLiquidattion', '-dateheurecargaison', '-idcargaison'],
                name='cg_pay_scope_date_idx',
            ),
        ),
    ]
