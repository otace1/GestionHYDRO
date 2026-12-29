from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage


def generated_document_storage(default_storage):
    """Keep local Celery exports private and shared with the Django container."""
    if settings.DEBUG and settings.DEVELOPMENT_MODE:
        return FileSystemStorage(location=Path(settings.BASE_DIR) / 'vol' / 'generated_documents')
    return default_storage
