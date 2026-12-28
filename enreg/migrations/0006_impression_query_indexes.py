from django.db import migrations, models


class AddFieldIfMissing(migrations.AddField):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        field = model._meta.get_field(self.name)
        with schema_editor.connection.cursor() as cursor:
            columns = {
                column.name for column in schema_editor.connection.introspection.get_table_description(
                    cursor, model._meta.db_table
                )
            }
        if field.column not in columns:
            super().database_forwards(app_label, schema_editor, from_state, to_state)


class AddIndexIfMissing(migrations.AddIndex):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        with schema_editor.connection.cursor() as cursor:
            constraints = schema_editor.connection.introspection.get_constraints(
                cursor, model._meta.db_table
            )
        if self.index.name not in constraints:
            super().database_forwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('enreg', '0005_reconcile_cargaison_pending_index'),
    ]

    operations = [
        AddFieldIfMissing(
            model_name='cargaison',
            name='date_reception_labo',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        AddIndexIfMissing(
            model_name='cargaison',
            index=models.Index(fields=['entrepot', 'date_reception_labo', 'idcargaison'], name='cg_ent_recv_id_idx'),
        ),
        AddIndexIfMissing(
            model_name='impressionresultat',
            index=models.Index(fields=['isPrinted', 'idcargaison'], name='imp_print_cargo_idx'),
        ),
        AddIndexIfMissing(
            model_name='impressionresultat',
            index=models.Index(fields=['printDate', 'idcargaison'], name='imp_date_cargo_idx'),
        ),
    ]
