"""Periodic maintenance for mobile authentication tokens."""

from celery import shared_task
from django.core.management import call_command


@shared_task(ignore_result=True)
def purge_expired_jwt_tokens():
    """Remove expired Simple JWT records without clearing active revocations."""
    call_command('flushexpiredtokens', verbosity=0)
