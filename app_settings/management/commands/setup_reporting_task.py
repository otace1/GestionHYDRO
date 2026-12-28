from django.core.management.base import BaseCommand
from django_celery_beat.models import PeriodicTask, CrontabSchedule
import json

class Command(BaseCommand):
    help = 'Setup the daily reporting task in Celery Beat'

    def handle(self, *args, **options):
        # Create schedule: daily at 18:00 (6:00 PM)
        schedule, created = CrontabSchedule.objects.get_or_create(
            minute='0',
            hour='18',
            day_of_week='*',
            day_of_month='*',
            month_of_year='*',
            timezone='Africa/Lubumbashi' # Standard for this project based on settings.py
        )

        # Create or update periodic task
        task, created = PeriodicTask.objects.update_or_create(
            crontab=schedule,
            name='Daily Activity Reporting',
            defaults={
                'task': 'app_settings.tasks.generate_and_send_daily_reports',
                'args': json.dumps([]),
            }
        )

        if created:
            self.stdout.write(self.style.SUCCESS(f"Created periodic task: {task.name}"))
        else:
            self.stdout.write(self.style.SUCCESS(f"Updated periodic task: {task.name}"))
