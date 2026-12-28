"""Warehouse dashboard queries and bounded request filters."""

from datetime import datetime, time, timedelta

from django.db.models import Count, Q
from django.utils import timezone

from accounts.models import AffectationEntrepot
from enreg.models import Cargaison, ImpressionResultat


TAB_FILTERS = {
    'pending': Q(etat="En attente d'echantillonage"),
    'to_inspect': Q(etatInspection=True),
    'inspected': Q(etatInspection=False, numact__isnull=False),
    'to_unload': Q(etat='Conforme aux exigences', impressionresultat__isConforme=1),
    'completed': Q(rapechctrl=1) | Q(etat='Echantillonner'),
}


def warehouse_cargo(user):
    assigned = AffectationEntrepot.objects.filter(username_id=user.pk).values('entrepot_id')
    return Cargaison.objects.filter(entrepot_id__in=assigned)


def parse_search(params):
    q = params.get('q', '').strip()
    f = params.get('f', '').strip()
    if len(q) > 250 or len(f) > 255:
        raise ValueError('Critère de recherche trop long.')
    return q, f


def parse_cargo_id(value):
    text = str(value or '')
    if not text.isascii() or not text.isdecimal() or len(text) > 10:
        return None
    number = int(text)
    return number if 0 < number <= 2147483647 else None


def search_cargo(queryset, q='', f=''):
    if q:
        queryset = queryset.filter(qrcode=q)
    if f:
        reference = Q(immatriculation=f) | Q(numdossier=f) | Q(declaration=f)
        if f.isascii() and f.isdecimal() and len(f) <= 10 and int(f) <= 2147483647:
            reference |= Q(numdos=int(f))
        queryset = queryset.filter(reference)
    return queryset


def dashboard_stats(user, q='', f=''):
    base = warehouse_cargo(user)
    searched = search_cargo(base, q, f)
    today = timezone.localdate()
    start = timezone.make_aware(datetime.combine(today, time.min), timezone.get_current_timezone())
    end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), timezone.get_current_timezone())
    counts = searched.aggregate(**{
        name: Count('pk', filter=condition)
        for name, condition in TAB_FILTERS.items()
    })
    counts['today'] = base.filter(dateheurecargaison__gte=start, dateheurecargaison__lt=end).count()
    counts['alerts'] = ImpressionResultat.objects.filter(
        idcargaison_id__in=base.values('pk'),
    ).filter(
        Q(idcargaison__toBeConsignated=True) | Q(idcargaison__toBeRefouler=True),
    ).filter(
        Q(idcargaison__isRefouler=False) | Q(idcargaison__isConsignated=False),
    ).count()
    return counts
