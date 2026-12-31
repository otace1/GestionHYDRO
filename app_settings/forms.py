from django import forms
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout, Row, Column, Submit, Reset
from crispy_forms.bootstrap import FormActions
from enreg.models import BureauDGDA, Banques, LiquidationModel, Importateur, Entrepot, Ville, Produit, Voie
from .models import CertificatePrintSettings, DocumentPrintProfile, ReportConfiguration

User = get_user_model()


class CertificatePrintSettingsForm(forms.ModelForm):
    class Meta:
        model = CertificatePrintSettings
        fields = [
            'logo', 'show_logo', 'page_size', 'page_margin_mm', 'logo_width_px',
            'apply_page_format_to_all',
            'document_reference', 'country_name', 'issuer_name', 'province_prefix',
            'laboratory_name', 'report_title', 'report_copy_count', 'copy_watermark_text',
            'product_heading', 'sample_heading',
            'analysis_heading', 'requirements_label', 'results_label', 'method_label',
            'decision_rule', 'result_scope_text', 'footer_text',
            'show_client_details', 'show_report_issuance_place',
            'show_report_issuance_date', 'show_test_date',
            'show_sample_details', 'show_analysis', 'show_results_sheet',
            'show_copy_watermark',
            'show_conclusion', 'show_signatures', 'show_footer', 'show_verification_qr',
            'sampling_report_title', 'sampling_agent_heading', 'sampling_client_heading',
            'sampling_goods_heading', 'inspection_report_title', 'inspection_seals_heading',
            'inspection_arrival_heading', 'inspection_specifications_heading',
            'inspection_inspector_heading',
        ]
        labels = {
            'logo': 'Logo OCC personnalisé',
            'show_logo': 'Afficher le logo',
            'page_size': 'Format du papier',
            'page_margin_mm': 'Marges (mm)',
            'logo_width_px': 'Largeur du logo (px)',
            'apply_page_format_to_all': 'Appliquer le format et les marges à tous les PDF',
            'document_reference': 'Référence du document',
            'country_name': 'Nom du pays',
            'issuer_name': "Nom de l'organisme",
            'province_prefix': 'Préfixe de la direction provinciale',
            'laboratory_name': 'Nom du laboratoire',
            'report_title': 'Titre du certificat',
            'report_copy_count': "Nombre d'exemplaires du rapport d'essai (original inclus)",
            'copy_watermark_text': 'Texte du filigrane des copies',
            'product_heading': 'Rubrique produit',
            'sample_heading': "Rubrique identification de l'échantillon",
            'analysis_heading': 'Rubrique paramètres',
            'requirements_label': 'Colonne exigences',
            'results_label': 'Colonne résultats',
            'method_label': "Colonne méthode d'essais",
            'decision_rule': 'Règle de décision',
            'result_scope_text': 'Portée des résultats',
            'footer_text': 'Pied de page',
            'show_client_details': 'Afficher les coordonnées du client',
            'show_report_issuance_place': 'Afficher le lieu d’émission du rapport',
            'show_report_issuance_date': 'Afficher la date d’émission du rapport',
            'show_test_date': 'Afficher la date d’essais',
            'show_sample_details': "Afficher l'identification de l'échantillon",
            'show_analysis': "Afficher le tableau d'analyses",
            'show_results_sheet': 'Joindre la fiche des résultats au certificat',
            'show_copy_watermark': 'Afficher le filigrane sur les copies',
            'show_conclusion': 'Afficher la conclusion',
            'show_signatures': 'Afficher les signatures',
            'show_footer': 'Afficher le pied de page',
            'show_verification_qr': 'Afficher le QR code de vérification',
            'sampling_report_title': "Titre du rapport d’échantillonnage",
            'sampling_agent_heading': 'Rubrique agent échantillonneur',
            'sampling_client_heading': 'Rubrique client',
            'sampling_goods_heading': 'Rubrique marchandise',
            'inspection_report_title': 'Titre du rapport d’inspection',
            'inspection_seals_heading': 'Rubrique scellés inférieurs',
            'inspection_arrival_heading': 'Rubrique arrivée et déchargement',
            'inspection_specifications_heading': 'Rubrique spécifications',
            'inspection_inspector_heading': 'Rubrique inspecteur',
        }
        widgets = {'footer_text': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-control'
        self.fields['logo'].widget.attrs.update({'accept': 'image/png,image/jpeg'})

    def clean_logo(self):
        logo = self.cleaned_data.get('logo')
        if not logo or not hasattr(logo, 'content_type'):
            return logo
        if logo.size > 2 * 1024 * 1024:
            raise ValidationError('Le logo ne peut pas dépasser 2 Mo.')
        if logo.image.format not in ('PNG', 'JPEG'):
            raise ValidationError('Utilisez une image PNG ou JPEG.')
        if max(logo.image.size) > 2000:
            raise ValidationError('Les dimensions ne peuvent pas dépasser 2000 px.')
        return logo

    def clean_page_margin_mm(self):
        value = self.cleaned_data['page_margin_mm']
        if not 5 <= value <= 20:
            raise ValidationError('Indiquez une marge entre 5 et 20 mm.')
        return value

    def clean_logo_width_px(self):
        value = self.cleaned_data['logo_width_px']
        if not 40 <= value <= 140:
            raise ValidationError('Indiquez une largeur entre 40 et 140 px.')
        return value

    def clean(self):
        cleaned = super().clean()
        text = (cleaned.get('copy_watermark_text') or '').strip()
        cleaned['copy_watermark_text'] = text
        if cleaned.get('show_copy_watermark') and not text:
            self.add_error('copy_watermark_text', 'Indiquez le texte du filigrane ou masquez-le.')
        return cleaned


class DocumentPrintProfileForm(forms.ModelForm):
    class Meta:
        model = DocumentPrintProfile
        fields = ['template_name', 'original_title', 'printed_title', 'page_size', 'page_margin_mm']
        labels = {
            'template_name': 'Modèle de document',
            'original_title': 'Titre actuel à remplacer',
            'printed_title': 'Nouveau titre imprimé',
            'page_size': 'Format particulier',
            'page_margin_mm': 'Marges particulières (mm)',
        }

    def __init__(self, *args, **kwargs):
        template_choices = kwargs.pop('template_choices', ())
        super().__init__(*args, **kwargs)
        self.fields['template_name'].widget = forms.Select(
            choices=[('', 'Choisir un document'), *template_choices],
            attrs={'class': 'form-control'},
        )
        for name, field in self.fields.items():
            if name != 'template_name':
                field.widget.attrs['class'] = 'form-control'

    def clean(self):
        cleaned = super().clean()
        original = cleaned.get('original_title', '').strip()
        replacement = cleaned.get('printed_title', '').strip()
        if bool(original) != bool(replacement):
            raise ValidationError('Indiquez le titre actuel et le nouveau titre ensemble.')
        margin = cleaned.get('page_margin_mm')
        if margin is not None and not 5 <= margin <= 25:
            self.add_error('page_margin_mm', 'Indiquez une marge entre 5 et 25 mm.')
        from .document_print import printable_templates
        if cleaned.get('template_name') not in printable_templates():
            self.add_error('template_name', 'Ce modèle de document n’est pas autorisé.')
        return cleaned

class ReportConfigurationForm(forms.ModelForm):
    class Meta:
        model = ReportConfiguration
        fields = [
            'name', 'recipient_emails', 'monitor_users', 'monitor_roles',
            'activity_types', 'report_format', 'include_attachment', 'is_active'
        ]
        widgets = {
            'recipient_emails': forms.Textarea(attrs={'rows': 2, 'placeholder': 'email1@example.com, email2@example.com'}),
            'activity_types': forms.TextInput(attrs={'placeholder': 'CREATE, UPDATE, DELETE'}),
            'monitor_users': forms.SelectMultiple(attrs={'class': 'select2'}),
            'monitor_roles': forms.SelectMultiple(attrs={'class': 'select2'}),
        }

    def __init__(self, *args, **kwargs):
        lazy_user_choices = kwargs.pop('lazy_user_choices', False)
        super().__init__(*args, **kwargs)
        if lazy_user_choices:
            self.fields['monitor_users'].queryset = User.objects.none()
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.CheckboxInput, forms.SelectMultiple)):
                field.widget.attrs.update({'class': 'form-control'})

    def clean_recipient_emails(self):
        raw = self.cleaned_data['recipient_emails']
        emails = [item.strip() for item in raw.split(',') if item.strip()]
        if not emails or len(emails) > 25:
            raise ValidationError('Indiquez entre 1 et 25 adresses e-mail.')
        for email in emails:
            validate_email(email)
        return ', '.join(dict.fromkeys(emails))

class UserProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'username', 'fonction', 'poste']
        labels = {
            'first_name': 'Prénom',
            'last_name': 'Nom',
            'username': "Nom d'utilisateur",
            'fonction': 'Fonction',
            'poste': 'Poste',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.form_method = 'POST'
        self.helper.layout = Layout(
            Row(
                Column('first_name', css_class='form-group col-md-6 mb-0'),
                Column('last_name', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('username', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('fonction', css_class='form-group col-md-6 mb-0'),
                Column('poste', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            FormActions(
                Submit('submit', 'Mettre à jour le profil', css_class='btn btn-primary px-4'),
            )
        )

class BureauDGDAForm(forms.ModelForm):
    class Meta:
        model = BureauDGDA
        fields = ['codebureau', 'descriptionbureau']
        labels = {
            'codebureau': 'Code Bureau',
            'descriptionbureau': 'Description',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('codebureau', css_class='form-group col-md-4 mb-0'),
                Column('descriptionbureau', css_class='form-group col-md-8 mb-0'),
                css_class='form-row'
            ),
        )

class BanqueForm(forms.ModelForm):
    class Meta:
        model = Banques
        fields = ['nombanque']
        labels = {
            'nombanque': 'Nom de la Banque',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nombanque', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
        )

class LiquidationModelForm(forms.ModelForm):
    class Meta:
        model = LiquidationModel
        fields = ['liquidationModel']
        labels = {
            'liquidationModel': 'Modèle de Liquidation',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('liquidationModel', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
        )

class ImportateurForm(forms.ModelForm):
    class Meta:
        model = Importateur
        fields = ['nomimportateur', 'adresseimportateur', 'nifimportateur', 'email']
        labels = {
            'nomimportateur': "Nom de l'Importateur",
            'adresseimportateur': 'Adresse',
            'nifimportateur': 'NIF',
            'email': 'Email',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nomimportateur', css_class='form-group col-md-6 mb-0'),
                Column('nifimportateur', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('adresseimportateur', css_class='form-group col-md-6 mb-0'),
                Column('email', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
        )

class EntrepotForm(forms.ModelForm):
    class Meta:
        model = Entrepot
        fields = ['nomentrepot', 'adresseentrepot', 'ville']
        labels = {
            'nomentrepot': "Nom de l'Entrepôt",
            'adresseentrepot': 'Adresse Physique',
            'ville': 'Ville',
        }

    def __init__(self, *args, **kwargs):
        lazy_city_choices = kwargs.pop('lazy_city_choices', False)
        super().__init__(*args, **kwargs)
        if lazy_city_choices:
            self.fields['ville'].queryset = Ville.objects.none()
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nomentrepot', css_class='form-group col-md-6 mb-0'),
                Column('ville', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('adresseentrepot', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
        )

class VilleForm(forms.ModelForm):
    class Meta:
        model = Ville
        fields = ['nomville', 'province']
        labels = {
            'nomville': 'Nom de la Ville',
            'province': 'Province',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nomville', css_class='form-group col-md-6 mb-0'),
                Column('province', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
        )

class ProduitForm(forms.ModelForm):
    class Meta:
        model = Produit
        fields = ['nomproduit']
        labels = {
            'nomproduit': 'Nom du Produit',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nomproduit', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
        )

class VoieForm(forms.ModelForm):
    class Meta:
        model = Voie
        fields = ['nomvoie']
        labels = {
            'nomvoie': "Nom de la Voie",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column('nomvoie', css_class='form-group col-md-12 mb-0'),
                css_class='form-row'
            ),
        )
