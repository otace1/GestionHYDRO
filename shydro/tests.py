import json
import io
import tempfile
from unittest.mock import patch
from types import SimpleNamespace

from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import AffectationVille, MyUser, Roles, UserActivityLog
from enreg.models import (
    Cargaison, Compartiment, Entrepot, Entrepot_echantillon, Importateur,
    Inspection, Produit, SealState, Ville, Voie,
)
from shydro.views import (
    lineupdate, numreq, regularisation, regularisation_create_form,
    regularisationCargaison, regularisationEntrepot, regularisationImportateur,
    regularisation_filter_options, regularisation_response,
    responseAffichageTableau, rapportActivite, responseRapportActivite,
    filterOptionsRapportActivite, startRapportActiviteExport,
    checkExportTaskStatus, downloadRapportActiviteExport,
    reInspecter, impressionRappEch, impressionRappInsp,
    tableaudeBordHydro, kpi_details_hydro,
)
from shydro.models import DossierSequence
from shydro.tasks import export_kpi_details_to_excel
from openpyxl import load_workbook


class RequisitionAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(idrole=7, role='Agent Hydro')
        other_role = Roles.objects.create(idrole=2, role='Autre')
        cls.user = MyUser.objects.create_user('hydrotest', role, 'test-password')
        cls.other_user = MyUser.objects.create_user('othertest', other_role, 'test-password')
        cls.city = Ville.objects.create(nomville='Ville A', province='Province A')
        other_city = Ville.objects.create(nomville='Ville B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=cls.city)
        warehouse = Entrepot.objects.create(nomentrepot='Dépôt A', adresseentrepot='A', ville=cls.city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Dépôt B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur A')
        product = Produit.objects.create(nomproduit='MOGAS')
        road = Voie.objects.create(nomvoie='Route')
        common = dict(voie=road, importateur=importer, produit=product,
                      frontiere=cls.city, volume=30, etat='En attente requisition')
        cls.cargo = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other_cargo = Cargaison.objects.create(entrepot=other_warehouse, **common)

    def test_activity_report_page_and_filters_are_scoped(self):
        page = RequestFactory().get('/shydro/rapportActivite/')
        page.user = self.user
        response = rapportActivite(page)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Rapport d’activités')
        self.assertContains(response, 'export-progress-modal')
        options = RequestFactory().get('/shydro/rapportActivite/filters/')
        options.user = self.user
        with CaptureQueriesContext(connection) as queries:
            data = json.loads(filterOptionsRapportActivite(options).content)
        self.assertLessEqual(len(queries), 6)
        self.assertIn(self.cargo.entrepot_id, [item['id'] for item in data['entrepots']])
        self.assertNotIn(self.other_cargo.entrepot_id, [item['id'] for item in data['entrepots']])

    def test_hydro_dashboard_kpi_is_scoped_and_rejects_malformed_pages(self):
        request = RequestFactory().post('/shydro/kpiDetailsHydro/', data={'kpi': 'total', 'page': '1'})
        request.user = self.user
        with CaptureQueriesContext(connection) as queries:
            response = kpi_details_hydro(request)
        self.assertEqual(response.status_code, 200)
        rows = json.loads(response.content)['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['entrepot'], self.cargo.entrepot.nomentrepot)
        self.assertLessEqual(len(queries), 4)

        for page in ('broken', '-1', '1001'):
            request = RequestFactory().post('/shydro/kpiDetailsHydro/', data={'kpi': 'total', 'page': page})
            request.user = self.user
            self.assertEqual(kpi_details_hydro(request).status_code, 400)
        request = RequestFactory().post('/shydro/kpiDetailsHydro/', data='[]', content_type='application/json')
        request.user = self.user
        self.assertEqual(kpi_details_hydro(request).status_code, 400)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_hydro_dashboard_cache_respects_assignment_changes(self):
        cache.clear()
        request = RequestFactory().get('/shydro/tableaudeBordHydro/')
        request.user = self.user
        self.assertEqual(tableaudeBordHydro(request).status_code, 200)
        with patch('shydro.views.render', side_effect=lambda _request, _template, context: context):
            self.assertEqual(tableaudeBordHydro(request)['c'], 1)
            AffectationVille.objects.filter(username=self.user, ville=self.city).delete()
            self.assertEqual(tableaudeBordHydro(request)['c'], 0)
        cache.clear()

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_hydro_dashboard_cold_query_count(self):
        cache.clear()
        request = RequestFactory().get('/shydro/tableaudeBordHydro/')
        request.user = self.user
        with patch('shydro.views.render', side_effect=lambda _request, _template, context: context):
            with CaptureQueriesContext(connection) as queries:
                context = tableaudeBordHydro(request)
        self.assertEqual(context['c'], 1)
        self.assertEqual(context['field']['total'], context['c'])
        self.assertLessEqual(len(queries), 5)
        cache.clear()

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_hydro_dashboard_reuses_metrics_for_same_city_scope(self):
        cache.clear()
        colleague = MyUser.objects.create_user('hydrocolleague', self.user.role, 'test-password')
        AffectationVille.objects.create(username=colleague, ville=self.city)
        first = RequestFactory().get('/shydro/tableaudeBordHydro/')
        first.user = self.user
        second = RequestFactory().get('/shydro/tableaudeBordHydro/')
        second.user = colleague
        with patch('shydro.views.render', side_effect=lambda _request, _template, context: context):
            expected = tableaudeBordHydro(first)
            with CaptureQueriesContext(connection) as queries:
                actual = tableaudeBordHydro(second)
        self.assertEqual(actual['c'], expected['c'])
        self.assertEqual(len(queries), 1)
        cache.clear()

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    @patch('shydro.views.AsyncResult')
    def test_hydro_kpi_export_status_uses_private_download(self, task_result):
        task_id = 'hydro-kpi-private'
        cache.set('export:owner:' + task_id, self.user.id, 60)
        task_result.return_value = SimpleNamespace(state='SUCCESS', result={
            'storage_key': 'xlsx/kpi/private.xlsx',
            'file_name': 'private.xlsx',
            'scope_entrepot_ids': [self.cargo.entrepot_id],
        })
        request = RequestFactory().get('/shydro/checkExportTaskStatus/' + task_id)
        request.user = self.user
        response = checkExportTaskStatus(request, task_id)
        self.assertEqual(response.status_code, 200)
        self.assertIn('/shydro/', json.loads(response.content)['result']['file_url'])
        AffectationVille.objects.filter(username=self.user, ville=self.city).delete()
        self.assertEqual(checkExportTaskStatus(request, task_id).status_code, 404)
        cache.delete('export:owner:' + task_id)

    def test_hydro_kpi_export_is_scoped_and_excel_text_is_safe(self):
        self.cargo.importateur.nomimportateur = '=HYPERLINK("https://example.test")'
        self.cargo.importateur.save(update_fields=['nomimportateur'])
        saved = {}

        def save_file(path, content):
            saved['content'] = content.read()
            return path

        with patch('django.core.files.storage.default_storage.save', side_effect=save_file):
            result = export_kpi_details_to_excel.run(self.user.id, 'total', timezone.localdate().year)
        self.assertIn(self.cargo.entrepot_id, result['scope_entrepot_ids'])
        self.assertNotIn(self.other_cargo.entrepot_id, result['scope_entrepot_ids'])
        self.assertIn('storage_key', result)
        rows = list(load_workbook(io.BytesIO(saved['content']), read_only=True).active.values)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1][2].startswith("'="))

    def test_activity_report_rejects_malformed_filters(self):
        for filters in (
            {'date_from': '2026-99-99'},
            {'date_from': '2026-01-01'},
            {'entrepot_id': '1 OR 1=1'},
            {'numdos': '9' * 120},
            {'search[value]': '9' * 120},
            {'length': '1000', 'date_from': '2026-01-01'},
        ):
            with self.subTest(filters=list(filters)):
                request = RequestFactory().post('/shydro/responseRapportActivite/', data=filters)
                request.user = self.user
                self.assertEqual(responseRapportActivite(request).status_code, 400)

    def test_activity_report_revoked_assignment_clears_cached_results(self):
        request = RequestFactory().post(
            '/shydro/responseRapportActivite/',
            data={'date_from': timezone.localdate().isoformat(),
                  'date_to': timezone.localdate().isoformat()},
        )
        request.user = self.user
        before = json.loads(responseRapportActivite(request).content)
        self.assertEqual(before['recordsFiltered'], 1)
        options = RequestFactory().get('/shydro/rapportActivite/filters/')
        options.user = self.user
        self.assertTrue(json.loads(filterOptionsRapportActivite(options).content)['entrepots'])
        AffectationVille.objects.filter(username=self.user, ville=self.city).delete()
        after = json.loads(responseRapportActivite(request).content)
        self.assertEqual(after['recordsFiltered'], 0)
        self.assertEqual(after['data'], [])
        self.assertEqual(json.loads(filterOptionsRapportActivite(options).content)['entrepots'], [])

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_activity_filter_options_share_cache_only_for_same_scope(self):
        cache.clear()
        report_role = Roles.objects.create(idrole=13, role='Rapports')
        colleague = MyUser.objects.create_user('reportcolleague', report_role, 'test-password')
        AffectationVille.objects.create(username=colleague, ville=self.city)

        first = RequestFactory().get('/shydro/rapportActivite/filters/')
        first.user = self.user
        expected = json.loads(filterOptionsRapportActivite(first).content)
        second = RequestFactory().get('/shydro/rapportActivite/filters/')
        second.user = colleague
        with CaptureQueriesContext(connection) as queries:
            actual = json.loads(filterOptionsRapportActivite(second).content)
        self.assertEqual(actual, expected)
        self.assertEqual(len(queries), 1)

        AffectationVille.objects.filter(username=colleague, ville=self.city).delete()
        revoked = json.loads(filterOptionsRapportActivite(second).content)
        self.assertEqual(revoked['entrepots'], [])
        cache.clear()

    def test_activity_table_query_count_stays_constant_with_more_rows(self):
        Cargaison.objects.bulk_create([
            Cargaison(
                voie=self.cargo.voie, importateur=self.cargo.importateur,
                produit=self.cargo.produit, frontiere=self.city,
                entrepot=self.cargo.entrepot, volume=20,
                etat='En attente requisition',
            )
            for _ in range(12)
        ])
        request = RequestFactory().post(
            '/shydro/responseRapportActivite/',
            data={'date_from': '2020-01-01', 'date_to': '2030-01-01'},
        )
        request.user = self.user
        # A period over 366 days is intentionally rejected on screen.
        self.assertEqual(responseRapportActivite(request).status_code, 400)
        request = RequestFactory().post(
            '/shydro/responseRapportActivite/',
            data={'date_from': timezone.localdate().isoformat(),
                  'date_to': timezone.localdate().isoformat()},
        )
        request.user = self.user
        with CaptureQueriesContext(connection) as queries:
            response = responseRapportActivite(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['recordsFiltered'], 13)
        self.assertLessEqual(len(queries), 4)

    def test_activity_row_actions_match_available_reports(self):
        request = RequestFactory().post(
            '/shydro/responseRapportActivite/',
            data={'date_from': timezone.localdate().isoformat(),
                  'date_to': timezone.localdate().isoformat()},
        )
        request.user = self.user

        def actions():
            response = responseRapportActivite(request)
            self.assertEqual(response.status_code, 200)
            rows = json.loads(response.content)['data']
            self.assertEqual(len(rows), 1)
            return rows[0]

        row = actions()
        self.assertFalse(row['has_sampling_report'])
        self.assertFalse(row['has_inspection'])
        self.assertFalse(row['has_inspection_report'])

        Entrepot_echantillon.objects.create(idcargaison=self.cargo)
        row = actions()
        self.assertTrue(row['has_sampling_report'])
        self.assertFalse(row['has_inspection_report'])

        inspection = Inspection.objects.create(idcargaison=self.cargo, dens=0.8)
        row = actions()
        self.assertTrue(row['has_inspection'])
        self.assertFalse(row['has_inspection_report'])

        inspection.temp = 20
        inspection.save(update_fields=['temp'])
        row = actions()
        self.assertTrue(row['has_inspection_report'])

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_activity_table_shares_aggregate_cache_only_for_same_scope(self):
        cache.clear()
        report_role = Roles.objects.create(idrole=13, role='Rapports')
        colleague = MyUser.objects.create_user('reporttable', report_role, 'test-password')
        AffectationVille.objects.create(username=colleague, ville=self.city)
        filters = {
            'date_from': timezone.localdate().isoformat(),
            'date_to': timezone.localdate().isoformat(),
        }

        def table_request(user):
            request = RequestFactory().post('/shydro/responseRapportActivite/', data=filters)
            request.user = user
            return request

        with CaptureQueriesContext(connection) as first_queries:
            first = json.loads(responseRapportActivite(table_request(self.user)).content)
        with CaptureQueriesContext(connection) as shared_queries:
            shared = json.loads(responseRapportActivite(table_request(colleague)).content)
        self.assertEqual(first['recordsFiltered'], shared['recordsFiltered'])
        self.assertLessEqual(len(first_queries), 4)
        self.assertLessEqual(len(shared_queries), 2)

        AffectationVille.objects.filter(username=colleague, ville=self.city).delete()
        revoked = json.loads(responseRapportActivite(table_request(colleague)).content)
        self.assertEqual(revoked['data'], [])
        cache.clear()

    @patch('shydro.tasks.export_rapport_activite_xlsx.delay')
    def test_activity_export_is_owned_and_download_is_private(self, delay):
        delay.return_value = SimpleNamespace(id='test-export-task')
        start = RequestFactory().post(
            '/shydro/rapportActivite/export/start/',
            data=json.dumps({'date_from': '2020-01-01', 'date_to': '2026-12-31'}),
            content_type='application/json',
        )
        start.user = self.user
        self.assertEqual(startRapportActiviteExport(start).status_code, 200)
        bad_start = RequestFactory().post(
            '/shydro/rapportActivite/export/start/', data='[]', content_type='application/json',
        )
        bad_start.user = self.user
        self.assertEqual(startRapportActiviteExport(bad_start).status_code, 400)
        task = SimpleNamespace(state='SUCCESS', result={
            'storage_key': 'private/report.xlsx', 'file_name': 'report.xlsx', 'rows': 1,
        })
        with patch('shydro.views.AsyncResult', return_value=task), \
             patch('shydro.views.generated_document_storage') as storage_factory:
            storage_factory.return_value.open.return_value = io.BytesIO(b'xlsx')
            own = RequestFactory().get('/shydro/checkExportTaskStatus/test-export-task')
            own.user = self.user
            status = json.loads(checkExportTaskStatus(own, 'test-export-task').content)
            self.assertEqual(status['state'], 'SUCCESS')
            self.assertNotIn('storage_key', status['result'])
            download = downloadRapportActiviteExport(own, 'test-export-task')
            self.assertEqual(download.status_code, 200)
            download.close()
            other = RequestFactory().get('/shydro/checkExportTaskStatus/test-export-task')
            other.user = self.other_user
            self.assertEqual(checkExportTaskStatus(other, 'test-export-task').status_code, 404)
            self.assertEqual(downloadRapportActiviteExport(other, 'test-export-task').status_code, 404)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    @patch('shydro.tasks.export_rapport_activite_xlsx.delay')
    def test_activity_export_limits_repeat_queue_requests(self, delay):
        delay.return_value = SimpleNamespace(id='limited-export-task')
        def start():
            request = RequestFactory().post(
                '/shydro/rapportActivite/export/start/',
                data=json.dumps({'date_from': '2026-01-01', 'date_to': '2026-12-31'}),
                content_type='application/json',
            )
            request.user = self.user
            return startRapportActiviteExport(request)
        self.assertEqual(start().status_code, 200)
        self.assertEqual(start().status_code, 429)
        delay.assert_called_once()
        cache.clear()

    def test_activity_export_scope_revocation_blocks_result(self):
        UserActivityLog.objects.create(
            user=self.user, action='Shydro Export Task', object_id='scoped-export-task',
        )
        task = SimpleNamespace(state='PROGRESS', info={
            'phase': 'rendering', 'percent': 50, 'done': 1, 'total': 2,
            'scope_entrepot_ids': [self.cargo.entrepot_id],
        }, result={
            'storage_key': 'private/report.xlsx', 'file_name': 'report.xlsx', 'rows': 1,
            'scope_entrepot_ids': [self.cargo.entrepot_id],
        })
        request = RequestFactory().get('/shydro/checkExportTaskStatus/scoped-export-task')
        request.user = self.user
        with patch('shydro.views.AsyncResult', return_value=task):
            progress = json.loads(checkExportTaskStatus(request, 'scoped-export-task').content)
            self.assertEqual(progress['progress'], 50)
            self.assertNotIn('scope_entrepot_ids', progress['meta'])
            AffectationVille.objects.filter(username=self.user, ville=self.city).delete()
            self.assertEqual(checkExportTaskStatus(request, 'scoped-export-task').status_code, 404)
            task.state = 'SUCCESS'
            self.assertEqual(downloadRapportActiviteExport(request, 'scoped-export-task').status_code, 404)

    def test_activity_export_keeps_cargo_references_as_text(self):
        from django.core.files.storage import FileSystemStorage
        from openpyxl import load_workbook
        from shydro.tasks import export_rapport_activite_xlsx

        Cargaison.objects.filter(pk=self.cargo.pk).update(immatriculation='=2+2')
        with tempfile.TemporaryDirectory() as media_root, \
             patch('shydro.tasks.generated_document_storage', return_value=FileSystemStorage(location=media_root)), \
             patch.object(export_rapport_activite_xlsx, 'update_state'):
            result = export_rapport_activite_xlsx.run({'date_from': '2020-01-01'}, self.user.id)
            self.assertEqual(result['rows'], 1)
            with FileSystemStorage(location=media_root).open(result['storage_key'], 'rb') as file:
                cell = load_workbook(file, read_only=True).active['G2']
                self.assertEqual(cell.value, '=2+2')
                self.assertEqual(cell.data_type, 's')

    def activity_action(self, view, user, row_id, accept='application/pdf'):
        request = RequestFactory().post(
            '/shydro/report-action/', data=json.dumps({'rowId': row_id}),
            content_type='application/json', HTTP_ACCEPT=accept,
        )
        request.user = user
        return view(request)

    def test_activity_actions_validate_ids_and_scope(self):
        for view in (reInspecter, impressionRappEch, impressionRappInsp):
            with self.subTest(view=view.__name__):
                self.assertEqual(self.activity_action(view, self.user, 'bad').status_code, 400)
                self.assertEqual(self.activity_action(view, self.user, self.other_cargo.pk).status_code, 404)
        self.assertEqual(self.activity_action(reInspecter, self.other_user, self.cargo.pk).status_code, 403)
        self.assertEqual(self.activity_action(reInspecter, self.user, self.cargo.pk).status_code, 409)

    def test_activity_report_roles_are_enforced_server_side(self):
        AffectationVille.objects.create(username=self.other_user, ville=self.city)
        page = RequestFactory().get('/shydro/rapportActivite/')
        page.user = self.other_user
        self.assertEqual(rapportActivite(page).status_code, 403)
        table = RequestFactory().post(
            '/shydro/responseRapportActivite/',
            data={'date_from': timezone.localdate().isoformat(),
                  'date_to': timezone.localdate().isoformat()},
        )
        table.user = self.other_user
        self.assertEqual(responseRapportActivite(table).status_code, 403)
        options = RequestFactory().get('/shydro/rapportActivite/filters/')
        options.user = self.other_user
        self.assertEqual(filterOptionsRapportActivite(options).status_code, 403)
        start = RequestFactory().post(
            '/shydro/rapportActivite/export/start/',
            data=json.dumps({'date_from': '2026-01-01', 'date_to': '2026-01-02'}),
            content_type='application/json',
        )
        start.user = self.other_user
        self.assertEqual(startRapportActiviteExport(start).status_code, 403)
        self.assertEqual(self.activity_action(impressionRappEch, self.other_user, self.cargo.pk).status_code, 403)

        report_role = Roles.objects.create(idrole=13, role='Rapports')
        report_user = MyUser.objects.create_user('reporttest', report_role, 'test-password')
        AffectationVille.objects.create(username=report_user, ville=self.city)
        page.user = report_user
        response = rapportActivite(page)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'const CAN_REINSPECT = false')
        self.assertEqual(self.activity_action(reInspecter, report_user, self.cargo.pk).status_code, 403)

    def test_reinspection_resets_compartment_totals_atomically(self):
        inspection = Inspection.objects.create(idcargaison=self.cargo, dens=0.8, temp=20)
        seal_state = SealState.objects.create(sealstate='Intact')
        Compartiment.objects.create(
            idinspection=inspection, sealstate=seal_state, gov=10, gsv=9,
            mta=8, mtv=7,
        )
        self.assertEqual(self.activity_action(reInspecter, self.user, self.cargo.pk).status_code, 200)
        self.assertFalse(Compartiment.objects.filter(idinspection=inspection).exists())
        self.cargo.refresh_from_db()
        self.assertTrue(self.cargo.etatInspection)
        self.assertEqual(
            (self.cargo.gov_total, self.cargo.gsv_total, self.cargo.mta_total, self.cargo.mtv_total),
            (0, 0, 0, 0),
        )
        self.assertEqual(UserActivityLog.objects.filter(action='Shydro Reinspection', object_id=str(self.cargo.pk)).count(), 1)

    @patch('shydro.views.render_to_pdf_content', return_value=b'%PDF-test')
    def test_sampling_report_uses_three_queries_and_binary_pdf(self, render_pdf):
        Entrepot_echantillon.objects.create(idcargaison=self.cargo)
        with CaptureQueriesContext(connection) as queries:
            response = self.activity_action(impressionRappEch, self.user, self.cargo.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response.content, b'%PDF-test')
        self.assertLessEqual(len(queries), 3)
        legacy = self.activity_action(impressionRappEch, self.user, self.cargo.pk, accept='application/json')
        self.assertIn('pdf_base64', json.loads(legacy.content))

    @patch('shydro.views.render_to_pdf_content', return_value=b'%PDF-test')
    def test_inspection_report_is_scoped_and_bounded(self, render_pdf):
        Inspection.objects.create(idcargaison=self.cargo, dens=0.8, temp=20,
                                  meterbefore=0, meterafter=1000)
        Cargaison.objects.filter(pk=self.cargo.pk).update(numCertInspection=1)
        with CaptureQueriesContext(connection) as queries:
            response = self.activity_action(impressionRappInsp, self.user, self.cargo.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertLessEqual(len(queries), 7)

    @patch('shydro.views.render_to_pdf_content', return_value=b'%PDF-test')
    def test_inspection_report_reuses_its_certificate_number(self, render_pdf):
        Inspection.objects.create(idcargaison=self.cargo, dens=0.8, temp=20,
                                  meterbefore=0, meterafter=1000)
        self.assertEqual(self.activity_action(impressionRappInsp, self.user, self.cargo.pk).status_code, 200)
        self.cargo.refresh_from_db()
        first_number = self.cargo.numCertInspection
        self.assertEqual(first_number, 1)
        self.assertEqual(self.activity_action(impressionRappInsp, self.user, self.cargo.pk).status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.numCertInspection, first_number)

    def test_activity_pdf_actions_render_real_documents(self):
        Entrepot_echantillon.objects.create(idcargaison=self.cargo)
        Inspection.objects.create(idcargaison=self.cargo, dens=0.8, temp=20,
                                  meterbefore=0, meterafter=1000)
        Cargaison.objects.filter(pk=self.cargo.pk).update(numCertInspection=1)
        for view in (impressionRappEch, impressionRappInsp):
            with self.subTest(view=view.__name__):
                response = self.activity_action(view, self.user, self.cargo.pk)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.content.startswith(b'%PDF-'))

    def requisition(self, user, cargo, reference='REQ-1'):
        request = RequestFactory().post('/shydro/numdoss/',
            data=json.dumps({'jsonData': reference, 'idcargaison': cargo.pk}),
            content_type='application/json')
        request.user = user
        return numreq(request)

    def test_rejects_unassigned_cargo_and_role(self):
        self.assertEqual(self.requisition(self.other_user, self.cargo).status_code, 403)
        self.assertEqual(self.requisition(self.user, self.other_cargo).status_code, 403)
        self.cargo.refresh_from_db()
        self.assertIsNone(self.cargo.numdos)

    def test_registration_is_once_only_and_logged(self):
        response = self.requisition(self.user, self.cargo)
        self.assertEqual(response.status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.numdos, 1)
        self.assertEqual(self.cargo.numreq, 'REQ-1')
        self.assertEqual(self.cargo.etat, "En attente d'echantillonage")
        self.assertEqual(self.requisition(self.user, self.cargo).status_code, 409)
        self.assertEqual(UserActivityLog.objects.filter(user=self.user, action='Control order data creation').count(), 1)

    def test_next_cargo_uses_next_city_year_number(self):
        first = self.requisition(self.user, self.cargo)
        self.assertEqual(first.status_code, 200)
        warehouse = self.cargo.entrepot
        second = Cargaison.objects.create(
            voie=self.cargo.voie, importateur=self.cargo.importateur,
            produit=self.cargo.produit, frontiere=self.city,
            entrepot=warehouse, volume=20, etat='En attente requisition',
        )
        response = self.requisition(self.user, second, 'REQ-2')
        self.assertEqual(response.status_code, 200)
        second.refresh_from_db()
        self.assertEqual(second.numdos, 2)
        self.assertEqual(DossierSequence.objects.get(ville=self.city, year=timezone.localdate().year).last_number, 2)

    def test_invalid_reference_and_old_cargo(self):
        self.assertEqual(self.requisition(self.user, self.cargo, '').status_code, 400)
        Cargaison.objects.filter(pk=self.cargo.pk).update(
            dateheurecargaison=timezone.now() - timezone.timedelta(days=800))
        self.assertEqual(self.requisition(self.user, self.cargo).status_code, 400)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'En attente requisition')

    def test_list_role_and_legacy_get_are_blocked(self):
        request = RequestFactory().post('/shydro/response/responseAffichageTableau/',
            data={'flt_date_from': '2020-01-01'})
        request.user = self.other_user
        self.assertEqual(responseAffichageTableau(request).status_code, 403)
        request = RequestFactory().get('/shydro/update/%s' % self.cargo.pk)
        request.user = self.user
        self.assertEqual(lineupdate(request, self.cargo.pk).status_code, 405)
        request = RequestFactory().post('/shydro/update/%s' % self.cargo.pk)
        request.user = self.user
        self.assertEqual(lineupdate(request, self.cargo.pk).status_code, 410)
        self.cargo.refresh_from_db()
        self.assertIsNone(self.cargo.numdos)

    def test_revoked_city_disappears_from_table_immediately(self):
        request = RequestFactory().post('/shydro/response/responseAffichageTableau/',
            data={'flt_date_from': '2020-01-01'})
        request.user = self.user
        before = json.loads(responseAffichageTableau(request).content)
        self.assertEqual(before['recordsFiltered'], 1)
        AffectationVille.objects.filter(username=self.user, ville=self.city).delete()
        after = json.loads(responseAffichageTableau(request).content)
        self.assertEqual(after['recordsFiltered'], 0)

    def table_response(self, **filters):
        request = RequestFactory().post(
            '/shydro/response/responseAffichageTableau/', data=filters)
        request.user = self.user
        return responseAffichageTableau(request)

    def test_filter_ids_remain_valid_after_display_name_changes(self):
        warehouse = self.cargo.entrepot
        warehouse.nomentrepot = 'Nouveau dépôt'
        warehouse.save(update_fields=['nomentrepot'])
        response = self.table_response(
            flt_frontiere=str(self.city.pk),
            flt_importateur=str(self.cargo.importateur_id),
            flt_entrepot=str(warehouse.pk),
            flt_produit=str(self.cargo.produit_id),
        )
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body['recordsFiltered'], 1)
        self.assertEqual(body['data'][0]['idcargaison'], self.cargo.pk)
        self.assertEqual(json.loads(self.table_response(
            flt_entrepot=str(self.other_cargo.entrepot_id)).content)['recordsFiltered'], 0)

    def test_malformed_filters_return_400(self):
        for filters in (
            {'flt_date_from': 'not-a-date'},
            {'flt_date_from': '2026-02-01', 'flt_date_to': '2026-01-01'},
            {'flt_numdos': '9' * 5000},
            {'search[value]': '9' * 5000},
            {'flt_immat': 'A'},
            {'flt_entrepot': 'not-an-id'},
            {'length': '101', 'flt_date_from': '2020-01-01'},
        ):
            with self.subTest(filters=list(filters)):
                self.assertEqual(self.table_response(**filters).status_code, 400)

    def test_offset_past_results_returns_no_page_rows(self):
        response = self.table_response(flt_date_from='2020-01-01', start='1000000')
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body['recordsFiltered'], 1)
        self.assertEqual(body['data'], [])

    def test_regularisation_page_loads_cargo_form_on_demand(self):
        request = RequestFactory().get('/shydro/regularisation/')
        request.user = self.user
        response = regularisation(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="reg-cargo-form-fields"')
        self.assertNotContains(response, 'name="voie"')
        form_request = RequestFactory().get('/shydro/regularisation/create-form/')
        form_request.user = self.user
        form_response = regularisation_create_form(form_request)
        self.assertContains(form_response, 'name="voie"')

    def test_regularisation_filter_options_respect_city_assignment(self):
        request = RequestFactory().get('/shydro/regularisation/filter-options/')
        request.user = self.user
        response = regularisation_filter_options(request)
        self.assertEqual(response.status_code, 200)
        warehouse_ids = {row['id'] for row in json.loads(response.content)['entrepots']}
        self.assertIn(self.cargo.entrepot_id, warehouse_ids)
        self.assertNotIn(self.other_cargo.entrepot_id, warehouse_ids)

    def test_regularisation_rows_use_ids_and_reject_bad_filters(self):
        request = RequestFactory().post('/shydro/regularisation_response/', {
            'flt_entrepot': str(self.cargo.entrepot_id), 'length': '20'})
        request.user = self.user
        body = json.loads(regularisation_response(request).content)
        self.assertEqual(body['recordsFiltered'], 1)
        self.assertEqual(body['data'][0]['idcargaison'], self.cargo.pk)
        request = RequestFactory().post('/shydro/regularisation_response/', {
            'flt_date_from': 'invalid'})
        request.user = self.user
        self.assertEqual(regularisation_response(request).status_code, 400)

    def test_regularisation_creation_forms_validate_and_scope_location(self):
        request = RequestFactory().post('/shydro/regularisation/importateur/', {
            'nomimportateur': ''}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        request.user = self.user
        self.assertEqual(regularisationImportateur(request).status_code, 400)

        request = RequestFactory().post('/shydro/regularisation/entrepot/', {
            'nomentrepot': 'Test', 'ville': str(self.other_cargo.entrepot.ville_id),
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        request.user = self.user
        self.assertEqual(regularisationEntrepot(request).status_code, 403)

        cargo_data = {
            'voie': str(self.cargo.voie_id),
            'frontiere': str(self.city.pk),
            'provenance': 'CD',
            'importateur': str(self.cargo.importateur_id),
            'produit': str(self.cargo.produit_id),
            'entrepot': str(self.cargo.entrepot_id),
            'immatriculation': 'REG-123',
            'transitaire': 'Test',
            'volume': '30',
        }
        request = RequestFactory().post('/shydro/regularisation/cargaison/', cargo_data,
            HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        request.user = self.user
        self.assertEqual(regularisationCargaison(request).status_code, 200)
        self.assertTrue(Cargaison.objects.filter(immatriculation='REG-123',
            etat='En attente requisition').exists())
