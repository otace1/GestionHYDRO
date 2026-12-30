"""Read-only checks for conflicts before the release job runs migrations."""

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, migrations, router
from django.db.migrations.executor import MigrationExecutor


# These deployed operations inspect the schema before creating an object. Keep
# the list explicit so a future custom subclass is not silently treated as safe.
_EXISTING_SCHEMA_AWARE_OPERATIONS = {
    'hydrocarbures.migration_operations.CreateModelIfMissing',
    'hydrocarbures.migration_operations.AddFieldIfMissing',
    'hydrocarbures.migration_operations.AddIndexIfMissing',
    'enreg.migrations.0006_impression_query_indexes.AddFieldIfMissing',
    'enreg.migrations.0006_impression_query_indexes.AddIndexIfMissing',
    'enreg.migrations.0007_cargaison_payment_scope_index.AddFieldIfMissing',
    'enreg.migrations.0007_cargaison_payment_scope_index.AddIndexIfMissing',
}


def _handles_existing_schema(operation):
    operation_class = type(operation)
    return f'{operation_class.__module__}.{operation_class.__name__}' in _EXISTING_SCHEMA_AWARE_OPERATIONS


def pending_schema_conflicts(connection):
    """Find schema objects that a pending migration would try to create again."""
    executor = MigrationExecutor(connection)
    executor.loader.check_consistent_history(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    with connection.cursor() as cursor:
        tables = set(connection.introspection.table_names(cursor))

    conflicts = []
    columns_by_table = {}
    indexes_by_table = {}

    for migration, backwards in plan:
        if backwards:
            continue
        state = executor.loader.project_state((migration.app_label, migration.name), at_end=True)
        label = f'{migration.app_label}.{migration.name}'
        for operation in migration.operations:
            if _handles_existing_schema(operation):
                continue
            if isinstance(operation, migrations.CreateModel):
                model = state.apps.get_model(migration.app_label, operation.name)
                if router.allow_migrate_model(connection.alias, model) and model._meta.db_table in tables:
                    conflicts.append(f'{label}: table {model._meta.db_table} already exists')
            elif isinstance(operation, migrations.AddField):
                model = state.apps.get_model(migration.app_label, operation.model_name)
                if not router.allow_migrate_model(connection.alias, model):
                    continue
                field = model._meta.get_field(operation.name)
                table = field.remote_field.through._meta.db_table if field.many_to_many else model._meta.db_table
                if table not in tables:
                    continue
                if field.many_to_many:
                    conflicts.append(f'{label}: table {table} already exists')
                    continue
                if table not in columns_by_table:
                    with connection.cursor() as cursor:
                        columns_by_table[table] = {
                            column.name for column in connection.introspection.get_table_description(cursor, table)
                        }
                if field.column in columns_by_table[table]:
                    conflicts.append(f'{label}: column {table}.{field.column} already exists')
            elif isinstance(operation, migrations.AddIndex):
                model = state.apps.get_model(migration.app_label, operation.model_name)
                table = model._meta.db_table
                if not router.allow_migrate_model(connection.alias, model) or table not in tables:
                    continue
                if table not in indexes_by_table:
                    with connection.cursor() as cursor:
                        indexes_by_table[table] = connection.introspection.get_constraints(cursor, table)
                if operation.index.name in indexes_by_table[table]:
                    conflicts.append(f'{label}: index {operation.index.name} already exists on {table}')
    return len(plan), conflicts


class Command(BaseCommand):
    help = 'Check migration history and pending schema creations without modifying the database.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default='default', choices=connections)

    def handle(self, *args, **options):
        try:
            count, conflicts = pending_schema_conflicts(connections[options['database']])
        except Exception as exc:
            raise CommandError(f'Migration preflight could not validate the database: {exc}') from exc
        if conflicts:
            details = '\n'.join(f'  - {item}' for item in conflicts)
            raise CommandError(
                f'{len(conflicts)} migration conflict(s) found before applying changes:\n{details}\n'
                'Compare the existing schema and django_migrations history. Do not delete tables '
                'or fake a migration without verifying them.'
            )
        self.stdout.write(self.style.SUCCESS(f'Migration preflight passed ({count} pending migration(s)).'))
