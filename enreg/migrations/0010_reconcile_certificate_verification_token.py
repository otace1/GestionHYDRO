from django.db import migrations


def ensure_certificate_verification_token(apps, schema_editor):
    """Repair databases where 0004 is recorded but its column is absent."""
    cargo = apps.get_model('enreg', 'Cargaison')
    table = cargo._meta.db_table
    with schema_editor.connection.cursor() as cursor:
        columns = {
            column.name
            for column in schema_editor.connection.introspection.get_table_description(cursor, table)
        }
    if 'certificate_verification_token' not in columns:
        schema_editor.add_field(cargo, cargo._meta.get_field('certificate_verification_token'))


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('enreg', '0009_liquidationmodel_cargaison_code_labo_and_more'),
    ]

    operations = [
        migrations.RunPython(ensure_certificate_verification_token, migrations.RunPython.noop),
    ]
