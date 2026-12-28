"""TLS configuration for the managed MySQL connection."""

import os
import ssl

from django.core.exceptions import ImproperlyConfigured


def mysql_ssl_configuration():
    """Trust the CA supplied at runtime while retaining hostname verification."""
    ca_pem = os.environ.get('DATABASE_CA_CERT', '').replace('\\n', '\n').strip()
    if not ca_pem:
        return {'ca': os.environ.get('DATABASE_CA_CERT_PATH', '/app/hydrocarbures/ca.crt')}

    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata=ca_pem)
    except (ValueError, ssl.SSLError) as exc:
        raise ImproperlyConfigured('DATABASE_CA_CERT must contain a valid PEM CA certificate.') from exc
    return context
