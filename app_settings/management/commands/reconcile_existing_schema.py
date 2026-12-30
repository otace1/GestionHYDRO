"""Reconcile fully present structural schema changes with migration history.

Only verifiable structural operations are supported. Incomplete schemas are
never recorded as migrated. The command does not run DDL.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, migrations, router
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder

from .reconcile_initial_migration import _verify_table


def verify_existing_migration(connection, loader, key):
    migration = loader.disk_migrations[key]
    if not migration.operations or any(
        not isinstance(operation, (migrations.CreateModel, migrations.AddField, migrations.AddIndex))
        for operation in migration.operations
    ):
        return 'unsupported', []

    state = loader.project_state(key, at_end=True)
    with connection.cursor() as cursor:
        existing_tables = set(connection.introspection.table_names(cursor))

    objects = []
    models_to_check = {}
    indexes_to_check = []
    for operation in migration.operations:
        model = state.apps.get_model(
            key[0], operation.name if isinstance(operation, migrations.CreateModel) else operation.model_name
        )
        if not router.allow_migrate_model(connection.alias, model):
            continue
        table = model._meta.db_table
        models_to_check[table] = model
        if isinstance(operation, migrations.CreateModel):
            objects.append(('table', table, None))
            for field in model._meta.local_many_to_many:
                through = field.remote_field.through
                if through._meta.auto_created:
                    objects.append(('table', through._meta.db_table, None))
                    models_to_check[through._meta.db_table] = through
        elif isinstance(operation, migrations.AddField):
            field = model._meta.get_field(operation.name)
            if field.many_to_many:
                through = field.remote_field.through
                if not through._meta.auto_created:
                    return 'unsupported', []
                objects.append(('table', through._meta.db_table, None))
                models_to_check[through._meta.db_table] = through
            else:
                objects.append(('column', table, field.column))
        else:
            if not operation.index.fields or operation.index.expressions or operation.index.condition:
                return 'unsupported', []
            objects.append(('index', table, operation.index.name))
            indexes_to_check.append((table, operation.index))

    if not objects:
        return 'unsupported', []

    columns = {}
    constraints = {}
    present = []
    absent = []
    for kind, table, column in objects:
        label = table if kind == 'table' else f'{table}.{column}'
        if kind == 'table':
            exists = table in existing_tables
        elif table not in existing_tables:
            exists = False
        elif kind == 'column':
            if table not in columns:
                with connection.cursor() as cursor:
                    columns[table] = {
                        item.name for item in connection.introspection.get_table_description(cursor, table)
                    }
            exists = column in columns[table]
        elif table not in existing_tables:
            exists = False
        else:
            if table not in constraints:
                with connection.cursor() as cursor:
                    constraints[table] = connection.introspection.get_constraints(cursor, table)
            exists = column in constraints[table]
        (present if exists else absent).append(label)

    if not present:
        return 'absent', absent
    if absent:
        raise CommandError(
            f'{key[0]}.{key[1]} is only partially present. '
            f'Present: {present}; missing: {absent}. Inspect and repair the schema before migration.'
        )
    for table, model in models_to_check.items():
        _verify_table(connection, model, table)
    for table, index in indexes_to_check:
        if table not in constraints:
            with connection.cursor() as cursor:
                constraints[table] = connection.introspection.get_constraints(cursor, table)
        actual = constraints[table][index.name]
        model = models_to_check[table]
        expected_columns = [model._meta.get_field(name).column for name in index.fields]
        if actual.get('columns') != expected_columns or not actual.get('index'):
            raise CommandError(f'{table}: index {index.name} does not match the migration.')
    return 'verified', present


def reconcile_existing_schema(connection, *, record=False):
    """Reconcile any fully verified structural migrations in dependency order."""
    executor = MigrationExecutor(connection)
    loader = executor.loader
    loader.check_consistent_history(connection)
    plan = executor.migration_plan(loader.graph.leaf_nodes())
    applied = set(loader.applied_migrations)
    verified = []
    recorder = MigrationRecorder(connection) if record else None
    for migration, backwards in plan:
        if backwards:
            continue
        key = (migration.app_label, migration.name)
        if any(node.key not in applied for node in loader.graph.node_map[key].parents):
            continue
        status, objects = verify_existing_migration(connection, loader, key)
        if status != 'verified':
            continue
        verified.append((key, objects))
        if record:
            recorder.record_applied(*key)
            applied.add(key)
    return verified


class Command(BaseCommand):
    help = 'Verify and reconcile existing structural schema migrations without changing tables.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default='default', choices=connections)
        parser.add_argument('--record', action='store_true')

    def handle(self, *args, **options):
        verified = reconcile_existing_schema(connections[options['database']], record=options['record'])
        for key, objects in verified:
            action = 'Recorded' if options['record'] else 'Verified'
            self.stdout.write(self.style.SUCCESS(f'{action} {key[0]}.{key[1]}: {objects}'))
        if not verified:
            self.stdout.write('No existing structural migration needs reconciliation.')
