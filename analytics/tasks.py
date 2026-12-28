from celery import shared_task
from enreg.models import Cargaison
from analytics.models import FactCargaison
from django.db import transaction

@shared_task
def sync_cargaison_to_warehouse():
    """
    ETL task to synchronize data from production (MySQL) to Warehouse (PostgreSQL).
    It fetches data from the default database, transforms it into a normalized format,
    and updates the FactCargaison table in the warehouse database.
    """
    # Using 'using' to be explicit about source/destination
    # although WarehouseRouter handles it for FactCargaison
    production_data = Cargaison.objects.using('default').all()
    
    for item in production_data:
        # Transformation logic
        importateur_name = item.importateur.nom if item.importateur else "N/A"
        produit_name = item.produit.nom if item.produit else "N/A"
        entrepot_name = item.entrepot.nom if item.entrepot else "N/A"
        
        # Upsert into warehouse
        FactCargaison.objects.update_or_create(
            source_id=item.id,
            defaults={
                'numero_dossier': item.numdossier,
                'importateur': importateur_name,
                'produit': produit_name,
                'entrepot': entrepot_name,
                'volume_declare': item.quantitedeclaree,
                'date_cargaison': item.dateheurecargaison,
            }
        )
    
    return f"Synced {production_data.count()} records to Data Warehouse."
