from django.urls import reverse

from enreg.models import Cargaison
from .base import CargoAPITestCase


class CargaisonRequisitionListTests(CargoAPITestCase):
    def get(self, **params):
        return self.client.get(reverse('cargaisonRequisitionList'), params)

    def ids(self, response):
        return [row['id'] for row in response.data['last_response']]

    def test_page_size_sets_the_number_of_rows(self):
        for n in range(12):
            self.make_cargo(f'P{n}', n)
        self.assertEqual(len(self.ids(self.get(page=1, page_size=10))), 10)

    def test_legacy_pagination_parameter_still_works(self):
        for n in range(8):
            self.make_cargo(f'P{n}', n)
        self.assertEqual(len(self.ids(self.get(pagination=7))), 7)

    def test_default_page_size_is_20_and_maximum_is_100(self):
        for n in range(105):
            self.make_cargo(f'P{n}', n)
        self.assertEqual(len(self.ids(self.get())), 20)
        self.assertEqual(len(self.ids(self.get(page_size=1000))), 100)

    def test_unusable_numbers_fall_back_to_defaults(self):
        self.make_cargo('P1')
        for value in ('abc', '0', '-3', ''):
            with self.subTest(value=value):
                response = self.get(page=value, page_size=value)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(self.ids(response)), 1)

    def test_page_past_the_end_is_empty(self):
        self.make_cargo('P1')
        response = self.get(page=2, page_size=10)
        self.assertEqual(self.ids(response), [])
        self.assertIsNone(response.data['next'])

    def test_search_matches_plate_or_importer(self):
        plate = self.make_cargo('ABC123', importateur=self.beta)
        importer = self.make_cargo('XYZ999', importateur=self.alpha)
        self.assertEqual(self.ids(self.get(search='abc1')), [plate.pk])
        self.assertEqual(self.ids(self.get(search=' alpha ')), [importer.pk])
        self.assertEqual(self.get(search='abc1').data['count'], 1)

    def test_rows_registered_at_the_same_time_have_a_fixed_order(self):
        cargos = [self.make_cargo(f'P{n}') for n in range(6)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        pages = [self.ids(self.get(page=page, page_size=2)) for page in (1, 2, 3)]
        self.assertEqual(sum(pages, []), expected)

    def test_next_is_null_only_on_the_last_page(self):
        for n in range(4):
            self.make_cargo(f'P{n}', n)
        self.assertIsNotNone(self.get(page=1, page_size=2).data['next'])
        self.assertIsNone(self.get(page=2, page_size=2).data['next'])

    def test_cursor_is_unaffected_by_arrivals_and_departures(self):
        # Two rows per minute, so the cursor also has to split equal dates.
        cargos = [self.make_cargo(f'P{n}', n // 2) for n in range(9)]
        expected = [cargo.pk for cargo in reversed(cargos)]
        first = self.get(page_size=3)
        self.make_cargo('NEW', 60)
        Cargaison.objects.filter(pk=expected[2]).update(etat="En attente d'echantillonage")
        second = self.get(page_size=3, cursor=first.data['next'])
        third = self.get(page_size=3, cursor=second.data['next'])
        self.assertEqual(self.ids(first) + self.ids(second) + self.ids(third), expected)
        self.assertIsNone(third.data['next'])

    def test_malformed_cursor_is_refused(self):
        for value in ('abc', '12', '1_x', '9' * 40 + '_1'):
            with self.subTest(value=value):
                self.assertEqual(self.get(cursor=value).status_code, 400)

    def test_only_waiting_cargo_of_assigned_warehouses_is_listed(self):
        mine = self.make_cargo('MINE')
        self.make_cargo('OTHER', entrepot=self.other_entrepot)
        self.make_cargo('DONE', etat='Echantillonner')
        self.assertEqual(self.ids(self.get()), [mine.pk])

    def test_row_format(self):
        cargo = self.make_cargo('ABC123')
        response = self.get().json()
        self.assertEqual(response, {
            'count': 1,
            'next': None,
            'last_response': [{
                'id': cargo.pk,
                'dateheurecargaison': '2026-12-01',
                'importateur': 'ALPHA PETROLE',
                'immatriculation': 'ABC123',
                'produit': 'GASOIL',
                'volume': 30.0,
            }],
        })
