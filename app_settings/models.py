from django.db import models
from django.conf import settings
from accounts.models import Roles

class ReportConfiguration(models.Model):
    REPORT_FORMAT_CHOICES = [
        ('summary', 'Summary'),
        ('detailed', 'Detailed'),
        ('both', 'Both (Summary + Detailed)'),
    ]

    name = models.CharField(max_length=255, help_text="A unique name for this reporting rule")
    recipient_emails = models.TextField(help_text="Comma-separated list of recipient email addresses")
    
    # Filtering
    monitor_users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='monitored_reports')
    monitor_roles = models.ManyToManyField(Roles, blank=True, related_name='monitored_reports')
    activity_types = models.TextField(blank=True, help_text="Comma-separated list of activity actions to include (e.g., 'CREATE,UPDATE,DELETE'). Leave empty for all.")
    
    # Format
    report_format = models.CharField(max_length=20, choices=REPORT_FORMAT_CHOICES, default='summary')
    include_attachment = models.BooleanField(default=False, help_text="Include a CSV attachment with detailed logs")
    
    # Status
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def get_recipient_list(self):
        return [email.strip() for email in self.recipient_emails.split(',') if email.strip()]

    def get_activity_types_list(self):
        if not self.activity_types:
            return []
        return [action.strip() for action in self.activity_types.split(',') if action.strip()]
