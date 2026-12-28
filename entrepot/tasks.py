import logging
from celery import shared_task
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from enreg.models import Cargaison, Entrepot_echantillon
from accounts.models import MyUser
from accounts.services import log_action
from .dashboard import warehouse_cargo
from .numrappech import numRappEch

logger = logging.getLogger(__name__)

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
