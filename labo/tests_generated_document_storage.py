from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, override_settings

from .generated_document_storage import generated_document_storage


class GeneratedDocumentStorageTests(SimpleTestCase):
    def test_local_exports_are_private_and_shareable(self):
        with TemporaryDirectory() as directory:
            with override_settings(DEBUG=True, DEVELOPMENT_MODE=True, BASE_DIR=directory):
                storage = generated_document_storage(object())
                key = storage.save('pdf/certificates/test.pdf', ContentFile(b'%PDF-test'))
                self.assertEqual(storage.open(key, 'rb').read(), b'%PDF-test')
                self.assertTrue(
                    Path(directory, 'vol', 'generated_documents', key).is_file()
                )

    @override_settings(DEBUG=False, DEVELOPMENT_MODE=False)
    def test_deployed_exports_keep_configured_storage(self):
        cloud_storage = object()
        self.assertIs(generated_document_storage(cloud_storage), cloud_storage)
