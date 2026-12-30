"""Reconcile an imported initial schema with Django's migration recorder.

This command never creates, drops, or alters application tables. Recording an
existing migration requires an explicit flag after a read-only schema check.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, migrations, models, router
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder


def _expected_type(field):
    if field.get_internal_type() in {'FileField', 'ImageField'}:
        return 'CharField'
    if field.is_relation and field.many_to_one:
        target_type = field.target_field.get_internal_type()
        return {
            'AutoField': 'IntegerField',
            'BigAutoField': 'BigIntegerField',
            'SmallAutoField': 'SmallIntegerField',
        }.get(target_type, target_type)
    return field.get_internal_type()


def _verify_table(connection, model, table):
    with connection.cursor() as cursor:
        columns = {
            column.name: column
            for column in connection.introspection.get_table_description(cursor, table)
        }
        constraints = connection.introspection.get_constraints(cursor, table)

    for field in model._meta.local_fields:
        column = columns.get(field.column)
        if column is None:
            raise CommandError(f'{table}: missing column {field.column}.')
        actual_type = connection.introspection.get_field_type(column.type_code, column)
        expected_type = _expected_type(field)
        # MySQL reports its tinyint-backed Django BooleanField as IntegerField.
        allowed_types = {expected_type}
        if expected_type == 'BooleanField':
            allowed_types.add('IntegerField')
        if actual_type not in allowed_types:
            raise CommandError(
                f'{table}.{field.column}: expected {expected_type}, found {actual_type}.'
            )
        if expected_type == 'CharField' and column.internal_size is not None:
            if column.internal_size != field.max_length:
                raise CommandError(f'{table}.{field.column}: character length does not match.')
        if expected_type == 'DecimalField' and column.precision is not None:
            if (column.precision, column.scale) != (field.max_digits, field.decimal_places):
                raise CommandError(f'{table}.{field.column}: decimal precision does not match.')
        if column.null_ok is not None and bool(column.null_ok) != bool(field.null):
            raise CommandError(f'{table}.{field.column}: nullability does not match.')
        if field.unique and not field.primary_key and not any(
            item.get('unique') and item.get('columns') == [field.column]
            for item in constraints.values()
        ):
            raise CommandError(f'{table}.{field.column}: unique constraint is missing.')
        if field.db_index and not field.unique and not any(
            item.get('index') and field.column in item.get('columns', [])
            for item in constraints.values()
        ):
            raise CommandError(f'{table}.{field.column}: index is missing.')
        if field.is_relation and field.many_to_one and field.db_constraint and not any(
            item.get('foreign_key') and field.column in item.get('columns', [])
            for item in constraints.values()
        ):
            raise CommandError(f'{table}.{field.column}: foreign key is missing.')

    pk_columns = {field.column for field in model._meta.local_fields if field.primary_key}
    if pk_columns and not any(
        item.get('primary_key') and set(item.get('columns', [])) == pk_columns
        for item in constraints.values()
    ):
        raise CommandError(f'{table}: primary key does not match.')
    for constraint in model._meta.constraints:
        actual = constraints.get(constraint.name)
        if actual is None or (isinstance(constraint, models.UniqueConstraint) and not actual.get('unique')):
            raise CommandError(f'{table}: missing constraint {constraint.name}.')
    for field_names in model._meta.unique_together:
        expected = {model._meta.get_field(name).column for name in field_names}
        if not any(item.get('unique') and set(item.get('columns', [])) == expected
                   for item in constraints.values()):
            raise CommandError(f'{table}: missing unique constraint on {sorted(expected)}.')


def verify_initial_migration(connection, app_label, migration_name):
    loader = MigrationLoader(connection)
    loader.check_consistent_history(connection)
    key = (app_label, migration_name)
    migration = loader.disk_migrations.get(key)
    if migration is None or migration.initial is not True:
        raise CommandError('Select an existing migration explicitly marked initial=True.')
    if key in loader.applied_migrations:
        return 'applied', []
    if not migration.operations or any(
        not isinstance(operation, migrations.CreateModel) for operation in migration.operations
    ):
        raise CommandError('Only initial migrations containing CreateModel operations are supported.')
    state = loader.project_state(key, at_end=True)
    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
    models = [state.apps.get_model(app_label, operation.name) for operation in migration.operations]
    tables = []
    for model in models:
        if not router.allow_migrate_model(connection.alias, model):
            continue
        tables.append((model._meta.db_table, model))
        for field in model._meta.local_many_to_many:
            through = field.remote_field.through
            if through._meta.auto_created:
                tables.append((through._meta.db_table, through))
    if not tables:
        raise CommandError('The migration has no managed tables on this database.')
    found = [table for table, _model in tables if table in existing]
    if not found:
        return 'absent', [table for table, _model in tables]
    missing_parents = [
        parent.key for parent in loader.graph.node_map[key].parents
        if parent.key not in loader.applied_migrations
    ]
    if missing_parents:
        raise CommandError(f'Apply prerequisite migrations first: {missing_parents}.')
    missing = [table for table, _model in tables if table not in existing]
    if missing:
        raise CommandError(f'Initial schema is incomplete; missing tables: {missing}.')
    for table, model in tables:
        _verify_table(connection, model, table)
    return 'verified', [table for table, _model in tables]


class Command(BaseCommand):
    help = 'Verify an existing initial schema, then optionally record its migration without altering tables.'

    def add_arguments(self, parser):
        parser.add_argument('app_label')
        parser.add_argument('migration_name')
        parser.add_argument('--database', default='default', choices=connections)
        parser.add_argument('--record', action='store_true')

    def handle(self, *args, **options):
        connection = connections[options['database']]
        status, tables = verify_initial_migration(
            connection, options['app_label'], options['migration_name']
        )
        if status == 'applied':
            self.stdout.write('Migration is already recorded; nothing to do.')
        elif status == 'absent':
            self.stdout.write('No initial tables exist; run migrate normally.')
        elif options['record']:
            MigrationRecorder(connection).record_applied(options['app_label'], options['migration_name'])
            self.stdout.write(self.style.SUCCESS(
                f'Recorded {options["app_label"]}.{options["migration_name"]} after verifying '
                f'{len(tables)} existing tables.'
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f'Verified {len(tables)} existing tables; add --record to reconcile migration history.'
            ))
