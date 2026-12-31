import io
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from pypdf import PdfWriter

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.test import override_settings
from django.core.cache import cache
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIRequestFactory, force_authenticate

from api.views import receptionEchantillonLabo
from accounts.models import (
    AffectationLaboratoire, AffectationVille, ListeLaboratoire, MyUser, Roles, UserActivityLog,
)
from enreg.models import (
    AffectationParametre, Cargaison, Entrepot, Entrepot_echantillon, Importateur,
    ImpressionResultat, LaboReception, ParametresProduits, Produit, ResultatAnalyse, Ville, Voie,
)
from .views import (
    affichageenchantillon, affichageenchantillonResponse, receptionechantillon,
    saisieResultatAjax, saisieResultatParametre, saisieResultatParametreAjax,
    validationResulat, clearSaisie, correctionNature,
    affichagetableauvalidation1Response, affichageDetailsResultats, conformeAjx,
    nonconformeAjx, refaireAjx, bulkConforme1, laboValidationKPIs,
    affichagetableauvalidation2Response, affichageDetailsResultatsDroite,
    conformeAjx2, nonconformeAjx2, bulkConforme2, bulkRefaire2, GestionValidation,
    laboManagementReportKPIs,
    GestionImpressionLabo, laboImpressionKPIs, responseAffichagetableauimpression,
    responseArchivesTableau, impressioncertificat, impressionCertificatBulk,
    bulkPrintStatus, downloadCertificatesBulk, responseImpressionReport,
    impressionReportStatus, impressionReportDownload,
)
from .tasks import generate_certificates_pdf_task, generate_impression_report_task
from .impression_report import build_impression_report


class LaboValidation1Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(pk=6, role='Validation niveau 1')
        cls.user = MyUser.objects.create_user(username='validation1_test', role=role, password='test')
        city = Ville.objects.create(nomville='Ville validation A', province='Province A')
        other_city = Ville.objects.create(nomville='Ville validation B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=city)
        warehouse = Entrepot.objects.create(nomentrepot='Entrepôt validation A', adresseentrepot='A', ville=city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Entrepôt validation B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur validation')
        product = Produit.objects.create(nomproduit='MOGAS')
        route = Voie.objects.create(nomvoie='Route')
        common = dict(voie=route, importateur=importer, produit=product, frontiere=city,
                      provenance='CD', volume=100, immatriculation='TEST', etat='Validation en cours 1')
        cls.cargo = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other_cargo = Cargaison.objects.create(entrepot=other_warehouse, **common)

    def post(self, view, data):
        request = RequestFactory().post('/labo/validation1/', data)
        request.user = self.user
        return view(request)

    def test_list_rejects_malformed_pagination_and_search(self):
        for payload in ({'draw': 'bad'}, {'start': '-1'}, {'length': '101'},
                        {'length': '-1'}, {'search[value]': 'x' * 101}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(affichagetableauvalidation1Response, payload).status_code, 400)
        response = self.post(affichagetableauvalidation1Response, {'draw': '1', 'start': '0', 'length': '10'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['recordsTotal'], 1)

    def test_kpis_scope_and_stage(self):
        level_one = self.post(laboValidationKPIs, {'stage': '1'})
        self.assertEqual(level_one.status_code, 200)
        self.assertEqual(json.loads(level_one.content)['lvl1']['pending'], 1)
        self.assertNotIn('lvl2', json.loads(level_one.content))
        self.assertEqual(self.post(laboValidationKPIs, {'stage': 'invalid'}).status_code, 400)

        self.cargo.etat = 'Validation en cours 2'
        self.cargo.save(update_fields=['etat'])
        level_two = self.post(laboValidationKPIs, {'stage': '2'})
        self.assertEqual(json.loads(level_two.content), {'lvl2': {'pending': 1, 'done_today': 0}})

    def test_list_search_uses_name_prefix_and_exact_code(self):
        Cargaison.objects.filter(pk=self.cargo.pk).update(code_labo=1234)
        for term, expected in [('Importateur', 1), ('portateur', 0), ('1234', 1), ('123', 0)]:
            with self.subTest(term=term):
                response = self.post(affichagetableauvalidation1Response, {
                    'draw': '1', 'start': '0', 'length': '10', 'search[value]': term,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(json.loads(response.content)['recordsFiltered'], expected)

    def test_details_and_decisions_reject_other_warehouse(self):
        request = RequestFactory().get('/labo/affichageDetailsResultatsGauche/1')
        request.user = self.user
        self.assertEqual(affichageDetailsResultats(request, self.cargo.pk).status_code, 200)
        self.assertEqual(affichageDetailsResultats(request, self.other_cargo.pk).status_code, 404)
        for view in (conformeAjx, nonconformeAjx, refaireAjx):
            self.assertEqual(self.post(view, {'idcargaison': self.other_cargo.pk}).status_code, 409)
        self.other_cargo.refresh_from_db()
        self.assertEqual(self.other_cargo.etat, 'Validation en cours 1')

    def test_details_show_result_summary_without_caching(self):
        parameter = ParametresProduits.objects.create(nomParametre='Densité')
        AffectationParametre.objects.create(
            idproduit=self.cargo.produit, idParametre=parameter, valeurMin=0, valeurMax=1,
        )
        ResultatAnalyse.objects.create(idcargaison=self.cargo, idParametre=parameter, valeurResultat=2)
        request = RequestFactory().get('/labo/affichageDetailsResultatsGauche/1')
        request.user = self.user
        response = affichageDetailsResultats(request, self.cargo.pk)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'1 hors norme', response.content)
        self.assertIn('no-store', response['Cache-Control'])

    def test_single_decision_cannot_repeat(self):
        self.assertEqual(self.post(conformeAjx, {'idcargaison': 'invalid'}).status_code, 400)
        self.assertEqual(self.post(conformeAjx, {'idcargaison': self.cargo.pk}).status_code, 200)
        self.assertEqual(self.post(nonconformeAjx, {'idcargaison': self.cargo.pk}).status_code, 409)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Validation en cours 2')
        self.assertEqual(self.cargo.conformite, 'Conforme aux exigences')

    def test_bulk_selection_is_atomic_and_bounded(self):
        mixed = {'selectedRowIds[]': [str(self.cargo.pk), str(self.other_cargo.pk)]}
        self.assertEqual(self.post(bulkConforme1, mixed).status_code, 409)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Validation en cours 1')
        for ids in ([str(self.cargo.pk)] * 2, ['bad'], [str(self.cargo.pk)] * 101):
            self.assertEqual(self.post(bulkConforme1, {'selectedRowIds[]': ids}).status_code, 400)
        self.assertEqual(self.post(bulkConforme1, {'selectedRowIds[]': [str(self.cargo.pk)]}).status_code, 200)

    def test_read_only_role_cannot_decide(self):
        viewer_role = Roles.objects.create(pk=5, role='Laboratoire')
        self.user.role = viewer_role
        self.user.save(update_fields=['role'])
        self.assertEqual(self.post(affichagetableauvalidation1Response, {}).status_code, 200)
        self.assertEqual(self.post(conformeAjx, {'idcargaison': self.cargo.pk}).status_code, 403)
        self.assertEqual(self.post(bulkConforme1, {'selectedRowIds[]': [str(self.cargo.pk)]}).status_code, 403)

    def test_reanalysis_still_supports_level_two_role(self):
        manager_role = Roles.objects.create(pk=10, role='Validation niveau 2')
        self.user.role = manager_role
        self.user.save(update_fields=['role'])
        self.cargo.etat = 'Validation en cours 2'
        self.cargo.save(update_fields=['etat'])
        self.assertEqual(self.post(refaireAjx, {'idcargaison': self.cargo.pk}).status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Refaire')


class LaboValidation2Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(pk=10, role='Validation niveau 2')
        cls.user = MyUser.objects.create_user(username='validation2_test', role=role, password='test')
        city = Ville.objects.create(nomville='Ville finale A', province='Province A')
        other_city = Ville.objects.create(nomville='Ville finale B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=city)
        warehouse = Entrepot.objects.create(nomentrepot='Entrepôt finale A', adresseentrepot='A', ville=city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Entrepôt finale B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur finale')
        product = Produit.objects.create(nomproduit='MOGAS')
        route = Voie.objects.create(nomvoie='Route')
        common = dict(voie=route, importateur=importer, produit=product, frontiere=city,
                      provenance='CD', volume=100, immatriculation='TEST', etat='Validation en cours 2')
        cls.cargo = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other_cargo = Cargaison.objects.create(entrepot=other_warehouse, **common)

    def post(self, view, data):
        request = RequestFactory().post('/labo/validation2/', data)
        request.user = self.user
        return view(request)

    def test_page_and_list_are_scoped_and_bounded(self):
        request = RequestFactory().get('/labo/validation2/')
        request.user = self.user
        self.assertEqual(GestionValidation.affichagetableauvalidation2(request).status_code, 200)
        for payload in ({'draw': 'bad'}, {'start': '-1'}, {'length': '101'},
                        {'search[value]': 'x' * 101}):
            self.assertEqual(self.post(affichagetableauvalidation2Response, payload).status_code, 400)
        response = self.post(affichagetableauvalidation2Response, {'draw': '1', 'length': '10'})
        self.assertEqual(json.loads(response.content)['recordsTotal'], 1)
        self.assertEqual(json.loads(self.post(affichagetableauvalidation2Response,
                                            {'search[value]': 'Importateur'}).content)['recordsFiltered'], 1)

    def test_modal_and_decisions_reject_unassigned_cargo(self):
        request = RequestFactory().get('/labo/affichageDetailsResultatsDroite/1')
        request.user = self.user
        self.assertEqual(affichageDetailsResultatsDroite(request, self.cargo.pk).status_code, 200)
        self.assertEqual(affichageDetailsResultatsDroite(request, self.other_cargo.pk).status_code, 404)
        self.assertEqual(self.post(conformeAjx2, {'idcargaison': self.other_cargo.pk}).status_code, 409)
        self.assertEqual(self.post(bulkRefaire2, {'selectedRowIds[]': [str(self.other_cargo.pk)]}).status_code, 409)

    def test_single_decision_is_not_repeatable(self):
        self.assertEqual(self.post(conformeAjx2, {'idcargaison': 'bad'}).status_code, 400)
        self.assertEqual(self.post(conformeAjx2, {'idcargaison': self.cargo.pk}).status_code, 200)
        self.assertEqual(self.post(nonconformeAjx2, {'idcargaison': self.cargo.pk}).status_code, 409)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Conforme aux exigences')
        self.assertEqual(ImpressionResultat.objects.filter(idcargaison=self.cargo).count(), 1)
        self.assertEqual(json.loads(self.post(laboValidationKPIs, {'stage': '2'}).content)['lvl2']['done_today'], 1)

    def test_bulk_decision_is_atomic_and_bounded(self):
        for ids in ([str(self.cargo.pk)] * 2, ['bad'], [str(self.cargo.pk)] * 101):
            self.assertEqual(self.post(bulkConforme2, {'selectedRowIds[]': ids}).status_code, 400)
        self.assertEqual(self.post(bulkConforme2, {
            'selectedRowIds[]': [str(self.cargo.pk), str(self.other_cargo.pk)]
        }).status_code, 409)
        self.assertFalse(ImpressionResultat.objects.filter(idcargaison=self.cargo).exists())
        self.assertEqual(self.post(bulkConforme2, {'selectedRowIds[]': [str(self.cargo.pk)]}).status_code, 200)

    def test_read_only_role_and_report_filters(self):
        for date_range in ('bad', '2026-12-27 to 2026-12-01', '2024-01-01 to 2026-12-27'):
            request = RequestFactory().post('/labo/managementReportKPIs/',
                                            json.dumps({'date_range': date_range}),
                                            content_type='application/json')
            request.user = self.user
            self.assertEqual(laboManagementReportKPIs(request).status_code, 400)
        request = RequestFactory().post('/labo/managementReportKPIs/',
                                        json.dumps({'date_range': '2026-12-27', 'entrepot_id': 'invalid'}),
                                        content_type='application/json')
        request.user = self.user
        self.assertEqual(laboManagementReportKPIs(request).status_code, 400)
        viewer_role = Roles.objects.create(pk=5, role='Laboratoire')
        self.user.role = viewer_role
        self.user.save(update_fields=['role'])
        self.assertEqual(self.post(affichagetableauvalidation2Response, {}).status_code, 200)
        self.assertEqual(self.post(conformeAjx2, {'idcargaison': self.cargo.pk}).status_code, 403)
        self.assertEqual(self.post(bulkConforme2, {'selectedRowIds[]': [str(self.cargo.pk)]}).status_code, 403)


class LaboImpressionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(pk=5, role='Laboratoire')
        cls.user = MyUser.objects.create_user(username='impression_test', role=role, password='test')
        city = Ville.objects.create(nomville='Ville impression A', province='Province A')
        other_city = Ville.objects.create(nomville='Ville impression B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=city)
        warehouse = Entrepot.objects.create(nomentrepot='Entrepôt impression A', adresseentrepot='A', ville=city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Entrepôt impression B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur impression')
        product = Produit.objects.create(nomproduit='MOGAS')
        route = Voie.objects.create(nomvoie='Route')
        common = dict(voie=route, importateur=importer, produit=product, frontiere=city,
                      provenance='CD', volume=100, immatriculation='TEST', etat='Conforme aux exigences')
        cls.pending = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.printed = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other = Cargaison.objects.create(entrepot=other_warehouse, **common)
        ImpressionResultat.objects.create(idcargaison=cls.pending, isPrinted=False)
        ImpressionResultat.objects.create(idcargaison=cls.printed, isPrinted=True, printDate='2026-12-01')
        ImpressionResultat.objects.create(idcargaison=cls.other, isPrinted=False)

    def request(self, method, path, data=None, **kwargs):
        factory = RequestFactory()
        request = getattr(factory, method)(path, data or {}, **kwargs)
        request.user = self.user
        request.session = {}
        return request

    def test_page_kpis_and_report_options_are_scoped(self):
        page = GestionImpressionLabo.affichagetableauimpression(
            self.request('get', '/labo/impression/'))
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'id="progress-bar-inner"', page.content)
        self.assertIn(b'id="btnOpenPdf"', page.content)
        self.assertIn(b'id="reportProgressModal"', page.content)
        self.assertIn(b'Archives', page.content)
        archives_page = GestionImpressionLabo.archivesImpression(
            self.request('get', '/labo/impression/archives/'))
        self.assertEqual(archives_page.status_code, 200)
        self.assertIn(b'id="archives-table"', archives_page.content)
        kpis = laboImpressionKPIs(self.request('post', '/labo/impressionKPIs/'))
        self.assertEqual(json.loads(kpis.content), {'total': 2, 'completed': 1, 'remaining': 1})
        options = GestionImpressionLabo.impressionFilterOptions(
            self.request('get', '/labo/impression/filter-options/'))
        self.assertEqual(len(json.loads(options.content)['entrepots']), 1)

    def test_pending_list_and_invalid_filters(self):
        view = responseAffichagetableauimpression
        for data in ({'length': '-1'}, {'length': '101'}, {'start': '-1'},
                     {'draw': 'bad'}, {'date_start': 'bad'}, {'printed_status': 'bad'},
                     {'q': 'x' * 101}):
            self.assertEqual(view(self.request('post', '/labo/impression/response/', data)).status_code, 400)
        response = view(self.request('post', '/labo/impression/response/', {'draw': '1', 'length': '10'}))
        payload = json.loads(response.content)
        self.assertEqual(payload['recordsTotal'], 1)
        self.assertEqual(payload['data'][0]['idcargaison'], self.pending.pk)

    def test_archives_require_filter_and_reject_bad_values(self):
        view = responseArchivesTableau
        for data in ({}, {'code_labo': 'bad'}, {'date_start': 'bad'}, {'length': '-1'}):
            self.assertEqual(view(self.request('post', '/labo/archives/', data)).status_code, 400)
        response = view(self.request('post', '/labo/archives/', {'date_start': '2026-12-01'}))
        self.assertEqual(json.loads(response.content)['recordsFiltered'], 1)

    def test_print_actions_reject_unassigned_and_oversized_selection(self):
        request = self.request('post', '/labo/impression/cq/',
                               json.dumps({'idcargaison': self.other.pk, 'mark_printed': True}),
                               content_type='application/json')
        self.assertEqual(impressioncertificat(request).status_code, 404)
        request = self.request('post', '/labo/impression/cq/',
                               json.dumps({'idcargaison': self.printed.pk, 'mark_printed': True}),
                               content_type='application/json')
        self.assertEqual(impressioncertificat(request).status_code, 409)
        for ids, status in (([str(self.pending.pk)] * 2, 400),
                            ([str(self.pending.pk)] * 101, 400),
                            ([str(self.pending.pk), str(self.other.pk)], 409)):
            request = self.request('post', '/labo/impressionCertificatBulk/', {'selectedRowIds[]': ids})
            self.assertEqual(impressionCertificatBulk(request).status_code, status)
        self.assertEqual(bulkPrintStatus(self.request('get', '/labo/tasks/task/status/'), 'task').status_code, 404)
        self.assertEqual(downloadCertificatesBulk(self.request('get', '/labo/download/task/'), 'task').status_code, 404)

    def test_single_print_queues_celery_for_print_and_reprint(self):
        city = self.pending.entrepot.ville
        laboratory = ListeLaboratoire.objects.create(denominationLaboratoire='Labo impression test')
        AffectationLaboratoire.objects.create(
            idLaboratoire=laboratory, userId=self.user, ville=city, signGauche=True,
        )
        AffectationLaboratoire.objects.create(
            idLaboratoire=laboratory, userId=self.user, ville=city, signGauche=False,
        )
        with patch('labo.views.generate_certificates_pdf_task.delay') as delay:
            delay.return_value.id = 'single-print-task'
            for cargo, mark_printed in ((self.pending, True), (self.printed, False)):
                request = self.request(
                    'post', '/labo/impression/cq/',
                    json.dumps({'idcargaison': cargo.pk, 'mark_printed': mark_printed}),
                    content_type='application/json',
                )
                response = impressioncertificat(request)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(json.loads(response.content)['task_id'], 'single-print-task')
                self.assertEqual(delay.call_args.kwargs['marks_printed'], mark_printed)
                self.assertEqual(delay.call_args.args[0], [str(cargo.pk)])
        self.assertEqual(UserActivityLog.objects.filter(action='Bulk Certificate Print Task').count(), 2)
        self.assertFalse(ImpressionResultat.objects.get(idcargaison=self.pending).isPrinted)

    def test_report_rejects_unbounded_requests(self):
        for data in ({}, {'date_start': 'bad', 'date_end': '2026-12-01'},
                     {'date_start': '2024-01-01', 'date_end': '2026-12-01'},
                     {'date_start': '2026-12-01', 'date_end': '2026-12-01', 'format': 'csv'},
                     {'date_start': '2026-12-01', 'date_end': '2026-12-01', 'entrepot': 'bad'}):
            self.assertEqual(responseImpressionReport(
                self.request('post', '/labo/impression/report/', data)).status_code, 400)
        self.assertEqual(responseImpressionReport(self.request('get', '/labo/impression/report/')).status_code, 405)
        with patch('labo.views.generate_impression_report_task.delay') as delay:
            delay.return_value.id = 'report-task-test'
            report = responseImpressionReport(self.request('post', '/labo/impression/report/', {
                'date_start': '2026-12-01', 'date_end': '2026-12-01', 'format': 'xlsx',
            }))
            self.assertEqual(report.status_code, 202)
            self.assertEqual(json.loads(report.content)['task_id'], 'report-task-test')
            self.assertEqual(delay.call_args.args[0], self.user.pk)
        self.assertTrue(UserActivityLog.objects.filter(
            user=self.user, action='Impression Report Task', object_id='report-task-test',
        ).exists())

    def test_report_uses_separate_date_paths_and_bounded_fetch(self):
        filters = {'date_start': '2026-12-01', 'date_end': '2026-12-01', 'format': 'xlsx'}
        with CaptureQueriesContext(connection) as queries:
            content, extension, total = build_impression_report(self.user, filters)
        self.assertEqual(extension, 'xlsx')
        self.assertEqual(total, 1)
        self.assertTrue(content)
        certificate_reads = [query for query in queries if 'enreg_impressionresultat' in query['sql']]
        self.assertEqual(len(certificate_reads), 3)

    def test_report_includes_reprint_logged_after_original_print_date(self):
        log = UserActivityLog.objects.create(
            user=self.user, action='Certificat Imprimé', object_id=str(self.printed.pk),
            description='Réimpression de test',
        )
        UserActivityLog.objects.filter(pk=log.pk).update(
            timestamp=timezone.make_aware(datetime(2026, 12, 2, 12, 0)),
        )
        content, extension, total = build_impression_report(self.user, {
            'date_start': '2026-12-02', 'date_end': '2026-12-02', 'format': 'xlsx',
        })
        self.assertEqual(total, 1)
        sheet = load_workbook(io.BytesIO(content), read_only=True).active
        self.assertEqual(sheet.max_row, 2)

    def test_report_task_generates_stored_file_and_progress(self):
        filters = {'date_start': '2026-12-01', 'date_end': '2026-12-01', 'format': 'xlsx'}
        with patch('labo.tasks.default_storage') as storage:
            with patch.object(generate_impression_report_task, 'update_state') as update_state:
                storage.save.return_value = 'reports/impressions/test.xlsx'
                result = generate_impression_report_task.run(self.user.pk, filters)
        self.assertEqual(result['format'], 'xlsx')
        self.assertEqual(result['total'], 1)
        self.assertEqual(
            [call.kwargs['meta']['phase'] for call in update_state.call_args_list],
            ['filtering', 'loading', 'rendering', 'saving'],
        )
        self.assertTrue(storage.save.call_args.args[1].size)

    def test_pdf_report_builder_returns_pdf(self):
        content, extension, total = build_impression_report(self.user, {
            'date_start': '2026-12-01', 'date_end': '2026-12-01', 'format': 'pdf',
        })
        self.assertEqual((extension, total), ('pdf', 1))
        self.assertTrue(content.startswith(b'%PDF'))

    def test_report_status_and_download_are_owner_only(self):
        UserActivityLog.objects.create(
            user=self.user, action='Impression Report Task', object_id='report-owner-test',
            description='Test task',
        )
        with patch('labo.views.AsyncResult') as result:
            result.return_value.state = 'PROGRESS'
            result.return_value.info = {'phase': 'rendering', 'percent': 75}
            status = impressionReportStatus(
                self.request('get', '/labo/impression/report/status/report-owner-test/'), 'report-owner-test')
            self.assertEqual(json.loads(status.content)['percent'], 75)
            result.return_value.state = 'SUCCESS'
            result.return_value.result = {
                'storage_key': 'private/report.xlsx', 'file_name': 'rapport.xlsx',
                'format': 'xlsx', 'total': 1,
            }
            status = impressionReportStatus(
                self.request('get', '/labo/impression/report/status/report-owner-test/'), 'report-owner-test')
            self.assertNotIn('storage_key', json.loads(status.content))
            with patch('labo.views.default_storage') as storage:
                storage.exists.return_value = True
                storage.open.return_value = io.BytesIO(b'xlsx-test')
                download = impressionReportDownload(
                    self.request('get', '/labo/impression/report/download/report-owner-test/'), 'report-owner-test')
                self.assertEqual(download.status_code, 200)
                self.assertIn('attachment', download['Content-Disposition'])
            other_role = Roles.objects.create(pk=1, role='Administrateur')
            other = MyUser.objects.create_user(username='other_report_user', role=other_role, password='test')
            request = self.request('get', '/labo/impression/report/status/report-owner-test/')
            request.user = other
            self.assertEqual(impressionReportStatus(request, 'report-owner-test').status_code, 404)
            self.assertEqual(impressionReportDownload(request, 'report-owner-test').status_code, 404)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_impression_kpis_cache_reuses_recent_result(self):
        cache.clear()
        first = laboImpressionKPIs(self.request('post', '/labo/impressionKPIs/'))
        with CaptureQueriesContext(connection) as queries:
            second = laboImpressionKPIs(self.request('post', '/labo/impressionKPIs/'))
        self.assertEqual(json.loads(first.content), json.loads(second.content))
        self.assertEqual(len(queries), 0)

    def test_only_task_owner_can_poll(self):
        UserActivityLog.objects.create(
            user=self.user, action='Bulk Certificate Print Task', object_id='test-task',
            description='Test task',
        )
        with patch('labo.views.AsyncResult') as result:
            result.return_value.state = 'PENDING'
            owner = bulkPrintStatus(self.request('get', '/labo/tasks/test-task/status/'), 'test-task')
            self.assertEqual(owner.status_code, 200)
            other_role = Roles.objects.create(pk=1, role='Administrateur')
            other_user = MyUser.objects.create_user(username='other_print_user', role=other_role, password='test')
            request = self.request('get', '/labo/tasks/test-task/status/')
            request.user = other_user
            self.assertEqual(bulkPrintStatus(request, 'test-task').status_code, 404)

    def test_task_progress_and_download_do_not_expose_storage_path(self):
        UserActivityLog.objects.create(
            user=self.user, action='Bulk Certificate Print Task', object_id='print-progress-task',
            description='Test task',
        )
        with patch('labo.views.AsyncResult') as result:
            result.return_value.state = 'PROGRESS'
            result.return_value.info = {
                'phase': 'saving', 'percent': 92, 'done': 1, 'total': 2, 'failed': 1,
            }
            status = bulkPrintStatus(
                self.request('get', '/labo/tasks/print-progress-task/status/'), 'print-progress-task',
            )
            self.assertEqual(json.loads(status.content)['phase'], 'saving')
            self.assertEqual(json.loads(status.content)['percent'], 92)
            result.return_value.state = 'SUCCESS'
            result.return_value.result = {
                'storage_key': 'private/certificates.pdf', 'file_name': 'certificates.pdf',
                'done': 1, 'total': 2, 'failed': 1,
            }
            status = bulkPrintStatus(
                self.request('get', '/labo/tasks/print-progress-task/status/'), 'print-progress-task',
            )
            self.assertNotIn('storage_key', json.loads(status.content))
            self.assertEqual(json.loads(status.content)['failed'], 1)
            with patch('labo.views.default_storage') as storage:
                storage.exists.return_value = True
                storage.open.return_value = io.BytesIO(b'%PDF-test')
                download = downloadCertificatesBulk(
                    self.request('get', '/labo/impressionCertificatBulk/download/print-progress-task/', {'inline': '1'}),
                    'print-progress-task',
                )
                self.assertEqual(download.status_code, 200)
                self.assertIn('inline', download['Content-Disposition'])

    def test_celery_task_reports_real_stages_and_marks_after_save(self):
        ListeLaboratoire.objects.create(denominationLaboratoire='Labo task test')
        pdf = PdfWriter()
        pdf.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        pdf.write(output)
        with patch('labo.tasks.render_certificate_pdf_content', return_value=(output.getvalue(), 'MOGAS')):
            with patch('labo.tasks.default_storage') as storage:
                with patch.object(generate_certificates_pdf_task, 'update_state') as update_state:
                    storage.save.return_value = 'pdf/certificats/test.pdf'
                    result = generate_certificates_pdf_task.run(
                        [str(self.pending.pk)], 'PROVINCE', {}, {}, 'Labo task test', user_id=self.user.pk,
                    )
        self.assertEqual(result['done'], 1)
        self.assertEqual(result['failed'], 0)
        self.assertEqual(
            [call.kwargs['meta']['phase'] for call in update_state.call_args_list],
            ['preparing', 'rendering', 'assembling', 'saving', 'finalizing'],
        )
        self.assertTrue(ImpressionResultat.objects.get(idcargaison=self.pending).isPrinted)


class LaboAnalyseModalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(role='Laboratoire')
        cls.user = MyUser.objects.create_user(username='analyse_test', role=role, password='test')
        cls.city = Ville.objects.create(nomville='Analyse A', province='Province A')
        other_city = Ville.objects.create(nomville='Analyse B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=cls.city)
        warehouse = Entrepot.objects.create(nomentrepot='Labo A', adresseentrepot='A', ville=cls.city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Labo B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur analyse')
        cls.product = Produit.objects.create(nomproduit='MOGAS')
        cls.other_product = Produit.objects.create(nomproduit='GASOIL')
        route = Voie.objects.create(nomvoie='Route')
        common = dict(voie=route, importateur=importer, produit=cls.product,
                      frontiere=cls.city, provenance='CD', volume=100,
                      immatriculation='TEST', etat='Analyse Labo en cours')
        cls.cargo = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other_cargo = Cargaison.objects.create(entrepot=other_warehouse, **common)
        cls.param = ParametresProduits.objects.create(nomParametre='Densité')
        cls.unassigned = ParametresProduits.objects.create(nomParametre='Soufre')
        AffectationParametre.objects.create(idproduit=cls.product, idParametre=cls.param)

    def post(self, view, **data):
        request = RequestFactory().post('/labo/analyse/', data)
        request.user = self.user
        return view(request)

    def test_modal_endpoints_reject_other_warehouse(self):
        cargo_id = self.other_cargo.pk
        self.assertEqual(self.post(saisieResultatAjax, idcargaison=cargo_id).status_code, 404)
        self.assertEqual(self.post(saisieResultatParametreAjax, idcargaison=cargo_id,
                                   idParametre=self.param.pk, inputValue='1').status_code, 404)
        self.assertEqual(self.post(clearSaisie, idcargaison=cargo_id, rowId=self.param.pk).status_code, 404)
        self.assertEqual(self.post(validationResulat, idcargaison=cargo_id).status_code, 404)
        self.assertEqual(self.post(correctionNature, idcargaison=cargo_id,
                                   produit=self.other_product.pk).status_code, 404)

    def test_rejects_unassigned_and_malformed_values(self):
        self.assertEqual(self.post(saisieResultatParametreAjax, idcargaison=self.cargo.pk,
                                   idParametre=self.unassigned.pk, inputValue='1').status_code, 400)
        self.assertEqual(self.post(saisieResultatParametreAjax, idcargaison=self.cargo.pk,
                                   idParametre=self.param.pk, inputValue='NaN').status_code, 400)
        self.assertFalse(ResultatAnalyse.objects.filter(idcargaison=self.cargo).exists())

    def test_modal_endpoints_reject_other_role_and_get(self):
        request = RequestFactory().get('/labo/analyse/')
        request.user = self.user
        self.assertEqual(saisieResultatAjax(request).status_code, 405)
        other_role = Roles.objects.create(role='Autre')
        self.user.role = other_role
        self.user.save(update_fields=['role'])
        self.assertEqual(self.post(saisieResultatAjax, idcargaison=self.cargo.pk).status_code, 404)
        self.assertEqual(self.post(validationResulat, idcargaison=self.cargo.pk).status_code, 404)

    def test_save_clear_and_validate_results(self):
        response = self.post(saisieResultatParametreAjax, idcargaison=self.cargo.pk,
                             idParametre=self.param.pk, inputValue='0')
        self.assertTrue(json.loads(response.content)['completed'])
        self.cargo.refresh_from_db()
        first_entry = self.cargo.date_resultat
        self.assertIsNotNone(first_entry)
        self.assertEqual(self.post(saisieResultatParametreAjax, idcargaison=self.cargo.pk,
                                   idParametre=self.param.pk, inputValue='2').status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.date_resultat, first_entry)
        self.assertEqual(self.post(clearSaisie, idcargaison=self.cargo.pk,
                                   rowId=self.param.pk).status_code, 200)
        self.assertEqual(self.post(validationResulat, idcargaison=self.cargo.pk).status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Validation en cours 1')
        self.assertEqual(self.cargo.date_resultat, first_entry)
        self.assertEqual(self.post(validationResulat, idcargaison=self.cargo.pk).status_code, 404)

    def test_blank_result_does_not_date_the_certificate(self):
        response = self.post(saisieResultatParametreAjax, idcargaison=self.cargo.pk,
                             idParametre=self.param.pk, inputValue='')
        self.assertFalse(json.loads(response.content)['completed'])
        self.cargo.refresh_from_db()
        self.assertIsNone(self.cargo.date_resultat)

    def test_legacy_result_entry_sets_the_same_date(self):
        request = RequestFactory().post('/labo/saisieResultatParametre/', {'valeurResultat': '1.5'})
        request.user = self.user
        request.session = {'pk': self.cargo.pk}
        self.assertEqual(saisieResultatParametre(request, self.param.pk).status_code, 302)
        self.cargo.refresh_from_db()
        self.assertIsNotNone(self.cargo.date_resultat)

    def test_validate_without_results(self):
        self.assertEqual(self.post(validationResulat, idcargaison=self.cargo.pk).status_code, 200)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.etat, 'Validation en cours 1')

    def test_correction_requires_valid_product(self):
        self.assertEqual(self.post(correctionNature, idcargaison=self.cargo.pk,
                                   produit='bad').status_code, 400)
        self.cargo.refresh_from_db()
        self.assertEqual(self.cargo.produit_id, self.product.pk)


class LaboRequestValidationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(pk=1, id=1, role_id=4, is_authenticated=True)

    def post_list(self, payload):
        request = self.factory.post('/labo/echantillon/', json.dumps(payload), content_type='application/json')
        request.user = self.user
        return affichageenchantillonResponse(request)

    def post_reception(self, payload):
        request = self.factory.post('/labo/reception/', json.dumps(payload), content_type='application/json')
        request.user = self.user
        return receptionechantillon(request)

    def test_list_requires_filter(self):
        self.assertEqual(self.post_list({'entrepot_id': 'all'}).status_code, 400)

    def test_list_rejects_malformed_or_oversized_filters(self):
        for payload in (
            [],
            {'num_dossier': '9' * 100},
            {'num_re': 'abc'},
            {'immatriculation': 'x' * 251},
            {'entrepot_id': 'invalid'},
            {'qrcode': 'test', 'page': '9' * 100},
            {'qrcode': 'test', 'page_size': 100000},
            {'qrcode': 'test', 'page_size': 0},
            {'qrcode': 'test', 'dir': 'invalid'},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.post_list(payload).status_code, 400)

    def test_list_denies_other_role(self):
        self.user.role_id = 2
        self.assertEqual(self.post_list({'qrcode': 'test'}).status_code, 403)

    def test_page_denies_other_role(self):
        self.user.role_id = 2
        request = self.factory.get('/labo/')
        request.user = self.user
        self.assertEqual(affichageenchantillon(request).status_code, 403)

    def test_reception_rejects_bad_id_and_role(self):
        self.assertEqual(self.post_reception({'idcargaison': 'invalid'}).status_code, 400)
        self.assertEqual(self.post_reception({'idcargaison': '9' * 100}).status_code, 400)
        self.user.role_id = 2
        self.assertEqual(self.post_reception({'idcargaison': 1}).status_code, 403)

    def test_reception_requires_post(self):
        request = self.factory.get('/labo/reception/')
        request.user = self.user
        self.assertEqual(receptionechantillon(request).status_code, 405)


class LaboReceptionAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(role='Laboratoire')
        cls.user = MyUser.objects.create_user(username='labo_test', role=role, password='test')
        cls.city = Ville.objects.create(nomville='Ville A', province='Province A')
        cls.other_city = Ville.objects.create(nomville='Ville B', province='Province B')
        AffectationVille.objects.create(username=cls.user, ville=cls.city)
        cls.warehouse = Entrepot.objects.create(nomentrepot='Entrepôt A', adresseentrepot='A', ville=cls.city)
        cls.other_warehouse = Entrepot.objects.create(nomentrepot='Entrepôt B', adresseentrepot='B', ville=cls.other_city)
        cls.importer = Importateur.objects.create(nomimportateur='Importateur test')
        cls.product = Produit.objects.create(nomproduit='MOGAS')
        cls.route = Voie.objects.create(nomvoie='Route')

    def make_cargo(self, warehouse):
        cargo = Cargaison.objects.create(
            voie=self.route, importateur=self.importer, produit=self.product,
            frontiere=self.city, provenance='CD', entrepot=warehouse,
            volume=100, immatriculation='TEST', etat='Echantillonner',
        )
        Entrepot_echantillon.objects.create(idcargaison=cargo, qte='1')
        cargo.qrcode = f'QR-{cargo.pk}'
        cargo.save(update_fields=['qrcode'])
        return cargo

    def receive(self, cargo):
        request = RequestFactory().post(
            '/labo/reception/', json.dumps({'idcargaison': cargo.pk}), content_type='application/json',
        )
        request.user = self.user
        return receptionechantillon(request)

    def test_cannot_receive_outside_assigned_city(self):
        cargo = self.make_cargo(self.other_warehouse)
        self.assertEqual(self.receive(cargo).status_code, 404)
        cargo.refresh_from_db()
        self.assertEqual(cargo.etat, 'Echantillonner')
        self.assertFalse(LaboReception.objects.filter(pk=cargo.pk).exists())

    def test_reception_is_single_use(self):
        cargo = self.make_cargo(self.warehouse)
        response = self.receive(cargo)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.receive(cargo).status_code, 409)
        cargo.refresh_from_db()
        self.assertEqual(cargo.etat, 'Analyse Labo en cours')
        self.assertEqual(LaboReception.objects.filter(pk=cargo.pk).count(), 1)

    def mobile_receive(self, cargo):
        request = APIRequestFactory().post(
            '/api/receptionEchantillonLabo/', {'qrCode': cargo.qrcode}, format='json',
        )
        force_authenticate(request, user=self.user)
        return receptionEchantillonLabo(request)

    def test_mobile_reception_respects_city_assignment(self):
        cargo = self.make_cargo(self.other_warehouse)
        self.assertEqual(self.mobile_receive(cargo).status_code, 404)
        self.assertFalse(LaboReception.objects.filter(pk=cargo.pk).exists())

    def test_mobile_reception_is_single_use(self):
        cargo = self.make_cargo(self.warehouse)
        self.assertEqual(self.mobile_receive(cargo).status_code, 200)
        self.assertEqual(self.mobile_receive(cargo).status_code, 409)
        self.assertEqual(LaboReception.objects.filter(pk=cargo.pk).count(), 1)
