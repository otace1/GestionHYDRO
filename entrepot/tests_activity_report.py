from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import AffectationEntrepot, MyUser, Roles
from enreg.models import Cargaison, Entrepot, Importateur, Produit, Ville, Voie

from .activity_report import WarehouseActivityFilters


class WarehouseActivityReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(idrole=3, role='Entrepôt')
        cls.user = MyUser.objects.create_user('warehouse_report_user', role, 'test-password')
        city = Ville.objects.create(nomville='Ville test', province='Province test')
        cls.assigned = Entrepot.objects.create(nomentrepot='Entrepôt autorisé', adresseentrepot='Adresse', ville=city)
        cls.other = Entrepot.objects.create(nomentrepot='Entrepôt privé', adresseentrepot='Adresse', ville=city)
        AffectationEntrepot.objects.create(username=cls.user, entrepot=cls.assigned)
        supplier = Importateur.objects.create(nomimportateur='Fournisseur test')
        product = Produit.objects.create(nomproduit='GASOIL')
        route = Voie.objects.create(nomvoie='Route')
        for warehouse in (cls.assigned, cls.other):
            Cargaison.objects.create(
                entrepot=warehouse, importateur=supplier, produit=product,
                frontiere=city, voie=route, volume=12.5,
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
