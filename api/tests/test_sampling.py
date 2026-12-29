from urllib.parse import urlencode

from django.urls import reverse

from accounts.models import AffectationEntrepot, MyUser, Roles
from enreg.models import Cargaison, Entrepot_echantillon
from .base import CargoAPITestCase

WAITING = "En attente d'echantillonage"
METHOD = 'RUNNING SAMPLING'


class SamplingTestCase(CargoAPITestCase):
    def waiting_cargo(self, plate='ABC123', minutes=0, **kwargs):
        cargo = self.make_cargo(plate, minutes, etat=WAITING, **kwargs)
        Cargaison.objects.filter(pk=cargo.pk).update(qrcode=f'qr-{cargo.pk}', numdos=77, numreq='REQ-9')
        return cargo

    def save_sample(self, cargo, **changes):
        # Form-encoded, as the app sends it.
        data = {'id': cargo.pk, 'matriculeAgent': 'AG-1', 'methodeUtilisee': METHOD, 'qte': '2.0', **changes}
        return self.client.post(reverse('enregistrementEchantillonnage'), urlencode(data), content_type='application/x-www-form-urlencoded')

    def assertRefused(self, response, status_code, *words):
        self.assertEqual(response.status_code, status_code)
        self.assertIsInstance(response.data, dict)
        for word in words:
            self.assertIn(word, response.data['detail'])

    def use_role(self, pk):
        role, _ = Roles.objects.get_or_create(pk=pk, defaults={'role': 'Autre'})
        user = MyUser.objects.create_user(f'user_{pk}', role, 'test-password')
        AffectationEntrepot.objects.create(username=user, entrepot=self.entrepot)
        self.client.force_authenticate(user)


class SamplingListTests(SamplingTestCase):
    def get(self, **params):
        return self.client.get(reverse('cargaisonEchantillonnageList'), params)

    def ids(self, response):
        return [row['id'] for row in response.data['last_response']]

    def test_page_size_and_legacy_pagination(self):
        for n in range(12):
            self.waiting_cargo(f'P{n}', n)
        self.assertEqual(len(self.ids(self.get(page=1, page_size=10))), 10)
        self.assertEqual(len(self.ids(self.get(pagination=7))), 7)

    def test_page_past_the_end_is_empty(self):
        self.waiting_cargo()
        self.assertEqual(self.ids(self.get(page=2)), [])

    def test_cursor_is_unaffected_by_arrivals_and_departures(self):
        cargos = [self.waiting_cargo(f'P{n}', n // 2) for n in range(7)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        first = self.get(page_size=4, cursor='')
        self.waiting_cargo('NEW', 60)
        Cargaison.objects.filter(pk=expected[3]).update(etat='Echantillonner')
        second = self.get(page_size=4, cursor=first.data['next'])
        self.assertEqual(self.ids(first) + self.ids(second), expected)
        self.assertIsNone(second.data['next'])

    def test_without_cursor_the_response_holds_only_the_rows(self):
        # The released application lists every top-level value of the response.
        cargos = [self.waiting_cargo(f'P{n}', n) for n in range(12)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        pages = [self.get(page=page, search='', page_size=10).json() for page in (1, 2, 3)]
        self.assertEqual([list(page) for page in pages], [['last_response']] * 3)
        self.assertEqual([[row['id'] for row in page['last_response']] for page in pages],
                         [expected[:10], expected[10:], []])

    def test_malformed_cursor_is_refused(self):
        self.assertRefused(self.get(cursor='abc'), 400, 'Curseur')

    def test_row_format(self):
        cargo = self.waiting_cargo()
        self.make_cargo('NOT-WAITING')
        self.waiting_cargo('ELSEWHERE', entrepot=self.other_entrepot)
        response = self.get(cursor='').json()
        self.assertEqual(response, {
            'count': 1,
            'next': None,
            'last_response': [{
                'id': cargo.pk,
                'numdos': 77,
                'requisition': 'REQ-9',
                'dateheurecargaison': '2026-12-01',
                'importateur': 'ALPHA PETROLE',
                'immatriculation': 'ABC123',
                'produit': 'GASOIL',
                'volume': 30.0,
            }],
        })


class SaveSampleTests(SamplingTestCase):
    def test_valid_sample_is_saved(self):
        cargo = self.waiting_cargo()
        response = self.save_sample(cargo)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['numRappEch'], 1)
        self.assertEqual(Entrepot_echantillon.objects.get(pk=cargo.pk).qte, '2.0')
        cargo.refresh_from_db()
        self.assertEqual(cargo.etat, 'Echantillonner')

    def test_empty_or_invalid_values_are_refused_with_a_reason(self):
        cargo = self.waiting_cargo()
        cases = [('qte', value, 'quantité') for value in ('', 'null', 'abc', '0', '-1', 'nan', 'inf')]
        cases += [('matriculeAgent', value, 'matricule') for value in ('', '  ', 'null', 'x' * 257)]
        cases += [('methodeUtilisee', value, 'méthode') for value in ('', 'null', 'NULL', 'x' * 257)]
        cases += [('id', value, 'argaison') for value in ('', 'null', 'abc', '99999999999')]
        for field, value, word in cases:
            with self.subTest(field=field, value=value[:10]):
                self.assertRefused(self.save_sample(cargo, **{field: value}), 400, word)
        self.assertFalse(Entrepot_echantillon.objects.exists())

    def test_second_sample_is_refused_and_the_first_is_kept(self):
        cargo = self.waiting_cargo()
        self.save_sample(cargo)
        self.assertRefused(self.save_sample(cargo, qte='9'), 409, 'déjà')
        self.assertEqual(Entrepot_echantillon.objects.get(pk=cargo.pk).qte, '2.0')

    def test_cargo_that_is_not_waiting_is_refused(self):
        self.assertRefused(self.save_sample(self.make_cargo('EARLY')), 409, "pas en attente")

    def test_cargo_of_another_warehouse_is_not_found(self):
        self.assertRefused(self.save_sample(self.waiting_cargo(entrepot=self.other_entrepot)), 404, 'introuvable')

    def test_other_roles_are_refused(self):
        self.use_role(2)
        self.assertRefused(self.save_sample(self.waiting_cargo()), 403, 'autorisé')


class SamplingReportTests(SamplingTestCase):
    def report(self, **params):
        return self.client.get(reverse('rapportEchantillonnage'), params)

    def test_report_repeats_the_response_of_the_save(self):
        cargo = self.waiting_cargo()
        saved = self.save_sample(cargo).json()
        self.assertEqual(self.report(id=cargo.pk).json(), saved)
        self.assertEqual(self.report(qrCode=f'qr-{cargo.pk}').json(), saved)
        self.assertEqual(saved['id'], cargo.pk)
        self.assertEqual(saved['qteLabo'], '2.0')
        self.assertTrue(saved['dateEchantillonnage'].endswith('+02:00'))

    def test_report_is_available_after_the_cargo_has_moved_on(self):
        cargo = self.waiting_cargo()
        self.save_sample(cargo)
        Cargaison.objects.filter(pk=cargo.pk).update(etat='Conforme aux exigences')
        self.assertEqual(self.report(id=cargo.pk).status_code, 200)

    def test_missing_or_invalid_reference_is_refused(self):
        self.assertRefused(self.report(), 400)
        self.assertRefused(self.report(id='null'), 400)

    def test_cargo_without_sample_is_not_found(self):
        self.assertRefused(self.report(id=self.waiting_cargo().pk), 404, 'Aucun')

    def test_cargo_of_another_warehouse_is_not_found(self):
        cargo = self.waiting_cargo()
        self.save_sample(cargo)
        Cargaison.objects.filter(pk=cargo.pk).update(entrepot=self.other_entrepot)
        self.assertRefused(self.report(id=cargo.pk), 404)

    def test_other_roles_are_refused(self):
        self.use_role(2)
        self.assertRefused(self.report(id=self.waiting_cargo().pk), 403, 'autorisé')


class ScanSamplingTests(SamplingTestCase):
    def scan(self, **data):
        return self.client.post(reverse('scanEchantillonnage'), urlencode(data), content_type='application/x-www-form-urlencoded')

    def test_waiting_cargo_is_returned(self):
        cargo = self.waiting_cargo()
        response = self.scan(qrCode=f' qr-{cargo.pk} ')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'id': cargo.pk, 'numdos': 77, 'requisition': 'REQ-9', 'dateheurecargaison': '2026-12-01',
            'importateur': 'ALPHA PETROLE', 'immatriculation': 'ABC123', 'produit': 'GASOIL', 'volume': 30.0,
        })

    def test_warehouse_assigned_twice_still_finds_the_cargo(self):
        AffectationEntrepot.objects.create(username=self.user, entrepot=self.entrepot)
        self.assertEqual(self.scan(qrCode=f'qr-{self.waiting_cargo().pk}').status_code, 200)

    def test_sampled_cargo_is_refused(self):
        cargo = self.waiting_cargo()
        self.save_sample(cargo)
        self.assertRefused(self.scan(qrCode=f'qr-{cargo.pk}'), 403, 'déjà')

    def test_cargo_that_is_not_waiting_is_refused(self):
        cargo = self.make_cargo('EARLY')
        Cargaison.objects.filter(pk=cargo.pk).update(qrcode='early')
        self.assertRefused(self.scan(qrCode='early'), 403, 'pas en attente')

    def test_unknown_or_missing_code(self):
        self.assertRefused(self.scan(qrCode='unknown'), 404)
        self.assertRefused(self.scan(qrCode=''), 400)
        self.assertRefused(self.scan(), 400)


class SamplingMethodTests(SamplingTestCase):
    def test_methods_are_those_of_the_web_form_without_the_placeholder(self):
        response = self.client.get(reverse('methodesEchantillonnage'))
        self.assertEqual(response.status_code, 200)
        methods = response.json()['methodes']
        self.assertEqual(len(methods), 8)
        self.assertIn('Running Sampling (Prélèvement continu)', methods)
        self.assertEqual(methods[-1], 'Other (Autre)')

    def test_every_method_is_accepted_and_stored_unchanged(self):
        for n, method in enumerate(self.client.get(reverse('methodesEchantillonnage')).json()['methodes']):
            with self.subTest(method=method):
                cargo = self.waiting_cargo(f'P{n}')
                response = self.save_sample(cargo, methodeUtilisee=method)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['methodeEchantillonnage'], method)

    def test_login_is_required(self):
        self.client.force_authenticate(None)
        self.assertRefused(self.client.get(reverse('methodesEchantillonnage')), 401)
