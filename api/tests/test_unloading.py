from urllib.parse import urlencode

from django.urls import reverse

from enreg.models import Cargaison, Inspection
from .base import CargoAPITestCase

READY = 'Conforme aux exigences'
UNLOADED = 'Cargaison dechargee'


class UnloadingTestCase(CargoAPITestCase):
    def ready_cargo(self, plate='ABC123', minutes=0, inspected=True, **kwargs):
        cargo = self.make_cargo(plate, minutes, **{'etat': READY, **kwargs})
        Cargaison.objects.filter(pk=cargo.pk).update(qrcode=f'qr-{cargo.pk}', numdos=77, numreq='REQ-9')
        if inspected:
            Inspection.objects.create(idcargaison=cargo, dens=0.75, temp=25)
        return cargo

    def post(self, name, data):
        return self.client.post(reverse(name), urlencode(data), content_type='application/x-www-form-urlencoded')

    def assertRefused(self, response, status_code, word):
        self.assertEqual(response.status_code, status_code)
        self.assertIn(word, response.data['detail'])

    def row(self, cargo):
        return {
            'id': cargo.pk, 'numdos': 77, 'requisition': 'REQ-9', 'dateheurecargaison': '2026-12-01',
            'importateur': 'ALPHA PETROLE', 'immatriculation': 'ABC123', 'produit': 'GASOIL', 'volume': 30.0,
        }


class UnloadingListTests(UnloadingTestCase):
    def get(self, **params):
        return self.client.get(reverse('cargaisonListeDechargement'), params)

    def ids(self, response):
        return [row['id'] for row in response.data['last_response']]

    def test_without_cursor_the_response_holds_only_the_rows(self):
        # The released application lists every top-level value of the response.
        cargos = [self.ready_cargo(f'P{n}', n) for n in range(12)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        pages = [self.get(page=page, search='', page_size=10).json() for page in (1, 2, 3)]
        self.assertEqual([list(page) for page in pages], [['last_response']] * 3)
        self.assertEqual([[row['id'] for row in page['last_response']] for page in pages],
                         [expected[:10], expected[10:], []])

    def test_cursor_is_unaffected_by_arrivals_and_departures(self):
        cargos = [self.ready_cargo(f'P{n}', n // 2) for n in range(7)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        first = self.get(page_size=4, cursor='')
        self.ready_cargo('NEW', 60)
        Cargaison.objects.filter(pk=expected[3]).update(etat=UNLOADED)
        second = self.get(page_size=4, cursor=first.data['next'])
        self.assertEqual(self.ids(first) + self.ids(second), expected)
        self.assertIsNone(second.data['next'])

    def test_only_trucks_ready_in_assigned_warehouses_are_listed(self):
        cargo = self.ready_cargo()
        self.ready_cargo('SHORE')
        Cargaison.objects.filter(immatriculation='SHORE').update(before=True)
        self.ready_cargo('DONE', etat=UNLOADED)
        self.ready_cargo('ELSEWHERE', entrepot=self.other_entrepot)
        self.assertEqual(self.get(cursor='').json(),
                         {'count': 1, 'next': None, 'last_response': [self.row(cargo)]})


class ScanUnloadingTests(UnloadingTestCase):
    def test_ready_truck_is_returned_as_a_list_row(self):
        cargo = self.ready_cargo()
        response = self.post('scanDechargement', {'qrCode': f' qr-{cargo.pk} '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.row(cargo))

    def test_truck_waiting_for_the_go_is_still_accepted(self):
        cargo = self.ready_cargo(etat='En attente de dechargement')
        self.assertEqual(self.post('scanDechargement', {'qrCode': f'qr-{cargo.pk}'}).status_code, 200)

    def test_refusals(self):
        done = self.ready_cargo(etat=UNLOADED)
        early = self.ready_cargo(etat='Echantillonner')
        self.assertRefused(self.post('scanDechargement', {'qrCode': f'qr-{done.pk}'}), 403, 'déjà')
        self.assertRefused(self.post('scanDechargement', {'qrCode': f'qr-{early.pk}'}), 403, 'pas prête')
        self.assertRefused(self.post('scanDechargement', {'qrCode': 'unknown'}), 404, 'introuvable')
        self.assertRefused(self.post('scanDechargement', {'qrCode': ''}), 400, 'vide')
        self.assertRefused(self.post('scanDechargement', {}), 400, 'vide')


class SaveUnloadingTests(UnloadingTestCase):
    def save(self, cargo_id, **changes):
        return self.post('dechargementCargaison',
                         {'id': cargo_id, 'meterbefore': '100.0', 'meterafter': '30100.0', **changes})

    def test_unloading_is_saved(self):
        cargo = self.ready_cargo()
        response = self.save(cargo.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(str(response.data['id']), str(cargo.pk))
        cargo.refresh_from_db()
        self.assertEqual(cargo.etat, UNLOADED)
        self.assertIsNotNone(cargo.dateDechargement)

    def test_values_the_released_application_sends_are_still_accepted(self):
        for value in ('null', '', '0.0', '-5.0', '1200.5'):
            with self.subTest(value=value):
                cargo = self.ready_cargo()
                self.assertEqual(self.save(cargo.pk, meterbefore=value, meterafter=value).status_code, 200)

    def test_second_unloading_is_still_accepted(self):
        cargo = self.ready_cargo()
        self.save(cargo.pk)
        self.assertEqual(self.save(cargo.pk).status_code, 200)

    def test_truck_without_inspection_is_refused(self):
        cargo = self.ready_cargo(inspected=False)
        self.assertRefused(self.save(cargo.pk), 403, 'pas encore été inspectée')
        cargo.refresh_from_db()
        self.assertEqual(cargo.etat, READY)

    def test_unknown_truck_is_refused(self):
        self.assertRefused(self.save(999999), 404, 'introuvable')

    def test_invalid_truck_reference_is_refused(self):
        for value in ('null', '', 'abc'):
            with self.subTest(value=value):
                self.assertRefused(self.save(value), 400, 'invalide')

    def test_missing_meter_is_refused(self):
        cargo = self.ready_cargo()
        for name in ('meterbefore', 'meterafter'):
            data = {'id': cargo.pk, 'meterbefore': '1', 'meterafter': '2'}
            del data[name]
            with self.subTest(name=name):
                self.assertRefused(self.post('dechargementCargaison', data), 400, 'compteur')
