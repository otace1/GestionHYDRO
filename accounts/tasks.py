import datetime
import uuid
from contextlib import contextmanager

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import connections
from django.utils import timezone

from .models import AuditLog, UserActivityLog, MyUser
from .services import log_action


PURGE_BATCH_SIZE = 500
PURGE_LOCK_NAME = 'gestionhydro_audit_log_purge'


@contextmanager
def _purge_lock():
    """Keep a scheduled run and a manual run from deleting in parallel."""
    connection = connections['default']
    if connection.vendor in ('mysql', 'postgresql'):
        if connection.vendor == 'mysql':
            claim_sql = 'SELECT GET_LOCK(%s, 0)'
            release_sql = 'SELECT RELEASE_LOCK(%s)'
            parameter = PURGE_LOCK_NAME
        else:
            claim_sql = 'SELECT pg_try_advisory_lock(%s)'
            release_sql = 'SELECT pg_advisory_unlock(%s)'
            parameter = 74190562
        with connection.cursor() as cursor:
            cursor.execute(claim_sql, [parameter])
            acquired = bool(cursor.fetchone()[0])
        try:
            yield acquired
        finally:
            if acquired:
                with connection.cursor() as cursor:
                    cursor.execute(release_sql, [parameter])
    else:
        # SQLite development and tests have no database advisory locks.
        token = str(uuid.uuid4())
        acquired = cache.add(PURGE_LOCK_NAME, token, timeout=6 * 60 * 60)
        try:
            yield acquired
        finally:
            if acquired and cache.get(PURGE_LOCK_NAME) == token:
                cache.delete(PURGE_LOCK_NAME)


def _delete_expired_in_batches(model, cutoff, on_batch=None):
    """Delete a bounded set of indexed, expired rows per transaction."""
    deleted = 0
    batches = 0
    while True:
        ids = list(
            model.objects.filter(timestamp__lt=cutoff)
            .order_by('timestamp', 'pk')
            .values_list('pk', flat=True)[:PURGE_BATCH_SIZE]
        )
        if not ids:
            return deleted, batches
        count, _ = model.objects.filter(pk__in=ids).delete()
        deleted += count
        batches += 1
        if on_batch and batches % 100 == 0:
            on_batch(deleted)


@shared_task(bind=True)
def purge_old_logs(self, user_id=None):
    """Keep only the most recent configured days of both log tables."""
    days = int(settings.AUDIT_LOG_RETENTION_DAYS)
    if not 1 <= days <= 3650:
        raise ValueError('Audit log retention must be between 1 and 3650 days.')
    with _purge_lock() as acquired:
        if not acquired:
            return {'status': 'skipped', 'message': 'Une purge est déjà en cours.',
                    'activity_count': 0, 'audit_count': 0, 'total_deleted': 0, 'batches': 0}
        cutoff_date = timezone.now() - datetime.timedelta(days=days)
        self.update_state(state='PROGRESS', meta={'progress': 10, 'status': 'Purge des activités…'})
        activity_count, activity_batches = _delete_expired_in_batches(
            UserActivityLog, cutoff_date,
            on_batch=lambda count: self.update_state(
                state='PROGRESS', meta={'progress': 10, 'status': f'{count} activités supprimées…'}),
        )
        self.update_state(state='PROGRESS', meta={'progress': 60, 'status': 'Purge des audits…'})
        audit_count, audit_batches = _delete_expired_in_batches(
            AuditLog, cutoff_date,
            on_batch=lambda count: self.update_state(
                state='PROGRESS', meta={'progress': 60, 'status': f'{count} audits supprimés…'}),
        )

        user = MyUser.objects.filter(pk=user_id).first() if user_id else None
        total_deleted = activity_count + audit_count
        log_action(
            user=user,
            action='PURGE',
            module='accounts',
            description=(f'Purge Celery des journaux de plus de {days} jours : '
                         f'{activity_count} activités et {audit_count} audits supprimés.'),
        )
        return {
            'status': 'success',
            'activity_count': activity_count,
            'audit_count': audit_count,
            'total_deleted': total_deleted,
            'batches': activity_batches + audit_batches,
            'retention_days': days,
            'message': f'Purged {total_deleted} logs older than {days} days.'
        }
