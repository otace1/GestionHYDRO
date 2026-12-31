from io import BytesIO
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict
from django.test import SimpleTestCase, TestCase, override_settings
from django.template.loader import get_template
from django.urls import reverse
from PIL import Image
from pypdf import PdfReader

from accounts.models import MyUser, Roles

from .document_print import format_pdf_html, is_occ_logo_url, logo_data_uri, printable_templates
from .forms import CertificatePrintSettingsForm, DocumentPrintProfileForm
from .models import CertificatePrintSettings, DocumentPrintProfile
from labo.utils import render_to_pdf_content
from enreg.certificate_pdf import _certificate_conclusion, _verification_assets


class DocumentPrintFormatTests(SimpleTestCase):
    def test_copy_watermark_text_and_visibility_can_be_configured(self):
        config = CertificatePrintSettings()
        self.assertEqual(config.copy_watermark_text, 'COPIE')
        self.assertTrue(config.show_copy_watermark)

        data = model_to_dict(config)
        data['copy_watermark_text'] = ' DUPLICATA '
        form = CertificatePrintSettingsForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save(commit=False).copy_watermark_text, 'DUPLICATA')

        data['copy_watermark_text'] = ''
        self.assertFalse(CertificatePrintSettingsForm(data=data).is_valid())
        data.pop('show_copy_watermark')
        form = CertificatePrintSettingsForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save(commit=False).show_copy_watermark)

    def test_report_copy_count_includes_original_and_is_bounded(self):
        config = CertificatePrintSettings()
        self.assertEqual(config.report_copy_count, 1)
        data = model_to_dict(config)
        data['report_copy_count'] = '3'
        form = CertificatePrintSettingsForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save(commit=False).report_copy_count, 3)

        for value in ('0', '11'):
            with self.subTest(value=value):
                data['report_copy_count'] = value
                self.assertFalse(CertificatePrintSettingsForm(data=data).is_valid())

    def test_results_sheet_can_be_enabled_in_certificate_settings(self):
        config = CertificatePrintSettings()
        self.assertFalse(config.show_results_sheet)
        data = model_to_dict(config)
        data['show_results_sheet'] = 'on'
        form = CertificatePrintSettingsForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save(commit=False).show_results_sheet)

    def test_report_metadata_visibility_can_be_set_independently(self):
        config = CertificatePrintSettings(show_analysis=False, show_footer=False)
        context = {
            'document_print_settings': config,
            'province': 'HAUT-KATANGA',
            'date_impression_document': date(2026, 12, 31),
            'date_resultat': date(2026, 11, 26),
        }
        labels = {
            'show_report_issuance_place': 'Lieu d’émission du rapport',
            'show_report_issuance_date': "Date d'émission du rapport",
            'show_test_date': "Date d'essais",
        }
        template = get_template('certificates/certificate.html')
        visible = template.render(context)
        for label in labels.values():
            self.assertIn(label, visible)
        self.assertIn('31/12/2026', visible)
        self.assertIn('26/11/2026', visible)

        for field, hidden_label in labels.items():
            with self.subTest(field=field):
                setattr(config, field, False)
                markup = template.render(context)
                self.assertNotIn(hidden_label, markup)
                for other_field, other_label in labels.items():
                    if other_field != field:
                        self.assertIn(other_label, markup)
                setattr(config, field, True)

        data = model_to_dict(config)
        for field in labels:
            data.pop(field)
        form = CertificatePrintSettingsForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        saved_config = form.save(commit=False)
        for field in labels:
            self.assertFalse(getattr(saved_config, field))

    def test_empty_decision_rule_is_accepted_and_omitted_from_certificate(self):
        config = CertificatePrintSettings()
        data = model_to_dict(config)
        data['decision_rule'] = ''
        form = CertificatePrintSettingsForm(data=data, instance=config)

        self.assertTrue(form.is_valid(), form.errors)
        saved_config = form.save(commit=False)
        self.assertEqual(saved_config.decision_rule, '')

        markup = get_template('certificates/certificate.html').render({
            'document_print_settings': saved_config,
            'certificate_conclusion': 'Conclusion de test',
        })
        self.assertNotIn('simple acceptation', markup)
        self.assertIn('Conclusion de test', markup)

    def test_signer_details_are_together_before_signature(self):
        config = CertificatePrintSettings(show_analysis=False, show_footer=False)
        markup = get_template('certificates/certificate.html').render({
            'document_print_settings': config,
            'signGauche': {'fonction': 'Fonction gauche', 'first_name': 'Prénom',
                           'last_name': 'Gauche', 'poste': 'Titre gauche'},
            'signDroite': {'fonction': 'Fonction droite', 'first_name': 'Prénom',
                           'last_name': 'Droite', 'poste': 'Titre droite'},
            'signGaucheSignatureUri': 'data:image/png;base64,GAUCHE',
            'signDroiteSignatureUri': 'data:image/png;base64,DROITE',
        })

        for side in ('gauche', 'droite'):
            name = f'Prénom {side.capitalize()}'
            positions = [markup.index(f'Titre {side}'), markup.index(name),
                         markup.index(f'Fonction {side}'), markup.index(f'base64,{side.upper()}')]
            self.assertEqual(positions, sorted(positions))
            self.assertNotIn('signature-space', markup[positions[0]:positions[2]])

    def test_shared_format_only_changes_print_headers_and_known_logo(self):
        config = CertificatePrintSettings(country_name='Pays <test>', issuer_name='Nouvel organisme',
                                          show_logo=False, apply_page_format_to_all=True)
        profile = DocumentPrintProfile(original_title='RAPPORT D’INSPECTION',
                                       printed_title='Inspection <spéciale>', page_size='Letter',
                                       page_margin_mm=12)
        markup = ('<html><head></head><body><img src="/media/occ.png">'
                  '<img src="/media/other.png"><b>OFFICE CONGOLAIS DE CONTROLE</b>'
                  '<b>RAPPORT D’INSPECTION N° 12</b></body></html>')
        result = format_pdf_html(markup, config, profile)
        self.assertNotIn('/media/occ.png', result)
        self.assertIn('/media/other.png', result)
        self.assertIn('Nouvel organisme', result)
        self.assertIn('Inspection &lt;spéciale&gt; N° 12', result)
        self.assertIn('size: Letter;', result)
        self.assertIn('margin: 12mm;', result)

        config.show_logo = True
        visible = format_pdf_html(markup, config, profile)
        self.assertIn('width:80px!important;height:auto!important;', visible)

    def test_logo_paths_and_template_choices(self):
        self.assertTrue(is_occ_logo_url('file:///media/Logo_occ_new.png'))
        self.assertFalse(is_occ_logo_url('https://example.test/user.png'))
        self.assertIn('certificates/certificate.html', printable_templates())
        self.assertIn('report/act.html', printable_templates())
        self.assertIn('rapportechantillonage.html', printable_templates())
        self.assertIn('rapport.html', printable_templates())
        self.assertIn('entrepot/rapportechantillonage.html', printable_templates())
        self.assertIn('entrepot/rapport.html', printable_templates())
        self.assertIn('documents/rapportInspection.html', printable_templates())
        self.assertNotIn('report/Report1/gasoilreport.html', printable_templates())
        config = CertificatePrintSettings()
        self.assertTrue(logo_data_uri(config).startswith('data:image/png;base64,'))

    def test_profile_rejects_unknown_template(self):
        form = DocumentPrintProfileForm(data={'template_name': '../secret.html',
                                              'original_title': 'A', 'printed_title': 'B'},
                                        template_choices=[('rapport.html', 'rapport.html')])
        self.assertFalse(form.is_valid())
        self.assertIn('template_name', form.errors)

    def test_logo_rejects_svg(self):
        config = CertificatePrintSettings()
        form = CertificatePrintSettingsForm(
            data=model_to_dict(config),
            files={'logo': SimpleUploadedFile('logo.svg', b'<svg></svg>', content_type='image/svg+xml')},
            instance=config,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('logo', form.errors)

    def test_certificate_sections_and_labels_are_rendered_safely(self):
        config = CertificatePrintSettings(
            show_analysis=False, show_sample_details=False, show_signatures=False,
            show_footer=False, report_title='Essai <contrôlé>',
        )
        markup = get_template('certificates/certificate.html').render({
            'document_print_settings': config,
            'certificate_qr_data_uri': 'data:image/png;base64,AA==',
            'body_font_size': '8px',
        })
        self.assertIn('Essai &lt;contrôlé&gt;', markup)
        self.assertNotIn('III. PARAMETRES', markup)
        self.assertNotIn('II.1. Provenance', markup)
        self.assertNotIn('id="footerContent"', markup)
        self.assertIn('QR Verification', markup)

        config.show_verification_qr = False
        hidden_qr_markup = get_template('certificates/certificate.html').render({
            'document_print_settings': config,
            'certificate_qr_data_uri': 'data:image/png;base64,AA==',
            'body_font_size': '8px',
        })
        self.assertNotIn('QR Verification', hidden_qr_markup)

    def test_conclusion_uses_validated_decision(self):
        self.assertNotIn('conclusion_text', CertificatePrintSettingsForm().fields)
        self.assertIn('show_verification_qr', CertificatePrintSettingsForm().fields)
        cargo = SimpleNamespace(conformite='Conforme aux exigences')
        self.assertIn('non conforme', _certificate_conclusion(
            SimpleNamespace(isConforme=False), cargo))
        self.assertIn('conforme', _certificate_conclusion(
            SimpleNamespace(isConforme=True), cargo))
        self.assertIn('non renseignée', _certificate_conclusion(None, SimpleNamespace(conformite='')))

    def test_hidden_qr_keeps_verification_identity_without_rendering_image(self):
        config = CertificatePrintSettings(show_verification_qr=False)
        with patch('enreg.certificate_pdf.ensure_certificate_verification_token') as ensure, \
             patch('enreg.certificate_pdf.get_certificate_verification_url') as url, \
             patch('enreg.certificate_pdf.build_certificate_qr_data_uri') as qr:
            self.assertEqual(_verification_assets(object(), config), ('', ''))
            ensure.assert_called_once()
            url.assert_not_called()
            qr.assert_not_called()

    def test_active_sampling_and_inspection_templates_keep_record_values(self):
        config = CertificatePrintSettings(
            sampling_report_title='Prélèvement contrôlé', sampling_agent_heading='Préleveur',
            sampling_client_heading='Destinataire', sampling_goods_heading='Produit examiné',
            inspection_report_title='Certificat de contrôle',
            inspection_seals_heading='Scellés bas',
            inspection_arrival_heading='Arrivée et déchargement',
            inspection_specifications_heading='Caractéristiques',
            inspection_inspector_heading='Contrôleur',
        )
        sampling = get_template('rapportechantillonage.html').render({
            'document_print_settings': config, 'numrappechauto': 'ECH-123',
            'importateur': 'IMPORTATEUR-TEST',
        })
        self.assertIn('Prélèvement contrôlé N° ECH-123', sampling)
        self.assertIn('Préleveur', sampling)
        self.assertIn('Destinataire', sampling)
        self.assertIn('Produit examiné', sampling)
        self.assertIn('IMPORTATEUR-TEST', sampling)

        for name in ('rapport.html', 'documents/rapportInspection.html'):
            with self.subTest(template=name):
                inspection = get_template(name).render({
                    'document_print_settings': config, 'numCertInspection': 'INS-456',
                })
                self.assertIn('Certificat de contrôle N°: </b> INS-456', inspection)
                self.assertIn('Scellés bas', inspection)
                self.assertIn('Arrivée et déchargement', inspection)
                self.assertIn('Caractéristiques', inspection)
                self.assertIn('Contrôleur', inspection)

    def test_warehouse_report_templates_use_their_own_layout(self):
        config = CertificatePrintSettings(
            sampling_report_title='Prélèvement contrôlé',
            inspection_report_title='Certificat de contrôle',
        )
        sampling_template = get_template('entrepot/rapportechantillonage.html')
        inspection_template = get_template('entrepot/rapport.html')
        self.assertIn('/entrepot/templates/entrepot/', sampling_template.origin.name)
        self.assertIn('/entrepot/templates/entrepot/', inspection_template.origin.name)

        sampling = sampling_template.render({
            'document_print_settings': config, 'numrappechauto': 'ECH-123',
        })
        self.assertIn('Prélèvement contrôlé N° ECH-123', sampling)
        self.assertIn('class="section-heading"', sampling)

        inspection = inspection_template.render({
            'document_print_settings': config,
            'inspection': SimpleNamespace(volumein='Cu.Mtrs', weightin='Cu.Mtrs',
                                          tempin='Cu.Mtrs', innagein='CM'),
        })
        self.assertIn('Certificat de contrôle', inspection)
        self.assertIn('VOLUME IN: Cu.Mtrs', inspection)
        self.assertNotIn('Cu.Mtrs Cu.Mtrs', inspection)


class DocumentPrintViewTests(TestCase):
    def setUp(self):
        role = Roles.objects.create(role='Documents')
        self.admin = MyUser.objects.create_user(username='docadmin', role=role, password='password123')
        self.admin.is_admin = True
        self.admin.save(update_fields=['is_admin'])
        self.viewer = MyUser.objects.create_user(username='docviewer', role=role, password='password123')

    def test_admin_only_view_and_logo(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse('settings_documents')).status_code, 403)
        self.assertEqual(self.client.get(reverse('settings_document_logo')).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('settings_documents')).status_code, 200)
        self.assertContains(self.client.get(reverse('settings_documents')), 'Afficher le QR code de vérification')
        response = self.client.get(reverse('settings_document_logo'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertEqual(response.content, (Path(settings.BASE_DIR) / 'media' / 'Logo_occ_new.png').read_bytes())

    def test_update_branding_and_profile(self):
        self.client.force_login(self.admin)
        config = CertificatePrintSettings()
        data = model_to_dict(config)
        data.pop('logo', None)
        data.pop('show_sample_details', None)
        data.update({'action': 'save_branding', 'issuer_name': 'Agence de contrôle',
                     'show_logo': 'on', 'show_analysis': 'on'})
        response = self.client.post(reverse('settings_documents'), data)
        self.assertEqual(response.status_code, 302, response.context if response.status_code == 200 else '')
        self.assertEqual(CertificatePrintSettings.objects.get(pk=1).issuer_name, 'Agence de contrôle')
        self.assertFalse(CertificatePrintSettings.objects.get(pk=1).show_sample_details)

        response = self.client.post(reverse('settings_documents'), {
            'action': 'save_profile', 'template_name': 'report/act.html',
            'original_title': 'ATTESTATION DE CODIFICATION',
            'printed_title': 'Attestation de traçabilité', 'page_size': 'A4',
            'page_margin_mm': '10',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DocumentPrintProfile.objects.get().printed_title, 'Attestation de traçabilité')

    def test_non_certificate_pdf_uses_uploaded_logo_and_issuer(self):
        with TemporaryDirectory() as directory, override_settings(
            DEFAULT_FILE_STORAGE='django.core.files.storage.FileSystemStorage', MEDIA_ROOT=directory,
        ):
            buffer = BytesIO()
            Image.new('RGB', (24, 24), '#bc2342').save(buffer, format='PNG')
            data = model_to_dict(CertificatePrintSettings())
            data.pop('logo', None)
            data.update({'action': 'save_branding', 'issuer_name': 'Agence documentaire',
                         'show_logo': 'on', 'logo': SimpleUploadedFile(
                             'occ-test.png', buffer.getvalue(), content_type='image/png')})
            self.client.force_login(self.admin)
            response = self.client.post(reverse('settings_documents'), data)
            self.assertEqual(response.status_code, 302)
            config = CertificatePrintSettings.objects.get(pk=1)
            pdf = render_to_pdf_content('report/act.html', {})
            reader = PdfReader(BytesIO(pdf))
            self.assertTrue(any(page.images for page in reader.pages))
            embedded = Image.open(BytesIO(reader.pages[0].images[0].data)).convert('RGB')
            self.assertEqual(embedded.getpixel((0, 0)), (188, 35, 66))
            self.assertIn('Agence documentaire', ''.join(page.extract_text() for page in reader.pages))

            config.show_logo = False
            config.save(update_fields=['show_logo'])
            hidden_pdf = render_to_pdf_content('report/act.html', {})
            self.assertFalse(any(page.images for page in PdfReader(BytesIO(hidden_pdf)).pages))
