import base64
import datetime
import io
import math
import uuid
from urllib.parse import urlencode
from datetime import date
from re import template

from django.contrib.auth.decorators import login_required
# Sending email
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.paginator import PageNotAnInteger, EmptyPage, Paginator
from django.db.models import Q, Sum, Case, When, FloatField, F, Value, CharField
from django.http import FileResponse, HttpResponse, HttpResponseBadRequest
from django.http import JsonResponse
from django.core.files.storage import default_storage
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.db import transaction
import json
from django_tables2 import RequestConfig
from django_tables2.paginators import LazyPaginator
from openpyxl import Workbook

from accounts.models import *
from accounts.services import log_action
from enreg.certificate_verification import (
    build_certificate_qr_data_uri,
    ensure_certificate_verification_token,
    get_certificate_verification_url,
)
from enreg.certificate_pdf import render_certificate_pdf_response
from labo.utils import render_to_pdf
from shydro.numact import num_cert_inspection
from .calculs import *
from .forms import *
from .numrappech import numRappEch
from .tables import *
from .tasks import process_sampling_task
from django.views.decorators.http import require_POST
from django.views.decorators.http import require_GET
from django.views.decorators.cache import never_cache
from django.utils import timezone
from celery.result import AsyncResult
from .dashboard import TAB_FILTERS, dashboard_stats, parse_cargo_id, parse_search, search_cargo, warehouse_cargo
from .activity_report import WarehouseActivityFilters, assigned_warehouses, report_queryset, report_summary
from .tasks import export_warehouse_activity_xlsx
from labo.generated_document_storage import generated_document_storage


def get_assigned_cargo(request, pk, *, lock=False, related=()):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    queryset = warehouse_cargo(request.user)
    if related:
        queryset = queryset.select_related(*related)
    if lock:
        queryset = queryset.select_for_update()
    return get_object_or_404(queryset, pk=pk)


def mark_certificate_as_printed(idcargaison):
    """
    Mark a certificate as printed without losing the original print date.
    """
    today = timezone.now().date()
    impression, created = ImpressionResultat.objects.get_or_create(
        idcargaison_id=idcargaison,
        defaults={
            'isPrinted': True,
            'printDate': today,
        }
    )

    updates = {}
    if impression.isPrinted is not True:
        updates['isPrinted'] = True
    if impression.printDate is None:
        updates['printDate'] = today

    if updates:
        ImpressionResultat.objects.filter(pk=impression.pk).update(**updates)

    return not created and impression.isPrinted is True


def get_entrepot_stats(user, q=None, f=None):
    counts = dashboard_stats(user, q or '', f or '')
    counts['sampled'] = counts['completed']
    return counts


@login_required(login_url='login')
@require_GET
def warehouse_activity_report(request):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied

    warehouses = assigned_warehouses(request.user)
    today = timezone.localdate()
    data = request.GET.copy()
    if not data.get('date_from') and 'date_from' not in data:
        data['date_from'] = (today - datetime.timedelta(days=29)).isoformat()
    if not data.get('date_to') and 'date_to' not in data:
        data['date_to'] = today.isoformat()
    form = WarehouseActivityFilters(data, warehouses=warehouses)
    summary = None
    page = None
    if form.is_valid() and warehouses:
        queryset = report_queryset([warehouse.pk for warehouse in warehouses], form.cleaned_data)
        summary = report_summary(queryset)
        inspection_city_ids = set(AffectationVille.objects.filter(
            username_id=request.user.pk,
        ).values_list('ville_id', flat=True))
        rows = queryset.order_by('-dateheurecargaison', '-pk').values(
            'idcargaison', 'dateheurecargaison', 'numdos', 'numdossier',
            'immatriculation', 'importateur__nomimportateur', 'entrepot__nomentrepot',
            'entrepot__ville_id', 'produit__nomproduit', 'etat', 'volume',
            'gsv_total', 'entrepot_echantillon__dateechantillonage',
            'inspection__dateinspection', 'inspection__dens', 'inspection__temp',
            'dateDechargement',
        )
        page = Paginator(rows, 25).get_page(request.GET.get('page'))
        page.object_list = list(page.object_list)
        for row in page.object_list:
            row['has_sampling_report'] = row['entrepot_echantillon__dateechantillonage'] is not None
            row['has_inspection_report'] = (
                row['inspection__dateinspection'] is not None
                and row['inspection__dens'] is not None
                and row['inspection__temp'] is not None
                and row['entrepot__ville_id'] in inspection_city_ids
            )

    return render(request, 'warehouse_activity_report.html', {
        'form': form,
        'warehouses': warehouses,
        'summary': summary,
        'page': page,
        'filter_query': urlencode({key: value for key, value in data.items() if key != 'page'}),
    })


@login_required(login_url='login')
@require_POST
def start_warehouse_activity_export(request):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    if request.content_type not in ('application/x-www-form-urlencoded', 'multipart/form-data'):
        return JsonResponse({'error': 'Requête invalide.'}, status=400)
    content_length = request.META.get('CONTENT_LENGTH', '')
    if str(content_length).isdecimal() and int(content_length) > 4096:
        return JsonResponse({'error': 'Requête trop volumineuse.'}, status=400)
    if len(request.body) > 4096:
        return JsonResponse({'error': 'Requête trop volumineuse.'}, status=400)
    warehouses = assigned_warehouses(request.user)
    if not warehouses:
        return JsonResponse({'error': 'Aucun entrepôt affecté.'}, status=400)
    form = WarehouseActivityFilters(request.POST, warehouses=warehouses)
    if not form.is_valid():
        return JsonResponse({'error': 'Corrigez les filtres avant l’export.'}, status=400)
    cleaned = form.cleaned_data
    params = {
        'date_from': cleaned['date_from'].isoformat(),
        'date_to': cleaned['date_to'].isoformat(),
        'warehouse': cleaned['warehouse'],
    }
    scope_ids = [int(cleaned['warehouse'])] if cleaned['warehouse'] else [warehouse.pk for warehouse in warehouses]
    throttle_key = f'warehouse:activity-export:queue:{request.user.pk}'
    if not cache.add(throttle_key, True, 30):
        return JsonResponse({'error': 'Un export vient d’être demandé. Réessayez dans quelques instants.'}, status=429)
    try:
        task = export_warehouse_activity_xlsx.delay(params, request.user.pk, scope_ids)
    except Exception:
        cache.delete(throttle_key)
        return JsonResponse({'error': 'Impossible de démarrer l’export.'}, status=503)
    tasks = request.session.get('warehouse_activity_exports', {})
    tasks[str(task.id)] = scope_ids
    request.session['warehouse_activity_exports'] = dict(list(tasks.items())[-5:])
    return JsonResponse({'task_id': task.id})


def _owned_warehouse_export(request, task_id):
    if request.user.role_id not in (1, 3, 9):
        return None
    scope_ids = request.session.get('warehouse_activity_exports', {}).get(str(task_id))
    if not isinstance(scope_ids, list) or not scope_ids:
        return None
    current_ids = {warehouse.pk for warehouse in assigned_warehouses(request.user)}
    return scope_ids if set(scope_ids).issubset(current_ids) else None


@login_required(login_url='login')
@never_cache
@require_GET
def warehouse_activity_export_status(request, task_id):
    scope_ids = _owned_warehouse_export(request, task_id)
    if not scope_ids:
        return JsonResponse({'error': 'Export introuvable.'}, status=404)
    task = AsyncResult(str(task_id))
    state = task.state or 'PENDING'
    if state == 'SUCCESS':
        result = task.result if isinstance(task.result, dict) else {}
        if result.get('scope_ids') != scope_ids or not result.get('storage_key'):
            return JsonResponse({'error': 'Export indisponible.'}, status=404)
        return JsonResponse({
            'state': 'SUCCESS', 'progress': 100, 'rows': result.get('rows', 0),
            'download_url': reverse('warehouse_activity_export_download', kwargs={'task_id': task_id}),
        })
    if state in ('FAILURE', 'REVOKED'):
        return JsonResponse({'state': 'FAILURE', 'error': 'Échec de génération. Réduisez la période ou réessayez.'})
    meta = task.info if state == 'PROGRESS' and isinstance(task.info, dict) else {}
    percent = meta.get('percent', 0)
    return JsonResponse({
        'state': state, 'progress': max(0, min(99, percent)) if isinstance(percent, (int, float)) else 0,
        'done': meta.get('done', 0), 'total': meta.get('total', 0),
    })


@login_required(login_url='login')
@never_cache
@require_GET
def warehouse_activity_export_download(request, task_id):
    scope_ids = _owned_warehouse_export(request, task_id)
    if not scope_ids:
        return HttpResponse('Fichier introuvable.', status=404)
    task = AsyncResult(str(task_id))
    if task.state != 'SUCCESS':
        return HttpResponse('Export non disponible.', status=404)
    result = task.result if isinstance(task.result, dict) else {}
    if result.get('scope_ids') != scope_ids or not result.get('storage_key'):
        return HttpResponse('Fichier introuvable.', status=404)
    try:
        storage = generated_document_storage(default_storage)
        return FileResponse(
            storage.open(result['storage_key'], 'rb'),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            filename=result.get('file_name', 'rapport_entrepots.xlsx'),
        )
    except Exception:
        return HttpResponse('Fichier introuvable.', status=404)


# Gestion des echantillonages
class GestionEchantillonage():
    # Methode permettant l'affichage du tableau d'echantillonage
    @login_required(login_url='login')
    @require_GET
    def tableauechantillonnage(request):
        user = request.user
        if user.role_id not in (1, 3, 9):
            return redirect('logout')

        try:
            q, f = parse_search(request.GET)
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))

        tab = request.GET.get('tab', 'pending')
        if tab not in TAB_FILTERS:
            tab = 'pending'
        base = search_cargo(warehouse_cargo(user), q, f)
        queryset = base.filter(TAB_FILTERS[tab])
        if tab == 'to_inspect':
            queryset = queryset.annotate(status=Case(
                When(entrepot__ville__nomville='KALEMIE', then=Value('Appurement')),
                When(entrepot__ville__isnull=True, then=Value('No Ville')),
                default=Value('Pending'), output_field=CharField(),
            ))
        order = '-impressionresultat__printDate' if tab == 'to_unload' else '-date_inspection' if tab == 'inspected' else '-dateheurecargaison'
        queryset = queryset.order_by(order, '-pk')
        table_class, prefix = {
            'pending': (EchantillonTable, '1_'),
            'to_inspect': (EnAttenteInspection, '4_'),
            'inspected': (CargaisonInspecteeTable, '6_'),
            'to_unload': (CargaisonDechargement, '5_'),
            'completed': (RapportEchantillonage, '3_'),
        }[tab]
        table = table_class(queryset, prefix=prefix)
        RequestConfig(request, paginate={'per_page': 10}).configure(table)

        request.session['url'] = request.get_full_path()
        return render(request, 'entrepot.html', {
            'active_tab': tab,
            'active_table': table,
            'search_q': q,
            'search_f': f,
            'stats': get_entrepot_stats(user, q=q, f=f),
            'form': Echantilloner(),
            'form_inspection': Special_inspection_form(),
            'form_dechargement': MeterAfter(),
        })

    # Fonction d'affichage des resultats des compteurs
    @login_required(login_url='login')
    @require_GET
    def c1(request):
        user = request.user
        id = user.id
        request.session['url'] = request.get_full_path()
        role = user.role_id
        form = Echantilloner(request.POST or None)

        if role == 1 or role == 3 or role == 9:
            try:
                q, f = parse_search(request.GET)
            except ValueError as exc:
                return HttpResponseBadRequest(str(exc))
            
            stats = get_entrepot_stats(user, q=q, f=f)
            
            qs = warehouse_cargo(user).filter(
                Q(etat="En attente d'echantillonage") | Q(tampon='0') | Q(etat='En attente requisition'))
            qs = search_cargo(qs, q, f).order_by('-dateheurecargaison', '-pk')
                
            table = EchantillonTable(qs, prefix="1_")
            RequestConfig(request, paginate={"per_page": 10}).configure(table)

            return render(request, 'entrepot.html', {
                'cargaison': table,
                'active_table': table,
                'active_tab': 'pending',
                'search_q': q,
                'search_f': f,
                'stats': stats,
                'form': form,
                'form_inspection': Special_inspection_form(),
                'form_dechargement': MeterAfter(),
            })
        else:
            return redirect('logout')

    @login_required(login_url='login')
    @require_GET
    def c2(request):
        user = request.user
        id = user.id
        today = timezone.localdate()
        role = user.role_id
        form = Echantilloner(request.POST or None)

        request.session['url'] = request.get_full_path()
        if role == 1 or role == 3 or role == 9:
            try:
                q, f = parse_search(request.GET)
            except ValueError as exc:
                return HttpResponseBadRequest(str(exc))
            
            stats = get_entrepot_stats(user, q=q, f=f)
            
            start = timezone.make_aware(datetime.datetime.combine(today, datetime.time.min), timezone.get_current_timezone())
            end = timezone.make_aware(datetime.datetime.combine(today + datetime.timedelta(days=1), datetime.time.min), timezone.get_current_timezone())
            qs = warehouse_cargo(user).filter(
                Q(etat='En attente requisition') | Q(tampon='0'),
                dateheurecargaison__gte=start, dateheurecargaison__lt=end)
            qs = search_cargo(qs, q, f).order_by('-dateheurecargaison', '-pk')
                
            table = EchantillonTable(qs)

            RequestConfig(request, paginate={"per_page": 10}).configure(table)

            return render(request, 'entrepot.html', {
                'cargaison': table,
                'active_table': table,
                'active_tab': 'pending',
                'search_q': q,
                'search_f': f,
                'stats': stats,
                'form': form,
                'form_inspection': Special_inspection_form(),
                'form_dechargement': MeterAfter(),
            })
        else:
            return redirect('logout')

    # Compatibility routes for older warehouse links.
    @login_required(login_url='login')
    @require_POST
    def echantilloner(request):
        return echantillonage(request)

    @login_required(login_url='login')
    @require_GET
    def rechercheqrcode(request):
        if request.user.role_id not in (1, 3, 9):
            raise PermissionDenied
        try:
            q, f = parse_search(request.GET)
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))
        return redirect(f"{reverse('entrepot')}?{urlencode({'tab': 'pending', 'q': q, 'f': f})}")

    @login_required(login_url='login')
    @require_GET
    def rechercherre(request):
        if request.user.role_id not in (1, 3, 9):
            raise PermissionDenied
        try:
            q, f = parse_search(request.GET)
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))
        return redirect(f"{reverse('entrepot')}?{urlencode({'tab': 'completed', 'q': q, 'f': f})}")


# Class de gestion de dechargement
class GestionDechargement():
    # Methode d'affichage du tableau de dechargement
    @login_required(login_url='login')
    def tableaudechargement(request):
        # Getting Logged in user detail for filtering
        user = request.user
        role = user.role_id
        form = MeterAfter()
        template = 'entrepot_dechargement.html'

        if role == 3 or role == 1:
            context = {'form': form}
            return render(request, template, context)
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def tableauDechargementResponse(request):
        # Getting Logged in user detail for filtering
        user = request.user
        id = user.id
        role = user.role_id

        if role == 3 or role == 1:
            q = request.GET.get('q')
            f = request.GET.get('f')
            qs = Cargaison.objects.filter(
                etat='Conforme aux exigences',
                impressionresultat__isConforme=1,
                entrepot__affectationentrepot__username_id=id,
            )

            if q:
                qs = qs.filter(qrcode__icontains=q)
            
            if f:
                qs = qs.filter(Q(immatriculation=f) | Q(numdossier=f) | Q(declaration=f))

            qs = qs.values(
                'idcargaison',
                'dateheurecargaison__date',
                'importateur__nomimportateur',
                'immatriculation',
                'numdos',
                'produit__nomproduit',
            ).order_by(
                '-impressionresultat__printDate'
            )

            # Number of items to show per page
            items_per_page = 10

            # Initialize the Paginator with the QuerySet and the number of items per page
            paginator = Paginator(qs, items_per_page)

            # Get the current page number from the request's GET parameters
            draw = int(request.GET.get('draw', 1))  # Get the draw value for proper AJAX handling
            start = int(request.GET.get('start', 0))  # Get the starting index for pagination
            length = int(request.GET.get('length', items_per_page))  # Get the number of items per page

            # Calculate the current page number based on start and length
            current_page = (start // length) + 1

            try:
                # Get the current page from the Paginator
                page = paginator.page(current_page)
            except PageNotAnInteger:
                # If page is not an integer, deliver the first page.
                page = paginator.page(1)
            except EmptyPage:
                # If page is out of range (e.g. 9999), return an empty JSON response.
                return JsonResponse({'data': [], 'draw': draw, 'recordsTotal': 0, 'recordsFiltered': 0})

            # Convert the page object to a list of dictionaries
            data = list(page)

            # Return JSON response with the data
            return JsonResponse({
                'data': data,
                'draw': draw,
                'recordsTotal': paginator.count,
                'recordsFiltered': paginator.count,
            })

        else:
            return redirect('logout')


@login_required(login_url='login')
def impressionRe(request, pk):
    # Generer le rapport d'echantillonage
    c = get_assigned_cargo(request, pk, related=('entrepot__ville', 'importateur', 'produit', 'voie'))
    template = 'rapportechantillonage.html'
    e = get_object_or_404(Entrepot_echantillon, idcargaison=pk)
    entrepot = c.entrepot
    dateechantillonage = e.dateechantillonage
    dateech = dateechantillonage
    methodeutilisee = e.methodeutilisee
    matricule = e.matricule
    numdos = c.numdos
    importateur = c.importateur
    adresseimportateur = importateur.adresseimportateur
    produit = c.produit
    volume = c.volume
    provenance = c.provenance.name
    voie = c.voie.nomvoie
    immatriculation = c.immatriculation
    qtelabo = e.qte
    numrappechauto = e.numrappechauto

    data = {
        'dateechantillonage': dateechantillonage,
        'dateech': dateech,
        'entrepot': entrepot,
        'numdos': numdos,
        'methodeutilisee': methodeutilisee,
        'importateur': importateur,
        'adresseimportateur': adresseimportateur,
        'produit': produit,
        'volume': volume,
        'provenance': provenance,
        'voie': voie,
        'immatriculation': immatriculation,
        'matricule': matricule,
        'qtelabo': qtelabo,
        'numrappechauto': numrappechauto,
        'conformite': e.conformite,
    }

    # Render PDF Files
    pdf = render_to_pdf(template, data)
    if pdf is None:
        return HttpResponse('Rapport indisponible.', status=503)
    pdf['Content-Disposition'] = f'attachment; filename="rapport-echantillonnage-{pk}.pdf"'
    return pdf


@login_required(login_url='login')
def impressionRapport(request, pk):
    cargaison = get_assigned_cargo(request, pk, related=('entrepot__ville', 'importateur', 'produit', 'voie'))
    ville = cargaison.entrepot.ville_id
    if not AffectationVille.objects.filter(username=request.user, ville_id=ville).exists():
        raise PermissionDenied
    province = cargaison.entrepot.ville.province.upper()

    template = 'rapport.html'
    #
    # pk = request.session['id']

    inspection = get_object_or_404(Inspection, idcargaison=pk)
    if inspection.dens is None or inspection.temp is None:
        return HttpResponse('Mesures d’inspection incomplètes.', status=409)

    if cargaison.numCertInspection == None:
        numCertInspection = num_cert_inspection(ville)
        cargaison.numCertInspection = numCertInspection
        cargaison.save(update_fields=['numCertInspection'])
    else:
        numCertInspection = cargaison.numCertInspection

    if inspection.meterbefore is None:
        inspection.meterbefore = 0
    if inspection.meterafter is None:
        inspection.meterafter = 0
    seal = InspectionSeal.objects.filter(idcargaison=pk).select_related('sealstate')

    compartiment = Compartiment.objects.filter(
        idinspection=inspection.idinspection).select_related('sealstate')
    totals = compartiment.aggregate(gov=Sum('gov'), gsv=Sum('gsv'), mta=Sum('mta'), mtv=Sum('mtv'))
    govTotal = f"{totals['gov'] or 0:.3f}"
    gsvTotal = f"{totals['gsv'] or 0:.3f}"
    mtaTotal = f"{totals['mta'] or 0:.3f}"
    mtvTotal = f"{totals['mtv'] or 0:.3f}"

    def percentage(difference, base):
        divisor = float(base or 0)
        return round(difference * 100 / divisor, 3) if divisor else 0.0

    densite = densite15(inspection.temp, inspection.dens)  # densite 15c
    govMeter = round((inspection.meterafter - inspection.meterbefore) / 1000, 3)  # govmeter
    vcfMeter = vcf(densite, inspection.temp)  # vcfMeter
    gsvMeter = gsv(vcfMeter, govMeter)  # gsvMeter
    mtaMeter = mta(gsvMeter, densite)  # mta Meter

    govLt = float(cargaison.volume)  # gov LT
    vcfLt = vcf(densite, inspection.temp)  # VCF LT
    gsvLt = (cargaison.volume15)  # GSV LT
    if gsvLt is None:
        gsvLt = 0
    # gsvLt = gsv(vcfLt, govLt)  # GSV LT
    mtvLt = (cargaison.tonnagevide)  # MTV LT
    if mtvLt is None:
        mtvLt = 0
    # mtvLt = mtv(gsvLt, densite)  # MTV LT
    mtaLt = (cargaison.tonnageair)  # MTA LT
    if mtaLt is None:
        mtaLt = 0
    # mtaLt = mta(gsvLt, densite)  # MTA LT

    govLtTanker = round((govLt - float(govTotal)), 3)  # Difference LT/Tanker
    gsvLtTanker = round((float(gsvLt) - float(gsvTotal)), 3)  # Difference GSV LT/Tanker
    mtvLtTanker = round((float(mtvLt) - float(mtvTotal)), 3)  # Difference mtv LT/Tanker
    mtaLtTanker = round((float(mtaLt) - float(mtaTotal)), 3)  # Difference mtv LT/Tanker
    prLtTanker = percentage(govLtTanker, govLt)
    prGsvLtTanker = percentage(gsvLtTanker, gsvLt)
    prMtaLtTanker = percentage(mtaLtTanker, mtaLt)
    prMtvLtTanker = percentage(mtvLtTanker, mtvLt)

    govTankerMeter = float(govTotal) - float(govMeter)  # Difference Tanker/Meter
    gsvTankerMeter = float(gsvTotal) - float(gsvMeter)  # Difference GSV Tanker/Meter
    mtaTankerMeter = round((float(mtaTotal) - mtaMeter), 3)  # Difference MTA Tanker/Meter
    prTankerMeter = percentage(govTankerMeter, govTotal)

    govLtMeter = govLt - govMeter  # Diff LT/Meter
    gsvLtMeter = round((float(gsvLt) - gsvMeter), 3)  # Diff GSV LT/Meter
    mtaLtMeter = float(mtaLt) - mtaMeter  # Diff mta LT/Meter
    prLtMeter = percentage(govLtMeter, govLt)
    prGsvLtMeter = percentage(gsvLtMeter, gsvLt)
    prMtaLtMeter = percentage(mtaLtMeter, mtaLt)

    # Certified Quantity
    govMax = gsvMax = mtaMax = 0.0
    if govMeter > 0:
        govMax = govMeter
        gsvMax = gsvMeter
        mtaMax = mtaMeter
    else:
        if float(govTotal) > 0:
            govMax = govTotal
            gsvMax = gsvTotal
            mtaMax = mtaTotal
        else:
            if govLt > 0:
                govMax = govLt
                gsvMax = gsvLt
                mtaMax = mtaLt

    # govMax = round((max(govTotal, govMeter, govLt)),3)  # Max value of GOV
    # gsvMax = round((max(gsvTotal, gsvMeter, gsvLt)),3)  # Max value of GSV
    # mtaMax = round((max(mtaTotal, mtaMeter, mtaLt)),3)  # Max value of MTA

    fraisOcc = round((11 * float(gsvMax)), 3)  # Frais occ a Payer

    # Getting data from laboratory
    labo_data = Resultat.objects.filter(idcargaison_id=pk).first()
    if labo_data is not None:
        color = labo_data.couleurastm
        aspect = labo_data.aspect
        odor = labo_data.odeur
    else:
        color = '-'
        aspect = '-'
        odor = '-'

    # Last 3 Cargo Data Fetch
    lastthreecargo = warehouse_cargo(request.user).filter(immatriculation=cargaison.immatriculation).order_by(
        '-dateheurecargaison')[:3]

    data = {
        'cargaison': cargaison,
        'province': province,
        'numCertInspection': numCertInspection,
        'inspection': inspection,
        'densite': densite,
        'prGsvLtTanker': prGsvLtTanker,
        'prMtaLtTanker': prMtaLtTanker,
        'prMtvLtTanker': prMtvLtTanker,
        'prGsvLtMeter': prGsvLtMeter,
        'prMtaLtMeter': prMtaLtMeter,
        'prLtTanker': prLtTanker,
        'prTankerMeter': prTankerMeter,
        'prLtMeter': prLtMeter,
        'govmeter': govMeter,
        'govTotal': govTotal,
        'gsvTotal': gsvTotal,
        'mtaTotal': mtaTotal,
        'gsvMeter': gsvMeter,
        'govLt': govLt,
        'govLtTanker': govLtTanker,
        'govTankerMeter': govTankerMeter,
        'gsvTankerMeter': gsvTankerMeter,
        'mtaTankerMeter': mtaTankerMeter,
        'govLtMeter': govLtMeter,
        'gsvLtTanker': gsvLtTanker,
        'mtvLtTanker': mtvLtTanker,
        'mtaLtTanker': mtaLtTanker,
        'gsvLtMeter': gsvLtMeter,
        'mtaLtMeter': mtaLtMeter,
        'gsvLt': gsvLt,
        'mtvLt': mtvLt,
        'mtaLt': mtaLt,
        'govMax': govMax,
        'gsvMax': gsvMax,
        'mtaMax': mtaMax,
        'fraisOcc': fraisOcc,
        'seal': seal,
        'lastthreecargo': lastthreecargo,
        # 'flast': flast,
        # 'slast': slast,
        # 'tlast': tlast,
        'color': color,
        'aspect': aspect,
        'odor': odor,
        'compartiment': compartiment,

    }
    # Render PDF Files
    pdf = render_to_pdf(template, data)
    return pdf or HttpResponse('Rapport indisponible.', status=503)


@login_required(login_url='login')
@require_GET
def get_sampling_form(request, pk):
    cargaison = get_assigned_cargo(request, pk, related=('importateur', 'produit'))
    if cargaison.etat != "En attente d'echantillonage":
        return HttpResponseBadRequest("Cette cargaison n'est plus en attente d'échantillonnage.")
    form = Echantilloner()
    return render(request, 'partials/sampling_form.html', {
        'form': form,
        'cargaison': cargaison
    })


@login_required(login_url='login')
@require_POST
def echantillonage(request):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    pk = parse_cargo_id(request.POST.get('pk'))
    if pk is None:
        return JsonResponse({'status': 'error', 'message': 'ID cargaison invalide.'}, status=400)
    cargo = get_assigned_cargo(request, pk)
    if cargo.etat != "En attente d'echantillonage" or Entrepot_echantillon.objects.filter(idcargaison_id=pk).exists():
        return JsonResponse({'status': 'error', 'message': "Cette cargaison n'est plus en attente d'échantillonnage."}, status=409)
    form = Echantilloner(request.POST)
    if not form.is_valid():
        return JsonResponse({'status': 'error', 'message': 'Erreur de validation.', 'errors': form.errors}, status=400)
    task = process_sampling_task.delay(pk, form.cleaned_data, request.user.pk)
    request.session['sampling_task_id'] = task.id
    return JsonResponse({'status': 'success', 'task_id': task.id, 'message': 'Traitement en cours...'})


@login_required(login_url='login')
@require_GET
def sampling_task_status(request, task_id):
    try:
        uuid.UUID(task_id)
    except ValueError:
        return HttpResponseBadRequest('Identifiant de tâche invalide.')
    if request.user.role_id not in (1, 3, 9) or request.session.get('sampling_task_id') != task_id:
        raise PermissionDenied
    task = AsyncResult(task_id)
    state = task.status
    if state == 'PROGRESS':
        meta = task.info if isinstance(task.info, dict) else {}
        result = {'progress': meta.get('progress', 0), 'status': meta.get('status', 'En cours...')}
    elif state == 'SUCCESS':
        result = task.result if isinstance(task.result, dict) else {'status': 'error', 'message': 'Résultat indisponible.'}
    else:
        result = None
    return JsonResponse({'task_status': state, 'task_result': result})


@login_required(login_url='login')
def view_pdf(request):
    # Get PDF data from cache
    pdf_data = cache.get('pdf_data')

    # Return PDF as response
    response = HttpResponse(pdf_data, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="report.pdf"'
    return response


@login_required(login_url='login')
def rapportechantillonage(request, pk):
    template = 'rapportechantillonage.html'
    c = get_assigned_cargo(request, pk, related=('entrepot', 'importateur', 'produit', 'voie'))
    e = get_object_or_404(Entrepot_echantillon, idcargaison=pk)

    entrepot = c.entrepot
    dateechantillonage = e.dateechantillonage
    dateech = dateechantillonage
    numdos = c.numdos
    importateur = c.importateur
    adresseimportateur = importateur.adresseimportateur
    produit = c.produit
    volume = c.volume
    provenance = c.provenance.name
    voie = c.voie.nomvoie
    immatriculation = c.immatriculation
    qtelabo = e.qte
    numrappechauto = e.numrappechauto

    data = {
        'dateechantillonage': dateechantillonage,
        'dateech': dateech,
        'entrepot': entrepot,
        'numdos': numdos,
        'importateur': importateur,
        'adresseimportateur': adresseimportateur,
        'matricule': e.matricule,
        'methodeutilisee': e.methodeutilisee,
        'conformite': e.conformite,
        'produit': produit,
        'volume': volume,
        'provenance': provenance,
        'voie': voie,
        'immatriculation': immatriculation,
        'qtelabo': qtelabo,
        'numrappechauto': numrappechauto,
    }

    # Render PDF Files
    pdf = render_to_pdf(template, data)
    if pdf is None:
        return HttpResponse('Rapport indisponible.', status=503)
    disposition = 'inline' if request.GET.get('view') == '1' else 'attachment'
    pdf['Content-Disposition'] = f'{disposition}; filename="rapport-echantillonnage-{pk}.pdf"'
    return pdf


@login_required(login_url='login')
def impressionCert(request, pk):
    a = get_assigned_cargo(request, pk, related=('entrepot__ville', 'importateur', 'produit'))
    user = request.user
    if not AffectationVille.objects.filter(username=user, ville_id=a.entrepot.ville_id).exists():
        raise PermissionDenied
    province = a.entrepot.ville.province.upper()
    role = user.role_id
    if role == 3 or role == 9 or role == 1:
        log_action(
            request,
            action="PRINT_CQ",
            description=f"Impression du Certificat de Qualité pour la cargaison {a.idcargaison}",
            obj=a
        )
        pdf = render_certificate_pdf_response(
            cargaison=a,
            request=request,
            province=province,
            date_impression_document=timezone.localdate(),
        )
        if pdf:
            a.impression = True
            a.save(update_fields=['impression'])
            mark_certificate_as_printed(pk)
        return pdf
    else:
        return redirect('logout')


# Seals Inspections
@login_required(login_url='login')
def choiceoftype(request, pk):
    template = 'choicetype.html'
    form = PreInspectionForm1(request.POST or None)

    if request.method == 'POST':
        if form.is_valid():
            meter = form.cleaned_data['meter']
            tanker = form.cleaned_data['tanker']
            shore = form.cleaned_data['shore']

            # Test pour affichage des formulaires correspondant
            if meter is False:
                if tanker is False:
                    if shore is False:
                        template = 'error.html'
                        context = {}
                        return render(request, template, context)  # Meter=0,Tanker=0,Shore=0
                    else:
                        return redirect('shore', pk=pk)  # Meter=0,Tanker=0,Shore=1
                else:
                    if shore is False:
                        return redirect('seals', pk=pk)  # Meter=0,Tanker=1,Shore=0
                    else:
                        return HttpResponseBadRequest  # Meter=0,Tanker=1,Shore=1
            else:
                if tanker is False:
                    if shore is False:
                        return redirect('seals', pk=pk)  # Meter=1,Tanker=0,Shore=0
                    else:
                        return redirect('shore', pk=pk)  # Meter=1,Tanker=0,Shore=1
                else:
                    if shore is False:
                        return redirect('seals', pk=pk)  # Meter=1,Tanker=1,Shore=0
                    else:
                        return HttpResponseBadRequest  # Meter=1,Tanker=1,Shore=1
    else:
        context = {'form': form}
        return render(request, template, context)


@login_required(login_url='login')
def seals(request, pk):
    template = 'formPreInspection1.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    form = SealInspection(request.POST or None)
    request.session['id'] = pk

    if request.method == 'POST':
        if form.is_valid():
            form = form.save(commit=False)
            form.idcargaison = cargaison
            form.save()
            return redirect('seal-details', pk=form.id)
        else:
            template = "partials/sealinspection.html"
            return render(request, template, {'form': form})

    context = {
        "form": form,
        "cargaison": cargaison,
        # "seals":seals,
    }
    return render(request, template, context)


@login_required(login_url='login')
def sealinspection(request):
    template = 'partials/sealinspection.html'
    form = SealInspection()
    context = {
        "form": form
    }
    return render(request, template, context)


@login_required(login_url='login')
def detailseals(request, pk):
    template = 'partials/sealdetails.html'
    seals = InspectionSeal.objects.get(id=pk)
    context = {"seals": seals}
    return render(request, template, context)


@login_required(login_url='login')
def sealsdelete(request, pk):
    seal = InspectionSeal.objects.get(pk=pk)
    seal.delete()
    return HttpResponse()


@login_required(login_url='login')
def updateseals(request, pk):
    template = 'partials/sealinspection.html'
    seal = InspectionSeal.objects.get(pk=pk)
    form = SealInspection(request.POST or None, instance=seal)

    if request.method == "POST":
        if request.method == 'POST':
            if form.is_valid():
                form = form.save()
                return redirect('seal-details', pk=form.id)

    context = {
        "form": form,
        "seal": seal,
    }
    return render(request, template, context)


@login_required(login_url='login')
def tankerinspection(request):
    pk = request.session['id']
    template = 'tankerInspection.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    form = TankerInspection(request.POST or None)
    if request.method == 'POST':
        if form.is_valid():
            # produit = request.POST['produit']
            # produit = Produit.objects.get(idproduit=produit)
            dens = request.POST['dens']
            temp = request.POST['temp']
            innagein = request.POST['innagein']
            if innagein == '':
                innagein == 'N/A'
            volumein = request.POST['volumein']
            tempin = request.POST['tempin']
            weightin = request.POST['weightin']
            # # meterbefore = request.POST['meterbefore']
            # if meterbefore == '':
            #     meterbefore = 0
            try:
                data = Inspection(idcargaison=cargaison, dens=dens, temp=temp, innagein=innagein, volumein=volumein,
                                  tempin=tempin, weightin=weightin)
                data.save()
            except:
                data = Inspection.objects.get(idcargaison=cargaison)
                data.dens = dens
                data.temp = temp
                data.innagein = innagein
                data.volumein = volumein
                data.tempin = tempin
                data.weightin = weightin
                data.save(update_fields=['dens', 'temp', 'innagein', 'volumein', 'tempin', 'weightin'])
            return redirect('compartiment', pk=pk)
    else:
        context = {'form': form}
        return render(request, template, context)


@login_required(login_url='login')
def compartiment(request, pk):
    template = 'formCompartiment1.html'
    inspection = Inspection.objects.get(idcargaison=pk)
    form = CompartimentInspection(request.POST or None)
    request.session['id'] = pk

    if request.method == 'POST':
        if form.is_valid():
            form = form.save(commit=False)

            t = request.POST['tempcomp']  # Temperature du compartiment
            govCompart = request.POST['gov']  # Gov du compartiment

            # calcul des valeurs d'inspection
            # Recuperation des valeurs pour calcul de la densite a 15
            densite = inspection.dens
            temperature = inspection.temp
            d = densite15(temperature, densite)  # Calcul Dens a 15

            v = vcf(d, t)  # VCF
            g = gsv(v, govCompart)  # GSV
            m = mtv(g, d)  # MTV
            a = mta(g, d)  # MTA

            # Recuperation des donnees des calculs
            form.gsv = g
            form.mtv = m
            form.mta = a
            form.vcf = v
            form.idinspection = inspection

            form.save()
            return redirect('compartiment-details', pk=form.id)
        else:
            template = "partials/compartimentinspection.html"
            return render(request, template, {'form': form})

    context = {
        "form": form,
        "cargaison": inspection,
        # "seals":seals,
    }
    return render(request, template, context)


@login_required(login_url='login')
def compartimentinspection(request):
    template = 'partials/compartimentinspection.html'
    form = CompartimentInspection()
    context = {
        "form": form
    }
    return render(request, template, context)


@login_required(login_url='login')
def detailscompartiment(request, pk):
    template = 'partials/compartimentdetails.html'
    compartiment = Compartiment.objects.get(id=pk)
    context = {"compartiment": compartiment}
    return render(request, template, context)


@login_required(login_url='login')
def compartimentdelete(request, pk):
    compartement = Compartiment.objects.get(pk=pk)
    compartement.delete()
    return HttpResponse()


@login_required(login_url='login')
def updatecompartiment(request, pk):
    template = 'partials/compartimentinspection.html'
    compartiment = Compartiment.objects.get(pk=pk)
    form = CompartimentInspection(request.POST or None, instance=compartiment)

    if request.method == "POST":
        if request.method == 'POST':
            if form.is_valid():
                form = form.save()
                return redirect('compartiment-details', pk=form.id)

    context = {
        "form": form,
        "compartiment": compartiment,
    }
    return render(request, template, context)


@login_required(login_url='login')
@require_POST
def meterafter(request):
    form = MeterAfter(request.POST)
    pk = parse_cargo_id(request.POST.get('idcargaison'))
    if pk is None or not form.is_valid():
        return JsonResponse({'status': 'error', 'message': 'Données de déchargement invalides.'}, status=400)
    with transaction.atomic():
        cargaison = get_assigned_cargo(request, pk, lock=True)
        if cargaison.etat != 'Conforme aux exigences' or not ImpressionResultat.objects.filter(idcargaison=cargaison, isConforme=1).exists():
            return JsonResponse({'status': 'error', 'message': "Cette cargaison n'est plus prête pour le déchargement."}, status=409)
        inspection = Inspection.objects.filter(idcargaison=cargaison).first()
        if inspection is None:
            return JsonResponse({'status': 'error', 'message': "La cargaison n'a pas encore été inspectée."}, status=409)
        inspection.meterbefore = form.cleaned_data['meterbefore']
        inspection.meterafter = form.cleaned_data['meterafter']
        inspection.save(update_fields=['meterbefore', 'meterafter'])
        cargaison.etat = 'Cargaison dechargee'
        cargaison.dateDechargement = timezone.now()
        cargaison.save(update_fields=['etat', 'dateDechargement'])
        log_action(request, action='OFFLOAD_COMPLETE',
                   description=f'Déchargement terminé pour la cargaison {cargaison.pk}', obj=cargaison)
    return JsonResponse({'status': 'success'})


@login_required(login_url='login')
def shoreinspection(request, pk):
    # pk = request.session['id']
    template = 'shoreInspectionForm.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    try:
        Inspection.objects.get(idcargaison_id=cargaison)
        print("OK")
        return redirect('shore-inspection-after', pk=pk)
    except:
        form = ShoreInspection(request.POST or None)
        if request.method == 'POST':
            if form.is_valid():
                produit = request.POST['produit']
                produit = Produit.objects.get(idproduit=produit)
                innagein = request.POST['innagein']
                volumein = request.POST['volumein']
                tempin = request.POST['tempin']
                weightin = request.POST['weightin']
                data = Inspection(idcargaison=cargaison, produit=produit, innagein=innagein,
                                  volumein=volumein, tempin=tempin, weightin=weightin)
                data.save()
                return redirect('shore-inspection', pk=pk)
        else:
            context = {'form': form}
            return render(request, template, context)


@login_required(login_url='login')
def shoretankbefore(request, pk):
    template = 'ShoreInspection.html'
    inspection = Inspection.objects.get(idcargaison=pk)
    cargaison = Cargaison.objects.get(idcargaison=pk)
    form = ShoreInspectionBefore(request.POST or None)
    request.session['id'] = pk

    if request.method == 'POST':
        if form.is_valid():
            form = form.save(commit=False)
            form.idinspection = inspection
            form.save()
            # Update fields to show that this shore has passed the before inspection
            cargaison.before = 1
            cargaison.save(update_fields=['before'])

            return redirect('shore-details', pk=form.id)
        else:
            template = "partials/shoreinspection.html"
            return render(request, template, {'form': form})

    context = {
        "form": form,
        "cargaison": cargaison,
    }
    return render(request, template, context)


@login_required(login_url='login')
def shoretankafter(request, pk):
    template = 'ShoreInspectionAfter.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    inspection = Inspection.objects.get(idcargaison=cargaison)
    form = ShoreInspectionAfter(request.POST or None)
    request.session['id'] = pk

    if request.method == 'POST':
        if form.is_valid():
            tankdenomafter = request.POST['tankdenomafter']
            prodinnageafter = request.POST['prodinnageafter']
            fwdeepafter = request.POST['fwdeepafter']
            govafter = request.POST['govafter']
            tempafter = request.POST['tempafter']
            densityafter = request.POST['densityafter']

            a = ShoreTank.objects.get(idinspection=inspection)
            a.tankdenomafter = tankdenomafter
            a.prodinnageafter = prodinnageafter
            a.fwdeepafter = fwdeepafter
            a.govafter = govafter
            a.tempafter = tempafter
            a.densityafter = densityafter

            a.save(update_fields=['tankdenomafter', 'prodinnageafter', 'prodinnageafter', 'fwdeepafter', 'govafter',
                                  'tempafter', 'densityafter'])
            # Update fields to show that this shore has passed the before inspection
            cargaison.after = 1
            cargaison.save(update_fields=['after'])

            return redirect('shore-details-after', pk=form.id)
        else:
            template = "partials/shoreinspection.html"
            return render(request, template, {'form': form})

    context = {
        "form": form,
        "cargaison": cargaison,
    }
    return render(request, template, context)


@login_required(login_url='login')
def shore(request):
    template = 'partials/shoreinspection.html'
    form = ShoreInspectionBefore()
    context = {
        "form": form
    }
    return render(request, template, context)


@login_required(login_url='login')
def shoreafter(request):
    template = 'partials/shoreinspectionafter.html'
    form = ShoreInspectionAfter()
    context = {
        "form": form
    }
    return render(request, template, context)


@login_required(login_url='login')
def shoredetails(request, pk):
    # print(pk)
    template = 'partials/shoredetails.html'
    shore = ShoreTank.objects.get(id=pk)
    context = {"shore": shore}
    return render(request, template, context)


@login_required(login_url='login')
def shoredetailsafter(request, pk):
    # print(pk)
    template = 'partials/shoredetailsafter.html'
    shore = ShoreTank.objects.get(id=pk)
    context = {"shore": shore}
    return render(request, template, context)


@login_required(login_url='login')
def shoredelete(request, pk):
    shore = Shore.objects.get(pk=pk)
    shore.delete()
    return HttpResponse()


@login_required(login_url='login')
def shoredeleteafter(request, pk):
    shore = Shore.objects.get(pk=pk)
    shore.delete()
    return HttpResponse()


@login_required(login_url='login')
def shoreupdate(request, pk):
    template = 'partials/shoreinspection.html'
    shore = Shore.objects.get(pk=pk)
    form = ShoreInspectionBefore(request.POST or None, instance=shore)

    if request.method == "POST":
        if request.method == 'POST':
            if form.is_valid():
                form = form.save()
                return redirect('shore-details', pk=form.id)

    context = {
        "form": form,
        "shore": shore,
    }
    return render(request, template, context)


@login_required(login_url='login')
def shoreupdateafter(request, pk):
    template = 'partials/shoreinspectionafter.html'
    shore = Shore.objects.get(pk=pk)
    form = ShoreInspectionAfter(request.POST or None, instance=shore)

    if request.method == "POST":
        if request.method == 'POST':
            if form.is_valid():
                tankdenomafter = request.POST['tankdenomafter']
                prodinnageafter = request.POST['prodinnageafter']
                fwdeepafter = request.POST['fwdeepafter']
                govafter = request.POST['govafter']
                tempafter = request.POST['tempafter']
                densityafter = request.POST['densityafter']

                shore.tankdenomafter = tankdenomafter
                shore.prodinnageafter = prodinnageafter
                shore.fwdeepafter = fwdeepafter
                shore.govafter = govafter
                shore.tempafter = tempafter
                shore.densityafter = densityafter

                shore.save(
                    update_fields=['tankdenomafter', 'prodinnageafter', 'prodinnageafter', 'fwdeepafter', 'govafter',
                                   'tempafter', 'densityafter'])

                return redirect('shore-details-after', pk=form.id)

    context = {
        "form": form,
        "shore": shore,
    }
    return render(request, template, context)


@login_required(login_url='login')
def tableaurapports(request):
    user = request.user.id
    template = 'tableauRapport.html'
    context = {}
    return render(request, template, context)


@login_required(login_url='login')
def responseTableauRapports(request):
    user = request.user.id
    q = request.GET.get('q')
    f = request.GET.get('f')
    qs = Cargaison.objects.filter(
        entrepot__affectationentrepot__username_id=user,
        etatInspection=0,
    )

    if q:
        qs = qs.filter(qrcode__icontains=q)

    if f:
        qs = qs.filter(Q(immatriculation=f) | Q(numdossier=f) | Q(declaration=f))

    qs = qs.annotate(
        volConst=Sum('inspection__compartiment__gov'),
        gsvT=Sum('inspection__compartiment__gsv')
    ).values(
        'idcargaison',
        'numdos',
        'declaration',
        'inspection__idinspection',
        'entrepot__ville__nomville',
        'inspection__dateinspection',
        'importateur__nomimportateur',
        'entrepot__nomentrepot',
        'immatriculation',
        'produit__nomproduit',
        'dateheurecargaison__date',
        'requisitiondackdate',
        'dateDechargement',
        'entrepot_echantillon__dateechantillonage',
        'entrepot_echantillon__laboreception__datereceptionlabo',
        'impressionresultat__printDate',
        'inspection__dateinspection',
        'volume',
        'volConst',
        gsvT=Case(
            When(inspection__compartiment__gsv__isnull=False, then=F('gsvT')),
            default=0,
            output_field=FloatField()
        )
    ).order_by('-inspection__dateinspection')
    # Number of items to show per page
    items_per_page = 10

    # Initialize the Paginator with the QuerySet and the number of items per page
    paginator = Paginator(qs, items_per_page)

    # Get the current page number from the request's GET parameters
    draw = int(request.GET.get('draw', 1))  # Get the draw value for proper AJAX handling
    start = int(request.GET.get('start', 0))  # Get the starting index for pagination
    length = int(request.GET.get('length', items_per_page))  # Get the number of items per page

    # Calculate the current page number based on start and length
    current_page = (start // length) + 1

    try:
        # Get the current page from the Paginator
        page = paginator.page(current_page)
    except PageNotAnInteger:
        # If page is not an integer, deliver the first page.
        page = paginator.page(1)
    except EmptyPage:
        # If page is out of range (e.g. 9999), return an empty JSON response.
        return JsonResponse({'data': [], 'draw': draw, 'recordsTotal': 0, 'recordsFiltered': 0})

    # Convert the page object to a list of dictionaries
    data = list(page)

    # Check if it's an AJAX request and if the export flag is set
    # Check if it's an AJAX request and if the export flag is set
    export = request.GET.get('export', None)
    if export == 'excel':
        # Retrieve all data (no lazy pagination) and store it in a list
        data = list(qs)

        # Create a new Excel workbook
        workbook = Workbook()
        sheet = workbook.active

        # Write headers to the Excel file
        header_row = ['DATE ENTREE', 'FOURNISSEUR', 'ENTREPOT', 'PRODUIT', 'VOL.DECL.', 'IMMATR.',
                      '#.T1D',
                      '#.REQ.']

        # Combine header and data rows using zip
        all_rows = [header_row] + [
            [
                row['dateheurecargaison__date'],
                row['frontiere__nomville'],
                row['importateur__nomimportateur'],
                row['entrepot__nomentrepot'],
                row['produit__nomproduit'],
                row['immatriculation'],
                row['declaration'],
                row['numdos'],
                row['requisitiondackdate__date'],
                row['entrepot_echantillon__dateechantillonage__date'],
                row['entrepot_echantillon__laboreception__datereceptionlabo__date'],
                row['impressionresultat__printDate'],
                row['inspection__dateinspection'],
                row['volume'],
                row['volConst'],
                row['gsvT'],
            ] for row in data
        ]

        # Write data rows to the Excel file
        for row in all_rows:
            sheet.append(row)

        # Create an in-memory stream to hold the Excel file data
        excel_stream = io.BytesIO()
        workbook.save(excel_stream)
        excel_stream.seek(0)

        # Prepare the response to return the Excel file
        response = HttpResponse(excel_stream,
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = 'attachment; filename="rapport_brut_journalier.xlsx"'
        return response

    # Return JSON response with the data
    return JsonResponse({
        'data': data,
        'draw': draw,
        'recordsTotal': paginator.count,
        'recordsFiltered': paginator.count,
    })


@login_required(login_url='login')
def natureProduit(request, pk):
    user = request.user.id
    template = 'natureProduit.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    form = NatureProduit(request.POST or None)

    if request.method == 'POST':
        if form.is_valid():
            produit = request.POST['produit']
            if int(produit) == int(cargaison.produit.idproduit):
                c = ControlNatureProduit(idcargaison=cargaison, natureProduitEntrepot=produit.nomproduit,
                                         userEntrepot=user, conformiteProduit=True)
                return redirect('echantillonage', pk=pk)
            else:
                produit = Produit.objects.get(idproduit=produit)
                c = ControlNatureProduit(idcargaison=cargaison, natureProduitEntrepot=produit.nomproduit,
                                         userEntrepot=user, conformiteProduit=False)
                c.save()
                return redirect('entrepot')
    else:
        context = {'form': form}
        return render(request, template, context)


@login_required(login_url='login')
def affichageProduitNonConforme(request):
    user = request.user
    role = user.role_id
    id = user.id
    template = 'affichageProduitNonConforme.html'

    # qs = ControlNatureProduit.objects.filter(idcargaison__entrepot__affectationentrepot__username_id=id,conformiteProduit=False)
    qs = Entrepot_echantillon.objects.filter(idcargaison__toBeRefouler=1, idcargaison__isRefouler=0,
                                             idcargaison__entrepot__affectationentrepot__username_id=id)
    qs1 = Entrepot_echantillon.objects.filter(idcargaison__toBeConsignated=1, idcargaison__isConsignated=0,
                                              idcargaison__entrepot__affectationentrepot__username_id=id)

    table = NonConformeOrganoleptique(qs, prefix='1')
    table1 = NonConformeLaboratoire(qs1, prefix='2')
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 10}).configure(table)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 10}).configure(table1)
    context = {
        'table': table,
        'table1': table1,
    }
    return render(request, template, context)


@login_required(login_url='login')
def affichageEnAttenteRequisition(request):
    user = request.user
    role = user.role_id
    id = user.id
    template = 'enAttenteRequisition.html'
    qs = Cargaison.objects.filter(etat="En attente requisition",
                                  entrepot__affectationentrepot__username_id=id).order_by('-dateheurecargaison')
    table = CargaisonEnAttenteRequisition(qs)
    RequestConfig(request, paginate={"per_page": 10}).configure(table)
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def correctionNonConformite(request, pk):
    user = request.user.id
    # Update Product Name Correction
    x = ControlNatureProduit.objects.get(idcontrol=pk)
    x.correctionNature = x.natureProduitEntrepot
    x.userEntrepot = user
    x.conformiteProduit = True
    x.save(update_fields=['correctionNature', 'userEntrepot', 'conformiteProduit'])
    return redirect('entrepot')


@login_required(login_url='login')
def inspection(request, pk):
    user = request.user.id
    role = user.role_id

    if role == 3 or role == 1:
        qs = Cargaison.objects.filter(etatInspection=True, etat="Echantillonner", before=False,
                                      entrepot__affectationentrepot__username_id=id).order_by('-dateheurecargaison')
        table = CargaisonDechargement(qs, prefix='1_')

        # affichage des tanker cabotteurs
        qs1 = Cargaison.objects.filter(before=True, entrepot__affectationentrepot__username_id=id).order_by(
            '-dateheurecargaison')
        table1 = TankerCabotteur(qs1, prefix='2_')
        RequestConfig(request, paginate={"per_page": 10}).configure(table)
        RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 10}).configure(table1)
        return render(request, 'entrepot_dechargement.html', {'cargaison': table,
                                                              'rapport': table1,
                                                              })
    else:
        return redirect('logout')


@login_required(login_url='login')
def affichageInspection(request):
    user = request.user.id
    try:
        # Fetch the user's ville
        affectation_ville = AffectationVille.objects.get(username_id=user)
        ville = affectation_ville.ville.nomville  # Access the related ville's name
    except AffectationVille.DoesNotExist:
        ville = None  # Handle cases where no Ville is assigned to the user

    template = 'entrepot_enAttenteInspection.html'
    form = Special_inspection_form()

    # Determine the status condition outside the query
    if ville == "KALEMIE":
        status_appurement = Value("Appurement")
        status_other = Value("Pending")  # Default for non-KALEMIE
    elif ville is None:
        status_appurement = Value("No Ville")
        status_other = Value("Pending")
    else:
        status_appurement = Value("Pending")
        status_other = Value("Pending")

    q = request.GET.get('q')
    f = request.GET.get('f')
    # Fetch and annotate the queryset
    qs = (Cargaison.objects.filter(etatInspection=True, entrepot__affectationentrepot__username_id=user)
          .annotate(
        status=Case(
            When(entrepot__ville__nomville="KALEMIE", then=status_appurement),  # Ville is KALEMIE
            When(~Q(entrepot__ville__nomville="KALEMIE") & Q(entrepot__ville__isnull=False), then=status_other),   # Ville is not KALEMIE
            When(entrepot__ville__isnull=True, then=Value("No Ville")),  # Ville is None
            default=Value("Unknown"),
            output_field=CharField()
        )
    )
          .order_by('-dateheurecargaison'))

    if q:
        qs = qs.filter(qrcode__icontains=q)
    
    if f:
        qs = qs.filter(Q(immatriculation=f) | Q(numdossier=f) | Q(declaration=f))


    # Configure the table with the queryset
    table = EnAttenteInspection(qs, prefix='1_')
    RequestConfig(request, paginate={"per_page": 10}).configure(table)

    context = {
        'form': form,
        'table': table
    }
    return render(request, template, context)


@login_required(login_url='login')
def marquageInspectionWeb(request):
    user = request.user.id
    ville = AffectationVille.objects.get(username_id=user)
    pk = request.session['id']
    c = Cargaison.objects.get(idcargaison=pk)
    c.etatInspection = 0
    c.numact = num_cert_inspection(ville)
    c.save(update_fields=['etatInspection', 'numact'])

    UserActivityLog.objects.create(
        user=request.user,
        action="Inspection completed",
        description=f"User has completed the inspection of the record  {c.idcargaison}",
    )

    # Create a dictionary with the data you want to return
    response_data = {
        'message': 'Inspection marked successfully',
        'status': 'success',
        'pk': pk,
    }

    # Return a JSON response
    return JsonResponse(response_data)


@login_required(login_url='login')
def consignatedOk(request, pk):
    c = Cargaison.objects.get(idcargaison=pk)
    c.isConsignated = 1
    c.toBeConsignated = 0
    c.save(update_fields=['isConsignated', 'toBeConsignated'])
    return redirect('affichageProduitNonConforme')


@login_required(login_url='login')
def refouleOk(request, pk):
    c = Cargaison.objects.get(idcargaison=pk)
    c.isRefouler = 1
    c.toBeRefouler = 0
    c.save(update_fields=['isRefouler', 'toBeRefouler'])
    return redirect('affichageProduitNonConforme')


#Fonction pour les appurement des volumes a Kalemie seulement
@login_required(login_url='login')
@require_POST
def appurement_vol(request):
    pk = parse_cargo_id(request.POST.get('recordId'))
    form = Special_inspection_form(request.POST)
    if pk is None or not form.is_valid():
        return JsonResponse({'status': 'error', 'message': 'Données d’appurement invalides.'}, status=400)
    ville = AffectationVille.objects.filter(username=request.user, ville__nomville='KALEMIE').first()
    if ville is None:
        raise PermissionDenied
    with transaction.atomic():
        cargo = get_assigned_cargo(request, pk, lock=True)
        if not cargo.etatInspection or cargo.entrepot.ville_id != ville.ville_id:
            return JsonResponse({'status': 'error', 'message': "Cette cargaison n'est plus prête pour l’appurement."}, status=409)
        values = form.cleaned_data
        gov = values['gov']
        if values['index_deb'] is not None and values['index_fin'] is not None:
            gov = values['index_fin'] - values['index_deb']
        if gov <= 0:
            return JsonResponse({'status': 'error', 'message': 'Le volume doit être positif.'}, status=400)
        dens = values['dens']
        temp = values['temp']
        d = densite15(temp, dens)
        v = vcf(d, temp)
        g = gsv(v, gov)
        seal = get_object_or_404(SealState, idsealstate=1)
        inspection, _ = Inspection.objects.get_or_create(
            idcargaison=cargo,
            defaults={'dens': dens, 'temp': temp, 'innagein': 'cm',
                      'volumein': 'Cu.Mtrs', 'tempin': 'C°', 'weightin': 'm/t'},
        )
        Compartiment.objects.create(
            compart='TANKER', sealNumber='N/A', gov=g, tempcomp=temp,
            vcf=v, mta=mta(g, d), mtv=mtv(g, d), gsv=g,
            idinspection=inspection, sealstate=seal,
        )
        cargo.etatInspection = False
        cargo.numact = num_cert_inspection(ville.ville_id)
        cargo.save(update_fields=['etatInspection', 'numact'])
    return JsonResponse({'status': 'success', 'message': 'Données enregistrées'})


@login_required(login_url='login')
def get_inspection_wizard(request, pk, step):
    """
    Returns the partial HTML for each step of the inspection wizard.
    """
    c = get_assigned_cargo(request, pk)
    if not c.etatInspection:
        return JsonResponse({'status': 'error', 'message': "Cette cargaison n'est plus en attente d'inspection."}, status=409)
    inspection, created = Inspection.objects.get_or_create(idcargaison=c)
    
    context = {
        'c': c,
        'inspection': inspection,
        'step': step,
    }
    
    if step == 'select_type':
        initial = {
            'meter': inspection.meterbefore is not None,
            'tanker': inspection.dens is not None and not c.before,
            'shore': c.before
        }
        form = PreInspectionForm1(request.POST or None, initial=initial)
        if request.method == 'POST':
            if form.is_valid():
                c.before = form.cleaned_data.get('shore', False)
                c.save(update_fields=['before'])
                return JsonResponse({'status': 'success', 'next_step': 'seals' if not c.before else 'measurements'})
            else:
                return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)
            
        context['form'] = form
        template = 'partials/inspection_steps/selection.html'
        
    elif step == 'seals':
        if request.method == 'POST':
            # Validation: ensure at least one seal is recorded if it's not a shore inspection
            # (In shore inspection, seals might be different or optional at this step)
            seals_count = InspectionSeal.objects.filter(idcargaison=c).count()
            if seals_count > 0:
                return JsonResponse({'status': 'success', 'next_step': 'measurements'})
            else:
                return JsonResponse({
                    'status': 'error', 
                    'message': "Veuillez ajouter au moins un scellé avant de continuer."
                }, status=400)

        form = SealInspection()
        seals = InspectionSeal.objects.filter(idcargaison=c)
        context.update({
            'form': form,
            'seals': seals
        })
        template = 'partials/inspection_steps/seals.html'
        
    elif step == 'measurements':
        if c.before: # Shore mode
            initial = {
                'produit': inspection.produit,
                'innagein': inspection.innagein,
                'volumein': inspection.volumein,
                'tempin': inspection.tempin,
                'weightin': inspection.weightin,
            }
            form = ShoreInspection(request.POST or None, initial=initial)
        else: # Tanker/Meter mode
            initial = {
                'dens': inspection.dens,
                'temp': inspection.temp,
                'innagein': inspection.innagein,
                'volumein': inspection.volumein,
                'tempin': inspection.tempin,
                'weightin': inspection.weightin,
            }
            form = TankerInspection(request.POST or None, initial=initial)
            
        if request.method == 'POST':
            if form.is_valid():
                if c.before:
                    inspection.produit = form.cleaned_data.get('produit')
                else:
                    inspection.dens = form.cleaned_data.get('dens')
                    inspection.temp = form.cleaned_data.get('temp')
                    
                inspection.innagein = form.cleaned_data.get('innagein')
                inspection.volumein = form.cleaned_data.get('volumein')
                inspection.tempin = form.cleaned_data.get('tempin')
                inspection.weightin = form.cleaned_data.get('weightin')
                inspection.save()
                return JsonResponse({'status': 'success', 'next_step': 'details'})
            else:
                return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)
            
        context['form'] = form
        template = 'partials/inspection_steps/measurements.html'
        
    elif step == 'details':
        if request.method == 'POST':
            # Validation: ensure at least one detail is recorded
            if c.before:
                count = ShoreTank.objects.filter(idinspection=inspection).count()
                msg = "Veuillez ajouter au moins un réservoir."
            else:
                count = Compartiment.objects.filter(idinspection=inspection).count()
                msg = "Veuillez ajouter au moins un compartiment."
            
            if count > 0:
                return JsonResponse({'status': 'success', 'next_step': 'finalize'})
            else:
                return JsonResponse({'status': 'error', 'message': msg}, status=400)

        if c.before: # Shore mode -> ShoreTanks
            form = ShoreInspectionBefore()
            details = ShoreTank.objects.filter(idinspection=inspection)
            context['mode'] = 'shore'
        else: # Tanker/Meter mode -> Compartments
            form = CompartimentInspection()
            details = Compartiment.objects.filter(idinspection=inspection)
            context['mode'] = 'tanker'
            
        context.update({
            'form': form,
            'details': details
        })
        template = 'partials/inspection_steps/details.html'
        
    elif step == 'finalize':
        seals_count = InspectionSeal.objects.filter(idcargaison=c).count()
        if c.before:
            details_count = ShoreTank.objects.filter(idinspection=inspection).count()
            inspection_type = "Shore Inspection"
        else:
            details_count = Compartiment.objects.filter(idinspection=inspection).count()
            inspection_type = "Tanker/Meter Inspection"
            
        context.update({
            'seals_count': seals_count,
            'details_count': details_count,
            'inspection_type': inspection_type
        })
        template = 'partials/inspection_steps/finalize.html'
    
    else:
        return HttpResponseBadRequest("Invalid step")

    return render(request, template, context)

@login_required(login_url='login')
@require_POST
def add_inspection_seal(request, pk):
    c = get_assigned_cargo(request, pk)
    if not c.etatInspection:
        return JsonResponse({'status': 'error', 'message': "Inspection déjà terminée."}, status=409)
    form = SealInspection(request.POST)
    if form.is_valid():
        seal = form.save(commit=False)
        seal.idcargaison = c
        seal.save()
        return JsonResponse({'status': 'success'})
    return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)

@login_required(login_url='login')
@require_POST
def delete_inspection_seal(request, seal_pk):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    seal = get_object_or_404(InspectionSeal.objects.filter(
        idcargaison__in=warehouse_cargo(request.user).filter(etatInspection=True)), pk=seal_pk)
    seal.delete()
    return JsonResponse({'status': 'success'})

@login_required(login_url='login')
@require_POST
def add_inspection_detail(request, pk):
    c = get_assigned_cargo(request, pk)
    if not c.etatInspection:
        return JsonResponse({'status': 'error', 'message': "Inspection déjà terminée."}, status=409)
    inspection = get_object_or_404(Inspection, idcargaison=c)
    if not c.before and (inspection.temp is None or inspection.dens is None):
        return JsonResponse({'status': 'error', 'message': 'Enregistrez les mesures avant les compartiments.'}, status=400)
    
    if c.before: # Shore mode
        form = ShoreInspectionBefore(request.POST)
        if form.is_valid():
            detail = form.save(commit=False)
            detail.idinspection = inspection
            detail.save()
            return JsonResponse({'status': 'success'})
    else: # Tanker mode
        form = CompartimentInspection(request.POST)
        if form.is_valid():
            detail = form.save(commit=False)
            detail.idinspection = inspection
            
            # Calculate values for compartment
            d = densite15(inspection.temp, inspection.dens)
            v = vcf(d, detail.tempcomp)
            g = gsv(v, detail.gov)
            m = mtv(g, d)
            a = mta(g, d)
            
            detail.vcf = v
            detail.gsv = g
            detail.mta = a
            detail.mtv = m
            detail.save()
            return JsonResponse({'status': 'success'})
            
    return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)

@login_required(login_url='login')
@require_POST
def delete_inspection_detail(request, detail_pk):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    allowed_inspections = Inspection.objects.filter(
        idcargaison__in=warehouse_cargo(request.user).filter(etatInspection=True))
    detail = Compartiment.objects.filter(pk=detail_pk, idinspection__in=allowed_inspections).first()
    if detail is None:
        detail = get_object_or_404(ShoreTank.objects.filter(idinspection__in=allowed_inspections), pk=detail_pk)
    
    detail.delete()
    return JsonResponse({'status': 'success'})

@login_required(login_url='login')
@require_POST
def finalize_inspection_wizard(request, pk):
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    with transaction.atomic():
        c = get_assigned_cargo(request, pk, lock=True)
        if not c.etatInspection:
            return JsonResponse({'status': 'error', 'message': "Inspection déjà terminée."}, status=409)
        if not AffectationVille.objects.filter(username=request.user, ville_id=c.entrepot.ville_id).exists():
            return JsonResponse({'status': 'error', 'message': 'Utilisateur non affecté à cette ville.'}, status=403)
        inspection = Inspection.objects.filter(idcargaison=c).first()
        if inspection is None or not InspectionSeal.objects.filter(idcargaison=c).exists():
            return JsonResponse({'status': 'error', 'message': 'Inspection ou scellés incomplets.'}, status=400)
        details = ShoreTank.objects if c.before else Compartiment.objects
        if not details.filter(idinspection=inspection).exists():
            return JsonResponse({'status': 'error', 'message': 'Détails d’inspection manquants.'}, status=400)
        c.etatInspection = False
        c.numact = num_cert_inspection(c.entrepot.ville_id)
        c.save(update_fields=['etatInspection', 'numact'])

    log_action(
        request,
        action="INSPECTION_FINALIZE",
        description=f"Inspection finalisée pour la cargaison {c.idcargaison} (Modal Wizard)",
        obj=c
    )

    return JsonResponse({
        'status': 'success',
        'message': 'Inspection finalisée avec succès.',
        'report_url': reverse('rapport', kwargs={'pk': pk})
    })


@login_required(login_url='login')
@require_GET
def inspection_init(request, pk):
    """
    Returns wizard metadata for initialization.
    """
    c = get_assigned_cargo(request, pk)
    if not c.etatInspection:
        return JsonResponse({'success': False, 'message': "Cette cargaison n'est plus en attente d'inspection."}, status=409)
    
    # Summary data
    cargaison_data = {
        'id': c.idcargaison,
        'reference': c.numdos or c.idcargaison,
        'immatriculation': c.immatriculation,
        'date': c.dateheurecargaison.strftime('%d/%m/%Y'),
        'entrepot': c.nom_entrepot,
        'produit': c.nom_produit,
        'produit_id': c.produit_id,
    }
    
    # Choices
    produits = list(Produit.objects.all().values('idproduit', 'nomproduit'))
    seal_states = list(SealState.objects.all().values('idsealstate', 'sealstate'))
    
    # Units from forms.py
    units = {
        'innagein': [dict(id=v[0], text=v[1]) for v in unites_mesure_innagein if v[0]],
        'volumein': [dict(id=v[0], text=v[1]) for v in unites_mesure_volumein if v[0]],
        'tempin': [dict(id=v[0], text=v[1]) for v in unites_mesure_tempin if v[0]],
        'weightin': [dict(id=v[0], text=v[1]) for v in unites_mesure_weightin if v[0]],
    }
    
    return JsonResponse({
        'success': True,
        'cargaison': cargaison_data,
        'choices': {
            'produits': produits,
            'seal_states': seal_states,
            'units': units,
        }
    })


@login_required(login_url='login')
@require_POST
def inspection_submit(request, pk):
    """
    Final submission endpoint for the inspection wizard.
    Accepts JSON payload and updates all related records within a transaction.
    """
    if request.user.role_id not in (1, 3, 9):
        raise PermissionDenied
    if len(request.body) > 65536:
        return JsonResponse({'success': False, 'message': 'Données trop volumineuses.'}, status=400)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return JsonResponse({'success': False, 'message': 'Invalid JSON format.'}, status=400)
    if not isinstance(data, dict) or data.get('inspection_type') not in ('shore', 'tanker'):
        return JsonResponse({'success': False, 'message': "Type d'inspection invalide."}, status=400)
    if not isinstance(data.get('measurements'), dict) or not isinstance(data.get('seals', []), list) or not isinstance(data.get('details', []), list):
        return JsonResponse({'success': False, 'message': 'Données d’inspection invalides.'}, status=400)
    measurements = data['measurements']
    if any(not isinstance(measurements.get(key, ''), str) or len(measurements.get(key, '')) > 256
           for key in ('innagein', 'volumein', 'tempin', 'weightin')):
        return JsonResponse({'success': False, 'message': 'Unités de mesure invalides.'}, status=400)
    seals = data.get('seals', [])
    details = data.get('details', [])
    if len(seals) > 100 or len(details) > 100:
        return JsonResponse({'success': False, 'message': 'Trop de lignes dans l’inspection.'}, status=400)
    if not details or (data['inspection_type'] == 'tanker' and not seals):
        return JsonResponse({'success': False, 'message': 'Ajoutez les scellés et les détails requis.'}, status=400)
    if any(not isinstance(item, dict) for item in seals + details):
        return JsonResponse({'success': False, 'message': 'Lignes d’inspection invalides.'}, status=400)
    if any(not isinstance(item.get('number'), str) or not item['number'].strip() or len(item['number']) > 256
           for item in seals):
        return JsonResponse({'success': False, 'message': 'Numéro de scellé invalide.'}, status=400)
    state_values = [item.get('state_id') for item in seals]
    if data['inspection_type'] == 'tanker':
        state_values += [item.get('seal_state_id') for item in details]
    if any(not str(value).isascii() or not str(value).isdecimal() or len(str(value)) > 10 for value in state_values):
        return JsonResponse({'success': False, 'message': 'État de scellé invalide.'}, status=400)
    valid_states = set(SealState.objects.filter(pk__in=state_values).values_list('pk', flat=True))
    if any(int(value) not in valid_states for value in state_values):
        return JsonResponse({'success': False, 'message': 'État de scellé inconnu.'}, status=400)
    if data['inspection_type'] == 'shore':
        product_id = parse_cargo_id(data.get('produit_id'))
        if product_id is None or not Produit.objects.filter(pk=product_id).exists():
            return JsonResponse({'success': False, 'message': 'Produit invalide.'}, status=400)

    try:
        with transaction.atomic():
            c = get_assigned_cargo(request, pk, lock=True)
            if not c.etatInspection:
                return JsonResponse({'success': False, 'message': "Cette cargaison n'est plus en attente d'inspection."}, status=409)
            if not AffectationVille.objects.filter(username=request.user, ville_id=c.entrepot.ville_id).exists():
                return JsonResponse({'success': False, 'message': 'Utilisateur non affecté à cette ville.'}, status=403)
            # Helper for safe float conversion from JSON strings
            def safe_float(val):
                if val is None or val == '':
                    return None
                if isinstance(val, bool):
                    raise ValueError('Nombre invalide')
                number = float(val)
                if not math.isfinite(number) or abs(number) > 1000000000:
                    raise ValueError('Nombre non fini')
                return number

            # 1. Main Inspection Record
            inspection, created = Inspection.objects.get_or_create(idcargaison=c)
            
            inspection.dens = safe_float(measurements.get('dens'))
            inspection.temp = safe_float(measurements.get('temp'))
            if inspection.dens is None or inspection.dens <= 0 or inspection.temp is None:
                raise ValueError('Mesures incomplètes')
            inspection.innagein = measurements.get('innagein')
            inspection.volumein = measurements.get('volumein')
            inspection.tempin = measurements.get('tempin')
            inspection.weightin = measurements.get('weightin')
            
            insp_type = data.get('inspection_type') # 'tanker' or 'shore'
            
            if insp_type == 'shore':
                # Product might change in shore inspection
                prod_id = data.get('produit_id')
                if prod_id:
                    inspection.produit_id = prod_id
            
            inspection.save()
            
            # 2. Seals
            InspectionSeal.objects.filter(idcargaison=c).delete()
            InspectionSeal.objects.bulk_create([
                InspectionSeal(idcargaison=c, manifoldnumber=str(s.get('number') or '')[:256],
                               sealstate_id=int(s['state_id']))
                for s in seals
            ])
            
            # 3. Details (Compartments or ShoreTanks)
            if insp_type == 'shore':
                Compartiment.objects.filter(idinspection=inspection).delete()
                ShoreTank.objects.filter(idinspection=inspection).delete()
                for tank in details:
                    if not isinstance(tank.get('denom'), str) or not tank['denom'].strip() or len(tank['denom']) > 32:
                        raise ValueError('Réservoir invalide')
                    tank_gov = safe_float(tank.get('gov'))
                    if tank_gov is None or tank_gov < 0 or safe_float(tank.get('temp')) is None:
                        raise ValueError('Mesures de réservoir incomplètes')
                ShoreTank.objects.bulk_create([
                    ShoreTank(
                        idinspection=inspection,
                        tankdenombefore=str(t.get('denom') or '')[:32],
                        prodinnagebefore=safe_float(t.get('innage')),
                        fwdeepbefore=safe_float(t.get('fw_deep')),
                        govbefore=safe_float(t.get('gov')),
                        tempbefore=safe_float(t.get('temp')),
                        densitybefore=safe_float(t.get('density'))
                    ) for t in details
                ])
                c.gov_total = c.gsv_total = c.mtv_total = c.mta_total = 0.0
                c.before = True
            else:
                ShoreTank.objects.filter(idinspection=inspection).delete()
                Compartiment.objects.filter(idinspection=inspection).delete()
                compartments = []
                totals = {'gov_total': 0.0, 'gsv_total': 0.0, 'mtv_total': 0.0, 'mta_total': 0.0}
                for comp in details:
                    if not isinstance(comp.get('name'), str) or not comp['name'].strip() or len(comp['name']) > 32:
                        raise ValueError('Compartiment invalide')
                    # Calculations logic replicated from add_inspection_detail
                    # Using current values from inspection object
                    temp_comp = safe_float(comp.get('temp'))
                    gov_comp = safe_float(comp.get('gov'))
                    if temp_comp is None or gov_comp is None or gov_comp < 0:
                        raise ValueError('Mesures de compartiment incomplètes')
                    
                    if inspection.temp is not None and inspection.dens is not None and temp_comp is not None and gov_comp is not None:
                        d15 = densite15(inspection.temp, inspection.dens)
                        vcf_val = vcf(d15, temp_comp)
                        gsv_val = gsv(vcf_val, gov_comp)
                        mtv_val = mtv(gsv_val, d15)
                        mta_val = mta(gsv_val, d15)
                    else:
                        # Fallback if somehow measurements are missing
                        vcf_val = gsv_val = mtv_val = mta_val = 0
                    
                    compartment = Compartiment(
                        idinspection=inspection,
                        compart=str(comp.get('name') or '')[:32],
                        sealNumber=str(comp.get('seal_number') or '')[:30],
                        sealstate_id=int(comp['seal_state_id']),
                        innage=safe_float(comp.get('innage')),
                        gov=gov_comp,
                        tempcomp=temp_comp,
                        vcf=vcf_val,
                        gsv=gsv_val,
                        mtv=mtv_val,
                        mta=mta_val
                    )
                    compartments.append(compartment)
                    totals['gov_total'] += gov_comp or 0
                    totals['gsv_total'] += gsv_val
                    totals['mtv_total'] += mtv_val
                    totals['mta_total'] += mta_val
                Compartiment.objects.bulk_create(compartments)
                for field, value in totals.items():
                    setattr(c, field, value)
                c.before = False
            
            # 4. Finalize
            c.etatInspection = 0
            c.numact = num_cert_inspection(c.entrepot.ville_id)
            c.save(update_fields=['before', 'etatInspection', 'numact', 'gov_total', 'gsv_total', 'mtv_total', 'mta_total'])
            
            log_action(
                request,
                action="INSPECTION_SUBMIT_WIZARD",
                description=f"Inspection soumise via nouveau wizard pour la cargaison {c.idcargaison}. Obs: {str(measurements.get('observations') or '')[:500]}",
                obj=c
            )

            # Summary values for frontend (Logic matching impressionRapport)
            gsv_tanker = c.gsv_total or 0
            gsv_lt = float(c.volume15 or 0)
            gsv_max = max(gsv_tanker, gsv_lt)
            
            mta_tanker = c.mta_total or 0
            mta_lt = float(c.tonnageair or 0)
            mta_max = max(mta_tanker, mta_lt)

            summary = {
                'gov': f"{max(c.gov_total or 0, float(c.volume or 0)):,.3f}",
                'gsv': f"{gsv_max:,.3f}",
                'mta': f"{mta_max:,.3f}",
                'mtv': f"{c.mtv_total or 0:,.3f}",
                'frais': f"{(11 * gsv_max):,.2f}"
            }
            
            return JsonResponse({
                'success': True,
                'message': 'Inspection validée avec succès.',
                'report_url': reverse('rapport', kwargs={'pk': pk}),
                'summary': summary
            })

    except (TypeError, ValueError, KeyError):
        return JsonResponse({'success': False, 'message': "Données d'inspection invalides."}, status=400)
