import os
import ssl
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from hydrocarbures.db_tls import mysql_ssl_configuration


class ManagedMysqlTlsTests(SimpleTestCase):
    def test_runtime_ca_keeps_certificate_and_hostname_checks(self):
        certificate = (Path(__file__).parent / 'ca.crt').read_text()
        with patch.dict(os.environ, {'DATABASE_CA_CERT': certificate}):
            context = mysql_ssl_configuration()
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_literal_newlines_and_invalid_certificates(self):
        certificate = (Path(__file__).parent / 'ca.crt').read_text()
        with patch.dict(os.environ, {'DATABASE_CA_CERT': certificate.replace('\n', '\\n')}):
            self.assertIsInstance(mysql_ssl_configuration(), ssl.SSLContext)
        with patch.dict(os.environ, {'DATABASE_CA_CERT': 'not a certificate'}):
            with self.assertRaises(ImproperlyConfigured):
                mysql_ssl_configuration()
