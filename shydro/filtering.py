from django import forms


class CargoFilterForm(forms.Form):
    draw = forms.IntegerField(min_value=0, max_value=2147483647)
    start = forms.IntegerField(min_value=0, max_value=2147483647)
    length = forms.IntegerField(min_value=1, max_value=100)

    flt_date_from = forms.DateField(required=False, input_formats=['%Y-%m-%d'])
    flt_date_to = forms.DateField(required=False, input_formats=['%Y-%m-%d'])
    flt_frontiere = forms.IntegerField(required=False, min_value=1, max_value=2147483647)
    flt_importateur = forms.IntegerField(required=False, min_value=1, max_value=2147483647)
    flt_entrepot = forms.IntegerField(required=False, min_value=1, max_value=2147483647)
    flt_produit = forms.IntegerField(required=False, min_value=1, max_value=2147483647)
    flt_immat = forms.CharField(required=False, strip=True, max_length=200)
    flt_declaration = forms.CharField(required=False, strip=True, max_length=255)
    flt_numdos = forms.CharField(required=False, strip=True, max_length=100)
    search_value = forms.CharField(required=False, strip=True, max_length=100)

    def clean(self):
        data = super().clean()
        start = data.get('flt_date_from')
        end = data.get('flt_date_to')
        if start and end and start > end:
            self.add_error('flt_date_to', 'La date de fin doit suivre la date de début.')
        for field in ('flt_immat', 'flt_declaration', 'flt_numdos', 'search_value'):
            value = data.get(field)
            if value and len(value) < 2:
                self.add_error(field, 'Saisissez au moins deux caractères.')
        return data
