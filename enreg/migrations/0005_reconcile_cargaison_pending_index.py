from django.db import migrations, models


INDEX_NAME = 'enreg_carga_etat_289f43_idx'


def ensure_pending_index(apps, schema_editor):
    """Restore an index declared in 0001 on databases whose schema lacks it."""
    cargo = apps.get_model('enreg', 'Cargaison')
    with schema_editor.connection.cursor() as cursor:
        indexes = schema_editor.connection.introspection.get_constraints(
            cursor, cargo._meta.db_table
        )
    if INDEX_NAME in indexes:
        return

    schema_editor.add_index(
        cargo,
        models.Index(
            fields=['etat', 'entrepot', '-dateheurecargaison', '-idcargaison'],
            name=INDEX_NAME,
        ),
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('enreg', '0004_cargaison_certificate_verification_token'),
    ]

    operations = [
        migrations.RunPython(ensure_pending_index, migrations.RunPython.noop),
    ]
