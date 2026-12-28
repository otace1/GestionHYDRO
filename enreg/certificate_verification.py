import base64
import secrets
from io import BytesIO

import qrcode
from django.conf import settings
from django.urls import reverse

from .models import Cargaison


def ensure_certificate_verification_token(cargaison):
    """
    Ensure that a cargaison has a stable verification token for certificate checks.
    """
    if cargaison.certificate_verification_token:
        return cargaison.certificate_verification_token

    token = None
    while True:
        candidate = secrets.token_hex(24)
        if not Cargaison.objects.filter(certificate_verification_token=candidate).exists():
            token = candidate
            break

    cargaison.certificate_verification_token = token
    cargaison.save(update_fields=['certificate_verification_token'])
    return token


def get_certificate_verification_url(cargaison, request=None):
    token = ensure_certificate_verification_token(cargaison)
    path = reverse('certificate_verify', kwargs={'token': token})

    if request is not None:
        return request.build_absolute_uri(path)

    configured_base = getattr(settings, 'CERTIFICATE_VERIFY_BASE_URL', '').strip()
    if configured_base:
        return f"{configured_base.rstrip('/')}{path}"

    ignored_hosts = {'', '*', 'localhost', '127.0.0.1', 'app', 'django-server', '10.0.2.2'}
    public_host = next(
        (
            host.strip()
            for host in getattr(settings, 'ALLOWED_HOSTS', [])
            if host.strip() not in ignored_hosts
        ),
        None
    )
    if public_host:
        return f"https://{public_host}{path}"

    return path


def build_certificate_qr_data_uri(url):
    qr_image = qrcode.make(url)
    buffer = BytesIO()
    qr_image.save(buffer, format='PNG')
    encoded = base64.b64encode(buffer.getvalue()).decode('ascii')
    return f"data:image/png;base64,{encoded}"
