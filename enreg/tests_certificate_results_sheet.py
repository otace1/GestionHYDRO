from io import BytesIO
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import call, patch

from django.test import SimpleTestCase
from pypdf import PdfReader, PdfWriter

from app_settings.models import CertificatePrintSettings
from enreg.certificate_pdf import (
    CERTIFICATE_TEMPLATE,
    RESULTS_SHEET_TEMPLATE,
    render_certificate_pdf_content,
)
from labo.utils import render_to_pdf_content


class CertificateResultsSheetTests(SimpleTestCase):
    @staticmethod
    def one_page_pdf():
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        output = BytesIO()
        writer.write(output)
        return output.getvalue()

    def test_results_sheet_is_appended_only_when_enabled(self):
        one_page = self.one_page_pdf()
        config = CertificatePrintSettings(show_results_sheet=True)
        context = {'document_print_settings': config}

        with patch('enreg.certificate_pdf.build_certificate_context',
                   return_value=(CERTIFICATE_TEMPLATE, context, 'GASOIL')):
            with patch('enreg.certificate_pdf.render_to_pdf_content',
                       side_effect=[one_page, one_page]) as render:
                pdf, product = render_certificate_pdf_content(cargaison=object())

        self.assertEqual(product, 'GASOIL')
        self.assertEqual(len(PdfReader(BytesIO(pdf)).pages), 2)
        self.assertEqual(render.call_args_list, [
            call(CERTIFICATE_TEMPLATE, context),
            call(RESULTS_SHEET_TEMPLATE, context),
        ])

        config.show_results_sheet = False
        with patch('enreg.certificate_pdf.build_certificate_context',
                   return_value=(CERTIFICATE_TEMPLATE, context, 'GASOIL')):
            with patch('enreg.certificate_pdf.render_to_pdf_content',
                       return_value=one_page) as render:
                pdf, _ = render_certificate_pdf_content(cargaison=object())

        self.assertEqual(len(PdfReader(BytesIO(pdf)).pages), 1)
        render.assert_called_once_with(CERTIFICATE_TEMPLATE, context)

    def test_report_copies_precede_single_results_sheet(self):
        one_page = self.one_page_pdf()
        config = CertificatePrintSettings(report_copy_count=3, show_results_sheet=True)
        context = {'document_print_settings': config}
        with patch('enreg.certificate_pdf.build_certificate_context',
                   return_value=(CERTIFICATE_TEMPLATE, context, 'GASOIL')):
            with patch('enreg.certificate_pdf.render_to_pdf_content',
                       side_effect=[one_page, one_page]) as render:
                pdf, _ = render_certificate_pdf_content(cargaison=object())

        pages = PdfReader(BytesIO(pdf)).pages
        self.assertEqual(len(pages), 4)
        self.assertNotIn('COPIE', pages[0].extract_text())
        self.assertIn('COPIE', pages[1].extract_text())
        self.assertIn('COPIE', pages[2].extract_text())
        self.assertNotIn('COPIE', pages[3].extract_text())
        self.assertEqual(render.call_args_list, [
            call(CERTIFICATE_TEMPLATE, context),
            call(RESULTS_SHEET_TEMPLATE, context),
        ])

    def test_copy_watermark_uses_settings_and_can_be_hidden(self):
        one_page = self.one_page_pdf()
        config = CertificatePrintSettings(report_copy_count=2, copy_watermark_text='DUPLICATA')
        context = {'document_print_settings': config}

        with patch('enreg.certificate_pdf.build_certificate_context',
                   return_value=(CERTIFICATE_TEMPLATE, context, 'GASOIL')):
            with patch('enreg.certificate_pdf.render_to_pdf_content', return_value=one_page):
                pdf, _ = render_certificate_pdf_content(cargaison=object())
        pages = PdfReader(BytesIO(pdf)).pages
        self.assertNotIn('DUPLICATA', pages[0].extract_text())
        self.assertIn('DUPLICATA', pages[1].extract_text())

        config.show_copy_watermark = False
        with patch('enreg.certificate_pdf.build_certificate_context',
                   return_value=(CERTIFICATE_TEMPLATE, context, 'GASOIL')):
            with patch('enreg.certificate_pdf.render_to_pdf_content', return_value=one_page):
                pdf, _ = render_certificate_pdf_content(cargaison=object())
        self.assertEqual(len(PdfReader(BytesIO(pdf)).pages), 2)
        self.assertTrue(all('DUPLICATA' not in page.extract_text()
                            for page in PdfReader(BytesIO(pdf)).pages))

    def test_results_sheet_renders_reference_sections_on_one_page(self):
        config = CertificatePrintSettings(show_logo=False)
        sampled_at = datetime(2026, 11, 26, 12, 2, tzinfo=timezone.utc)
        context = {
            'document_print_settings': config,
            'occ_logo_data_uri': '',
            'province': 'HAUT-KATANGA',
            'laboratoireData': 'DIVISION LABORATOIRE/LUBUMBASHI',
            'laboratoire': SimpleNamespace(numcertificatqualite=46814, codelabo=3944,
                                           datereceptionlabo=sampled_at),
            'annee': 2026,
            'mois': 11,
            'date_resultat': date(2026, 11, 26),
            'declarant': 'CARGO',
            'cargaison': SimpleNamespace(importateur='EXPRESS OIL', produit='GASOIL',
                                         provenance=SimpleNamespace(name='Tanzanie'),
                                         entrepot='EXPRESS OIL', volume=34, numdos=47767,
                                         immatriculation='T151EJF'),
            'echantillon': SimpleNamespace(numrappechauto=47206,
                                           dateechantillonage=sampled_at, matricule='', qte=2),
            'analysis_rows': [{'type': 'row', 'label': 'Acidité totale',
                               'requirement': '0,5 Max', 'result': '0,034',
                               'method': 'ASTM D974'}],
            'certificate_conclusion': 'Conclusion : Produit conforme',
        }

        with patch('app_settings.document_print.get_print_profile', return_value=None):
            pdf = render_to_pdf_content(RESULTS_SHEET_TEMPLATE, context)

        pages = PdfReader(BytesIO(pdf)).pages
        self.assertEqual(len(pages), 1)
        text = pages[0].extract_text()
        for expected in ('FICHE DES RESULTATS', '46814/2026', 'EXPRESS OIL',
                         'Acidité totale', '0,034', 'ASTM D974', 'ANALYSTE'):
            self.assertIn(expected, text)
