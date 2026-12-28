from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Q, Count
from django.http import HttpResponseForbidden
import logging

from enreg.models import Cargaison
from .utils import can_view_dashboard, get_current_year, get_current_year_range_filter, get_date_filters
import json


from django.views.decorators.http import require_POST


@login_required(login_url='login')
@require_POST
def kpiStatusCounts(request):
    """
    KPI counters for dashboard cards based on Cargaison statuses.
    Returns JSON: { data: { ... } }
    Cached for performance.
    """
    if not can_view_dashboard(request.user):
        return HttpResponseForbidden()
    try:
        year_filter, active_filters = get_date_filters(request, strict=True)
    except ValueError:
        return JsonResponse({'error': 'Invalid date range'}, status=400)
    cache_key = f"ads:kpi_status_counts_v3_{json.dumps(active_filters, sort_keys=True)}"
    data = cache.get(cache_key)

    if data is not None:
        return JsonResponse({'data': data})

    try:
        # Filter by extracted filters for dashboard cards
        base = Cargaison.objects.filter(year_filter)

        data = base.aggregate(
            attente_requisition=Count('idcargaison', filter=Q(etat="En attente requisition")),
            attente_echantillonage=Count('idcargaison', filter=Q(etat="En attente d'echantillonage")),
            analyse_labo_cours=Count('idcargaison', filter=Q(etat="Analyse Labo en cours")),
            inspection_en_attente=Count('idcargaison', filter=Q(etatInspection=True)),
            echantillonner=Count('idcargaison', filter=Q(etat="Echantillonner")),
            conforme_exigences=Count('idcargaison', filter=Q(etat="Conforme aux exigences")),
        )
        # Cache for 5 minutes
        cache.set(cache_key, data, 5 * 60)
        return JsonResponse({'data': data})
    except Exception:
        logging.getLogger(__name__).exception('Failed to load KPI status counts')
        return JsonResponse({'error': 'Failed to load KPI status counts'}, status=500)
