"""Schema operations that tolerate an imported or partially migrated MySQL DB.

These operations always update Django's migration state. Database changes are
limited to schema objects that are absent, so retrying after non-transactional
MySQL DDL does not fail with duplicate column, table, or index errors.
"""

from django.db import migrations


def _columns(schema_editor, table):
    with schema_editor.connection.cursor() as cursor:
        return {
            column.name for column in schema_editor.connection.introspection.get_table_description(cursor, table)
        }


def _constraints(schema_editor, table):
    with schema_editor.connection.cursor() as cursor:
        return schema_editor.connection.introspection.get_constraints(cursor, table)


def _has_rows(schema_editor, table):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f'SELECT 1 FROM {schema_editor.quote_name(table)} LIMIT 1')
        return cursor.fetchone() is not None


class CreateModelIfMissing(migrations.CreateModel):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        existing_tables = schema_editor.connection.introspection.table_names()
        if model._meta.db_table not in existing_tables:
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        for field in model._meta.local_fields:
            if field.column not in _columns(schema_editor, model._meta.db_table):
                schema_editor.add_field(model, field)


class AddFieldIfMissing(migrations.AddField):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        field = model._meta.get_field(self.name)
        if field.column not in _columns(schema_editor, model._meta.db_table):
            return super().database_forwards(app_label, schema_editor, from_state, to_state)


class AddIndexIfMissing(migrations.AddIndex):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        if self.index.name not in _constraints(schema_editor, model._meta.db_table):
            return super().database_forwards(app_label, schema_editor, from_state, to_state)


class RenameIndexIfNeeded(migrations.RenameIndex):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        constraints = _constraints(schema_editor, model._meta.db_table)
        if self.new_name in constraints:
            return
        if self.old_name in constraints:
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        for index in model._meta.indexes:
            if index.name == self.new_name:
                schema_editor.add_index(model, index)
                return


class AlterFieldIfEmpty(migrations.AlterField):
    """Avoid unplanned table rebuilds of imported operational data."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        if not _has_rows(schema_editor, model._meta.db_table):
            return super().database_forwards(app_label, schema_editor, from_state, to_state)


class AlterUniqueTogetherIfEmpty(migrations.AlterUniqueTogether):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        if not _has_rows(schema_editor, model._meta.db_table):
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
