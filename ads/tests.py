import io
import json
from unittest.mock import Mock, patch

from django.test import RequestFactory, SimpleTestCase

from .views import rapportBrutExport, rapportBrutExportDownload, rapportBrutExportStatus

from .utils import can_view_dashboard, get_date_filters


class DashboardFilterTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_custom_period_uses_end_exclusive_datetime_bounds(self):
        request = self.factory.get('/ads/', {
            'start_date': '2025-02-01', 'end_date': '2025-02-28',
        })
        query, active = get_date_filters(request, strict=True)

        self.assertEqual(active['mode'], 'custom')
        bounds = dict(query.children)
        self.assertEqual(bounds['dateheurecargaison__gte'].date().isoformat(), '2025-02-01')
        self.assertEqual(bounds['dateheurecargaison__lt'].date().isoformat(), '2025-03-01')

    def test_invalid_or_unbounded_filters_are_rejected(self):
        for params in (
            {'start_date': '2025-02-01'},
            {'start_date': '2025-03-01', 'end_date': '2025-02-01'},
            {'start_date': '2010-01-01', 'end_date': '2025-01-01'},
            {'start_date': '0001-01-01', 'end_date': '0001-01-02'},
            {'year': '99999'},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                get_date_filters(self.factory.get('/ads/', params), strict=True)

    def test_dashboard_role_gate(self):
        class User:
            is_authenticated = True
            role_id = 7

        user = User()
        self.assertTrue(can_view_dashboard(user))
        user.role_id = 2
        self.assertFalse(can_view_dashboard(user))


class DashboardExportTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = Mock(is_authenticated=True, role_id=7, id=42)

    @patch('ads.views.UserActivityLog.objects.create')
    @patch('ads.views.app.send_task')
    def test_start_export_records_owner(self, send_task, create_log):
        send_task.return_value.id = 'task-123'
        request = self.factory.post('/ads/rapport/brutEx/',
                                    data=json.dumps({'date_from': '2026-01-01', 'date_to': '2026-01-31'}),
                                    content_type='application/json')
        request.user = self.user
        response = rapportBrutExport(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['task_id'], 'task-123')
        create_log.assert_called_once()
        self.assertEqual(create_log.call_args.kwargs['object_id'], 'task-123')

    @patch('ads.views.app.send_task')
    def test_invalid_date_does_not_start_export(self, send_task):
        request = self.factory.post('/ads/rapport/brutEx/',
                                    data=json.dumps({'date_from': 'bad'}), content_type='application/json')
        request.user = self.user
        self.assertEqual(rapportBrutExport(request).status_code, 400)
        send_task.assert_not_called()

    @patch('ads.views.AsyncResult')
    @patch('ads.views._owns_ads_export', return_value=True)
    def test_status_points_to_ads_download(self, owner, result):
        result.return_value.state = 'SUCCESS'
        result.return_value.result = {'storage_key': 'xlsx/test.xlsx', 'file_name': 'test.xlsx'}
        request = self.factory.get('/ads/rapport/brutEx/status/task-123/')
        request.user = self.user
        data = json.loads(rapportBrutExportStatus(request, 'task-123').content)
        self.assertEqual(data['state'], 'SUCCESS')
        self.assertEqual(data['result']['file_url'], '/ads/rapport/brutEx/download/task-123/')

    @patch('ads.views._owns_ads_export', return_value=False)
    def test_other_user_cannot_read_status(self, owner):
        request = self.factory.get('/ads/rapport/brutEx/status/task-123/')
        request.user = self.user
        self.assertEqual(rapportBrutExportStatus(request, 'task-123').status_code, 404)

    @patch('ads.views.generated_document_storage')
    @patch('ads.views.AsyncResult')
    @patch('ads.views._owns_ads_export', return_value=True)
    def test_owner_can_download(self, owner, result, storage_factory):
        result.return_value.state = 'SUCCESS'
        result.return_value.result = {'storage_key': 'xlsx/test.xlsx', 'file_name': 'test.xlsx'}
        storage_factory.return_value.open.return_value = io.BytesIO(b'file')
        request = self.factory.get('/ads/rapport/brutEx/download/task-123/')
        request.user = self.user
        response = rapportBrutExportDownload(request, 'task-123')
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment', response['Content-Disposition'])
        storage_factory.return_value.open.assert_called_once_with('xlsx/test.xlsx', 'rb')
        response.close()
