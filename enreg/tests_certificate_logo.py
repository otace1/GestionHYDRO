import base64
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase
from pypdf import PdfReader

from enreg.certificate_pdf import CERTIFICATE_TEMPLATE, _occ_logo_data_uri
from labo.utils import render_to_pdf_content


class CertificateLogoTests(SimpleTestCase):
    def test_certificate_embeds_the_tracked_occ_logo(self):
        uri = _occ_logo_data_uri()
        self.assertTrue(uri.startswith('data:image/png;base64,'))
        self.assertEqual(
            base64.b64decode(uri.split(',', 1)[1]),
            (Path(settings.BASE_DIR) / 'media' / 'Logo_occ_new.png').read_bytes(),
        )

        pdf = render_to_pdf_content(CERTIFICATE_TEMPLATE, {
            'occ_logo_data_uri': uri,
            'body_font_size': '8px',
        })
        reader = PdfReader(BytesIO(pdf))
        self.assertTrue(any(page.images for page in reader.pages))
