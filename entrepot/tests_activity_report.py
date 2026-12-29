from datetime import timedelta
from unittest.mock import patch

from django.http import HttpResponse
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import AffectationEntrepot, AffectationVille, MyUser, Roles
from enreg.models import Cargaison, Entrepot, Entrepot_echantillon, Importateur, Inspection, Produit, Ville, Voie

from .activity_report import WarehouseActivityFilters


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

    def test_main_page_links_to_report(self):
        response = self.client.get(reverse('entrepot'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.url}"')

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
        with patch('entrepot.views.render_to_pdf', side_effect=lambda *args: HttpResponse(b'%PDF', content_type='application/pdf')):
            inline_response = self.client.get(url, {'view': '1'})
            download_response = self.client.get(url)
        self.assertTrue(inline_response['Content-Disposition'].startswith('inline;'))
        self.assertTrue(download_response['Content-Disposition'].startswith('attachment;'))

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
