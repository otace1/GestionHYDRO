"""Allocate the annual sampling report number for a warehouse city."""

from datetime import datetime, time

from django.db.models import Max
from django.utils import timezone

from enreg.models import Cargaison, Entrepot_echantillon, Ville


def numRappEch(cargo, ville):
    """Call inside a transaction; the city row serializes number allocation."""
    if not isinstance(cargo, Cargaison):
        cargo = Cargaison.objects.get(pk=cargo)
    city_id = ville.pk if isinstance(ville, Ville) else ville
    Ville.objects.select_for_update().get(pk=city_id)
    year = timezone.localtime(cargo.dateheurecargaison).year
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(datetime(year, 1, 1), time.min), tz)
    end = timezone.make_aware(datetime.combine(datetime(year + 1, 1, 1), time.min), tz)
    last = Entrepot_echantillon.objects.filter(
        idcargaison__dateheurecargaison__gte=start,
        idcargaison__dateheurecargaison__lt=end,
        idcargaison__entrepot__ville_id=city_id,
    ).aggregate(number=Max('numrappechauto'))['number']
    return (last or 0) + 1
