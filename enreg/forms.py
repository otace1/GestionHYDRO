import math

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout, Row, Column, HTML, Field
from django import forms
from django.utils.translation import gettext_lazy as _

from enreg.models import *


class Ajoutcargaison(forms.Form):
    voie = forms.ModelChoiceField(
        queryset=Voie.objects.all(), 
        label=_("Type Voie d'Entrée"),
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    frontiere = forms.ModelChoiceField(
        queryset=Ville.objects.all().order_by('nomville'), 
        label=_("Frontière d'Entrée"),
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    typeunitetransport = forms.ModelChoiceField(
        queryset=TypeUniteTransport.objects.all().order_by('unitetransport'),
        label=_("Type d'Unité de Transport"), 
        required=False,
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    provenance = CountryField().formfield(
        label=_("Provenance"),
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    importateur = forms.ModelChoiceField(
        queryset=Importateur.objects.all().order_by('nomimportateur'),
        label=_("Fournisseur / Importateur"), 
        required=True,
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    produit = forms.ModelChoiceField(
        queryset=Produit.objects.all(), 
        label=_("Nature du Produit"),
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    entrepot = forms.ModelChoiceField(
        queryset=Entrepot.objects.all().order_by('nomentrepot'),
        label=_("Entrepôt de Destination"),
        widget=forms.Select(attrs={'class': 'form-control custom-select'})
    )
    immatriculation = forms.CharField(
        label=_("Immatriculation"),
        max_length=200,
        widget=forms.TextInput(attrs={'placeholder': 'Ex: 1234AB/01', 'class': 'form-control'})
    )
    transitaire = forms.CharField(
        label=_("Transitaire"),
        max_length=255,
        widget=forms.TextInput(attrs={'placeholder': 'Nom du transitaire', 'class': 'form-control'})
    )
    declaration = forms.CharField(
        label=_("N°. Déclaration / T1"), 
        required=False,
        max_length=255,
        widget=forms.TextInput(attrs={'placeholder': 'Numéro de déclaration', 'class': 'form-control'})
    )
    volume = forms.FloatField(
        label=_("Volume Ambiant (m³)"),
        required=True,
        widget=forms.NumberInput(attrs={'placeholder': '0.00', 'class': 'form-control'})
    )
    volume15 = forms.FloatField(
        label=_("Volume à 15°C (m³)"),
        required=False,
        widget=forms.NumberInput(attrs={'placeholder': '0.00', 'class': 'form-control'})
    )
    volume20 = forms.FloatField(
        label=_("Volume à 20°C (m³)"),
        required=False,
        widget=forms.NumberInput(attrs={'placeholder': '0.00', 'class': 'form-control'})
    )
    tonnagevide = forms.FloatField(
        label=_("Tonnage Vide (t)"),
        required=False,
        widget=forms.NumberInput(attrs={'placeholder': '0.00', 'class': 'form-control'})
    )
    tonnageair = forms.FloatField(
        label=_("Tonnage Air (t)"),
        required=False,
        widget=forms.NumberInput(attrs={'placeholder': '0.00', 'class': 'form-control'})
    )

    def clean(self):
        cleaned_data = super().clean()
        typeunitetransport = cleaned_data.get('typeunitetransport')
        volume = cleaned_data.get('volume')

        for field_name in ('volume', 'volume15', 'volume20', 'tonnagevide', 'tonnageair'):
            value = cleaned_data.get(field_name)
            if value is not None and (not math.isfinite(value) or value <= 0):
                self.add_error(field_name, _("Saisissez une valeur supérieure à zéro."))

        if typeunitetransport and volume is not None and math.isfinite(volume) and volume > 0:
            if typeunitetransport.unitetransport.strip().upper() == "CAMION CITERNE" and volume > 40:
                self.add_error('volume', _("Pour un camion citerne, le volume ne peut pas dépasser 40 m³."))
        return cleaned_data

    def __init__(self, *args, **kwargs):
        super(Ajoutcargaison, self).__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            HTML('<section class="cargo-form-section" aria-labelledby="cargo-transport-title"><div class="cargo-form-section-head"><h6 id="cargo-transport-title">Transport et provenance</h6><p>Indiquez le point d’entrée et les informations du transport.</p></div>'),
            Row(
                Column(Field('voie', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('frontiere', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('typeunitetransport', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                css_class='form-row'
            ),
            Row(
                Column(Field('provenance', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('immatriculation', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('transitaire', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                css_class='form-row'
            ),
            HTML('</section>'),
            
            HTML('<section class="cargo-form-section" aria-labelledby="cargo-commercial-title"><div class="cargo-form-section-head"><h6 id="cargo-commercial-title">Détails commerciaux</h6><p>Renseignez les parties concernées et le produit.</p></div>'),
            Row(
                Column(Field('importateur', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                Column(Field('entrepot', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                css_class='form-row'
            ),
            Row(
                Column(Field('produit', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                Column(Field('declaration', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                css_class='form-row'
            ),
            HTML('</section>'),
            
            HTML('<section class="cargo-form-section" aria-labelledby="cargo-measures-title"><div class="cargo-form-section-head"><h6 id="cargo-measures-title">Mesures et quantités</h6><p>Saisissez les volumes en m³ et les tonnages en tonnes.</p></div>'),
            Row(
                Column(Field('volume', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('volume15', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                Column(Field('volume20', css_class='form-control'), css_class='form-group col-md-4 col-12 mb-3'),
                css_class='form-row'
            ),
            Row(
                Column(Field('tonnagevide', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                Column(Field('tonnageair', css_class='form-control'), css_class='form-group col-md-6 col-12 mb-3'),
                css_class='form-row'
            ),
            HTML('</section>'),
        )


