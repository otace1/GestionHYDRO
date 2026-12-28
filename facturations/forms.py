from bootstrap_datepicker_plus.widgets import DatePickerInput
from crispy_forms.bootstrap import Field, FormActions
from crispy_forms.helper import FormHelper, Layout
from crispy_forms.layout import Layout, Row, Column, Submit, Reset
from django import forms
from decimal import Decimal

from enreg.models import BureauDGDA, LiquidationModel, Banques

paiement_choices = [
    ('total', 'Total'),
    ('partiel', 'Partiel')
]


class SaisieBL(forms.Form):
    datebl = forms.DateField(widget=DatePickerInput(format='%Y-%m-%d'), label="Date du BL")
    datepay = forms.DateField(widget=DatePickerInput(format='%Y-%m-%d'), label="Date de paiement")
    codebureau = forms.ModelChoiceField(queryset=BureauDGDA.objects.all(), label='Bureau')
    numerobl = forms.IntegerField(min_value=1, label="N° BL")
    bankName = forms.ModelChoiceField(queryset=Banques.objects.all(), label='Banque')
    modele = forms.ModelChoiceField(queryset=LiquidationModel.objects.all(), label='Modèle')
    vol_liq = forms.DecimalField(max_digits=32, decimal_places=4, min_value=Decimal('0.0001'), label='Volume payé (m³)')
    paiement = forms.ChoiceField(choices=paiement_choices, label="Type d’appurement", required=True)

    def __init__(self, *args, **kwargs):
        super(SaisieBL, self).__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_id = 'post-form'
        self.helper.form_method = 'post'
        self.helper.layout = Layout(
            Row(
                Column('datebl', css_class='form-group col-md-6 mb-0'),
                Column('datepay', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('codebureau', css_class='form-group col-md-6 mb-0'),
                Column('numerobl', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('modele', css_class='form-group col-md-6 mb-0'),
                Column('bankName', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            Row(
                Column('vol_liq', css_class='form-group col-md-6 mb-0'),
                Column('paiement', css_class='form-group col-md-6 mb-0'),
                css_class='form-row'
            ),
            FormActions(
                Submit('ENREGISTRER', 'Enregistrer l’appurement', css_class='btn payment-submit'),
                Reset('EFFACER', 'Effacer', css_class='btn payment-reset'),
            ),
        )



