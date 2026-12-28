"""Bounded, warehouse-scoped certificate print reports."""

import io
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook

from accounts.models import UserActivityLog
from enreg.models import Entrepot, ImpressionResultat
from labo.utils import render_to_pdf


MAX_REPORT_CERTIFICATES = 5000


def parse_impression_report_filters(raw):
    export_format = raw.get('format', 'pdf')
    if export_format not in ('pdf', 'xlsx'):
        raise ValueError('Format invalide')
    start_raw = raw.get('date_start')
    end_raw = raw.get('date_end')
    if not all(isinstance(value, str) and len(value) == 10 for value in (start_raw, end_raw)):
        raise ValueError('Indiquez une période de début et de fin')
    try:
        start_date = datetime.strptime(start_raw, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_raw, '%Y-%m-%d').date()
    except ValueError as exc:
        raise ValueError('Période invalide') from exc
    if end_date < start_date or (end_date - start_date).days > 366:
        raise ValueError('Période invalide (366 jours maximum)')

    filters = {'date_start': start_raw, 'date_end': end_raw, 'format': export_format}
    for name in ('importateur', 'entrepot'):
        value = raw.get(name) or ''
        if not isinstance(value, str) or (value and (
            not value.isascii() or not value.isdecimal() or len(value) > 10
            or int(value) <= 0 or int(value) > 2147483647
        )):
            raise ValueError('Filtre invalide')
        filters[name] = value
    return filters


def build_impression_report(user, filters, progress=None):
    """Build PDF or XLSX bytes using fresh permissions and a bounded result set."""
    if user.role_id not in (1, 5):
        raise ValueError('Accès refusé')
    filters = parse_impression_report_filters(filters)
    start_date = datetime.strptime(filters['date_start'], '%Y-%m-%d').date()
    end_date = datetime.strptime(filters['date_end'], '%Y-%m-%d').date()
    if progress:
        progress('filtering', 15)

    allowed = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)
    base = ImpressionResultat.objects.filter(
        idcargaison__entrepot_id__in=allowed, isPrinted=True,
    )
    if filters['importateur']:
        base = base.filter(idcargaison__importateur_id=filters['importateur'])
    if filters['entrepot']:
        base = base.filter(idcargaison__entrepot_id=filters['entrepot'])

    log_filter = Q(action__startswith='Certificat Imprimé') & Q(
        timestamp__gte=timezone.make_aware(datetime.combine(start_date, time.min)),
        timestamp__lt=timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min)),
    )
    printed_cids = UserActivityLog.objects.filter(log_filter).values('object_id')
    date_ids = set(base.filter(printDate__range=(start_date, end_date))
                   .values_list('pk', flat=True)[:MAX_REPORT_CERTIFICATES + 1])
    if len(date_ids) > MAX_REPORT_CERTIFICATES:
        raise ValueError('Rapport trop volumineux. Réduisez la période ou les filtres.')
    log_ids = set(base.filter(idcargaison_id__in=printed_cids)
                  .values_list('pk', flat=True)[:MAX_REPORT_CERTIFICATES + 1])
    impression_ids = date_ids | log_ids
    if len(impression_ids) > MAX_REPORT_CERTIFICATES:
        raise ValueError('Rapport trop volumineux. Réduisez la période ou les filtres.')

    impressions = list(ImpressionResultat.objects.filter(pk__in=impression_ids)
                       .select_related('idcargaison')
                       .only(
                           'idcargaison_id', 'printDate',
                           'idcargaison__num_certificat_qualite', 'idcargaison__code_labo',
                           'idcargaison__nom_produit', 'idcargaison__nom_importateur',
                           'idcargaison__nom_entrepot',
                       ).order_by('-printDate', '-idImpression'))
    if progress:
        progress('loading', 45)

    cargo_ids = [str(item.idcargaison_id) for item in impressions]
    logs_by_cargo = defaultdict(list)
    logs = UserActivityLog.objects.filter(
        action__startswith='Certificat Imprimé', object_id__in=cargo_ids,
    ).select_related('user').only(
        'object_id', 'timestamp', 'user__first_name', 'user__last_name',
    ).order_by('timestamp')
    for log in logs:
        logs_by_cargo[log.object_id].append(log)

    data = []
    for impression in impressions:
        cargo = impression.idcargaison
        cargo_logs = logs_by_cargo.get(str(impression.idcargaison_id), [])
        period_logs = [log for log in cargo_logs if start_date <= log.timestamp.date() <= end_date]
        last_log = (period_logs or cargo_logs)[-1] if cargo_logs else None
        print_time = last_log.timestamp if last_log else (
            datetime.combine(impression.printDate, time.min) if impression.printDate else None
        )
        data.append({
            'reference': cargo.num_certificat_qualite or cargo.code_labo,
            'code_labo': cargo.code_labo,
            'type': cargo.nom_produit,
            'beneficiary': cargo.nom_importateur,
            'fournisseur': cargo.nom_importateur,
            'entrepot': cargo.nom_entrepot,
            'print_time': print_time,
            'printed_by': last_log.user.get_full_name() if last_log and last_log.user else 'N/A',
            'status': 'Réimprimé' if len(cargo_logs) > 1 else 'Imprimé',
            'num_prints': len(cargo_logs) or 1,
        })
    if progress:
        progress('rendering', 75)

    if filters['format'] == 'xlsx':
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Certificats Imprimés'
        sheet.append(['Référence', 'Code Labo', 'Type', 'Bénéficiaire', 'Fournisseur',
                      'Entrepôt', 'Date/Heure Impression', 'Imprimé par', 'Statut', 'Nbr Impressions'])
        for row in data:
            sheet.append([
                row['reference'], row['code_labo'], row['type'], row['beneficiary'],
                row['fournisseur'], row['entrepot'],
                row['print_time'].strftime('%Y-%m-%d %H:%M') if row['print_time'] else '—',
                row['printed_by'], row['status'], row['num_prints'],
            ])
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue(), 'xlsx', len(data)

    response = render_to_pdf('report/impression_report.html', {
        'data': data,
        'date_start': filters['date_start'],
        'date_end': filters['date_end'],
        'generated_at': timezone.now(),
        'user': user,
    })
    if response is None or response.status_code != 200:
        raise RuntimeError('Le document PDF n’a pas pu être généré')
    return response.content, 'pdf', len(data)
