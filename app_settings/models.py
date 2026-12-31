from django.db import models
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from accounts.models import Roles

class ReportConfiguration(models.Model):
    REPORT_FORMAT_CHOICES = [
        ('summary', 'Summary'),
        ('detailed', 'Detailed'),
        ('both', 'Both (Summary + Detailed)'),
    ]

    name = models.CharField(max_length=255, help_text="A unique name for this reporting rule")
    recipient_emails = models.TextField(help_text="Comma-separated list of recipient email addresses")

    # Filtering
    monitor_users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='monitored_reports')
    monitor_roles = models.ManyToManyField(Roles, blank=True, related_name='monitored_reports')
    activity_types = models.TextField(blank=True, help_text="Comma-separated list of activity actions to include (e.g., 'CREATE,UPDATE,DELETE'). Leave empty for all.")

    # Format
    report_format = models.CharField(max_length=20, choices=REPORT_FORMAT_CHOICES, default='summary')
    include_attachment = models.BooleanField(default=False, help_text="Include a CSV attachment with detailed logs")

    # Status
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def get_recipient_list(self):
        return [email.strip() for email in self.recipient_emails.split(',') if email.strip()]

    def get_activity_types_list(self):
        if not self.activity_types:
            return []
        return [action.strip() for action in self.activity_types.split(',') if action.strip()]


class CertificatePrintSettings(models.Model):
    """Shared branding and the laboratory certificate layout."""

    PAGE_SIZES = [('A4', 'A4'), ('Letter', 'Letter US')]

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    logo = models.ImageField(upload_to='document_branding/certificate/', blank=True)
    show_logo = models.BooleanField(default=True)
    show_verification_qr = models.BooleanField(default=True)
    page_size = models.CharField(max_length=10, choices=PAGE_SIZES, default='A4')
    page_margin_mm = models.PositiveSmallIntegerField(default=8)
    logo_width_px = models.PositiveSmallIntegerField(default=80)
    apply_page_format_to_all = models.BooleanField(default=False)

    document_reference = models.CharField(max_length=120, default='EQF 300.000.26 Rév.02 Du 26.08.2019')
    country_name = models.CharField(max_length=120, default='REPUBLIQUE DEMOCRATIQUE DU CONGO')
    issuer_name = models.CharField(max_length=120, default='OFFICE CONGOLAIS DE CONTROLE')
    province_prefix = models.CharField(max_length=120, default='DIRECTION PROVINCIALE DU')
    laboratory_name = models.CharField(max_length=160, default="LABORATOIRE D'ANALYSE DES PRODUITS PETROLIERS")
    report_title = models.CharField(max_length=80, default="RAPPORT D'ESSAI")
    product_heading = models.CharField(max_length=120, default='I. DESIGNATION DU PRODUIT')
    sample_heading = models.CharField(max_length=120, default="II. IDENTIFICATION DE L'ECHANTILLON")
    analysis_heading = models.CharField(max_length=120, default='III. PARAMETRES')
    requirements_label = models.CharField(max_length=80, default='EXIGENCES')
    results_label = models.CharField(max_length=80, default='RESULTATS')
    method_label = models.CharField(max_length=80, default="METHODE D'ESSAIS")
    decision_rule = models.CharField(
        max_length=255,
        blank=True,
        default='La règle de décision de conformité est celle dite de "simple acceptation (W=O)"',
    )
    # Historical value kept for compatibility; the printed conclusion now comes
    # from the validated cargo decision, never from editable layout settings.
    conclusion_text = models.CharField(
        max_length=255, default='Conclusion : Produit conforme aux exigences des paramètres effectués',
    )
    result_scope_text = models.CharField(
        max_length=255, default="Les résultats obtenus concernent l'objet soumis aux essais.",
    )
    footer_text = models.TextField(
        max_length=700,
        default=("Fin Rapport.\nR.C.KIN.84.534 N°Ident.Nat.A-04900-B-225, Bd M'SIRI B.P:1236 L'SHI | "
                 "Email: occ_ic-lubum.cd\nOCC: Membre de l'Organisation Internationale de Normalisation (ISO), "
                 "Membre des pays affiliés à la Commission Electrotechnique Internationale (CEI) et Membre de "
                 "l'Organisation Régionale de Normalisation (ORAN)"),
    )

    show_client_details = models.BooleanField(default=True)
    show_report_issuance_place = models.BooleanField(default=True)
    show_report_issuance_date = models.BooleanField(default=True)
    show_test_date = models.BooleanField(default=True)
    show_sample_details = models.BooleanField(default=True)
    show_analysis = models.BooleanField(default=True)
    show_results_sheet = models.BooleanField(default=False)
    report_copy_count = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(10)],
    )
    show_copy_watermark = models.BooleanField(default=True)
    copy_watermark_text = models.CharField(max_length=32, default='COPIE', blank=True)
    show_conclusion = models.BooleanField(default=True)
    show_signatures = models.BooleanField(default=True)
    show_footer = models.BooleanField(default=True)

    sampling_report_title = models.CharField(max_length=120, default='RAPPORT D’ECHANTILLONNAGE')
    sampling_agent_heading = models.CharField(max_length=120, default='Agent échantillonneur')
    sampling_client_heading = models.CharField(max_length=120, default='Client')
    sampling_goods_heading = models.CharField(max_length=120, default='Marchandise')
    inspection_report_title = models.CharField(max_length=120, default='INSPECTION CERTIFICATE')
    inspection_seals_heading = models.CharField(max_length=120, default='LOWER SEALS')
    inspection_arrival_heading = models.CharField(max_length=120, default='ON ARRIVAL AND TO BE DISCHARGED')
    inspection_specifications_heading = models.CharField(max_length=120, default='SPECIFICATIONS')
    inspection_inspector_heading = models.CharField(max_length=120, default='INSPECTOR')
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return 'Identité des documents et certificat de laboratoire'


class DocumentPrintProfile(models.Model):
    """Optional title and paper override for one printable template."""

    template_name = models.CharField(max_length=255, unique=True)
    original_title = models.CharField(max_length=255, blank=True)
    printed_title = models.CharField(max_length=255, blank=True)
    page_size = models.CharField(max_length=10, choices=CertificatePrintSettings.PAGE_SIZES, blank=True)
    page_margin_mm = models.PositiveSmallIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.template_name
