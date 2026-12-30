from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management.base import CommandError
from django.db import migrations
from django.test import SimpleTestCase

from app_settings.management.commands.check_release_migrations import pending_schema_conflicts
from app_settings.management.commands.reconcile_initial_migration import verify_initial_migration
from app_settings.models import ReportConfiguration


class ReleaseMigrationSafetyTests(SimpleTestCase):
    def _connection(self, tables):
        connection = MagicMock()
        connection.alias = 'default'
        connection.introspection.table_names.return_value = tables
        return connection

    def test_preflight_reports_existing_table_before_migrate(self):
        migration = SimpleNamespace(
            app_label='app_settings', name='0001_initial',
            operations=[migrations.CreateModel(name='ReportConfiguration', fields=[])],
        )
        executor = MagicMock()
        executor.loader.graph.leaf_nodes.return_value = [('app_settings', '0001_initial')]
        executor.migration_plan.return_value = [(migration, False)]
        executor.loader.project_state.return_value.apps.get_model.return_value = ReportConfiguration
        with patch('app_settings.management.commands.check_release_migrations.MigrationExecutor', return_value=executor), \
             patch('app_settings.management.commands.check_release_migrations.router.allow_migrate_model', return_value=True):
            count, conflicts = pending_schema_conflicts(self._connection(['app_settings_reportconfiguration']))
        self.assertEqual(count, 1)
        self.assertIn('app_settings.0001_initial: table app_settings_reportconfiguration already exists', conflicts)

    def test_reconcile_rejects_missing_many_to_many_tables(self):
        key = ('app_settings', '0001_initial')
        migration = SimpleNamespace(
            initial=True, operations=[migrations.CreateModel(name='ReportConfiguration', fields=[])],
        )
        loader = MagicMock()
        loader.disk_migrations = {key: migration}
        loader.applied_migrations = set()
        loader.project_state.return_value.apps.get_model.return_value = ReportConfiguration
        loader.graph.node_map[key].parents = []
        with patch('app_settings.management.commands.reconcile_initial_migration.MigrationLoader', return_value=loader), \
             patch('app_settings.management.commands.reconcile_initial_migration.router.allow_migrate_model', return_value=True):
            with self.assertRaisesRegex(CommandError, 'missing tables'):
                verify_initial_migration(self._connection(['app_settings_reportconfiguration']), *key)
