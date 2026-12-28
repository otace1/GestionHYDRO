from django.db import models


class DossierSequence(models.Model):
    ville = models.ForeignKey('enreg.Ville', on_delete=models.PROTECT)
    year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['ville', 'year'], name='unique_dossier_city_year'),
        ]
