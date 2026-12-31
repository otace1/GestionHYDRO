from datetime import datetime, timezone

from django.test import SimpleTestCase

from enreg.models import Cargaison


class CertificateDateTests(SimpleTestCase):
    def test_result_entry_date_takes_precedence_over_legacy_analysis_date(self):
        entered = datetime(2026, 6, 4, 10, 30, tzinfo=timezone.utc)
        legacy = datetime(2026, 6, 3, 9, 0, tzinfo=timezone.utc)
        reception = datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc)
        cargo = Cargaison(date_resultat=entered, date_analyse=legacy, date_reception_labo=reception)
        self.assertEqual(cargo.date_essais, entered)

    def test_legacy_analysis_date_is_used_when_result_date_is_missing(self):
        legacy = datetime(2025, 7, 30, 16, 48, tzinfo=timezone.utc)
        reception = datetime(2025, 7, 29, 9, 15, tzinfo=timezone.utc)
        self.assertEqual(Cargaison(date_analyse=legacy, date_reception_labo=reception).date_essais, legacy)

    def test_lab_reception_date_is_last_fallback(self):
        reception = datetime(2025, 7, 29, 9, 15, tzinfo=timezone.utc)
        self.assertEqual(Cargaison(date_reception_labo=reception).date_essais, reception)
        self.assertIsNone(Cargaison().date_essais)
