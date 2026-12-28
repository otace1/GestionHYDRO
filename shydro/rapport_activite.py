"""
Filters shared by the Rapport d'activités table (responseRapportActivite) and its
Excel export (shydro.tasks.export_rapport_activite_xlsx), so the file always holds
the rows the user sees on screen.
"""
import datetime

from django.db.models import Q
from django.utils import timezone

from enreg.models import Cargaison, Entrepot

MAX_SCREEN_DAYS = 366
MIN_SEARCH_CHARS = 3

FILTER_KEYS = (
    'date_from', 'date_to', 'frontiere_id', 'importateur_id', 'entrepot_id', 'produit_id',
    'immatriculation', 'declaration', 'numdos',
)


class RapportFilterError(ValueError):
    """A filter value the user has to correct (message is shown as is)."""


def allowed_entrepots_for(user_id):
    """Read the current perimeter; role changes must take effect immediately."""
    return list(
        Entrepot.objects.filter(ville__affectationville__username_id=user_id)
        .order_by('identrepot').values_list('identrepot', flat=True).distinct()
    )


def clean_params(raw_get):
    """Read the filters with a .get(key) callable (request.POST.get, dict.get) and strip them."""
    params = {k: str(raw_get(k, '') or '').strip() for k in FILTER_KEYS}
    params['search'] = str(raw_get('search[value]', '') or raw_get('search', '') or '').strip()
    return params


def has_any_filter(params):
    return any(params.get(k) for k in FILTER_KEYS) or len(params.get('search', '')) >= MIN_SEARCH_CHARS


def _parse_date(value):
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise RapportFilterError('Date invalide.')


def filter_queryset(user_id, params, max_days=MAX_SCREEN_DAYS, allowed_entrepots=None):
    """
    Cargaison queryset for the user's perimeter and filters, newest first.
    Returns None when the user has no entrepôt. Raises RapportFilterError on bad dates.
    Pass max_days=None to allow any period (export).
    """
    for key in FILTER_KEYS:
        value = params.get(key, '')
        limit = 10 if key.startswith('date_') else 100
        if not isinstance(value, str) or len(value) > limit:
            raise RapportFilterError('Filtre invalide ou trop long.')
    search = params.get('search', '')
    if not isinstance(search, str) or len(search) > 100:
        raise RapportFilterError('Recherche trop longue.')
    for key in ('frontiere_id', 'importateur_id', 'entrepot_id', 'produit_id'):
        value = params.get(key, '')
        if value and (not value.isascii() or not value.isdecimal() or int(value) > 2147483647):
            raise RapportFilterError('Identifiant de filtre invalide.')
    if params.get('numdos', '').isascii() and params.get('numdos', '').isdecimal():
        if int(params['numdos']) > 2147483647:
            raise RapportFilterError('Numéro de dossier invalide.')
    if search.isascii() and search.isdecimal() and int(search) > 2147483647:
        raise RapportFilterError('Recherche numérique invalide.')

    allowed = allowed_entrepots if allowed_entrepots is not None else allowed_entrepots_for(user_id)
    if not allowed:
        return None

    df = _parse_date(params['date_from']) if params.get('date_from') else None
    dt = _parse_date(params['date_to']) if params.get('date_to') else None
    if max_days is not None and bool(df) != bool(dt):
        raise RapportFilterError('Indiquez les deux dates de la période.')
    if df and dt:
        if dt < df:
            raise RapportFilterError('La date de fin doit être postérieure à la date de début.')
        if max_days is not None and (dt - df).days > max_days:
            raise RapportFilterError(
                f"Période limitée à {max_days} jours à l'écran. "
                "Utilisez l'export Excel pour une période plus longue."
            )

    qs = Cargaison.objects.filter(entrepot_id__in=allowed)

    # Date range without __date (index-friendly)
    tz = timezone.get_current_timezone()
    if df:
        qs = qs.filter(dateheurecargaison__gte=timezone.make_aware(datetime.datetime.combine(df, datetime.time.min), tz))
    if dt:
        qs = qs.filter(dateheurecargaison__lte=timezone.make_aware(datetime.datetime.combine(dt, datetime.time.max), tz))

    # Dropdown filters send ids; anything else is ignored
    for key in ('frontiere_id', 'importateur_id', 'entrepot_id', 'produit_id'):
        value = params.get(key, '')
        if value.isdigit():
            qs = qs.filter(**{key: int(value)})

    # Prefix matches only, so MySQL can use the column indexes
    if params.get('immatriculation'):
        qs = qs.filter(immatriculation__istartswith=params['immatriculation'])
    if params.get('declaration'):
        qs = qs.filter(declaration__istartswith=params['declaration'])
    numd = params.get('numdos', '')
    if numd:
        d_q = Q(numdossier__istartswith=numd) | Q(numreq__istartswith=numd)
        if numd.isdigit():
            d_q |= Q(numdos=int(numd))
        qs = qs.filter(d_q)

    # Global search: identifiers only (names have their own dropdown filters)
    s = params.get('search', '')
    if len(s) >= MIN_SEARCH_CHARS:
        search_q = Q(declaration__istartswith=s) | Q(immatriculation__istartswith=s) | Q(numreq__istartswith=s)
        if s.isdigit():
            search_q |= Q(numdos=int(s))
        qs = qs.filter(search_q)

    # Matches the (entrepot_id, dateheurecargaison, idcargaison) index
    return qs.order_by('-dateheurecargaison', '-idcargaison')


def density_kg_m3(value):
    """Older inspections store g/ml (0.836), newer ones kg/m³ (836): return kg/m³."""
    if value is None:
        return None
    return round(value * 1000, 1) if value < 2 else value
