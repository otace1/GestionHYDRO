"""Bounded activity report for a user's assigned warehouses."""

from datetime import datetime, time, timedelta

from django import forms
from django.db.models import Count, Q, Sum
from django.utils import timezone

from accounts.models import AffectationEntrepot
from enreg.models import Cargaison, Entrepot


STATUS_FILTERS = {
    'sampled': Q(entrepot_echantillon__dateechantillonage__isnull=False),
    'inspected': Q(inspection__dateinspection__isnull=False),
    'pending_requisition': Q(etat='En attente requisition'),
    'to_unload': Q(
        etat='Conforme aux exigences',
        impressionresultat__isConforme=True,
        dateDechargement__isnull=True,
    ),
}


class WarehouseActivityFilters(forms.Form):
    date_from = forms.DateField(label='Du', widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    date_to = forms.DateField(label='Au', widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    warehouse = forms.ChoiceField(label='Entrepôt', required=False, widget=forms.Select(attrs={'class': 'form-control'}))
    status = forms.ChoiceField(label='État', required=False, choices=[
        ('', 'Tous les états'),
        ('sampled', 'Échantillonnées'),
        ('inspected', 'Inspectées'),
        ('pending_requisition', 'En attente de réquisition'),
        ('to_unload', 'En attente de déchargement'),
    ], widget=forms.Select(attrs={'class': 'form-control'}))

    def __init__(self, *args, warehouses=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['warehouse'].choices = [('', 'Tous mes entrepôts')] + [
            (str(warehouse.pk), warehouse.nomentrepot) for warehouse in warehouses
        ]

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('date_from'), cleaned.get('date_to')
        if start and end:
            if end < start:
                self.add_error('date_to', 'La date de fin doit suivre la date de début.')
            elif (end - start).days > 366:
                self.add_error('date_to', 'La période ne peut pas dépasser 366 jours.')
        return cleaned


def assigned_warehouses(user):
    assigned = AffectationEntrepot.objects.filter(username_id=user.pk).values('entrepot_id')
    return list(Entrepot.objects.filter(pk__in=assigned).order_by('nomentrepot', 'pk'))


def report_queryset(warehouse_ids, cleaned):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(cleaned['date_from'], time.min), tz)
    end = timezone.make_aware(datetime.combine(cleaned['date_to'] + timedelta(days=1), time.min), tz)
    queryset = Cargaison.objects.filter(
        entrepot_id__in=warehouse_ids,
        dateheurecargaison__gte=start,
        dateheurecargaison__lt=end,
    )
    if cleaned['warehouse']:
        queryset = queryset.filter(entrepot_id=cleaned['warehouse'])
    if cleaned.get('status'):
        queryset = queryset.filter(STATUS_FILTERS[cleaned['status']])
        if cleaned['status'] == 'to_unload':
            queryset = queryset.distinct()
    return queryset


def report_summary(queryset):
    return queryset.aggregate(
        cargo_count=Count('pk'),
        declared_volume=Sum('volume'),
        gsv_inspected=Sum('gsv_total', filter=Q(inspection__dateinspection__isnull=False)),
        sampled_count=Count('pk', filter=Q(entrepot_echantillon__dateechantillonage__isnull=False)),
        inspected_count=Count('pk', filter=Q(inspection__dateinspection__isnull=False)),
        unloaded_count=Count('pk', filter=Q(dateDechargement__isnull=False)),
    )
