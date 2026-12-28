import django_tables2 as tables
from django.utils.translation import gettext_lazy as _
from .models import Cargaison

ACTIONS_TEMPLATE = """
{% load i18n %}
<button type="button" class="btn btn-cargaison-details" data-id="{{ record.pk }}">
    {% trans "Voir détails" %}
</button>
"""

class CargaisonTable(tables.Table):
    dateheurecargaison = tables.DateTimeColumn(format='d M Y, H:i', verbose_name=_('Date'))
    immatriculation = tables.Column(verbose_name=_('Immatriculation'))
    declaration = tables.Column(verbose_name=_('Déclaration'))
    importateur = tables.Column(accessor='nom_importateur', verbose_name=_('Importateur'))
    entrepot = tables.Column(accessor='nom_entrepot', verbose_name=_('Entrepôt'))
    produit = tables.Column(accessor='nom_produit', verbose_name=_('Produit'))
    volume = tables.TemplateColumn(
        '<span class="cargo-cell-volume">{{ record.volume|floatformat:2 }} m³</span>',
        verbose_name=_('Volume'), order_by='volume',
    )
    actions = tables.TemplateColumn(ACTIONS_TEMPLATE, verbose_name=_('Action'), orderable=False)

    class Meta:
        model = Cargaison
        template_name = "cargaison/table_compact.html"
        fields = ('dateheurecargaison', 'immatriculation', 'declaration', 'importateur', 'entrepot', 'produit', 'volume', 'actions')
        sequence = fields
        attrs = {'class': 'table table-hover cargo-list-table'}
        empty_text = _("Aucune cargaison trouvée.")
