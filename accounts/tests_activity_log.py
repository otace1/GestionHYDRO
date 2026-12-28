import io

from django.test import TestCase
from django.test import RequestFactory
from django.urls import reverse
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.core.cache import cache
from openpyxl import load_workbook

from accounts.models import AuditLog, MyUser, Roles, UserActivityLog
from accounts.views import activityLogResponse


class ActivityLogPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        admin_role = Roles.objects.create(role='Administrateur')
        viewer_role = Roles.objects.create(role='Lecteur')
        cls.admin = MyUser.objects.create_user('audit_admin', admin_role, 'test-password')
        cls.admin.is_admin = True
        cls.admin.save(update_fields=['is_admin'])
        cls.viewer = MyUser.objects.create_user('audit_viewer', viewer_role, 'test-password')
        cls.audit = AuditLog.objects.create(
            actor=cls.admin, action='UPDATE', app_label='accounts', model_name='myuser',
            object_pk='42', object_repr='Compte 42', changes={'role': {'from': 'A', 'to': 'B'}},
        )
        cls.activity = UserActivityLog.objects.create(
            user=cls.viewer, action='ACTION1', description='Opération de contrôle', status='success',
        )

    def test_list_is_light_and_details_are_scoped(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('activityLog')).status_code, 200)
        result = self.client.post(reverse('activityLogResponse'), {'source': 'audit'}).json()
        row = next(row for row in result['data'] if row['id'] == self.audit.pk)
        self.assertNotIn('changes', row)
        self.assertNotIn('new_state', row)
        detail = self.client.get(reverse('activityLogDetail', args=['audit', self.audit.pk]))
        self.assertContains(detail, 'Compte 42')
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(reverse('activityLogResponse'), {'source': 'audit'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('activityLogExport'), {'source': 'audit'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('activityLogDetail', args=['audit', self.audit.pk])).status_code, 403)
        own = self.client.post(reverse('activityLogResponse'), {'source': 'activity'}).json()
        self.assertEqual([row['id'] for row in own['data']], [self.activity.pk])

    def test_invalid_filters_are_rejected_and_page_length_is_bounded(self):
        self.client.force_login(self.admin)
        url = reverse('activityLogResponse')
        self.assertEqual(self.client.post(url, {'date_from': '2026-99-99'}).status_code, 400)
        self.assertEqual(self.client.post(url, {'date_to': '9999-12-31'}).status_code, 400)
        self.assertEqual(self.client.post(url, {'status': 'INVALID'}).status_code, 400)
        data = self.client.post(url, {'length': '-1', 'start': '-200', 'draw': 'oops'}).json()
        self.assertEqual(data['draw'], 1)
        self.assertTrue(any(row['id'] == self.audit.pk for row in data['data']))

    def test_exports_have_correct_formats_and_escape_formulas(self):
        AuditLog.objects.filter(pk=self.audit.pk).update(actor_username_snapshot='=2+2')
        self.client.force_login(self.admin)
        url = reverse('activityLogExport')
        csv_response = self.client.post(url, {'source': 'audit', 'format': 'csv', 'q': 'Compte 42'})
        self.assertEqual(csv_response.status_code, 200)
        csv_text = b''.join(csv_response.streaming_content).decode('utf-8-sig')
        self.assertIn("'=2+2", csv_text)
        xlsx_response = self.client.post(url, {'source': 'audit', 'format': 'xlsx', 'q': 'Compte 42'})
        self.assertEqual(xlsx_response.status_code, 200)
        workbook = load_workbook(io.BytesIO(xlsx_response.content), read_only=True)
        self.assertEqual(workbook.active['B2'].value, "'=2+2")

    def test_page_query_count_does_not_grow_with_rows(self):
        AuditLog.objects.bulk_create([
            AuditLog(actor=self.admin, action='UPDATE', app_label='accounts',
                     model_name='myuser', object_pk=str(index))
            for index in range(20)
        ])
        cache.delete('activity_log_count_audit')
        request = RequestFactory().post(reverse('activityLogResponse'), {'source': 'audit', 'length': '20'})
        request.user = self.admin
        with CaptureQueriesContext(connection) as queries:
            response = activityLogResponse(request)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(queries), 3)
