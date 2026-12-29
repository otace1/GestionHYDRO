import json
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from api.views import enregistrementEchantillonnage
from enreg.models import Cargaison
from .dashboard import parse_cargo_id, parse_search, search_cargo
from .forms import Echantilloner, MeterAfter
from .views import GestionEchantillonage, echantillonage, get_assigned_cargo, inspection_submit, sampling_task_status


class WarehouseRequestTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(pk=1, id=1, role_id=3, is_authenticated=True)

    def test_search_rejects_oversized_filters(self):
        with self.assertRaises(ValueError):
            parse_search({'q': 'x' * 251})
        with self.assertRaises(ValueError):
            parse_search({'f': 'x' * 256})

    def test_malformed_numeric_reference_does_not_enter_integer_lookup(self):
        query = search_cargo(Cargaison.objects.all(), f='999999999999999999999999').query
        self.assertNotIn('Cargaison.numdos)', str(query.where))

    def test_cargo_id_rejects_overflow_and_non_ascii_digits(self):
        self.assertIsNone(parse_cargo_id('999999999999999999'))
        self.assertIsNone(parse_cargo_id('١٢٣'))
        self.assertEqual(parse_cargo_id('123'), 123)

    def test_list_rejects_oversized_filter_without_querying(self):
        request = self.factory.get('/entrepot/', {'q': 'x' * 251})
        request.user = self.user
        response = GestionEchantillonage.tableauechantillonnage(request)
        self.assertEqual(response.status_code, 400)

    def test_cargo_lookup_rejects_wrong_role(self):
        request = self.factory.get('/entrepot/sampling-form/1/')
        request.user = SimpleNamespace(role_id=2)
        with self.assertRaises(PermissionDenied):
            get_assigned_cargo(request, 1)

    def test_sampling_rejects_malformed_id(self):
        request = self.factory.post('/entrepot/echantillonage/', {'pk': 'not-an-id'})
        request.user = self.user
        self.assertEqual(echantillonage(request).status_code, 400)

    def test_legacy_search_uses_bounded_main_listing(self):
        request = self.factory.get('/entrepot/rechercher/', {'q': ' QR-123 '})
        request.user = self.user
        response = GestionEchantillonage.rechercheqrcode(request)
        self.assertEqual(response.status_code, 302)
        self.assertIn('tab=pending', response['Location'])
        self.assertIn('q=QR-123', response['Location'])

    def test_inspection_rejects_malformed_payload(self):
        request = self.factory.post('/entrepot/inspection/submit/1/',
                                    data=json.dumps({'inspection_type': 'tanker', 'measurements': {}, 'details': ['bad']}),
                                    content_type='application/json')
        request.user = self.user
        self.assertEqual(inspection_submit(request, 1).status_code, 400)

    def test_sampling_status_requires_session_task(self):
        request = self.factory.get('/entrepot/sampling-status/00000000-0000-0000-0000-000000000001/')
        request.user = self.user
        request.session = {}
        with self.assertRaises(PermissionDenied):
            sampling_task_status(request, '00000000-0000-0000-0000-000000000001')

    def test_measurements_reject_negative_values(self):
        empty_form = Echantilloner()
        method = list(empty_form.fields['methodeutilisee'].choices)[1][0]
        aspect = list(empty_form.fields['conformite'].choices)[1][0]
        form = Echantilloner({'matricule': 'A', 'methodeutilisee': method, 'qte': '-1', 'conformite': aspect})
        self.assertIn('qte', form.errors)
        self.assertFalse(MeterAfter({'meterafter': '-1'}).is_valid())

    def test_sampling_quantity_accepts_normal_decimal_values(self):
        empty_form = Echantilloner()
        method = list(empty_form.fields['methodeutilisee'].choices)[1][0]
        aspect = list(empty_form.fields['conformite'].choices)[1][0]
        form = Echantilloner({
            'matricule': 'A', 'methodeutilisee': method,
            'qte': '1.5', 'conformite': aspect,
        })
        self.assertTrue(form.is_valid())
        self.assertEqual(form.fields['qte'].widget.attrs['step'], '0.01')


class WarehouseMobileGuardTests(SimpleTestCase):
    def test_mobile_sampling_rejects_malformed_id(self):
        request = APIRequestFactory().post('/api/enregistrementEchantillonnage/',
                                           {'id': 'not-an-id', 'matriculeAgent': 'A',
                                            'methodeUtilisee': 'test', 'qte': 1}, format='json')
        force_authenticate(request, user=SimpleNamespace(pk=1, role_id=3, is_authenticated=True))
        self.assertEqual(enregistrementEchantillonnage(request).status_code, 400)

    def test_mobile_sampling_rejects_other_role(self):
        request = APIRequestFactory().post('/api/enregistrementEchantillonnage/', {}, format='json')
        force_authenticate(request, user=SimpleNamespace(pk=1, role_id=2, is_authenticated=True))
        self.assertEqual(enregistrementEchantillonnage(request).status_code, 403)
