from django.test import TestCase, RequestFactory, override_settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from accounts.models import UserActivityLog, AuditLog
from accounts.services import log_action, sanitize_data
from django.utils import timezone
import json

User = get_user_model()

class LoggingSystemTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        # MyUser.create_user takes username, role, password
        from accounts.models import Roles
        Roles.objects.create(role='Other')
        self.role = Roles.objects.create(role='Admin')
        self.user = User.objects.create_user(username='testuser', role=self.role, password='password123')

    def test_sanitize_data(self):
        data = {
            'username': 'testuser',
            'password': 'secretpassword',
            'nested': {
                'token': 'secrettoken',
                'other': 'safe'
            },
            'card_number': '1234-5678',
            'api_key': 'abc-123'
        }
        sanitized = sanitize_data(data)
        self.assertEqual(sanitized['password'], '********')
        self.assertEqual(sanitized['nested']['token'], '********')
        self.assertEqual(sanitized['card_number'], '********')
        self.assertEqual(sanitized['api_key'], '********')
        self.assertEqual(sanitized['username'], 'testuser')
        self.assertEqual(sanitized['nested']['other'], 'safe')

    def test_log_action_with_request(self):
        UserActivityLog.objects.all().delete()
        request = self.factory.get('/some-path/')
        request.user = self.user
        
        log_action(request, 'TEST_ACTION', 'Test description')
        
        log = UserActivityLog.objects.filter(action='TEST_ACTION').last()
        self.assertIsNotNone(log)
        self.assertEqual(log.user, self.user)
        self.assertEqual(log.path, '/some-path/')
        self.assertEqual(log.username_snapshot, 'testuser')

    def test_log_action_without_request(self):
        UserActivityLog.objects.all().delete()
        log_action(None, 'SYSTEM_ACTION', 'System description')
        
        log = UserActivityLog.objects.filter(action='SYSTEM_ACTION').last()
        self.assertIsNotNone(log)
        self.assertIsNone(log.user)
        self.assertEqual(log.username_snapshot, 'System')

    def test_log_action_with_user_no_request(self):
        UserActivityLog.objects.all().delete()
        log_action(None, 'TASK_ACTION', 'Task description', user=self.user, module='test_module')
        
        log = UserActivityLog.objects.filter(action='TASK_ACTION').last()
        self.assertIsNotNone(log)
        self.assertEqual(log.user, self.user)
        self.assertEqual(log.username_snapshot, 'testuser')
        self.assertEqual(log.module, 'test_module')

    def test_log_action_keyword_only(self):
        UserActivityLog.objects.all().delete()
        log_action(action='KEYWORD_ACTION', description='Keyword only call')
        
        log = UserActivityLog.objects.filter(action='KEYWORD_ACTION').last()
        self.assertIsNotNone(log)
        self.assertEqual(log.username_snapshot, 'System')

    def test_logging_does_not_crash_on_error(self):
        # This should not raise an exception even if obj is weird
        log_action(None, 'CRASH_TEST', obj="not a model object")
        
        # Verify that we didn't break execution
        self.assertTrue(True)

    def test_activity_log_response_filters(self):
        UserActivityLog.objects.create(user=self.user, action='ACTION1', description='Desc 1', status='success')
        UserActivityLog.objects.create(user=self.user, action='ACTION2', description='Desc 2', status='failure')
        
        self.client.login(username='testuser', password='password123')
        
        # Test action filter
        response = self.client.post(reverse('activityLogResponse'), {'action': 'ACTION1', 'source': 'activity'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['recordsFiltered'], 1)
        self.assertEqual(data['data'][0]['action'], 'ACTION1')
        
        # Test global search
        response = self.client.post(reverse('activityLogResponse'), {'q': 'Desc 2', 'source': 'activity'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['recordsFiltered'], 1)
        self.assertEqual(data['data'][0]['description'], 'Desc 2')

    def test_middleware_request_storage(self):
        from accounts.middleware import get_current_request
        request = self.factory.get('/')
        request.user = self.user
        
        from accounts.middleware import RequestStoreMiddleware
        def get_response(req):
            self.assertEqual(get_current_request(), req)
            return None
            
        middleware = RequestStoreMiddleware(get_response)
        middleware(request)
        
        # Should be cleared after request
        self.assertIsNone(get_current_request())

    def test_activity_log_purge(self):
        from unittest.mock import patch
        from accounts.tasks import purge_old_logs

        self.user.is_admin = True
        self.user.save(update_fields=['is_admin'])

        old_date = timezone.now() - timezone.timedelta(days=31)
        recent_date = timezone.now() - timezone.timedelta(days=29)
        for action, timestamp in [('OLD_1', old_date), ('OLD_2', old_date), ('OLD_3', old_date), ('NEW', recent_date)]:
            activity = UserActivityLog.objects.create(user=self.user, action=action, description=action)
            UserActivityLog.objects.filter(pk=activity.pk).update(timestamp=timestamp)
            audit = AuditLog.objects.create(actor=self.user, action=action, app_label='accounts', model_name='MyUser', object_pk='1')
            AuditLog.objects.filter(pk=audit.pk).update(timestamp=timestamp)

        self.client.login(username='testuser', password='password123')

        with patch('accounts.tasks.PURGE_BATCH_SIZE', 2), patch.object(purge_old_logs, 'update_state'):
            result = purge_old_logs.run(user_id=self.user.id)
        self.assertEqual(result['activity_count'], 3)
        self.assertEqual(result['audit_count'], 3)
        self.assertGreater(result['batches'], 2)

        with patch('accounts.views.purge_old_logs.delay') as delay:
            delay.return_value.id = 'purge-task'
            response = self.client.post(reverse('activityLogPurge'), {'days': '1'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        delay.assert_called_once_with(user_id=self.user.id)

        self.assertEqual(UserActivityLog.objects.filter(action__startswith='OLD_').count(), 0)
        self.assertEqual(AuditLog.objects.filter(action__startswith='OLD_').count(), 0)
        self.assertEqual(UserActivityLog.objects.filter(action='NEW').count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='NEW').count(), 1)

    @override_settings(AUDIT_LOG_RETENTION_DAYS=7)
    def test_purge_uses_configured_age_threshold(self):
        from unittest.mock import patch
        from accounts.tasks import purge_old_logs

        for action, age in [('EXPIRED', 8), ('KEPT', 6)]:
            row = UserActivityLog.objects.create(user=self.user, action=action, description=action)
            UserActivityLog.objects.filter(pk=row.pk).update(timestamp=timezone.now() - timezone.timedelta(days=age))
        with patch.object(purge_old_logs, 'update_state'):
            result = purge_old_logs.run()
        self.assertEqual(result['retention_days'], 7)
        self.assertFalse(UserActivityLog.objects.filter(action='EXPIRED').exists())
        self.assertTrue(UserActivityLog.objects.filter(action='KEPT').exists())

    @override_settings(AUDIT_LOG_RETENTION_DAYS=0)
    def test_purge_rejects_invalid_retention(self):
        from accounts.tasks import purge_old_logs

        with self.assertRaises(ValueError):
            purge_old_logs.run()

    def test_overlapping_purge_is_skipped(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from accounts.tasks import purge_old_logs

        @contextmanager
        def unavailable_lock():
            yield False

        with patch('accounts.tasks._purge_lock', unavailable_lock), patch.object(purge_old_logs, 'update_state') as state:
            result = purge_old_logs.run()
        self.assertEqual(result['status'], 'skipped')
        state.assert_not_called()

    def test_purge_reports_unavailable_queue(self):
        from unittest.mock import patch

        self.user.is_admin = True
        self.user.save(update_fields=['is_admin'])
        self.client.login(username='testuser', password='password123')
        with patch('accounts.views.purge_old_logs.delay', side_effect=ConnectionError('broker unavailable')):
            response = self.client.post(reverse('activityLogPurge'))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('purge_task_id', self.client.session)

    def test_non_staff_cannot_purge_logs(self):
        from accounts.models import Roles
        self.user.role = Roles.objects.create(role='Viewer')
        self.user.save(update_fields=['role'])
        self.client.login(username='testuser', password='password123')
        response = self.client.post(reverse('activityLogPurge'))
        self.assertEqual(response.status_code, 403)

    def test_get_task_status_exception_serialization(self):
        """
        Verify that get_task_status correctly handles Exception objects in task_result.result.
        """
        from unittest.mock import patch, MagicMock

        self.user.is_admin = True
        self.user.save(update_fields=['is_admin'])
        self.client.login(username='testuser', password='password123')
        session = self.client.session
        session['purge_task_id'] = 'fake-id'
        session.save()
        
        with patch('accounts.views.AsyncResult') as mock_async_result:
            mock_task = MagicMock()
            mock_task.status = 'FAILURE'
            mock_task.result = TypeError("Some error message")
            mock_async_result.return_value = mock_task
            
            response = self.client.get(reverse('task_status', kwargs={'task_id': 'fake-id'}))
            
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['task_status'], 'FAILURE')
            self.assertEqual(data['task_result'], "Some error message")

    def test_task_status_requires_own_purge_task(self):
        self.client.login(username='testuser', password='password123')
        response = self.client.get(reverse('task_status', kwargs={'task_id': 'other-task'}))
        self.assertEqual(response.status_code, 403)
