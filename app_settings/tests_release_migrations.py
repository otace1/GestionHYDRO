from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management.base import CommandError
from django.db import migrations, models
from django.test import SimpleTestCase

from app_settings.management.commands.check_release_migrations import pending_schema_conflicts
from app_settings.management.commands.reconcile_initial_migration import _expected_type, verify_initial_migration
from app_settings.management.commands.reconcile_existing_schema import (
    reconcile_existing_schema, verify_existing_migration,
)
from app_settings.models import ReportConfiguration
from hydrocarbures.migration_operations import AddFieldIfMissing


class ReleaseMigrationSafetyTests(SimpleTestCase):
    def test_image_field_uses_text_column_in_mysql(self):
        self.assertEqual(_expected_type(models.ImageField()), 'CharField')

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

    def test_preflight_allows_existing_column_for_if_missing_operation(self):
        migration = SimpleNamespace(
            app_label='enreg', name='0003_cargaison_date_resultat',
            operations=[AddFieldIfMissing(
                model_name='cargaison', name='date_resultat',
                field=models.DateTimeField(null=True),
            )],
        )
        executor = MagicMock()
        executor.loader.graph.leaf_nodes.return_value = [('enreg', migration.name)]
        executor.migration_plan.return_value = [(migration, False)]
        executor.loader.project_state.return_value.apps.get_model.return_value = ReportConfiguration
        with patch('app_settings.management.commands.check_release_migrations.MigrationExecutor', return_value=executor):
            count, conflicts = pending_schema_conflicts(self._connection(['app_settings_reportconfiguration']))
        self.assertEqual(count, 1)
        self.assertEqual(conflicts, [])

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

    def test_reconcile_verifies_existing_table_and_added_field_together(self):
        key = ('app_settings', '0003_documentprintprofile_and_more')
        migration = SimpleNamespace(operations=[
            migrations.CreateModel(name='DocumentPrintProfile', fields=[]),
            migrations.AddField(model_name='certificateprintsettings', name='apply_page_format_to_all', field=None),
        ])
        loader = MagicMock()
        loader.disk_migrations = {key: migration}
        profile = MagicMock()
        profile._meta.db_table = 'app_settings_documentprintprofile'
        profile._meta.local_many_to_many = []
        certificate = MagicMock()
        certificate._meta.db_table = 'app_settings_certificateprintsettings'
        field = SimpleNamespace(many_to_many=False, column='apply_page_format_to_all')
        certificate._meta.get_field.return_value = field
        loader.project_state.return_value.apps.get_model.side_effect = [profile, certificate]
        connection = self._connection([
            'app_settings_documentprintprofile', 'app_settings_certificateprintsettings',
        ])
        connection.introspection.get_table_description.return_value = [
            SimpleNamespace(name='apply_page_format_to_all'),
        ]
        with patch('app_settings.management.commands.reconcile_existing_schema.router.allow_migrate_model', return_value=True), \
             patch('app_settings.management.commands.reconcile_existing_schema._verify_table') as verify_table:
            status, objects = verify_existing_migration(connection, loader, key)
        self.assertEqual(status, 'verified')
        self.assertEqual(len(objects), 2)
        self.assertEqual(verify_table.call_count, 2)

    def test_reconcile_rejects_partially_present_migration(self):
        key = ('app_settings', '0003_documentprintprofile_and_more')
        migration = SimpleNamespace(operations=[
            migrations.CreateModel(name='DocumentPrintProfile', fields=[]),
            migrations.AddField(model_name='certificateprintsettings', name='apply_page_format_to_all', field=None),
        ])
        loader = MagicMock()
        loader.disk_migrations = {key: migration}
        profile = MagicMock()
        profile._meta.db_table = 'app_settings_documentprintprofile'
        profile._meta.local_many_to_many = []
        certificate = MagicMock()
        certificate._meta.db_table = 'app_settings_certificateprintsettings'
        certificate._meta.get_field.return_value = SimpleNamespace(
            many_to_many=False, column='apply_page_format_to_all',
        )
        loader.project_state.return_value.apps.get_model.side_effect = [profile, certificate]
        connection = self._connection([
            'app_settings_documentprintprofile', 'app_settings_certificateprintsettings',
        ])
        connection.introspection.get_table_description.return_value = []
        with patch('app_settings.management.commands.reconcile_existing_schema.router.allow_migrate_model', return_value=True):
            with self.assertRaisesRegex(CommandError, 'partially present'):
                verify_existing_migration(connection, loader, key)

    def test_reconcile_processes_independent_apps_without_name_allowlist(self):
        first = SimpleNamespace(app_label='first_app', name='0001_initial')
        second = SimpleNamespace(app_label='second_app', name='0002_more')
        executor = MagicMock()
        executor.migration_plan.return_value = [(first, False), (second, False)]
        executor.loader.applied_migrations = set()
        executor.loader.graph.node_map[('first_app', '0001_initial')].parents = []
        executor.loader.graph.node_map[('second_app', '0002_more')].parents = []
        with patch('app_settings.management.commands.reconcile_existing_schema.MigrationExecutor', return_value=executor), \
             patch('app_settings.management.commands.reconcile_existing_schema.verify_existing_migration',
                   return_value=('verified', ['existing_table'])), \
             patch('app_settings.management.commands.reconcile_existing_schema.MigrationRecorder') as recorder:
            verified = reconcile_existing_schema(self._connection([]), record=True)
        self.assertEqual([key for key, _objects in verified], [
            ('first_app', '0001_initial'), ('second_app', '0002_more'),
        ])
        self.assertEqual(recorder.return_value.record_applied.call_count, 2)
