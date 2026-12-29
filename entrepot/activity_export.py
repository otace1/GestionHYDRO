"""Excel generation for the warehouse activity report."""

from datetime import datetime

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill


MAX_EXPORT_ROWS = 1_048_575  # One worksheet row is reserved for the header.

COLUMNS = (
    ('N° ENREGISTREMENT', 'idcargaison', 20),
    ('DATE ENTRÉE', 'dateheurecargaison', 20),
    ('DOSSIER', 'numdos', 16),
    ('IMMATRICULATION', 'immatriculation', 26),
    ('FOURNISSEUR', 'importateur__nomimportateur', 28),
    ('ENTREPÔT', 'entrepot__nomentrepot', 28),
    ('PRODUIT', 'produit__nomproduit', 18),
    ('STATUT', 'etat', 28),
    ('VOLUME DÉCLARÉ (m³)', 'volume', 22),
    ('GSV INSPECTÉ (m³)', 'gsv_total', 22),
    ('DATE ÉCHANTILLONNAGE', 'entrepot_echantillon__dateechantillonage', 24),
    ('DATE INSPECTION', 'inspection__dateinspection', 20),
    ('DATE DÉCHARGEMENT', 'dateDechargement', 22),
)


def _excel_value(value):
    if isinstance(value, datetime):
        return timezone.localtime(value).replace(tzinfo=None) if timezone.is_aware(value) else value
    return value


def append_activity_row(sheet, record):
    row = []
    inspected = record['inspection__dateinspection'] is not None
    for _label, field, _width in COLUMNS:
        value = record[field]
        if field == 'gsv_total' and not inspected:
            value = None
        cell = WriteOnlyCell(sheet, value=_excel_value(value))
        if isinstance(value, str):
            # Preserve user-entered references as text, including leading '='.
            cell.data_type = 's'
        elif isinstance(value, datetime):
            cell.number_format = 'dd/mm/yyyy hh:mm'
        elif field in ('volume', 'gsv_total') and value is not None:
            cell.number_format = '#,##0.000'
        row.append(cell)
    sheet.append(row)


def new_activity_workbook():
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('Cargaisons')
    sheet.freeze_panes = 'A2'
    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='147D83')
    header = []
    for index, (label, _field, width) in enumerate(COLUMNS, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width
        cell = WriteOnlyCell(sheet, value=label)
        cell.font = header_font
        cell.fill = header_fill
        header.append(cell)
    sheet.append(header)
    return workbook, sheet
