import datetime
from django.core.management.base import BaseCommand
from django.utils import timezone
from django.conf import settings
from accounts.models import UserActivityLog
from accounts.tasks import _delete_expired_in_batches

class Command(BaseCommand):
    help = 'Purge UserActivityLog records older than the configured retention period'

    def add_arguments(self, parser):
        parser.add_argument(
            '--days',
            type=int,
            default=getattr(settings, 'AUDIT_LOG_RETENTION_DAYS', 30),
            help='Number of days of logs to keep'
        )

    def handle(self, *args, **options):
        days = options['days']
        cutoff = timezone.now() - datetime.timedelta(days=days)
        
        count, _ = _delete_expired_in_batches(UserActivityLog, cutoff)
        
        self.stdout.write(self.style.SUCCESS(f'Successfully deleted {count} log entries older than {days} days.'))
