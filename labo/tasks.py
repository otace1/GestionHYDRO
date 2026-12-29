# labo/tasks.py

import os
import io
import importlib
import tempfile
import logging
from uuid import uuid4

from celery import shared_task
from django.db.models import Q
from django.utils import timezone
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.cache import cache
from django.db.models.functions import ExtractMonth, ExtractYear
from openpyxl import Workbook
from pypdf import PdfWriter, PdfReader

from enreg.models import (
    Cargaison, ResultatAnalyse, ImpressionResultat, Produit, Entrepot,
    Entrepot_echantillon, LaboReception, AffectationParametre
)
from enreg.certificate_pdf import render_certificate_pdf_content
from .generated_document_storage import generated_document_storage

logger = logging.getLogger(__name__)


@shared_task(bind=True)
def generate_impression_report_task(self, user_id, filters):
    """Create a bounded impression report outside the request process."""
    from accounts.models import MyUser
    from labo.impression_report import build_impression_report

    def progress(phase, percent):
        self.update_state(state='PROGRESS', meta={'phase': phase, 'percent': percent})

    user = MyUser.objects.filter(pk=user_id).first()
    if user is None or user.role_id not in (1, 5):
        return {'error': 'Accès refusé'}
    try:
        content, extension, total = build_impression_report(user, filters, progress=progress)
    except ValueError as exc:
        return {'error': str(exc)}
    progress('saving', 92)
    now = timezone.now()
    file_name = f'rapport_impressions_{now:%Y%m%d_%H%M%S}.{extension}'
    path = f'reports/impressions/{now:%Y/%m}/{uuid4().hex}.{extension}'
    storage_key = generated_document_storage(default_storage).save(path, ContentFile(content))
    return {'storage_key': storage_key, 'file_name': file_name,
            'format': extension, 'total': total}


@shared_task(bind=True)
def generate_certificates_pdf_task(self, selected_ids, province, sign_gauche_data, sign_droite_data, laboratoire_name, marks_printed=True, user_id=None):
    """
    Celery task to generate one or more certificate PDFs.
    If multiple, they are merged into a single PDF.
    """
    total = len(selected_ids)
    if total == 0:
        return {"error": "No IDs provided"}

    writer = PdfWriter()
    processed_count = 0
    rendered_data = []

    from accounts.models import ListeLaboratoire, UserActivityLog
    laboratoireData = ListeLaboratoire.objects.get(denominationLaboratoire=laboratoire_name)
    allowed_warehouse_ids = None
    if user_id:
        allowed_warehouse_ids = set(Entrepot.objects.filter(
            ville__affectationville__username_id=user_id
        ).values_list('pk', flat=True))
    self.update_state(state='PROGRESS', meta={
        'total': total, 'done': 0, 'percent': 5, 'phase': 'preparing',
    })

    for pk in selected_ids:
        try:
            # Re-fetch objects to ensure fresh data in worker
            cargos = Cargaison.objects.select_related(
                'entrepot_echantillon',
                'entrepot_echantillon__laboreception'
            ).filter(idcargaison=pk)
            if allowed_warehouse_ids is not None:
                cargos = cargos.filter(entrepot_id__in=allowed_warehouse_ids)
            cargaison = cargos.get()
            impressionData = ImpressionResultat.objects.filter(idcargaison_id=pk).first()
            if impressionData is None or bool(impressionData.isPrinted) == marks_printed:
                raise ValueError('Certificat indisponible pour cette impression')
            pdf_content, produit = render_certificate_pdf_content(
                cargaison=cargaison,
                province=province,
                sign_gauche=sign_gauche_data,
                sign_droite=sign_droite_data,
                laboratoire_data=laboratoireData,
                impression_data=impressionData,
                date_impression_document=timezone.localdate(),
            )
            if not pdf_content:
                raise ValueError('PDF vide')
            writer.append(io.BytesIO(pdf_content))
            rendered_data.append({'pk': pk, 'produit': produit})
        except Exception:
            logger.exception('Certificate generation failed for cargo %s', pk)
        finally:
            processed_count += 1
            percent = round(5 + (processed_count / total) * 75, 1)
            self.update_state(state='PROGRESS', meta={
                'total': total, 'done': processed_count, 'percent': percent,
                'phase': 'rendering', 'failed': processed_count - len(rendered_data),
            })

    if len(writer.pages) == 0:
        raise ValueError('Aucun certificat disponible pour cette impression')

    self.update_state(state='PROGRESS', meta={
        'total': total, 'done': processed_count, 'percent': 85, 'phase': 'assembling',
        'failed': total - len(rendered_data),
    })
    output = io.BytesIO()
    writer.write(output)
    output.seek(0)
    self.update_state(state='PROGRESS', meta={
        'total': total, 'done': processed_count, 'percent': 92, 'phase': 'saving',
        'failed': total - len(rendered_data),
    })

    now_dt = timezone.now()
    ts = now_dt.strftime("%Y%m%d%H%M%S")
    file_name = f"certificats_{ts}.pdf"
    rel_path = f"pdf/certificats/{now_dt.strftime('%Y')}/{now_dt.strftime('%m')}/{file_name}"
    
    storage_path = generated_document_storage(default_storage).save(rel_path, ContentFile(output.read()))
    self.update_state(state='PROGRESS', meta={
        'total': total, 'done': processed_count, 'percent': 96, 'phase': 'finalizing',
        'failed': total - len(rendered_data),
    })

    # Finalize printing status only after successful storage save
    if storage_path and marks_printed:
        pks_to_mark = [item['pk'] for item in rendered_data]
        if pks_to_mark:
            ImpressionResultat.objects.filter(
                idcargaison__in=pks_to_mark,
                isPrinted__isnull=True
            ).update(isPrinted=True)
            ImpressionResultat.objects.filter(
                idcargaison__in=pks_to_mark,
                isPrinted=False
            ).update(isPrinted=True)
            ImpressionResultat.objects.filter(
                idcargaison__in=pks_to_mark,
                printDate__isnull=True
            ).update(printDate=now_dt.date())
            
            # Log activity for each if user_id is provided
            if user_id:
                for item in rendered_data:
                    UserActivityLog.objects.create(
                        user_id=user_id,
                        action="Certificat Imprimé",
                        object_id=str(item['pk']),
                        description=f"Certificat pour cargaison {item['pk']} (Produit: {item['produit']}) imprimé via tâche groupée."
                    )
    elif user_id:
        for item in rendered_data:
            UserActivityLog.objects.create(
                user_id=user_id, action='Certificat Réimprimé', object_id=str(item['pk']),
                description=f"Certificat pour cargaison {item['pk']} réimprimé via tâche Celery.",
            )

    if user_id and marks_printed:
        cache.delete(f'labo_impression_kpis_{user_id}')

    return {
        "storage_key": storage_path,
        "file_name": file_name,
        "total": total,
        "done": len(rendered_data),
        "failed": total - len(rendered_data),
        "percent": 100.0,
    }


def _parse_date_range(value: str):
    """
    Expects: 'YYYY-MM-DD - YYYY-MM-DD'
    Returns: (date|None, date|None)
    """
    try:
        if not value:
            return None, None
        value = str(value).strip()
        if " - " not in value:
            return None, None

        a, b = value.split(" - ", 1)

        dtmod = importlib.import_module("datetime")  # ✅ real module, never shadowed
        start = dtmod.datetime.strptime(a.strip(), "%Y-%m-%d").date()
        end = dtmod.datetime.strptime(b.strip(), "%Y-%m-%d").date()

        if end < start:
            start, end = end, start
        return start, end
    except Exception:
        return None, None


def _fmt_date(v):
    """
    Robust formatter immune to 'datetime' name shadowing.
    """
    if v is None:
        return None

    dtmod = importlib.import_module("datetime")  # ✅ real module
    dt_cls = dtmod.datetime
    date_cls = dtmod.date

    if isinstance(v, dt_cls):
        try:
            if timezone.is_aware(v):
                v = timezone.localtime(v)
        except Exception:
            pass
        return v.strftime("%Y-%m-%d %H:%M")

    if isinstance(v, date_cls):
        return v.strftime("%Y-%m-%d")

    return str(v)


def _build_reception_queryset(user_id: int, filters: dict):
    qs = Cargaison.objects.filter(
        entrepot__ville__affectationville__username_id=user_id,
        entrepot_echantillon__laboreception__datereceptionlabo__isnull=False,
    )

    date_type = (filters.get("date_type") or "reception").strip()
    date_range = (filters.get("date_range") or "").strip()
    entrepot = (filters.get("entrepot") or "").strip()
    num_re = (filters.get("num_re") or "").strip()
    immat = (filters.get("immatriculation") or "").strip()
    code_labo = (filters.get("code_labo") or "").strip()
    search_value = (filters.get("search") or "").strip()

    start_date, end_date = _parse_date_range(date_range)
    if start_date and end_date:
        if date_type == "echantillon":
            qs = qs.filter(entrepot_echantillon__dateechantillonage__date__range=(start_date, end_date))
        else:
            qs = qs.filter(entrepot_echantillon__laboreception__datereceptionlabo__date__range=(start_date, end_date))

    if entrepot:
        qs = qs.filter(entrepot__nomentrepot__icontains=entrepot)
    if num_re:
        qs = qs.filter(entrepot_echantillon__numrappechauto__icontains=num_re)
    if immat:
        qs = qs.filter(immatriculation__icontains=immat)
    if code_labo:
        qs = qs.filter(entrepot_echantillon__laboreception__codelabo__icontains=code_labo)

    if search_value:
        qs = qs.filter(
            Q(numdos__icontains=search_value)
            | Q(entrepot_echantillon__numrappechauto__icontains=search_value)
            | Q(entrepot_echantillon__laboreception__codelabo__icontains=search_value)
            | Q(entrepot__nomentrepot__icontains=search_value)
            | Q(importateur__nomimportateur__icontains=search_value)
            | Q(immatriculation__icontains=search_value)
            | Q(produit__nomproduit__icontains=search_value)
        )

    return qs


@shared_task(bind=True)
def export_reception_rapports_to_xlsx(self, user_id: int, filters: dict):
    try:
        try:
            self.update_state(state="PROGRESS", meta={"total": 0, "done": 0, "percent": 0})
        except Exception:
            pass

        qs = _build_reception_queryset(user_id, filters).order_by(
            "-entrepot_echantillon__laboreception__datereceptionlabo"
        )

        values_qs = qs.values(
            "numdos",
            "entrepot_echantillon__numrappechauto",
            "entrepot_echantillon__laboreception__codelabo",
            "entrepot_echantillon__dateechantillonage__date",
            "entrepot_echantillon__laboreception__datereceptionlabo__date",
            "entrepot__nomentrepot",
            "importateur__nomimportateur",
            "immatriculation",
            "produit__nomproduit",
        )

        total = values_qs.count()

        EXCEL_MAX_DATA_ROWS = 1048576 - 1
        if total > EXCEL_MAX_DATA_ROWS:
            raise Exception(
                "Le résultat dépasse la limite d’Excel (1 048 576 lignes). "
                "Affinez vos filtres et réessayez."
            )

        wb = Workbook(write_only=True)
        ws = wb.create_sheet("Rapports")
        ws.append([
            "NUM.DOSS", "NUM.RE", "CODE LABO", "DATE ECHANT.",
            "DATE RECEP.", "ENTREPOT", "FOURNISSEUR",
            "IMMATRICULATION", "PRODUIT"
        ])

        done = 0
        chunk_size = 1000

        for r in values_qs.iterator(chunk_size=chunk_size):
            ws.append([
                r.get("numdos"),
                r.get("entrepot_echantillon__numrappechauto"),
                r.get("entrepot_echantillon__laboreception__codelabo"),
                _fmt_date(r.get("entrepot_echantillon__dateechantillonage__date")),
                _fmt_date(r.get("entrepot_echantillon__laboreception__datereceptionlabo__date")),
                r.get("entrepot__nomentrepot"),
                r.get("importateur__nomimportateur"),
                r.get("immatriculation"),
                r.get("produit__nomproduit"),
            ])

            done += 1
            if done % chunk_size == 0 or done == total:
                try:
                    percent = round((done / max(total, 1)) * 100, 2) if total else 100.0
                    self.update_state(state="PROGRESS", meta={"total": total, "done": done, "percent": percent})
                except Exception:
                    pass

        now_dt = timezone.now()
        ts = now_dt.strftime("%Y%m%d%H%M%S")
        file_name = f"rapport_reception_{ts}.xlsx"
        # Since MediaRootS3BotoStorage has location="media", 
        # saving "xlsx/..." results in "media/xlsx/..." in the bucket.
        # We store the path relative to the storage root.
        rel_path = f"xlsx/{now_dt.strftime('%Y')}/{now_dt.strftime('%m')}/{file_name}"
        
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)

        # Save to default storage (S3/Spaces)
        storage_path = default_storage.save(rel_path, ContentFile(bio.read()))
        # default_storage.url(storage_path) should return a usable URL (possibly already signed)
        file_url = default_storage.url(storage_path)

        # We return the actual path returned by save() to be safe
        storage_key = storage_path

        # Legacy fallback: also save to system temp dir for local serving if needed
        try:
            tmp_fname = f"rapport_reception_{user_id}_{self.request.id}.xlsx"
            tmp_path = os.path.join(tempfile.gettempdir(), tmp_fname)
            bio.seek(0)
            with open(tmp_path, "wb") as f:
                f.write(bio.read())
        except Exception:
            pass

        try:
            self.update_state(state="SUCCESS", meta={
                "total": total, "done": done, "percent": 100.0,
                "storage_key": storage_key, "file_url": file_url, "file_name": file_name
            })
        except Exception:
            pass

        return {
            "storage_key": storage_key,
            "file_url": file_url,
            "file_name": file_name,
            "total": total,
            "done": done,
            "percent": 100.0,
        }

    except Exception as e:
        try:
            self.update_state(state="FAILURE", meta={"total": 0, "done": 0, "percent": 0, "error": str(e)})
        except Exception:
            pass
        raise
