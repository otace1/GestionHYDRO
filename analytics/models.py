from django.db import models

class FactCargaison(models.Model):
    """
    Example of a normalized/denormalized fact table for the data warehouse.
    Synchronized from the production 'Cargaison' and related models.
    """
    source_id = models.IntegerField(unique=True)
    numero_dossier = models.CharField(max_length=100)
    importateur = models.CharField(max_length=255)
    produit = models.CharField(max_length=255)
    entrepot = models.CharField(max_length=255)
    volume_declare = models.DecimalField(max_digits=20, decimal_places=2, null=True)
    date_cargaison = models.DateTimeField(null=True)
    
    # Timestamps for DW tracking
    dw_created_at = models.DateTimeField(auto_now_add=True)
    dw_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = True
        db_table = 'fact_cargaison'
