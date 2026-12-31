from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.core.files.storage import FileSystemStorage
from django.http import HttpResponse
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import AffectationEntrepot, AffectationVille, MyUser, Roles
from enreg.models import (
    Cargaison, Entrepot, Entrepot_echantillon, Importateur, ImpressionResultat,
    Inspection, Produit, Ville, Voie,
)

from .activity_report import WarehouseActivityFilters
from .tasks import export_warehouse_activity_xlsx


class WarehouseActivityReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(idrole=3, role='Entrepôt')
        cls.user = MyUser.objects.create_user('warehouse_report_user', role, 'test-password')
        cls.city = Ville.objects.create(nomville='Ville test', province='Province test')
        cls.assigned = Entrepot.objects.create(nomentrepot='Entrepôt autorisé', adresseentrepot='Adresse', ville=cls.city)
        cls.other = Entrepot.objects.create(nomentrepot='Entrepôt privé', adresseentrepot='Adresse', ville=cls.city)
        AffectationEntrepot.objects.create(username=cls.user, entrepot=cls.assigned)
        supplier = Importateur.objects.create(nomimportateur='Fournisseur test')
        product = Produit.objects.create(nomproduit='GASOIL')
        route = Voie.objects.create(nomvoie='Route')
        for warehouse in (cls.assigned, cls.other):
            Cargaison.objects.create(
                entrepot=warehouse, importateur=supplier, produit=product,
                frontiere=cls.city, voie=route, volume=12.5,
                provenance='CD',
                immatriculation=f'CAMION-{warehouse.pk}',
            )

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse('warehouse_activity_report')

    def test_report_contains_only_assigned_warehouse(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['summary']['cargo_count'], 1)
        self.assertContains(response, 'CAMION-' + str(self.assigned.pk))
        self.assertNotContains(response, 'CAMION-' + str(self.other.pk))
        self.assertContains(response, 'Exporter Excel')

    def test_status_filter_uses_report_milestones_and_pending_states(self):
        cargo = Cargaison.objects.get(entrepot=self.assigned)
        cargo.etat = 'En attente requisition'
        cargo.save(update_fields=['etat'])
        choices = dict(WarehouseActivityFilters().fields['status'].choices)
        self.assertEqual(set(choices), {'', 'sampled', 'inspected', 'pending_requisition', 'to_unload'})

        def filtered_count(status):
            response = self.client.get(self.url, {'status': status})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['form'].cleaned_data['status'], status)
            self.assertIn('status=' + status, response.context['filter_query'])
            return response.context['summary']['cargo_count']

        self.assertEqual(filtered_count('pending_requisition'), 1)
        self.assertEqual(filtered_count('sampled'), 0)
        Entrepot_echantillon.objects.create(idcargaison=cargo)
        self.assertEqual(filtered_count('sampled'), 1)
        self.assertEqual(filtered_count('inspected'), 0)
        Inspection.objects.create(idcargaison=cargo, dens=820, temp=20)
        self.assertEqual(filtered_count('inspected'), 1)
        cargo.etat = 'Conforme aux exigences'
        cargo.save(update_fields=['etat'])
        ImpressionResultat.objects.create(idcargaison=cargo, isConforme=True)
        self.assertEqual(filtered_count('to_unload'), 1)
        ImpressionResultat.objects.create(idcargaison=cargo, isConforme=True)
        self.assertEqual(filtered_count('to_unload'), 1)
        cargo.dateDechargement = timezone.now()
        cargo.save(update_fields=['dateDechargement'])
        self.assertEqual(filtered_count('to_unload'), 0)

    def test_invalid_status_filter_is_rejected(self):
        response = self.client.get(self.url, {'status': 'unknown'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('status', response.context['form'].errors)
        self.assertIsNone(response.context['page'])

    def test_main_page_links_to_report(self):
        response = self.client.get(reverse('entrepot'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.url}"')

    def test_main_register_shows_only_active_stages(self):
        response = self.client.get(reverse('entrepot'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'tab=pending')
        self.assertContains(response, 'tab=to_inspect')
        self.assertContains(response, 'tab=to_unload')
        self.assertNotContains(response, 'tab=inspected')
        self.assertNotContains(response, 'tab=completed')

    def test_historical_register_links_open_activity_report(self):
        for tab in ('inspected', 'completed'):
            with self.subTest(tab=tab):
                response = self.client.get(reverse('entrepot'), {'tab': tab})
                self.assertRedirects(response, self.url)

    def test_document_actions_and_inspected_gsv_follow_availability(self):
        cargo = Cargaison.objects.get(entrepot=self.assigned)
        response = self.client.get(self.url)
        row = response.context['page'].object_list[0]
        self.assertFalse(row['has_sampling_report'])
        self.assertFalse(row['has_inspection_report'])
        self.assertNotContains(response, reverse('rapportechantillonage', args=[cargo.pk]))

        Entrepot_echantillon.objects.create(idcargaison=cargo)
        response = self.client.get(self.url)
        self.assertTrue(response.context['page'].object_list[0]['has_sampling_report'])
        self.assertContains(response, reverse('rapportechantillonage', args=[cargo.pk]) + '?view=1')
        self.assertNotContains(response, f'href="{reverse("rapport", args=[cargo.pk])}"')

        Inspection.objects.create(idcargaison=cargo, dens=820, temp=20)
        cargo.gsv_total = 11.7
        cargo.save(update_fields=['gsv_total'])
        response = self.client.get(self.url)
        self.assertEqual(response.context['summary']['gsv_inspected'], 11.7)
        self.assertFalse(response.context['page'].object_list[0]['has_inspection_report'])

        AffectationVille.objects.create(username=self.user, ville=self.city)
        response = self.client.get(self.url)
        self.assertTrue(response.context['page'].object_list[0]['has_inspection_report'])
        self.assertContains(response, f'href="{reverse("rapport", args=[cargo.pk])}"')

    def test_sampling_report_can_open_inline_without_changing_download_default(self):
        cargo = Cargaison.objects.get(entrepot=self.assigned)
        Entrepot_echantillon.objects.create(idcargaison=cargo)
        url = reverse('rapportechantillonage', args=[cargo.pk])
        with patch('entrepot.views.render_to_pdf',
                   side_effect=lambda *args: HttpResponse(b'%PDF', content_type='application/pdf')) as render:
            inline_response = self.client.get(url, {'view': '1'})
            download_response = self.client.get(url)
            self.assertEqual(render.call_args.args[0], 'entrepot/rapportechantillonage.html')
        self.assertTrue(inline_response['Content-Disposition'].startswith('inline;'))
        self.assertTrue(download_response['Content-Disposition'].startswith('attachment;'))

    def test_inspection_report_uses_warehouse_template(self):
        cargo = Cargaison.objects.get(entrepot=self.assigned)
        AffectationVille.objects.create(username=self.user, ville=self.city)
        Inspection.objects.create(idcargaison=cargo, dens=820, temp=20)
        with patch('entrepot.views.num_cert_inspection', return_value=8), \
             patch('entrepot.views.render_to_pdf',
                   return_value=HttpResponse(b'%PDF', content_type='application/pdf')) as render:
            response = self.client.get(reverse('rapport', args=[cargo.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(render.call_args.args[0], 'entrepot/rapport.html')

    def test_other_warehouse_filter_cannot_expand_scope(self):
        response = self.client.get(self.url, {'warehouse': str(self.other.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertIn('warehouse', response.context['form'].errors)
        self.assertIsNone(response.context['page'])

    def test_invalid_period_is_rejected(self):
        today = timezone.localdate()
        form = WarehouseActivityFilters({
            'date_from': (today - timedelta(days=367)).isoformat(),
            'date_to': today.isoformat(),
        })
        self.assertFalse(form.is_valid())
        self.assertIn('date_to', form.errors)

    def test_other_role_cannot_open_report(self):
        role = Roles.objects.create(idrole=2, role='Autre')
        self.user.role = role
        self.user.save(update_fields=['role'])
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)

    def test_export_start_rejects_other_warehouse_and_records_scope(self):
        url = reverse('warehouse_activity_export_start')
        today = timezone.localdate().isoformat()
        with patch('entrepot.views.export_warehouse_activity_xlsx.delay') as delay:
            rejected = self.client.post(url, {'date_from': today, 'date_to': today, 'warehouse': str(self.other.pk)})
            self.assertEqual(rejected.status_code, 400)
            delay.assert_not_called()
            task_id = 'ed5ae490-f087-4b1e-89f1-c752fcb1e4ca'
            delay.return_value = SimpleNamespace(id=task_id)
            accepted = self.client.post(url, {'date_from': today, 'date_to': today,
                                              'warehouse': str(self.assigned.pk), 'status': 'sampled'})
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()['task_id'], task_id)
        self.assertEqual(self.client.session['warehouse_activity_exports'][task_id], [self.assigned.pk])
        self.assertEqual(delay.call_args.args[2], [self.assigned.pk])
        self.assertEqual(delay.call_args.args[0]['status'], 'sampled')

    def test_export_start_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        today = timezone.localdate().isoformat()
        response = client.post(reverse('warehouse_activity_export_start'), {
            'date_from': today, 'date_to': today, 'warehouse': '',
        })
        self.assertEqual(response.status_code, 403)

    def test_export_download_requires_ownership_and_current_assignment(self):
        task_id = UUID('ed5ae490-f087-4b1e-89f1-c752fcb1e4ca')
        status_url = reverse('warehouse_activity_export_status', args=[task_id])
        download_url = reverse('warehouse_activity_export_download', args=[task_id])
        result = {'storage_key': 'warehouse_activity/report.xlsx', 'file_name': 'report.xlsx',
                  'rows': 1, 'scope_ids': [self.assigned.pk]}
        task = SimpleNamespace(state='SUCCESS', result=result)
        with patch('entrepot.views.AsyncResult', return_value=task):
            self.assertEqual(self.client.get(status_url).status_code, 404)
            session = self.client.session
            session['warehouse_activity_exports'] = {str(task_id): [self.assigned.pk]}
            session.save()
            self.assertEqual(self.client.get(status_url).json()['state'], 'SUCCESS')
            with patch('entrepot.views.generated_document_storage', return_value=SimpleNamespace(open=lambda *args: BytesIO(b'xlsx'))):
                download = self.client.get(download_url)
            self.assertEqual(download.status_code, 200)
            self.assertIn('attachment', download['Content-Disposition'])
            with patch('entrepot.views.assigned_warehouses', return_value=[]):
                self.assertEqual(self.client.get(status_url).status_code, 404)
                self.assertEqual(self.client.get(download_url).status_code, 404)

    def test_export_task_writes_only_assigned_rows_as_excel_text(self):
        cargo = Cargaison.objects.get(entrepot=self.assigned)
        cargo.immatriculation = '=1+1'
        cargo.etat = 'En attente requisition'
        cargo.save(update_fields=['immatriculation', 'etat'])
        Cargaison.objects.create(
            entrepot=self.assigned, importateur=cargo.importateur, produit=cargo.produit,
            frontiere=cargo.frontiere, voie=cargo.voie, volume=1, provenance='CD',
            immatriculation='HORS-FILTRE',
        )
        today = timezone.localdate().isoformat()
        params = {'date_from': today, 'date_to': today, 'warehouse': '', 'status': 'pending_requisition'}
        with TemporaryDirectory() as directory:
            storage = FileSystemStorage(location=directory)
            with patch('entrepot.tasks.generated_document_storage', return_value=storage):
                result = export_warehouse_activity_xlsx.apply(
                    args=(params, self.user.pk, [self.assigned.pk]), throw=True,
                ).get()
            with storage.open(result['storage_key'], 'rb') as file:
                workbook = load_workbook(file, read_only=True)
                rows = list(workbook['Cargaisons'].rows)
            self.assertEqual(result['rows'], 1)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][3].value, '=1+1')
            self.assertEqual(rows[1][3].data_type, 's')

    def test_export_task_rechecks_assignment_before_reading_cargo(self):
        today = timezone.localdate().isoformat()
        with self.assertRaises(ValueError):
            export_warehouse_activity_xlsx.apply(
                args=({'date_from': today, 'date_to': today, 'warehouse': ''},
                      self.user.pk, [self.other.pk]),
                throw=True,
            ).get()
