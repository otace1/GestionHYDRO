import os
import io
import datetime

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from labo.generated_document_storage import generated_document_storage

from hydrocarbures.celery import app
from shydro.tables import RapportActivite
from django.db.models import Q, Sum
from django.utils import timezone
from openpyxl import Workbook
from enreg.models import Cargaison
from entrepot.calculs import densite15, vcf


# app = Celery('tasks', broker='redis://127.0.0.1:6379/0', backend='redis://127.0.0.1:6379/1')


@app.task
def add(x, y):
    return x + y


@app.task
def export_report_task(export_format, queryset_data, request=None):
    try:
        # Lazy import to avoid hard dependency at worker startup
        try:
            from django_tables2 import RequestConfig  # type: ignore
            from django_tables2.export.export import TableExport  # type: ignore
        except Exception as imp_err:
            return {'error': f"django-tables2 is required for export_report_task: {imp_err}"}

        # Initialize the table with the queryset data
        table = RapportActivite(queryset_data)

        # If request is provided, configure pagination
        if request:
            RequestConfig(request, paginate={"per_page": 15}).configure(table)

        # Export the table
        exporter = TableExport(export_format, table, exclude_columns=("actions"))
        file_content = exporter.export()

        # Generate a unique file name using datetime
        current_datetime = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        file_name = f"table_{current_datetime}.{export_format}"

        # Save the exported file to the default storage (DigitalOcean Spaces)
        file_path = f"xlsx/{file_name}"
        file_content_file = ContentFile(file_content)
        file_url = default_storage.save(file_path, file_content_file)

        # Get the full URL of the exported file
        full_file_url = default_storage.url(file_path)

        # Return the full URL of the exported file along with the file name
        return {
            'file_url': full_file_url,
            'file_name': file_name,
        }

    except Exception as e:
        return {'error': str(e)}



@app.task(bind=True)
def export_rapport_activites_task(self, params: dict, user_id: int):
    """
    Build the Rapport d'activités Excel asynchronously using server-side filters/order.
    Saves the file to the default storage and returns a public URL and filename.

    IMPORTANT CHANGE:
      - We DO NOT filter by "frontiere" anymore.
      - The UI field "frontiere" is now treated as "entrepot_ville_id" (filters by entrepot__ville_id) for compatibility.
      - The primary param is now "entite" (also treated as entrepot_ville_id).
    """
    import io
    import datetime
    from django.db.models import Q, Sum
    from django.utils import timezone
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from openpyxl import Workbook

    # Rebuild queryset similar to responseRapportActivite
    qs = Cargaison.objects.all().values(
        'idcargaison',
        'numdos',
        'numdossier',
        'numreq',
        'declaration',
        'nom_frontiere',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
        'dateheurecargaison',
        'requisitiondackdate',
        'date_echantillon',
        'date_reception_labo',
        'date_analyse',
        'date_inspection',
        'dateDechargement',
        'volume',
        'gov_total',
        'gsv_total',
        'mta_total',
        'mtv_total',
        'densite_inspection',
        'temperature_inspection',
    )

    # ---------- Helpers ----------
    def g(k):
        v = params.get(k)
        return (v or '').strip() if isinstance(v, str) else (v or '')

    # ---------- Filters ----------
    date_from = g('date_from')
    date_to = g('date_to')

    # ⛔️ DO NOT USE "frontiere" as a direct frontiere filter anymore
    # ✅ Instead, treat "entite" (primary) and optionally "frontiere" (compatibility)
    #    as entrepot_ville_id (ville PK) if entrepot_ville_id is not explicitly provided
    frontiere_value = g('frontiere')  # compatibility: treat as ville id
    entite_value = g('entite')        # primary: treat as ville id

    imp_name = g('importateur')
    imp_id = g('importateur_id')
    ent_name = g('entrepot')
    ent_id = g('entrepot_id')
    ent_ids = params.get('entrepot_ids') or []

    # New: allow filtering by entrepot.ville_id directly
    ent_ville_id = params.get('entrepot_ville_id') or g('frontiere_id')
    ent_ville_ids = params.get('entrepot_ville_ids') or []

    # Fallback precedence for ville selection: explicit param > entite > frontiere (compat)
    if ent_ville_id is None or str(ent_ville_id).strip() == '':
        if entite_value:
            ent_ville_id = entite_value
        elif frontiere_value:
            ent_ville_id = frontiere_value

    prod_name = g('produit')
    prod_id = g('produit_id')
    immat = g('immatriculation')
    decl = g('declaration')
    numd = g('numdos')

    adv = Q()

    if date_from and date_to:
        adv &= Q(dateheurecargaison__date__range=[date_from, date_to])
    elif date_from:
        adv &= Q(dateheurecargaison__date__gte=date_from)
    elif date_to:
        adv &= Q(dateheurecargaison__date__lte=date_to)

    # Scoping by IDs (using indexed foreign keys is efficient)
    try:
        if ent_ville_ids:
            _ids = [int(x) for x in ent_ville_ids if str(x).isdigit()]
            if _ids: adv &= Q(frontiere_id__in=_ids)
        elif ent_ville_id and str(ent_ville_id).isdigit():
            adv &= Q(frontiere_id=int(ent_ville_id))
    except: pass

    if ent_ids:
        try:
            ids = [int(x) for x in ent_ids if str(x).isdigit()]
            if ids: adv &= Q(entrepot_id__in=ids)
        except: pass
    elif ent_id and str(ent_id).isdigit():
        adv &= Q(entrepot_id=int(ent_id))

    if imp_id and str(imp_id).isdigit():
        adv &= Q(importateur_id=int(imp_id))
    elif imp_name:
        adv &= Q(nom_importateur__istartswith=imp_name)

    if ent_name and not ent_ids and not ent_id:
        adv &= Q(nom_entrepot__istartswith=ent_name)

    if prod_id and str(prod_id).isdigit():
        adv &= Q(produit_id=int(prod_id))
    elif prod_name:
        adv &= Q(nom_produit__istartswith=prod_name)

    if immat:
        adv &= Q(immatriculation__istartswith=immat)
    if decl:
        adv &= Q(declaration__istartswith=decl)
    # Safe filter for dossier
    numd = g('numdos')
    if numd:
        s_num = str(numd).strip()
        if s_num:
            d_q = Q(numdossier__icontains=s_num) | Q(numreq__icontains=s_num)
            if s_num.isdigit():
                d_q |= Q(numdos=int(s_num))
            adv &= d_q

    if adv:
        qs = qs.filter(adv)

    # ---------- Global search ----------
    search_value = g('search[value]')
    if search_value:
        # Optimized prefix search using denormalized fields
        qs = qs.filter(
            Q(immatriculation__istartswith=search_value) |
            Q(declaration__istartswith=search_value) |
            Q(numdos__istartswith=search_value) |
            Q(nom_frontiere__istartswith=search_value) |
            Q(nom_importateur__istartswith=search_value) |
            Q(nom_entrepot__istartswith=search_value) |
            Q(nom_produit__istartswith=search_value) |
            Q(numreq__istartswith=search_value)
        )

    # ---------- Ordering ----------
    dt_columns_to_fields = [
        'dateheurecargaison',            # 0
        'nom_frontiere',                 # 1
        'nom_importateur',               # 2
        'nom_entrepot',                 # 3
        'nom_produit',                  # 4
        'volume',                       # 5
        'immatriculation',              # 6
        'declaration',                  # 7
        'numdos',                       # 8
        'requisitiondackdate',          # 9
        'date_echantillon',             # 10
        'date_reception_labo',          # 11
        'date_analyse',                 # 12
        'date_inspection',              # 13
        'dateDechargement',             # 14
        'gov_total',                    # 15
        None,                           # 16 (densite15)
        'inspection__temp',              # 17
        None,                           # 18 (vcf)
        'mta_total',                    # 19
        'mtv_total',                    # 20
        'gsv_total',                    # 21
        None,                           # 22 (actions)
    ]

    order = params.get('order') or []
    order_by = []
    try:
        for o in order:
            col = int(o.get('column'))
            dirv = o.get('dir') or 'asc'
            field = dt_columns_to_fields[col] if 0 <= col < len(dt_columns_to_fields) else None
            if field:
                order_by.append(('-' if dirv == 'desc' else '') + field)
    except Exception:
        order_by = []

    qs = qs.order_by(*order_by) if order_by else qs.order_by('-dateheurecargaison__date')

    # ---------- Workbook ----------
    wb = Workbook(write_only=True)
    ws = wb.create_sheet('Rapport')
    try:
        if len(wb.worksheets) > 1:
            wb.remove(wb.worksheets[0])
    except Exception:
        pass

    headers = [
        'DATE ENTREE','FRONTIERE','FOURNISSEUR','ENTREPOT','PRODUIT','VOL.DECL.',
        'IMMATR.','#.DECLARATION','#.DOSSIER','NUMDOS','DATE REQUISITION','DATE ECHANTILLONNAGE',
        'DATE RECEPTION LABO','DATE D\'ANALYSE','DATE D\'INSPECTION','DATE DE DECHARGEMENT',
        'VOL JAUGE (GOV)','DENSITE @15','TEMPERATURE','VCF','MTA','MTV','GSV'
    ]
    ws.append(headers)

    def _to_float(s):
        try:
            if s is None:
                return None
            if isinstance(s, (int, float)):
                return float(s)
            s = str(s).strip().replace(',', '.')
            return float(s) if s else None
        except Exception:
            return None

    EXCEL_MAX_DATA_ROWS = 1048576 - 1
    total = qs.count()
    if total > EXCEL_MAX_DATA_ROWS:
        raise Exception("Le résultat dépasse la limite d’Excel (1 048 576 lignes). Affinez vos filtres et réessayez.")

    done = 0

    def _fmt_dt(val):
        try:
            if val is None:
                return None
            if isinstance(val, datetime.datetime):
                if timezone.is_aware(val):
                    val = timezone.localtime(val)
                return val.strftime('%d/%m/%Y %H:%M')
            if isinstance(val, datetime.date):
                return val.strftime('%d/%m/%Y')
        except Exception:
            return None
        return str(val)

    # Optimized Loop for large datasets
    # Caching function lookups
    f_densite15 = densite15
    f_vcf = vcf
    
    def r3(v):
        try:
            return round(float(v), 3) if v is not None else None
        except Exception:
            return v

    for row in qs.iterator(chunk_size=2000):
        dens = _to_float(row.get('densite_inspection'))
        temp = _to_float(row.get('temperature_inspection'))
        d15 = None
        vcf_val = None
        
        if dens is not None and temp is not None:
            try:
                # Direct calculation only if values are present
                d15 = f_densite15(temp, dens)
                if d15 is not None:
                    vcf_val = f_vcf(d15, temp)
                    # Rounding optimized
                    d15 = round(float(d15), 5)
                if vcf_val is not None:
                    vcf_val = round(float(vcf_val), 6)
            except Exception:
                d15 = None
                vcf_val = None

        # Dossier fallback logic
        dossier = row.get('numdos') or row.get('numdossier') or row.get('numreq') or ''

        ws.append([
            _fmt_dt(row.get('dateheurecargaison')),
            row.get('nom_frontiere'),
            row.get('nom_importateur'),
            row.get('nom_entrepot'),
            row.get('nom_produit'),
            row.get('volume'),
            row.get('immatriculation'),
            row.get('declaration'),
            dossier,
            row.get('numdos'),
            _fmt_dt(row.get('requisitiondackdate')),
            _fmt_dt(row.get('date_echantillon')),
            _fmt_dt(row.get('date_reception_labo')),
            _fmt_dt(row.get('date_analyse')),
            _fmt_dt(row.get('date_inspection')),
            _fmt_dt(row.get('dateDechargement')),
            row.get('gov_total'),
            d15,
            temp,
            vcf_val,
            r3(row.get('mta_total')),
            r3(row.get('mtv_total')),
            r3(row.get('gsv_total')),
        ])

        done += 1
        # Update progress less frequently to reduce Redis/database I/O
        if done % 2000 == 0 or done == total:
            percent = round((done / max(total, 1)) * 100, 2)
            try:
                self.update_state(state='PROGRESS', meta={'total': total, 'done': done, 'percent': percent})
            except Exception:
                pass

    # ---------- Save to storage ----------
    now_dt = timezone.now()
    now = now_dt.strftime('%Y%m%d%H%M%S')
    file_name = f"rapport_activites_{now}.xlsx"
    file_path = f"xlsx/{now_dt.strftime('%Y')}/{now_dt.strftime('%m')}/{file_name}"

    content = io.BytesIO()
    wb.save(content)
    content.seek(0)
    default_storage.save(file_path, ContentFile(content.read()))
    file_url = default_storage.url(file_path)

    return {'file_url': file_url, 'file_name': file_name, 'expires_in_hours': 24}



# --- Cleanup task: delete exported files older than 24 hours ---
@app.task(bind=True)
def cleanup_old_exports(self):
    """
    Delete files under xlsx/ older than 24 hours using storage's modified_time.
    Works with FileSystemStorage and S3Boto3Storage.
    """
    cutoff = timezone.now() - datetime.timedelta(hours=24)

    storage = generated_document_storage(default_storage)

    def list_recursive(prefix):
        try:
            dirs, files = storage.listdir(prefix)
        except Exception:
            return []
        paths = [f"{prefix.rstrip('/')}/{f}" for f in files]
        for d in dirs:
            sub_prefix = f"{prefix.rstrip('/')}/{d}"
            paths.extend(list_recursive(sub_prefix))
        return paths

    base_prefix = 'xlsx'
    to_check = list_recursive(base_prefix)
    deleted = 0
    checked = 0
    for name in to_check:
        checked += 1
        try:
            mtime = storage.modified_time(name)
            # Some backends return naive datetimes
            if timezone.is_naive(mtime):
                mtime = timezone.make_aware(mtime, timezone.get_current_timezone())
            if mtime < cutoff:
                storage.delete(name)
                deleted += 1
        except Exception:
            # ignore errors per file
            continue

    return {'checked': checked, 'deleted': deleted}




@app.task(bind=True)
def export_kpi_details_to_excel(self, user_id: int, kpi: str, year: int = None):
    """
    Build an Excel file for KPI details (full dataset for the current user).
    Columns: DATE/HEURE, FRONTIÈRE, IMPORTATEUR, ENTREPÔT, PRODUIT, VOLUME, #.DOSSIER and
    one KPI-specific date column label.

    Returns a private storage key, file name, and assignment scope on success.
    """
    from django.core.files import File
    from django.core.files.storage import default_storage
    from openpyxl import Workbook
    from enreg.models import Cargaison, Entrepot
    from accounts.models import AffectationVille
    from django.db.models import Q

    # Base queryset within user scope
    # Note: Removed mandatory year filter to match dashboard real-time counts
    city_ids = AffectationVille.objects.filter(username_id=user_id).values('ville_id')
    scope_entrepot_ids = list(Entrepot.objects.filter(ville_id__in=city_ids)
                              .order_by('identrepot').values_list('identrepot', flat=True))
    filters = Q(entrepot__ville_id__in=city_ids)
    if year:
        filters &= Q(dateheurecargaison__gte=timezone.make_aware(datetime.datetime(year, 1, 1)),
                     dateheurecargaison__lt=timezone.make_aware(datetime.datetime(year + 1, 1, 1)))

    base_qs = Cargaison.objects.filter(filters).values(
        'dateheurecargaison',
        'frontiere__nomville',
        'importateur__nomimportateur',
        'entrepot__nomentrepot',
        'produit__nomproduit',
        'volume',
        'numdos',
        'requisitiondackdate',
        'date_echantillon',
        'date_reception_labo',
        'date_analyse',
        'date_inspection',
        'dateDechargement',
    ).order_by('-dateheurecargaison')

    # Map KPI to filter and label+date field
    kpi = (kpi or '').strip()
    date_label = 'Date'
    date_key = 'dateheurecargaison'

    if kpi == 'attente_echantillonnage':
        qs = base_qs.filter(etat="En attente d'echantillonage")
        date_label = 'Date Réquisition'
        date_key = 'requisitiondackdate'
    elif kpi == 'attente_reception_labo':
        qs = base_qs.filter(etat="Echantillonner")
        date_label = "Date Échantillonnage"
        date_key = 'date_echantillon'
    elif kpi == 'attente_resultats':
        qs = base_qs.filter(etat="Analyse Labo en cours")
        date_label = 'Date Réception Labo'
        date_key = 'date_reception_labo'
    elif kpi == 'attente_inspection':
        qs = base_qs.filter(etatInspection=True)
        date_label = "Date Échantillonnage"
        date_key = 'date_echantillon'
    elif kpi == 'attente_dechargement':
        qs = base_qs.filter(etat="Conforme aux exigences")
        date_label = "Date d'Analyse"
        date_key = 'date_analyse'
    else:
        # total or any other -> no extra filter
        qs = base_qs
        date_label = 'Date Cargaison'
        date_key = 'dateheurecargaison'

    # Build workbook
    wb = Workbook(write_only=True)
    ws = wb.create_sheet('KPI')

    headers = [
        'DATE/HEURE', 'FRONTIÈRE', 'IMPORTATEUR', 'ENTREPÔT', 'PRODUIT', 'VOLUME', '#.DOSSIER', date_label
    ]
    ws.append(headers)

    def _fmt_dt(v):
        if not v:
            return ''
        try:
            if hasattr(v, 'strftime'):
                from django.utils import timezone as _tz
                if isinstance(v, datetime.datetime) and _tz.is_aware(v):
                    v = _tz.localtime(v)
                return v.strftime('%d/%m/%Y %H:%M')
            return str(v)
        except Exception:
            return str(v)

    def _excel_text(value):
        text = str(value or '')
        return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text

    total = qs.count()
    done = 0

    # Use iterator for memory efficiency on large exports
    for row in qs.iterator(chunk_size=2000):
        ws.append([
            _fmt_dt(row.get('dateheurecargaison')),
            _excel_text(row.get('frontiere__nomville')),
            _excel_text(row.get('importateur__nomimportateur')),
            _excel_text(row.get('entrepot__nomentrepot')),
            _excel_text(row.get('produit__nomproduit')),
            row.get('volume') if row.get('volume') is not None else '',
            _excel_text(row.get('numdos')),
            _fmt_dt(row.get(date_key)),
        ])

        done += 1
        if done % 1000 == 0 or done == total:
            try:
                percent = round(done / max(total, 1) * 100, 2)
                self.update_state(state='PROGRESS', meta={'total': total, 'done': done, 'percent': percent})
            except Exception:
                pass

    # Save to storage
    now_dt = timezone.now()
    now = now_dt.strftime('%Y%m%d%H%M%S')
    safe_kpi = (kpi or 'total').replace(' ', '_')
    file_name = f"kpi_{safe_kpi}_{now}.xlsx"
    file_path = f"xlsx/kpi/{now_dt.strftime('%Y')}/{now_dt.strftime('%m')}/{file_name}"

    import io as _io
    content = _io.BytesIO()
    wb.save(content)
    content.seek(0)
    storage_key = default_storage.save(file_path, File(content))
    content.close()

    return {'storage_key': storage_key, 'file_name': file_name,
            'scope_entrepot_ids': scope_entrepot_ids, 'expires_in_hours': 24}





@app.task(bind=True)
def export_rapport_activite_xlsx(self, params: dict, user_id: int):
    """
    Excel export of the Rapport d'activités page.

    Uses the same filters and perimeter as the table (shydro.rapport_activite), so the
    file holds exactly the rows the user sees. Errors are raised so Celery marks the
    task FAILURE and the page shows the failure instead of an empty "Export prêt".
    Returns a storage key consumed by the authenticated download view.
    """
    import tempfile
    import time
    from django.core.files import File
    from django.db.models import OuterRef, Subquery, Max
    from shydro import rapport_activite
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill, Alignment
    from enreg.models import ImpressionResultat
    params = {k: str(params.get(k, '') or '').strip() for k in (*rapport_activite.FILTER_KEYS, 'search')}
    if not rapport_activite.has_any_filter(params):
        raise ValueError('Sélectionnez au moins un filtre avant d’exporter.')
    allowed_entrepots = rapport_activite.allowed_entrepots_for(user_id)
    base_qs = rapport_activite.filter_queryset(
        user_id, params, max_days=None, allowed_entrepots=allowed_entrepots,
    )
    if base_qs is None:
        raise ValueError("Aucun entrepôt n'est affecté à votre compte.")

    total = base_qs.count()
    if total == 0:
        raise ValueError('Aucune cargaison ne correspond aux filtres.')
    if total > 1048574:
        raise ValueError('Export trop volumineux pour un fichier Excel. Réduisez la période.')
    self.update_state(state='PROGRESS', meta={
        'phase': 'preparing', 'total': total, 'done': 0, 'percent': 5,
        'scope_entrepot_ids': allowed_entrepots,
    })

    # Latest certificate print date, as a subquery: a join would repeat cargaisons printed twice
    last_print = (ImpressionResultat.objects.filter(idcargaison=OuterRef('pk'))
                  .values('idcargaison').annotate(d=Max('printDate')).values('d')[:1])
    qs = base_qs.annotate(last_print=Subquery(last_print)).values(
        'dateheurecargaison', 'nom_frontiere', 'nom_importateur', 'nom_entrepot', 'nom_produit',
        'volume', 'immatriculation', 'declaration', 'numdos', 'etat', 'conformite',
        'requisitiondackdate', 'date_echantillon', 'date_reception_labo', 'dateHeureAnalyseLabo',
        'last_print', 'date_inspection', 'dateDechargement',
        'gov_total', 'densite_inspection', 'temperature_inspection', 'mta_total', 'mtv_total', 'gsv_total',
    )

    wb = Workbook(write_only=True)
    ws = wb.create_sheet('Rapport')

    # (header, width, number format)
    columns = [
        ('DATE ENTRÉE', 17, 'dd/mm/yyyy hh:mm'), ('FRONTIÈRE', 16, None), ('FOURNISSEUR', 28, None),
        ('ENTREPÔT', 22, None), ('PRODUIT', 12, None), ('VOL. DÉCL. (m³)', 14, '#,##0.000'),
        ('IMMATRICULATION', 22, None), ('N° DÉCLARATION', 15, None), ('N° DOSSIER', 11, '0'),
        ('STATUT', 22, None), ('DÉCISION LABO', 20, None),
        ('DATE RÉQUISITION', 17, 'dd/mm/yyyy hh:mm'), ('DATE ÉCHANTILLONNAGE', 17, 'dd/mm/yyyy hh:mm'),
        ('DATE RÉCEPTION LABO', 17, 'dd/mm/yyyy hh:mm'), ("DATE D'ANALYSE", 17, 'dd/mm/yyyy hh:mm'),
        ('DATE IMPRESSION CERTIFICAT', 15, 'dd/mm/yyyy'), ("DATE D'INSPECTION", 17, 'dd/mm/yyyy hh:mm'),
        ('DATE DÉCHARGEMENT', 17, 'dd/mm/yyyy hh:mm'),
        ('GOV (m³)', 12, '#,##0.000'), ('DENSITÉ OBS. (kg/m³)', 13, '0.0'), ('TEMPÉRATURE (°C)', 12, '0.0'),
        ('VCF', 9, '0.0000'), ('MTA (t)', 11, '#,##0.000'), ('MTV (t)', 11, '#,##0.000'), ('GSV (m³)', 12, '#,##0.000'),
    ]
    for i, (_h, width, _f) in enumerate(columns, start=1):
        ws.column_dimensions[_col_letter(i)].width = width
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = f"A1:{_col_letter(len(columns))}{total + 1}"

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='0B5E2A')
    header = []
    for h, _w, _f in columns:
        c = WriteOnlyCell(ws, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(wrap_text=True, vertical='center')
        header.append(c)
    ws.append(header)

    formats = [f for _h, _w, f in columns]

    def _local(value):
        # Excel has no time zones: write local, naive datetimes so they sort and filter as dates
        if value is None:
            return None
        if isinstance(value, datetime.datetime):
            return timezone.localtime(value).replace(tzinfo=None) if timezone.is_aware(value) else value
        return value

    def _cell(value, fmt):
        c = WriteOnlyCell(ws, value=value)
        # Cargo references are user supplied. Keep them as text even when they
        # begin with '=' so the exported workbook cannot execute a formula.
        if isinstance(value, str):
            c.data_type = 's'
        if fmt and value is not None:
            c.number_format = fmt
        return c

    sums = {'volume': 0.0, 'gov': 0.0, 'mta': 0.0, 'mtv': 0.0, 'gsv': 0.0}
    done = 0
    last_progress_at = time.monotonic()
    for r in qs.iterator(chunk_size=2000):
        # Volumes only once the cargo has been inspected (gov_total defaults to 0)
        inspected = r['date_inspection'] is not None and (r['gov_total'] or 0) > 0
        gov = r['gov_total'] if inspected else None
        gsv_v = r['gsv_total'] if inspected else None
        mta_v = r['mta_total'] if inspected else None
        mtv_v = r['mtv_total'] if inspected else None
        vcf_v = round(gsv_v / gov, 4) if inspected and gsv_v else None

        sums['volume'] += r['volume'] or 0
        if inspected:
            sums['gov'] += gov or 0
            sums['mta'] += mta_v or 0
            sums['mtv'] += mtv_v or 0
            sums['gsv'] += gsv_v or 0

        values = [
            _local(r['dateheurecargaison']), r['nom_frontiere'], r['nom_importateur'], r['nom_entrepot'],
            r['nom_produit'], r['volume'], r['immatriculation'], r['declaration'], r['numdos'],
            r['etat'], r['conformite'],
            _local(r['requisitiondackdate']), _local(r['date_echantillon']), _local(r['date_reception_labo']),
            _local(r['dateHeureAnalyseLabo']), r['last_print'], _local(r['date_inspection']),
            _local(r['dateDechargement']),
            gov, rapport_activite.density_kg_m3(r['densite_inspection']), r['temperature_inspection'],
            vcf_v, mta_v, mtv_v, gsv_v,
        ]
        ws.append([_cell(v, f) for v, f in zip(values, formats)])

        done += 1
        now = time.monotonic()
        if done == total or (done % 1000 == 0 and now - last_progress_at >= 1.5):
            self.update_state(state='PROGRESS', meta={
                'phase': 'rendering', 'total': total, 'done': done,
                'percent': round(5 + done * 80 / total, 1),
                'scope_entrepot_ids': allowed_entrepots,
            })
            last_progress_at = now

    # Totals row
    bold = Font(bold=True)
    totals = [None] * len(columns)
    totals[0] = f'TOTAL ({done} cargaisons)'
    for idx, key in ((5, 'volume'), (18, 'gov'), (22, 'mta'), (23, 'mtv'), (24, 'gsv')):
        totals[idx] = round(sums[key], 3)
    row = []
    for v, f in zip(totals, formats):
        c = _cell(v, f if isinstance(v, float) else None)
        c.font = bold
        row.append(c)
    ws.append(row)

    # File name says what is inside
    period = '_'.join(p for p in (params.get('date_from'), params.get('date_to')) if p) or 'toutes_dates'
    now_dt = timezone.localtime()
    file_name = f"rapport_activite_{period}_{now_dt.strftime('%Y%m%d%H%M%S')}.xlsx"
    file_path = f"xlsx/rapport_activite/{now_dt.strftime('%Y/%m')}/{file_name}"
    self.update_state(state='PROGRESS', meta={
        'phase': 'saving', 'total': total, 'done': done, 'percent': 92,
        'scope_entrepot_ids': allowed_entrepots,
    })

    # Write to a temporary file rather than holding a second copy of the workbook in memory
    with tempfile.NamedTemporaryFile(suffix='.xlsx') as tmp:
        wb.save(tmp.name)
        tmp.seek(0)
        saved_path = generated_document_storage(default_storage).save(
            file_path, File(tmp, name=file_name)
        )

    return {
        'storage_key': saved_path, 'file_name': file_name, 'rows': done,
        'scope_entrepot_ids': allowed_entrepots,
    }


def _col_letter(index):
    from openpyxl.utils import get_column_letter
    return get_column_letter(index)
