from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('enreg', '0005_reconcile_cargaison_pending_index'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='cargaison',
            index=models.Index(fields=['entrepot', 'date_reception_labo', 'idcargaison'], name='cg_ent_recv_id_idx'),
        ),
        migrations.AddIndex(
            model_name='impressionresultat',
            index=models.Index(fields=['isPrinted', 'idcargaison'], name='imp_print_cargo_idx'),
        ),
        migrations.AddIndex(
            model_name='impressionresultat',
            index=models.Index(fields=['printDate', 'idcargaison'], name='imp_date_cargo_idx'),
        ),
    ]
