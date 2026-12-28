from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase


class ReleaseMigrationGraphTests(SimpleTestCase):
    def test_migration_graph_reconstructs_release_state(self):
        state = MigrationLoader(None).project_state()
        self.assertIn(('enreg', 'cargaison'), state.models)
        self.assertIn(('accounts', 'myuser'), state.models)
        self.assertIn(('enreg', 'liquidationmodel'), state.models)
        self.assertIn(('accounts', 'auditlog'), state.models)
        self.assertIn('updated_at', state.models['accounts', 'signaturesmodel'].fields)
        self.assertIn('object_id', state.models['accounts', 'useractivitylog'].fields)
