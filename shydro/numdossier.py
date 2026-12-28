from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from enreg.models import Cargaison, Ville
from shydro.models import DossierSequence


def next_dossier_number(ville_id, cargo_date):
    """Allocate under a city lock; caller must commit the cargo update too."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Dossier allocation requires a transaction")

    current_year = timezone.localdate().year
    year = timezone.localtime(cargo_date).year
    if year not in (current_year, current_year - 1):
        raise ValueError("La date de la cargaison ne permet pas l'attribution d'un dossier.")

    Ville.objects.select_for_update().get(pk=ville_id)
    sequence = DossierSequence.objects.select_for_update().filter(
        ville_id=ville_id, year=year,
    ).first()
    if sequence is None:
        maximum = Cargaison.objects.filter(
            dateheurecargaison__year=year,
            entrepot__ville_id=ville_id,
        ).aggregate(last_code=Max('numdos'))['last_code']
        sequence = DossierSequence.objects.create(
            ville_id=ville_id, year=year, last_number=maximum or 0,
        )
    sequence.last_number += 1
    sequence.save(update_fields=['last_number'])
    return sequence.last_number






