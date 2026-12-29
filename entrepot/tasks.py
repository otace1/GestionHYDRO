import logging
import tempfile
from celery import shared_task
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from enreg.models import Cargaison, Entrepot_echantillon
from accounts.models import MyUser
from accounts.services import log_action
from .dashboard import warehouse_cargo
from .numrappech import numRappEch
from .activity_export import COLUMNS, MAX_EXPORT_ROWS, append_activity_row, new_activity_workbook
from .activity_report import WarehouseActivityFilters, assigned_warehouses, report_queryset
from labo.generated_document_storage import generated_document_storage

logger = logging.getLogger(__name__)


@shared_task(bind=True)
def export_warehouse_activity_xlsx(self, params, user_id, scope_ids):
    """Export the same bounded report while rechecking the user's current scope."""
    user = MyUser.objects.get(pk=user_id)
    if user.role_id not in (1, 3, 9):
        raise ValueError('Accès refusé.')
    warehouses = assigned_warehouses(user)
    current_ids = {warehouse.pk for warehouse in warehouses}
    if (not scope_ids or not isinstance(scope_ids, list)
            or any(type(pk) is not int for pk in scope_ids)
            or not set(scope_ids).issubset(current_ids)):
        raise ValueError('Affectation modifiée. Relancez l’export.')
    form = WarehouseActivityFilters(params, warehouses=warehouses)
    if not form.is_valid():
        raise ValueError('Filtres invalides.')
    if form.cleaned_data['warehouse'] and int(form.cleaned_data['warehouse']) not in scope_ids:
        raise ValueError('Entrepôt non autorisé.')

    queryset = report_queryset(scope_ids, form.cleaned_data)
    total = queryset.count()
    if not total:
        raise ValueError('Aucune cargaison à exporter.')
    if total > MAX_EXPORT_ROWS:
        raise ValueError('Export trop volumineux pour Excel. Réduisez la période.')
    self.update_state(state='PROGRESS', meta={'percent': 5, 'done': 0, 'total': total})

    workbook, sheet = new_activity_workbook()
    sheet.auto_filter.ref = f'A1:M{total + 1}'
    rows = queryset.order_by('-dateheurecargaison', '-pk').values(*(field for _, field, _ in COLUMNS))
    done = 0
    for record in rows.iterator(chunk_size=1000):
        if done >= MAX_EXPORT_ROWS:
            raise ValueError('Export trop volumineux pour Excel. Réduisez la période.')
        append_activity_row(sheet, record)
        done += 1
        if done % 2000 == 0:
            self.update_state(state='PROGRESS', meta={
                'percent': min(90, 5 + int(85 * done / total)), 'done': done, 'total': total,
            })

    self.update_state(state='PROGRESS', meta={'percent': 92, 'done': done, 'total': total})
    filename = f"rapport_entrepots_{params['date_from']}_{params['date_to']}_{timezone.now():%Y%m%d%H%M%S}.xlsx"
    storage = generated_document_storage(default_storage)
    with tempfile.NamedTemporaryFile(suffix='.xlsx') as temporary:
        workbook.save(temporary.name)
        temporary.seek(0)
        storage_key = storage.save(f'warehouse_activity/{filename}', File(temporary, name=filename))
    return {'storage_key': storage_key, 'file_name': filename, 'rows': done, 'scope_ids': scope_ids}

@shared_task(bind=True)
def process_sampling_task(self, pk, form_data, user_id):
    """
    Asynchronous task to process sampling and generate a report.
    """
    self.update_state(state='PROGRESS', meta={'progress': 10, 'status': 'Récupération des données...'})
    
    try:
        user = MyUser.objects.get(id=user_id)
        if user.role_id not in (1, 3, 9):
            return {'status': 'error', 'message': 'Accès refusé.'}
        with transaction.atomic():
            c = warehouse_cargo(user).select_related('entrepot__ville', 'importateur', 'produit', 'frontiere').select_for_update().get(pk=pk)
            if c.etat != "En attente d'echantillonage" or Entrepot_echantillon.objects.filter(idcargaison_id=pk).exists():
                return {'status': 'error', 'message': "Cette cargaison n'est plus en attente d'échantillonnage."}
            self.update_state(state='PROGRESS', meta={'progress': 30, 'status': "Enregistrement de l'échantillonnage..."})
            numrappechauto = numRappEch(c, c.entrepot.ville)
            c.rapechctrl = 1
            c.etatInspection = 1
            c.etat = 'Echantillonner'
            c.save(update_fields=['etat', 'rapechctrl', 'etatInspection'])
            e = Entrepot_echantillon.objects.create(
                idcargaison=c, numrappechauto=numrappechauto,
                matricule=form_data['matricule'], methodeutilisee=form_data['methodeutilisee'],
                qte=form_data['qte'], conformite=form_data['conformite'],
                dateechantillonage=timezone.now(),
            )
            log_action(user=user, action='SAMPLING_CREATE',
                       description=f'Échantillonnage créé pour la cargaison {c.pk} (via Celery)', obj=e)

        return {
            'status': 'success',
            'report_url': reverse('rapportechantillonage', kwargs={'pk': pk}),
            'message': 'Échantillonnage enregistré. Le rapport est prêt à être téléchargé.',
        }

    except (Cargaison.DoesNotExist, MyUser.DoesNotExist):
        return {'status': 'error', 'message': 'Cargaison indisponible.'}
    except IntegrityError:
        return {'status': 'error', 'message': 'Cet échantillonnage a déjà été enregistré.'}
    except Exception:
        logger.exception('Sampling task failed for cargo %s', pk)
        return {'status': 'error', 'message': "Le traitement de l'échantillonnage a échoué."}
