import json

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from accounts.models import AffectationVille, MyUser, Roles
from enreg.models import (
    Banques, BureauDGDA, Cargaison, Entrepot, Importateur,
    Liquidation, LiquidationModel, Produit, Ville, Voie,
)
from facturations.views import facturations, facturationsResponse, saisiebl


class FacturationsPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Roles.objects.create(idrole=7, role='Agent Hydro')
        denied_role = Roles.objects.create(idrole=2, role='Autre')
        cls.user = MyUser.objects.create_user('paymenttest', role, 'test-password')
        cls.denied_user = MyUser.objects.create_user('paymentdenied', denied_role, 'test-password')
        city = Ville.objects.create(nomville='Ville paiements', province='Province')
        other_city = Ville.objects.create(nomville='Autre ville', province='Province')
        AffectationVille.objects.create(username=cls.user, ville=city)
        warehouse = Entrepot.objects.create(nomentrepot='Dépôt A', adresseentrepot='A', ville=city)
        other_warehouse = Entrepot.objects.create(nomentrepot='Dépôt B', adresseentrepot='B', ville=other_city)
        importer = Importateur.objects.create(nomimportateur='Importateur A')
        product = Produit.objects.create(nomproduit='GASOIL')
        road = Voie.objects.create(nomvoie='Route')
        common = dict(voie=road, importateur=importer, produit=product,
                      frontiere=city, volume=40, declaration='DECL-100')
        cls.cargo = Cargaison.objects.create(entrepot=warehouse, **common)
        cls.other_cargo = Cargaison.objects.create(entrepot=other_warehouse, **common)
        cls.bureau = BureauDGDA.objects.create(codebureau='A1', descriptionbureau='Bureau A')
        cls.bank = Banques.objects.create(nombanque='Banque A')
        cls.modele = LiquidationModel.objects.create(liquidationModel='Modèle A')

    def table_request(self, user=None, **params):
        request = RequestFactory().get('/facturations/appurements/', params)
        request.user = user or self.user
        return request

    def payment_request(self, cargo=None, user=None, **changes):
        data = {
            'pk': str((cargo or self.cargo).pk), 'datebl': '2026-01-10',
            'datepay': '2026-01-11', 'numerobl': '123',
            'codebureau': str(self.bureau.pk), 'bankName': str(self.bank.pk),
            'modele': str(self.modele.pk), 'vol_liq': '30.0000', 'paiement': 'total',
        }
        data.update(changes)
        request = RequestFactory().post('/facturations/saisiebl/', data)
        request.user = user or self.user
        return request

    def test_page_and_table_are_scoped(self):
        page = RequestFactory().get('/facturations/')
        page.user = self.user
        page_response = facturations(page)
        self.assertEqual(page_response.status_code, 200)
        self.assertContains(page_response, 'id="post-form"')
        with CaptureQueriesContext(connection) as queries:
            response = facturationsResponse(self.table_request())
        self.assertLessEqual(len(queries), 3)
        self.assertFalse(any('GROUP BY' in query['sql'].upper() for query in queries))
        payload = json.loads(response.content)
        self.assertEqual(payload['recordsTotal'], 1)
        self.assertEqual(payload['recordsFiltered'], 1)
        self.assertEqual([row['idcargaison'] for row in payload['data']], [self.cargo.pk])
        self.assertEqual(payload['data'][0]['gsvTotal'], 0)

    def test_search_and_pagination_are_bounded(self):
        self.assertEqual(json.loads(facturationsResponse(self.table_request(**{
            'search[value]': 'DECL',
        })).content)['recordsFiltered'], 1)
        self.assertEqual(json.loads(facturationsResponse(self.table_request(**{
            'search[value]': 'ABSENT',
        })).content)['recordsFiltered'], 0)
        for params in ({'length': '-1'}, {'length': '1000'}, {'start': 'bad'},
                       {'draw': '-1'}, {'search[value]': 'x' * 101}):
            with self.subTest(params=params):
                self.assertEqual(facturationsResponse(self.table_request(**params)).status_code, 400)
        out_of_range = json.loads(facturationsResponse(self.table_request(start='100')).content)
        self.assertEqual(out_of_range['data'], [])
        self.assertEqual(out_of_range['recordsTotal'], 1)

    def test_table_query_count_does_not_grow_with_rows(self):
        Cargaison.objects.bulk_create([
            Cargaison(voie=self.cargo.voie, importateur=self.cargo.importateur,
                      produit=self.cargo.produit, frontiere=self.cargo.frontiere,
                      entrepot=self.cargo.entrepot, volume=20)
            for _ in range(15)
        ])
        with CaptureQueriesContext(connection) as queries:
            payload = json.loads(facturationsResponse(self.table_request(length='20')).content)
        self.assertEqual(len(payload['data']), 16)
        self.assertLessEqual(len(queries), 3)

    def test_table_scope_tracks_assignment_changes_without_duplicate_rows(self):
        AffectationVille.objects.create(username=self.user, ville=self.cargo.entrepot.ville)
        with_duplicate = json.loads(facturationsResponse(self.table_request()).content)
        self.assertEqual(with_duplicate['recordsTotal'], 1)
        self.assertEqual(len(with_duplicate['data']), 1)

        AffectationVille.objects.filter(username=self.user).delete()
        revoked = json.loads(facturationsResponse(self.table_request()).content)
        self.assertEqual(revoked['recordsTotal'], 0)
        self.assertEqual(revoked['data'], [])

    def test_deep_page_keeps_stable_order_and_scope(self):
        Cargaison.objects.bulk_create([
            Cargaison(voie=self.cargo.voie, importateur=self.cargo.importateur,
                      produit=self.cargo.produit, frontiere=self.cargo.frontiere,
                      entrepot=self.cargo.entrepot, volume=20)
            for _ in range(2020)
        ])
        expected_ids = list(Cargaison.objects.filter(entrepot=self.cargo.entrepot)
                            .order_by('-dateheurecargaison', '-idcargaison')
                            .values_list('idcargaison', flat=True)[2000:2020])
        with CaptureQueriesContext(connection) as queries:
            response = facturationsResponse(self.table_request(start='2000', length='20'))
        payload = json.loads(response.content)
        self.assertEqual(payload['recordsTotal'], 2021)
        self.assertEqual([row['idcargaison'] for row in payload['data']], expected_ids)
        self.assertNotIn(self.other_cargo.pk, expected_ids)
        self.assertLessEqual(len(queries), 4)

    def test_payment_rejects_invalid_or_out_of_scope_requests(self):
        self.assertEqual(saisiebl(self.payment_request(cargo=self.other_cargo)).status_code, 404)
        self.assertEqual(saisiebl(self.payment_request(pk='not-a-number')).status_code, 400)
        self.assertEqual(saisiebl(self.payment_request(vol_liq='-1')).status_code, 400)
        self.assertEqual(saisiebl(self.payment_request(paiement='unexpected')).status_code, 400)
        self.assertEqual(Liquidation.objects.count(), 0)
        self.assertEqual(facturationsResponse(self.table_request(user=self.denied_user)).status_code, 403)
        self.assertEqual(saisiebl(self.payment_request(user=self.denied_user)).status_code, 403)

    def test_payment_is_atomic_and_rejects_duplicate_bl(self):
        self.assertEqual(saisiebl(self.payment_request()).status_code, 200)
        self.assertEqual(saisiebl(self.payment_request()).status_code, 409)
        self.assertEqual(Liquidation.objects.filter(idcargaison=self.cargo).count(), 1)
        self.cargo.refresh_from_db()
        self.assertTrue(self.cargo.controlLiquidation)
        self.assertEqual(json.loads(facturationsResponse(self.table_request()).content)['recordsTotal'], 0)

    def test_partial_payment_moves_cargo_out_of_initial_queue(self):
        self.assertEqual(saisiebl(self.payment_request(paiement='partiel')).status_code, 200)
        self.cargo.refresh_from_db()
        self.assertTrue(self.cargo.partialLiquidattion)
        self.assertFalse(self.cargo.controlLiquidation)
        self.assertEqual(Liquidation.objects.get(idcargaison=self.cargo).type_appurement, 'partiel')
        self.assertEqual(json.loads(facturationsResponse(self.table_request()).content)['recordsTotal'], 0)
