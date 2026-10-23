import datetime

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import AuditLog, UserActivityLog, MyUser
from .services import log_action


PURGE_BATCH_SIZE = 500


def _delete_expired_in_batches(model, cutoff):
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


@shared_task(bind=True)
def purge_old_logs(self, user_id=None):
    """Keep only the most recent configured days of both log tables."""
    days = settings.AUDIT_LOG_RETENTION_DAYS
    cutoff_date = timezone.now() - datetime.timedelta(days=days)
    self.update_state(state='PROGRESS', meta={'progress': 10, 'status': 'Purge des activités…'})
    activity_count, activity_batches = _delete_expired_in_batches(UserActivityLog, cutoff_date)
    self.update_state(state='PROGRESS', meta={'progress': 60, 'status': 'Purge des audits…'})
    audit_count, audit_batches = _delete_expired_in_batches(AuditLog, cutoff_date)

    if user_id:
        user = MyUser.objects.filter(pk=user_id).first()
        if user:
            log_action(
                user=user,
                action='PURGE',
                module='accounts',
                description=(f'Purged logs older than {days} days via Celery: '
                             f'{activity_count} activity logs and {audit_count} audit logs.'),
            )

    total_deleted = activity_count + audit_count
    return {
        'status': 'success',
        'activity_count': activity_count,
        'audit_count': audit_count,
        'total_deleted': total_deleted,
        'batches': activity_batches + audit_batches,
        'message': f'Purged {total_deleted} logs older than {days} days.'
    }
