import base64
import io
import json
import math
from datetime import datetime, timedelta, time

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage
from django.db import IntegrityError, transaction, models
from django.db.models import Q, F, Case, When, Value, CharField, Count, Subquery, OuterRef, Exists
from django.db.models.functions import ExtractMonth, ExtractYear, Coalesce
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.conf import settings
from django.core.cache import cache
import boto3
from django.core.files.storage import default_storage
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache
from django_tables2 import RequestConfig
from django_tables2.export.export import TableExport
from django_tables2.paginators import LazyPaginator
from openpyxl import Workbook

from accounts.models import AffectationVille, AffectationLaboratoire, ListeLaboratoire, MyUser, UserActivityLog
from enreg.certificate_verification import (
    build_certificate_qr_data_uri,
    ensure_certificate_verification_token,
    get_certificate_verification_url,
)
from enreg.certificate_pdf import render_certificate_pdf_content, render_certificate_pdf_response
from .generated_document_storage import generated_document_storage
from enreg.models import (
    TypeUniteTransport, Nationalites, Banques, Voie, Ville, Importateur, Entrepot, Produit, Cargaison,
    Entrepot_echantillon, LaboReception, Resultat, Dechargement, BureauDGDA, Paiement, LiquidationModel,
    Liquidation, SealState, InspectionSeal, Inspection, Compartiment, ShoreTank, Shore, ShoreBefore,
    ShoreAfter, ControlNatureProduit, ParametresProduits, AffectationParametre, ResultatAnalyse, ImpressionResultat
)
from hydrocarbures.celery import app
from celery.result import AsyncResult
from labo.utils import render_to_pdf, render_to_pdf_content
from .codeLabo import generate_labo_code
from .forms import (
    NatureProduitLaboratoire, ReceptionEchantillon, ModificationEchantillon, RapportLabo, Mogas, Gasoil,
    JetA1, PetroleLampant, FiltresDate, CorrectionProduit
)
from .numCq import numCq
from .tables import (
    LaboratoireReception, TableauEchantillonRecu, AffichageAnalyse, AffichageAnalyseRefaire,
    AffichageValidation1, AffichageVal1, DetailsAnalyse, AffichageValidation2, AffichageValidation2Go,
    AffichageTableauImpression, AffichageTableauReImpression, TableEnvoiGo, RapportLaboTable,
    EchantReception, SaisieResultat, AffichageDetailResultat, RapportsLaboratoireReception,
    RapportLaboratoireEnAttenteReception, RapportLaboratoireEnAttenteResultat,
    RapportLaboratoireEnAttenteValidation, RapportLaboratoireEnchPrintedCert, rapportActiviteCQ
)
from .tasks import (
    export_reception_rapports_to_xlsx, generate_certificates_pdf_task,
    generate_impression_report_task,
)
from .impression_report import parse_impression_report_filters
from .reports import get_report_context
import os
import tempfile


# Sending email

# from django.core.mail import send_mail #Sending Email
#

# Class de gestion pouir le laboratoire
import logging
logger = logging.getLogger(__name__)

def idempotency_check(key, timeout=10):
    """
    Check if a key exists in cache. If not, set it and return True.
    If it exists, return False.
    """
    if cache.get(key):
        return False
    cache.set(key, True, timeout)
    return True


def mark_certificate_as_printed(idcargaison):
    """
    Mark a certificate as printed without losing the first print date.
    Returns True when the certificate had already been printed before this call.
    """
    today = timezone.now().date()
    with transaction.atomic():
        records = ImpressionResultat.objects.select_for_update().filter(idcargaison_id=idcargaison)
        if not records.exists():
            ImpressionResultat.objects.create(idcargaison_id=idcargaison, isPrinted=True, printDate=today)
            return False
        already_printed = records.filter(isPrinted=True).exists()
        records.exclude(isPrinted=True).update(isPrinted=True)
        records.filter(printDate__isnull=True).update(printDate=today)
        return already_printed

# Methode d'affichage des echantillons a la reception
@login_required(login_url='login')
@require_GET
def affichageenchantillon(request):
    user = request.user
    if user.role_id not in (1, 4):
        return JsonResponse({"success": False, "error": "Accès refusé."}, status=403)
    allowed_villes = AffectationVille.objects.filter(username_id=user.pk).values('ville_id')
    entrepots = Entrepot.objects.filter(ville_id__in=allowed_villes).order_by('nomentrepot')
    return render(request, 'labo.html', {'entrepots': entrepots})


# If you use these exceptions elsewhere; otherwise remove try/except blocks
# from django.core.paginator import EmptyPage, PageNotAnInteger


@login_required(login_url="login")
@require_POST
def affichageenchantillonResponse(request):
    user = request.user
    user_id = user.id
    role = getattr(user, "role_id", None)

    # Only allowed roles
    if role not in (1, 4):
        return JsonResponse({"success": False, "error": "Forbidden"}, status=403)

    # ---------------------------
    # Read POST payload safely
    # ---------------------------
    def get_payload():
        ct = (request.headers.get("Content-Type") or "").lower()
        if "application/json" in ct:
            try:
                if len(request.body) > 4096:
                    raise ValueError('Requête trop volumineuse.')
                payload = json.loads(request.body.decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError('Filtres invalides.')
                return payload
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError('JSON invalide.') from exc
        # regular form POST
        return request.POST

    try:
        params = get_payload()
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    def _s(key, default=""):
        v = params.get(key, default)
        if v is None:
            return default
        if not isinstance(v, (str, int)) or isinstance(v, bool):
            raise ValueError('Filtre invalide.')
        value = str(v).strip()
        if len(value) > 250:
            raise ValueError('Filtre trop long.')
        return value

    def _i(key, default=0, maximum=1000000):
        value = _s(key, str(default))
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            raise ValueError('Pagination invalide.')
        number = int(value)
        if number > maximum:
            raise ValueError('Pagination trop élevée.')
        return number

    try:
        entrepot_name = _s("entrepot")
        num_dossier = _s("num_dossier")
        num_re = _s("num_re")
        immat = _s("immatriculation")
        qrcode = _s("qrcode")
        f = _s("f")
        search_value = _s("search") or _s("search[value]")
        entrepot_id_param = _s("entrepot_id")
        order_col = _s("order[0][column]") or _s("sort")
        order_dir = (_s("order[0][dir]") or _s("dir", "desc")).lower()
        if order_dir not in ('asc', 'desc'):
            raise ValueError('Tri invalide.')
        def positive_id(value):
            if not value.isascii() or not value.isdecimal() or len(value) > 10:
                raise ValueError('Identifiant numérique invalide.')
            number = int(value)
            if number < 1 or number > 2147483647:
                raise ValueError('Identifiant numérique invalide.')
            return number
        dossier_number = positive_id(num_dossier) if num_dossier else None
        re_number = positive_id(num_re) if num_re else None
        entrepot_id_selected = positive_id(entrepot_id_param) if entrepot_id_param not in ('', 'all', '0') else 0
        search_number = positive_id(search_value) if search_value.isascii() and search_value.isdecimal() else None
        f_number = positive_id(f) if f.isascii() and f.isdecimal() else None
        start = _i('start', 0, 100000)
        length = _i('length', 10, 200)
        if 'page' in params or 'page_size' in params:
            page = _i('page', 1, 1000)
            length = _i('page_size', 10, 200)
            if page < 1 or length < 1:
                raise ValueError('Pagination invalide.')
            start = (page - 1) * length
        if not any((entrepot_name, num_dossier, num_re, immat, qrcode, f, search_value, entrepot_id_selected)):
            raise ValueError('Appliquez au moins un filtre.')
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    # 1. Optimize scoping: Pre-fetch allowed entrepôt IDs to avoid deep joins in the main query
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    # 2. Base QuerySet
    base_scope = Cargaison.objects.filter(
        etat="Echantillonner",
        entrepot_id__in=allowed_entrepot_ids
    )

    qs = base_scope

    # ---------------------------
    # Filters (POST only)
    # ---------------------------
    # Accept both new keys and legacy keys (so frontend variations still work)
    # 3. Apply Filters (using exact matches for numeric fields where possible)
    if entrepot_name:
        qs = qs.filter(nom_entrepot__iexact=entrepot_name)

    if num_dossier:
        qs = qs.filter(numdos=dossier_number)

    if num_re:
        qs = qs.filter(entrepot_echantillon__numrappechauto=re_number)

    if immat:
        qs = qs.filter(immatriculation__icontains=immat)

    if qrcode:
        qs = qs.filter(qrcode__iexact=qrcode)

    if f:
        f_q = Q(immatriculation__icontains=f) | Q(declaration__icontains=f)
        if f_number is not None:
            f_q |= Q(numdos=f_number)
        qs = qs.filter(f_q)

    if entrepot_id_selected > 0:
        qs = qs.filter(entrepot_id=entrepot_id_selected)

    # Optional: generic search text (POST key = search)
    if search_value:
        search_q = Q(nom_entrepot__icontains=search_value) | \
                   Q(immatriculation__icontains=search_value) | \
                   Q(nom_produit__icontains=search_value)

        if search_number is not None:
            search_q |= Q(numdos=search_number) | Q(entrepot_echantillon__numrappechauto=search_number)
        else:
            search_q |= Q(qrcode__iexact=search_value)

        qs = qs.filter(search_q)

    # ---------------------------
    # Ordering (whitelist)
    # ---------------------------
    # Accept either:
    # - DataTables keys: order[0][column], order[0][dir]
    # - Simple keys: sort, dir
    ordering_map = {
        "0": "dateheurecargaison",
        "1": "date_echantillon",
        "2": "nom_entrepot",
        "3": "nom_produit",
        "4": "immatriculation",
        "5": "numdos",
        "6": "entrepot_echantillon__numrappechauto",

        # also allow named sort keys (if frontend sends sort=entrepot etc.)
        "date_entree": "dateheurecargaison",
        "date_echant": "date_echantillon",
        "entrepot": "nom_entrepot",
        "produit": "nom_produit",
        "immat": "immatriculation",
        "dossier": "numdos",
        "re": "entrepot_echantillon__numrappechauto",
    }

    order_field = ordering_map.get(order_col, "date_echantillon")
    if order_dir == "desc":
        order_field = f"-{order_field}"

    qs = qs.order_by(order_field, '-pk')

    # ---------------------------
    # Pagination (POST only)
    # ---------------------------
    # Accept both:
    # - DataTables: start/length
    # - Page style: page/page_size
    if length <= 0:
        return JsonResponse({"success": False, "error": "Pagination invalide."}, status=400)

    # ---------------------------
    # Build response (fast)
    # ---------------------------
    total = base_scope.count()
    filtered = qs.count()

    rows = list(
        qs.values(
            "idcargaison",
            "dateheurecargaison__date",
            "date_echantillon__date",
            "nom_entrepot",
            "nom_produit",
            "immatriculation",
            "numdos",
            "entrepot_echantillon__numrappechauto",
        )[start:start + length]
    )

    # Rename keys for frontend compatibility
    for r in rows:
        r["entrepot_echantillon__dateechantillonage__date"] = r.pop("date_echantillon__date", None)
        r["entrepot__nomentrepot"] = r.pop("nom_entrepot", None)
        r["produit__nomproduit"] = r.pop("nom_produit", None)

    return JsonResponse({
        "success": True,
        "recordsTotal": total,
        "recordsFiltered": filtered,
        "data": rows,
    })


@login_required(login_url='login')
@require_POST
def receptionechantillon(request):
    user = request.user
    if user.role_id not in (1, 4):
        return JsonResponse({'success': False, 'error': 'Accès refusé.'}, status=403)
    if len(request.body) > 2048:
        return JsonResponse({'success': False, 'error': 'Requête trop volumineuse.'}, status=400)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'JSON invalide.'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'success': False, 'error': 'Données invalides.'}, status=400)
    raw_pk = data.get('idcargaison')
    pk_text = str(raw_pk) if isinstance(raw_pk, (str, int)) and not isinstance(raw_pk, bool) else ''
    if not pk_text.isascii() or not pk_text.isdecimal() or len(pk_text) > 10:
        return JsonResponse({'success': False, 'error': 'Identifiant invalide.'}, status=400)
    pk = int(pk_text)
    if pk < 1 or pk > 2147483647:
        return JsonResponse({'success': False, 'error': 'Identifiant invalide.'}, status=400)

    allowed_entrepots = Entrepot.objects.filter(
        ville__affectationville__username_id=user.pk
    ).values('identrepot')
    try:
        with transaction.atomic():
            cargo = Cargaison.objects.filter(
                pk=pk, entrepot_id__in=allowed_entrepots
            ).select_related('entrepot').select_for_update().first()
            if cargo is None:
                return JsonResponse({'success': False, 'error': 'Cargaison introuvable.'}, status=404)
            if cargo.etat != 'Echantillonner':
                return JsonResponse({'success': False, 'error': 'Échantillon déjà traité.'}, status=409)
            sample = Entrepot_echantillon.objects.filter(pk=pk).first()
            if sample is None:
                return JsonResponse({'success': False, 'error': 'Échantillon introuvable.'}, status=409)
            if LaboReception.objects.filter(pk=pk).exists():
                return JsonResponse({'success': False, 'error': 'Échantillon déjà réceptionné.'}, status=409)

            # A city lock serializes both monthly and annual sequence allocation.
            Ville.objects.select_for_update().get(pk=cargo.entrepot.ville_id)
            now = timezone.now()
            numcertificatqualite = numCq(cargo.entrepot.ville_id)
            codelabo = generate_labo_code(cargo.entrepot.ville_id)

            cargo.etat = 'Analyse Labo en cours'
            cargo.save(update_fields=['etat'])
            sample.idcargaison = cargo
            LaboReception.objects.create(
                idcargaison=sample,
                codelabo=codelabo,
                numcertificatqualite=numcertificatqualite,
                datereceptionlabo=now,
            )
            UserActivityLog.objects.create(
                user=user,
                action='Sample receiving acknowledgement',
                object_id=str(pk),
                description=f'User {user.get_full_name()} confirmed reception of sample for record {pk}. Assigned code: {codelabo}',
            )
    except IntegrityError:
        return JsonResponse({'success': False, 'error': 'Échantillon déjà réceptionné.'}, status=409)
    return JsonResponse({'success': True, 'codeLabo': codelabo})


# Modification echantillone receptionner
@login_required(login_url='login')
def modification(request):
    user = request.user
    id = user.id
    role = user.role_id
    if role == 1 or role == 4:
        if request.method == 'POST':
            pk = request.POST['pk']
            c = LaboReception.objects.get(idcargaison=pk)
            e = Entrepot_echantillon.objects.get(idcargaison=pk)
            codelabo = request.POST['codelabo']
            datereceptionlabo = request.POST['datereception']
            dateprelevement = request.POST['dateprelevement']
            c.codelabo = codelabo
            c.datereceptionlabo = datereceptionlabo
            c.save(update_fields=['codelabo', 'datereceptionlabo'])
            e.dateechantillonage = dateprelevement
            e.save(update_fields=['dateechantillonage'])
            response = {'valid': True}
            return JsonResponse(response, status=200)
    else:
        return redirect('logout')


# Methode de recherche par qrcode avec scanner
@login_required(login_url='login')
def rechercheqrcode(request):
    user = request.user
    role = user.role_id

    if role not in (1, 4):
        return redirect('logout')

    # Optimized scoping
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)

    q = request.GET.get('q', '').strip()
    if not q:
        return redirect('labo')

    form = ReceptionEchantillon()
    form1 = ModificationEchantillon()

    # Query for samples to receive
    qs1 = Entrepot_echantillon.objects.filter(
        idcargaison__qrcode=q,
        idcargaison__etat="Echantillonner",
        idcargaison__entrepot_id__in=allowed_entrepot_ids
    )
    table = LaboratoireReception(qs1, prefix='1_')

    # Query for received samples
    qs = LaboReception.objects.filter(
        idcargaison__idcargaison__etat="Analyse Labo en cours",
        idcargaison__idcargaison__entrepot_id__in=allowed_entrepot_ids
    ).order_by('-datereceptionlabo')
    table1 = TableauEchantillonRecu(qs, prefix='2_')

    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 21}).configure(table1)

    return render(request, 'labo.html', {
        'labo': table,
        'labo1': table1,
        'form': form,
        'form1': form1,
    })


# Recherche du code Labo
@login_required(login_url='login')
def recherchecode(request):
    user = request.user
    role = user.role_id

    if role not in (1, 4):
        return redirect('logout')

    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)

    q = request.GET.get('q', '').strip()
    if not q:
        return redirect('labo')

    form1 = ModificationEchantillon()
    form = ReceptionEchantillon()

    qs = Entrepot_echantillon.objects.filter(
        idcargaison__etat="Echantillonner",
        idcargaison__entrepot_id__in=allowed_entrepot_ids
    ).order_by('-dateechantillonage')
    table = LaboratoireReception(qs)

    qs1 = LaboReception.objects.filter(
        idcargaison__idcargaison__etat="Analyse Labo en cours",
        idcargaison__idcargaison__entrepot_id__in=allowed_entrepot_ids,
        codelabo=q
    ).order_by('-datereceptionlabo')
    table1 = TableauEchantillonRecu(qs1, prefix='2_')

    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 21}).configure(table1)

    return render(request, 'labo.html', {
        'labo': table,
        'labo1': table1,
        'form': form,
        'form1': form1,
    })


# Class de gestion des analyses au Laboratoire
class GestionAnalyse():
    # Fontion affichage tableau encodage des resultat Labo
    @login_required(login_url='login')
    def affichageanalyse(request):
        user = request.user
        role = user.role_id
        if role == 5 or role == 1:
            form = CorrectionProduit()
            
            # Optimized scoping
            allowed_entrepot_ids = Entrepot.objects.filter(
                ville__affectationville__username_id=user.id
            ).values_list('identrepot', flat=True)
            
            count = Cargaison.objects.filter(
                etat='Refaire',
                entrepot_id__in=allowed_entrepot_ids
            ).count()

            context = {
                'count': count,
                'form': form
            }
            return render(request, 'labo_analyse.html', context)
        else:
            return redirect('logout')

    # Fonction de recherche pour encodage résultat
    @login_required(login_url='login')
    def rechercheencodage1(request):
        user = request.user
        id = user.id
        role = user.role_id
        ville = AffectationVille.objects.get(username_id=id)
        v = ville.ville_id

        if role == 5 or role == 1:
            q = request.GET.get('codelabo')
            if q == "":
                return redirect('analyse')
            else:
                qs = LaboReception.objects.filter(idcargaison__idcargaison__etat='Analyse Labo en cours',
                                                  idcargaison__idcargaison__entrepot__ville=v, codelabo=q).order_by(
                    '-datereceptionlabo')
                table1 = AffichageAnalyse(qs, prefix='1_')
                qs2 = LaboReception.objects.filter(idcargaison__idcargaison__etat='Refaire',
                                                   idcargaison__idcargaison__entrepot__ville=v).order_by(
                    '-datereceptionlabo')
                table2 = AffichageAnalyseRefaire(qs2, prefix='2_')

                RequestConfig(request, paginate={"per_page": 15}).configure(
                    table1)
                RequestConfig(request, paginate={"per_page": 15}).configure(
                    table2)

                return render(request, 'labo_analyse.html', {
                    'analyse': table1,
                    'refaire': table2,
                })
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def rechercheencodage2(request):
        user = request.user
        id = user.id
        role = user.role_id
        ville = AffectationVille.objects.get(username_id=id)
        v = ville.ville_id

        if role == 5 or role == 1:
            q = request.GET.get('codelabo')
            if q == "":
                return redirect('analyse')
            else:
                qs = LaboReception.objects.filter(idcargaison__idcargaison__etat='Analyse Labo en cours',
                                                  idcargaison__idcargaison__entrepot__ville=v).order_by(
                    '-datereceptionlabo')
                table1 = AffichageAnalyse(qs, prefix='1_')
                qs2 = LaboReception.objects.filter(idcargaison__idcargaison__etat='Refaire',
                                                   idcargaison__idcargaison__entrepot__ville=v, codelabo=q).order_by(
                    '-datereceptionlabo')
                table2 = AffichageAnalyseRefaire(qs2, prefix='2_')

                RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(
                    table1)
                RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(
                    table2)

                return render(request, 'labo_analyse.html', {
                    'analyse': table1,
                    'refaire': table2,
                })
        else:
            return redirect('logout')

    # Fontion pour encodage des resulats labo
    @login_required(login_url='login')
    def encodageresultat(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 5 or role == 1:
            form = ResultatAnalyse()
            if request.method == 'POST':
                aspect = request.POST['aspect']
                odeur = request.POST['odeur']
                couleursaybolt = request.POST['couleursaybolt']
                couleurastm = request.POST['couleurastm']
                aciditetotal = request.POST['aciditetotal']
                soufre = request.POST['soufre']
                soufremercaptan = request.POST['soufremercaptan']
                docteurtest = request.POST['docteurtest']
                massevolumique = request.POST['massevolumique']
                distillation = request.POST['distillation']
                distillation10 = request.POST['distillation10']
                distillation20 = request.POST['distillation20']
                distillation50 = request.POST['distillation50']
                distillation90 = request.POST['distillation90']
                pointinitial = request.POST['pointinitial']
                pointfinal = request.POST['pointfinal']
                pointeclair = request.POST['pointeclair']
                pointfumee = request.POST['pointfumee']
                freezingpoint = request.POST['freezingpoint']
                residu = request.POST['residu']
                perte = request.POST['perte']
                viscosite = request.POST['viscosite']
                pointinflammabilite = request.POST['pointinflammabilite']
                pointecoulement = request.POST['pointecoulement']
                teneureau = request.POST['teneureau']
                sediment = request.POST['sediment']
                corrosion = request.POST['corrosion']
                conductivite = request.POST['conductivite']
                pourcent10 = request.POST['pourcent10']
                pourcent20 = request.POST['pourcent20']
                pourcent50 = request.POST['pourcent50']
                pourcent70 = request.POST['pourcent70']
                pourcent90 = request.POST['pourcent90']
                difftemperature = request.POST['difftemperature']
                tensionvapeur = request.POST['tensionvapeur']
                plomb = request.POST['plomb']
                indiceoctane = request.POST['indiceoctane']
                vol10 = request.POST['vol10']
                vol20 = request.POST['vol20']
                vol30 = request.POST['vol30']
                vol40 = request.POST['vol40']
                vol50 = request.POST['vol50']
                vol60 = request.POST['vol60']
                vol70 = request.POST['vol70']
                vol80 = request.POST['vol80']
                vol90 = request.POST['vol90']
                indicecetane = request.POST['indicecetane']
                densite = request.POST['densite']
                recuperation362 = request.POST['recuperation362']
                cendre = request.POST['cendre']

                # Gestion des cles etrangeres
                a = LaboReception.objects.get(idcargaison=pk)
                b = Cargaison.objects.get(idcargaison=pk)
                b.etat = "Validation en cours 1"
                b.save(update_fields=['etat'])

                p = Resultat(idcargaison=a, aspect=aspect, odeur=odeur, couleursaybolt=couleursaybolt,
                             couleurastm=couleurastm, aciditetotal=aciditetotal, soufre=soufre,
                             soufremercaptan=soufremercaptan,
                             docteurtest=docteurtest, massevolumique=massevolumique, distillation=distillation,
                             distillation10=distillation10,
                             distillation20=distillation20, distillation50=distillation50,
                             distillation90=distillation90,
                             pointinitial=pointinitial, pointfinal=pointfinal, pointeclair=pointeclair,
                             pointfumee=pointfumee,
                             freezingpoint=freezingpoint, residu=residu, perte=perte, viscosite=viscosite,
                             pointinflammabilite=pointinflammabilite,
                             pointecoulement=pointecoulement, teneureau=teneureau, sediment=sediment,
                             corrosion=corrosion, conductivite=conductivite,
                             pourcent10=pourcent10, pourcent20=pourcent20, pourcent50=pourcent50, pourcent70=pourcent70,
                             pourcent90=pourcent90,
                             difftemperature=difftemperature, tensionvapeur=tensionvapeur, plomb=plomb,
                             indicecetane=indicecetane,
                             indiceoctane=indiceoctane, vol10=vol10, vol20=vol20, vol30=vol30, vol40=vol40, vol50=vol50,
                             vol60=vol60, vol70=vol70,
                             vol80=vol80, vol90=vol90, densite=densite, recuperation362=recuperation362, cendre=cendre)
                p.save()
                return redirect('analyse')
            else:
                form = ResultatAnalyse()
                return render(request, 'labo_analyse_form.html', {'form': form})
        else:
            return redirect('logout')

    # Fonction pour encodage type produit MOGAS
    @login_required(login_url='login')
    def encodagemogas(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            form = Mogas()
            if request.method == 'POST':
                formSave = Mogas(request.POST)
                if formSave.is_valid():
                    aspect = formSave.cleaned_data['aspect']
                    odeur = formSave.cleaned_data['odeur']
                    couleursaybolt = formSave.cleaned_data['couleursaybolt']
                    soufre = formSave.cleaned_data['soufre']
                    distillation = formSave.cleaned_data['distillation']
                    pointfinal = formSave.cleaned_data['pointfinal']
                    residu = formSave.cleaned_data['residu']
                    corrosion = formSave.cleaned_data['corrosion']
                    pourcent10 = formSave.cleaned_data['pourcent10']
                    pourcent20 = formSave.cleaned_data['pourcent20']
                    pourcent50 = formSave.cleaned_data['pourcent50']
                    pourcent70 = formSave.cleaned_data['pourcent70']
                    pourcent90 = formSave.cleaned_data['pourcent90']
                    tensionvapeur = formSave.cleaned_data['tensionvapeur']
                    difftemperature = formSave.cleaned_data['difftemperature']
                    plomb = formSave.cleaned_data['plomb']
                    indiceoctane = formSave.cleaned_data['indiceoctane']
                    massevolumique15 = formSave.cleaned_data['massevolumique15']
                    dateimpression = today

                    # Gestion des cles etrangeres
                    a = LaboReception.objects.get(idcargaison=pk)

                    b = Cargaison.objects.get(idcargaison=pk)
                    b.produit_id = 1
                    b.etat = "Validation en cours 1"
                    b.save(update_fields=['etat', 'produit_id'])

                    p = Resultat(idcargaison=a, aspect=aspect, odeur=odeur, couleursaybolt=couleursaybolt,
                                 soufre=soufre,
                                 distillation=distillation, pointfinal=pointfinal,
                                 residu=residu, corrosion=corrosion, pourcent10=pourcent10, pourcent20=pourcent20,
                                 pourcent50=pourcent50, pourcent70=pourcent70, pourcent90=pourcent90,
                                 tensionvapeur=tensionvapeur, difftemperature=difftemperature, plomb=plomb,
                                 indiceoctane=indiceoctane, massevolumique15=massevolumique15,
                                 dateimpression=dateimpression)
                    p.save()

                    # Getting Parameters ID
                    #
                    #
                    #
                    #
                    # m = Produit.objects.get(idproduit=b.produit_id)
                    #
                    # n = ResultatAnalyse(idcargaison=b,)

                    return redirect(url)
                return redirect(url)
            else:
                form = Mogas()
                nom = 'MOGAS'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fontion pour Re-encodage type produit MOGAS
    @login_required(login_url='login')
    def encodagemogasr(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:

            form = Mogas()
            now = datetime.today()
            today = now.date()
            if request.method == 'POST':
                formSave = Mogas(request.POST)
                aspect = request.POST['aspect']
                odeur = request.POST['odeur']
                couleursaybolt = request.POST['couleursaybolt']
                soufre = request.POST['soufre']
                distillation = request.POST['distillation']
                pointfinal = request.POST['pointfinal']
                residu = request.POST['residu']
                corrosion = request.POST['corrosion']
                pourcent10 = request.POST['pourcent10']
                pourcent20 = request.POST['pourcent20']
                pourcent50 = request.POST['pourcent50']
                pourcent70 = request.POST['pourcent70']
                pourcent90 = request.POST['pourcent90']
                tensionvapeur = request.POST['tensionvapeur']
                difftemperature = request.POST['difftemperature']
                plomb = request.POST['plomb']
                indiceoctane = request.POST['indiceoctane']
                massevolumique15 = request.POST['massevolumique15']
                dateimpression = today

                # Gestion des cles etrangeres
                a = LaboReception.objects.get(idcargaison=pk)

                b = Cargaison.objects.get(idcargaison=pk)
                b.produit_id = 1
                b.etat = "Validation en cours 1"
                b.save(update_fields=['etat', 'produit_id'])

                p = Resultat.objects.get(idcargaison_id=pk)
                p.aspect = aspect
                p.odeur = odeur
                p.couleursaybolt = couleursaybolt
                p.soufre = soufre
                p.residu = residu
                p.corrosion = corrosion
                p.pourcent10 = pourcent10
                p.distillation = distillation
                p.pointfinal = pointfinal
                p.pourcent20 = pourcent20
                p.pourcent50 = pourcent50
                p.pourcent70 = pourcent70
                p.pourcent90 = pourcent90
                p.tensionvapeur = tensionvapeur
                p.difftemperature = difftemperature
                p.plomb = plomb
                p.indiceoctane = indiceoctane
                p.massevolumique15 = massevolumique15
                p.dateimpression = dateimpression

                p.save(
                    update_fields=['aspect', 'odeur', 'couleursaybolt', 'soufre', 'residu', 'corrosion', 'pourcent10',
                                   'distillation', 'pointfinal',
                                   'pourcent20', 'pourcent50', 'pourcent70', 'pourcent90', 'tensionvapeur',
                                   'difftemperature',
                                   'plomb', 'indiceoctane', 'massevolumique15', 'dateimpression'])

                return redirect(url)
            else:
                form = Mogas()
                nom = 'MOGAS'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fontion pour encodage type produit GASOIL
    @login_required(login_url='login')
    def encodagegasoil(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            if request.method == 'POST':
                formSave = Gasoil(request.POST)
                if formSave.is_valid():
                    couleurastm = formSave.cleaned_data['couleurastm']
                    aciditetotal = formSave.cleaned_data['aciditetotal']
                    soufre = formSave.cleaned_data['soufre']
                    massevolumique = formSave.cleaned_data['massevolumique']
                    massevolumique15 = formSave.cleaned_data['massevolumique15']
                    pointinitial = formSave.cleaned_data['pointinitial']
                    distillation10 = formSave.cleaned_data['distillation10']
                    distillation20 = formSave.cleaned_data['distillation20']
                    distillation50 = formSave.cleaned_data['distillation50']
                    distillation90 = formSave.cleaned_data['distillation90']
                    pointfinal = formSave.cleaned_data['pointfinal']
                    pointeclair = formSave.cleaned_data['pointeclair']
                    viscosite = formSave.cleaned_data['viscosite']
                    pointecoulement = formSave.cleaned_data['pointecoulement']
                    teneureau = formSave.cleaned_data['teneureau']
                    sediment = formSave.cleaned_data['sediment']
                    corrosion = formSave.cleaned_data['corrosion']
                    indicecetane = formSave.cleaned_data['indicecetane']

                    recuperation362 = formSave.cleaned_data['recuperation362']
                    cendre = formSave.cleaned_data['cendre']
                    dateimpression = today

                    # Gestion des cles etrangeres
                    a = LaboReception.objects.get(idcargaison=pk)
                    b = Cargaison.objects.get(idcargaison=pk)
                    b.produit_id = 2
                    b.etat = "Validation en cours 1"
                    b.save(update_fields=['etat', 'produit_id'])

                    p = Resultat(idcargaison=a, couleurastm=couleurastm, aciditetotal=aciditetotal, soufre=soufre,
                                 pointinitial=pointinitial,
                                 massevolumique=massevolumique, massevolumique15=massevolumique15,
                                 distillation10=distillation10, distillation20=distillation20,
                                 distillation50=distillation50, distillation90=distillation90,
                                 pointfinal=pointfinal, pointeclair=pointeclair, viscosite=viscosite,
                                 pointecoulement=pointecoulement, teneureau=teneureau,
                                 sediment=sediment, corrosion=corrosion, indicecetane=indicecetane,
                                 recuperation362=recuperation362, cendre=cendre, dateimpression=dateimpression)
                    p.save()
                    return redirect(url)
                return redirect(url)
            else:
                form = Gasoil()
                nom = 'GASOIL'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fontion pour Re-encodage type produit GASOIL
    @login_required(login_url='login')
    def encodagegasoilr(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            form = Gasoil()
            if request.method == 'POST':
                couleurastm = request.POST['couleurastm']
                aciditetotal = request.POST['aciditetotal']
                soufre = request.POST['soufre']
                massevolumique = request.POST['massevolumique']
                massevolumique15 = request.POST['massevolumique15']
                pointinitial = request.POST['pointinitial']
                distillation10 = request.POST['distillation10']
                distillation20 = request.POST['distillation20']
                distillation50 = request.POST['distillation50']
                distillation90 = request.POST['distillation90']
                pointfinal = request.POST['pointfinal']
                pointeclair = request.POST['pointeclair']
                viscosite = request.POST['viscosite']
                pointecoulement = request.POST['pointecoulement']
                teneureau = request.POST['teneureau']
                sediment = request.POST['sediment']
                corrosion = request.POST['corrosion']
                indicecetane = request.POST['indicecetane']

                recuperation362 = request.POST['recuperation362']
                cendre = request.POST['cendre']
                dateimpression = today

                # Gestion des cles etrangeres
                a = LaboReception.objects.get(idcargaison=pk)
                b = Cargaison.objects.get(idcargaison=pk)
                b.produit_id = 2
                b.etat = "Validation en cours 1"
                b.save(update_fields=['etat', 'produit_id'])

                p = Resultat.objects.get(idcargaison=pk)
                p.couleurastm = couleurastm
                p.aciditetotal = aciditetotal
                p.soufre = soufre
                p.massevolumique = massevolumique
                p.massevolumique15 = massevolumique15
                p.pointinitial = pointinitial
                p.distillation10 = distillation10
                p.distillation20 = distillation20
                p.distillation50 = distillation50
                p.distillation90 = distillation90
                p.pointfinal = pointfinal
                p.pointeclair = pointeclair
                p.viscosite = viscosite
                p.pointecoulement = pointecoulement
                p.teneureau = teneureau
                p.sediment = sediment
                p.corrosion = corrosion
                p.indicecetane = indicecetane
                p.recuperation362 = recuperation362
                p.cendre = cendre
                p.dateimpression = dateimpression

                p.save(update_fields=['couleurastm', 'aciditetotal', 'soufre', 'massevolumique', 'massevolumique15',
                                      'distillation10', 'distillation20', 'distillation50', 'pointinitial',
                                      'distillation90', 'pointfinal', 'pointeclair', 'viscosite', 'pointecoulement',
                                      'teneureau', 'sediment', 'corrosion',
                                      'indicecetane', 'recuperation362', 'cendre', 'dateimpression'])

                return redirect(url)
            else:
                form = Gasoil()
                nom = 'GASOIL'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fontion pour encodage type produit JETA1
    @login_required(login_url='login')
    def encodagejeta1(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            if request.method == 'POST':
                formSave = JetA1(request.POST)
                if formSave.is_valid():
                    aspect = formSave.cleaned_data['aspect']
                    couleursaybolt = formSave.cleaned_data['couleursaybolt']
                    aciditetotal = formSave.cleaned_data['aciditetotal']
                    soufre = formSave.cleaned_data['soufre']
                    soufremercaptan = formSave.cleaned_data['soufremercaptan']
                    docteurtest = formSave.cleaned_data['docteurtest']
                    # distillation = formSave.cleaned_data['distillation']
                    pointinitial = formSave.cleaned_data['pointinitial']
                    pointfinal = formSave.cleaned_data['pointfinal']
                    pointfumee = formSave.cleaned_data['pointfumee']
                    pointeclair = formSave.cleaned_data['pointeclair']
                    freezingpoint = formSave.cleaned_data['freezingpoint']
                    residu = formSave.cleaned_data['residu']
                    perte = formSave.cleaned_data['perte']
                    massevolumique15 = formSave.cleaned_data['massevolumique15']
                    viscosite = formSave.cleaned_data['viscosite']
                    pointinflammabilite = formSave.cleaned_data['pointinflammabilite']
                    teneureau = formSave.cleaned_data['teneureau']
                    corrosion = formSave.cleaned_data['corrosion']
                    conductivite = formSave.cleaned_data['conductivite']
                    vol10 = formSave.cleaned_data['vol10']
                    vol90 = formSave.cleaned_data['vol90']
                    dateimpression = today

                    # Gestion des cles etrangeres
                    a = LaboReception.objects.get(idcargaison=pk)
                    b = Cargaison.objects.get(idcargaison=pk)
                    b.produit_id = 3
                    b.etat = "Validation en cours 1"
                    b.save(update_fields=['etat', 'produit_id'])

                    p = Resultat(idcargaison=a, aspect=aspect, couleursaybolt=couleursaybolt, aciditetotal=aciditetotal,
                                 soufre=soufre, soufremercaptan=soufremercaptan, docteurtest=docteurtest,
                                 pointfinal=pointfinal, pointinitial=pointinitial, pointeclair=pointeclair,
                                 pointfumee=pointfumee, freezingpoint=freezingpoint, residu=residu, perte=perte,
                                 massevolumique15=massevolumique15, viscosite=viscosite,
                                 pointinflammabilite=pointinflammabilite, teneureau=teneureau, corrosion=corrosion,
                                 conductivite=conductivite,
                                 vol10=vol10, vol90=vol90, dateimpression=dateimpression
                                 )
                    p.save()
                    return redirect(url)
                return redirect(url)
            else:
                form = JetA1()
                nom = 'JET A1'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fontion pour Re-encodage type produit JETA1
    @login_required(login_url='login')
    def encodagejeta1r(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            if request.method == 'POST':
                aspect = request.POST['aspect']
                couleursaybolt = request.POST['couleursaybolt']
                aciditetotal = request.POST['aciditetotal']
                soufre = request.POST['soufre']
                soufremercaptan = request.POST['soufremercaptan']
                docteurtest = request.POST['docteurtest']
                # distillation = request.POST['distillation']
                pointinitial = request.POST['pointinitial']
                pointfinal = request.POST['pointfinal']
                pointfumee = request.POST['pointfumee']
                pointeclair = request.POST['pointeclair']
                freezingpoint = request.POST['freezingpoint']
                residu = request.POST['residu']
                perte = request.POST['perte']
                massevolumique15 = request.POST['massevolumique15']
                viscosite = request.POST['viscosite']
                pointinflammabilite = request.POST['pointinflammabilite']
                teneureau = request.POST['teneureau']
                corrosion = request.POST['corrosion']
                conductivite = request.POST['conductivite']
                vol10 = request.POST['vol10']
                vol90 = request.POST['vol90']
                dateimpression = today

                # Gestion des cles etrangeres
                a = LaboReception.objects.get(idcargaison=pk)
                b = Cargaison.objects.get(idcargaison=pk)
                b.produit_id = 3
                b.etat = "Validation en cours 1"
                b.save(update_fields=['etat', 'produit_id'])

                p = Resultat.objects.get(idcargaison=pk)
                p.aspect = aspect
                p.couleursaybolt = couleursaybolt
                p.aciditetotal = aciditetotal
                p.soufre = soufre
                p.soufremercaptan = soufremercaptan
                p.docteurtest = docteurtest
                p.pointfinal = pointfinal
                p.pointinitial = pointinitial
                p.pointeclair = pointeclair
                p.pointfumee = pointfumee
                p.freezingpoint = freezingpoint
                p.residu = residu
                p.perte = perte
                p.massevolumique15 = massevolumique15
                p.viscosite = viscosite
                p.pointinflammabilite = pointinflammabilite
                p.teneureau = teneureau
                p.corrosion = corrosion
                p.conductivite = conductivite
                p.vol10 = vol10
                p.vol90 = vol90
                p.dateimpression = dateimpression

                p.save(update_fields=['aspect', 'couleursaybolt', 'aciditetotal', 'soufre', 'soufremercaptan',
                                      'docteurtest', 'pointfinal', 'pointinitial',
                                      'pointeclair', 'pointfumee', 'freezingpoint', 'residu', 'perte',
                                      'massevolumique15', 'viscosite', 'pointinflammabilite',
                                      'teneureau', 'corrosion', 'conductivite', 'vol10', 'vol90', 'dateimpression'])

                return redirect(url)
            else:
                form = JetA1()
                nom = 'JET A1'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fonction pour encodage type produit Petrole
    @login_required(login_url='login')
    def encodagepetrole(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            if request.method == 'POST':
                formSave = PetroleLampant(request.POST)
                if formSave.is_valid():
                    aspect = request.POST['aspect']
                    couleursaybolt = request.POST['couleursaybolt']
                    aciditetotal = request.POST['aciditetotal']
                    soufre = request.POST['soufre']
                    soufremercaptan = request.POST['soufremercaptan']
                    docteurtest = request.POST['docteurtest']
                    # distillation = request.POST['distillation']
                    pointinitial = request.POST['pointinitial']
                    pointfinal = request.POST['pointfinal']
                    pointfumee = request.POST['pointfumee']
                    pointeclair = request.POST['pointeclair']
                    freezingpoint = request.POST['freezingpoint']
                    residu = request.POST['residu']
                    perte = request.POST['perte']
                    massevolumique15 = request.POST['massevolumique15']
                    viscosite = request.POST['viscosite']
                    pointinflammabilite = request.POST['pointinflammabilite']
                    teneureau = request.POST['teneureau']
                    corrosion = request.POST['corrosion']
                    conductivite = request.POST['conductivite']
                    vol10 = request.POST['vol10']
                    vol90 = request.POST['vol90']
                    dateimpression = today

                    # Gestion des cles etrangeres
                    a = LaboReception.objects.get(idcargaison=pk)
                    b = Cargaison.objects.get(idcargaison=pk)
                    b.etat = "Validation en cours 1"
                    b.produit_id = 4
                    b.save(update_fields=['etat', 'produit_id'])

                    p = Resultat(idcargaison=a, aspect=aspect, couleursaybolt=couleursaybolt, aciditetotal=aciditetotal,
                                 soufre=soufre, soufremercaptan=soufremercaptan, docteurtest=docteurtest,
                                 pointfinal=pointfinal, pointinitial=pointinitial, pointeclair=pointeclair,
                                 pointfumee=pointfumee, freezingpoint=freezingpoint, residu=residu, perte=perte,
                                 massevolumique15=massevolumique15, viscosite=viscosite,
                                 pointinflammabilite=pointinflammabilite, teneureau=teneureau, corrosion=corrosion,
                                 conductivite=conductivite,
                                 vol10=vol10, vol90=vol90, dateimpression=dateimpression
                                 )
                    p.save()
                    return redirect(url)
                return redirect(url)
            else:
                form = PetroleLampant()
                nom = 'PETROLE'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')

    # Fonction pour Re-encodage type produit Petrole
    @login_required(login_url='login')
    def encodagepetroler(request, pk):
        user = request.user
        id = user.id
        role = user.role_id

        url = request.session['url']
        td = datetime.today()
        today = td.date()

        if role == 5 or role == 1:
            if request.method == 'POST':
                aspect = request.POST['aspect']
                couleursaybolt = request.POST['couleursaybolt']
                aciditetotal = request.POST['aciditetotal']
                soufre = request.POST['soufre']
                soufremercaptan = request.POST['soufremercaptan']
                docteurtest = request.POST['docteurtest']
                # distillation = request.POST['distillation']
                pointinitial = request.POST['pointinitial']
                pointfinal = request.POST['pointfinal']
                pointfumee = request.POST['pointfumee']
                pointeclair = request.POST['pointeclair']
                freezingpoint = request.POST['freezingpoint']
                residu = request.POST['residu']
                perte = request.POST['perte']
                massevolumique15 = request.POST['massevolumique15']
                viscosite = request.POST['viscosite']
                pointinflammabilite = request.POST['pointinflammabilite']
                teneureau = request.POST['teneureau']
                corrosion = request.POST['corrosion']
                conductivite = request.POST['conductivite']
                vol10 = request.POST['vol10']
                vol90 = request.POST['vol90']
                dateimpression = today

                # Gestion des cles etrangeres
                a = LaboReception.objects.get(idcargaison=pk)
                b = Cargaison.objects.get(idcargaison=pk)
                b.produit_id = 4
                b.etat = "Validation en cours 1"
                b.save(update_fields=['etat', 'produit_id'])

                p = Resultat.objects.get(idcargaison=pk)
                p.aspect = aspect
                p.couleursaybolt = couleursaybolt
                p.aciditetotal = aciditetotal
                p.soufre = soufre
                p.soufremercaptan = soufremercaptan
                p.docteurtest = docteurtest
                p.pointfinal = pointfinal
                p.pointinitial = pointinitial
                p.pointeclair = pointeclair
                p.pointfumee = pointfumee
                p.freezingpoint = freezingpoint
                p.residu = residu
                p.perte = perte
                p.massevolumique15 = massevolumique15
                p.viscosite = viscosite
                p.pointinflammabilite = pointinflammabilite
                p.teneureau = teneureau
                p.corrosion = corrosion
                p.conductivite = conductivite
                p.vol10 = vol10
                p.vol90 = vol90
                p.dateimpression = dateimpression

                p.save(update_fields=['aspect', 'couleursaybolt', 'aciditetotal', 'soufre', 'soufremercaptan',
                                      'docteurtest', 'pointfinal', 'pointinitial',
                                      'pointeclair', 'pointfumee', 'freezingpoint', 'residu', 'perte',
                                      'massevolumique15', 'viscosite', 'pointinflammabilite',
                                      'teneureau', 'corrosion', 'conductivite', 'vol10', 'vol90', 'dateimpression'])

                return redirect(url)
            else:
                form = PetroleLampant()
                nom = 'PETROLE'
                return render(request, 'labo_analyse_form.html', {
                    'form': form,
                    'nom': nom,
                })
        else:
            return redirect('logout')


# Class gestion des validations au niveau du labo
class GestionValidation():
    # Fonction affichage des resultats sur Validation 1
    @login_required(login_url='login')
    def affichagetableauvalidation1(request):
        user = request.user
        role = user.role_id
        if role in (5, 1, 6):
            request.session['url'] = request.get_full_path()
            return render(request, 'labo_validation1.html', {'can_decide': role in (1, 6)})
        else:
            return redirect('logout')

    # Fonction encodage du code Labo
    @login_required(login_url='login')
    def codecertificat(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        url = request.session['url']
        if role == 5 or role == 1 or role == 6:
            if request.method == 'POST':
                numcertificatqualite = request.POST['numcertificatqualite']
                c = LaboReception.objects.get(idcargaison=pk)
                c.numcertificatqualite = numcertificatqualite
                c.save()

                return redirect(url)
            else:
                return redirect(url)
        else:
            return redirect('logout')

    # Fontion affichage des rapports en HTML avant conversion en PDF
    @login_required(login_url='login')
    def affichagerapportpdf(request, pk):
        user = request.user
        id = user.id

        # Get Town du point de dechargement pour l'attribution automatique des numeros
        c = Cargaison.objects.get(idcargaison=pk)
        c = c.entrepot_id
        c = Entrepot.objects.get(identrepot=c)
        ville = c.ville_id

        print(ville)
        # ville = AffectationVille.objects.get(username_id=id)
        # ville = ville.ville_id
        province = Ville.objects.get(idville=ville)
        province = province.province
        province = province.upper()
        role = user.role_id

        if role == 5 or role == 1 or role == 6 or role == "v2":
            cargaison = Cargaison.objects.get(idcargaison=pk)
            return render_certificate_pdf_response(
                cargaison=cargaison,
                request=request,
                province=province,
                date_impression_document=timezone.localdate(),
            )
            # Récuperation des dates
            cargaison = Cargaison.objects.get(idcargaison=pk)
            if cargaison.date_reception_labo:
                mois = cargaison.date_reception_labo.month
                annee = cargaison.date_reception_labo.year
            else:
                # Fallback to current date or handle missing date
                mois = datetime.today().month
                annee = datetime.today().year

            # Recuperation du produit de la cargaison
            p = Produit.objects.get(cargaison=pk)
            produit = p.nomproduit

            # Fecthing object with pk corresponding into database
            a = Cargaison.objects.get(idcargaison=pk)
            b = Entrepot_echantillon.objects.get(idcargaison=pk)
            c = LaboReception.objects.get(idcargaison=pk)
            d = Resultat.objects.get(idcargaison_id=pk)

            # Fetching into DBS general results
            numcertificatqualite = c.numcertificatqualite
            codelabo = c.codelabo
            dateanalyse = d.dateanalyse
            importateur = a.importateur
            # declarant = a.declarant
            dateechantillonage = b.dateechantillonage
            entrepot = a.entrepot
            provenance = a.provenance.name
            qte = b.qte
            datereceptionlabo = c.datereceptionlabo
            codelabo = c.codelabo
            numdossier = a.numdos
            immatriculation = a.immatriculation
            numrappech = b.numrappech

            # Test pour afficher les differents rapports
            if produit == 'GASOIL':
                template = 'report/gasoilreport.html'

                # Resultat Gasoil Fetching data into Database
                couleurastm = d.couleurastm
                aciditetotal = d.aciditetotal
                soufre = d.soufre
                massevolumique = d.massevolumique
                massevolumique15 = d.massevolumique15
                distillation = d.distillation
                distillation10 = d.distillation10
                distillation20 = d.distillation20
                distillation50 = d.distillation50
                distillation90 = d.distillation90
                pointinitial = d.pointinitial
                pointfinal = d.pointfinal
                pointeclair = d.pointeclair
                viscosite = d.viscosite
                pointecoulement = d.pointecoulement
                teneureau = d.teneureau
                sediment = d.sediment
                corrosion = d.corrosion
                indicecetane = d.indicecetane
                densite = d.densite
                recuperation362 = d.recuperation362
                cendre = d.cendre

                data = {
                    'numcertificatqualite': numcertificatqualite,
                    'dateanalyse': dateanalyse,
                    'importateur': importateur,
                    # 'declarant': declarant,
                    'entrepot': entrepot,
                    'dateechantillonage': dateechantillonage,
                    'provenance': provenance,
                    'qte': qte,
                    'datereceptionlabo': datereceptionlabo,
                    'codelabo': codelabo,
                    'numdossier': numdossier,
                    'immatriculation': immatriculation,
                    'couleurastm': couleurastm,
                    'aciditetotal': aciditetotal,
                    'soufre': soufre,
                    'massevolumique': massevolumique,
                    'distillation': distillation,
                    'distillation10': distillation10,
                    'distillation20': distillation20,
                    'distillation50': distillation50,
                    'distillation90': distillation90,
                    'pointfinal': pointfinal,
                    'pointeclair': pointeclair,
                    'pointinitial': pointinitial,
                    'viscosite': viscosite,
                    'pointecoulement': pointecoulement,
                    'teneureau': teneureau,
                    'sediment': sediment,
                    'corrosion': corrosion,
                    'indicecetane': indicecetane,
                    'densite': densite,
                    'recuperation362': recuperation362,
                    'cendre': cendre,
                    'massevolumique15': massevolumique15,
                    'numrappech': numrappech,
                    'produit': produit,
                    'mois': mois,
                    'annee': annee,
                    'province': province,
                }

                # Rendered PDF report
                pdf = render_to_pdf(template, data)
                return HttpResponse(pdf, content_type='application/pdf')

            else:
                if produit == 'MOGAS':
                    template = 'report/mogasreport.html'
                    # Resultat Gasoil Fetching data into Database
                    aspect = d.aspect
                    odeur = d.odeur
                    couleursaybolt = d.couleursaybolt
                    soufre = d.soufre
                    distillation = d.distillation
                    pointfinal = d.pointfinal
                    residu = d.residu
                    corrosion = d.corrosion
                    pourcent10 = d.pourcent10
                    pourcent20 = d.pourcent20
                    pourcent50 = d.pourcent50
                    pourcent70 = d.pourcent70
                    pourcent90 = d.pourcent90
                    tensionvapeur = d.tensionvapeur
                    difftemperature = d.difftemperature
                    plomb = d.plomb
                    indiceoctane = d.indiceoctane
                    massevolumique15 = d.massevolumique15

                    data = {
                        'numcertificatqualite': numcertificatqualite,
                        'dateanalyse': dateanalyse,
                        'importateur': importateur,
                        # 'declarant': declarant,
                        'entrepot': entrepot,
                        'dateechantillonage': dateechantillonage,
                        'provenance': provenance,
                        'qte': qte,
                        'datereceptionlabo': datereceptionlabo,
                        'codelabo': codelabo,
                        'numdossier': numdossier,
                        'immatriculation': immatriculation,
                        'numrappech': numrappech,
                        'aspect': aspect,
                        'odeur': odeur,
                        'couleursaybolt': couleursaybolt,
                        'soufre': soufre,
                        'distillation': distillation,
                        'pointfinal': pointfinal,
                        'residu': residu,
                        'corrosion': corrosion,
                        'pourcent10': pourcent10,
                        'pourcent20': pourcent20,
                        'pourcent50': pourcent50,
                        'pourcent70': pourcent70,
                        'pourcent90': pourcent90,
                        'tensionvapeur': tensionvapeur,
                        'difftemperature': difftemperature,
                        'plomb': plomb,
                        'indiceoctane': indiceoctane,
                        'massevolumique15': massevolumique15,
                        'produit': produit,
                        'mois': mois,
                        'annee': annee,
                        'province': province,
                    }

                    # Rendered PDF report
                    pdf = render_to_pdf(template, data)
                    return HttpResponse(pdf, content_type='application/pdf')
                else:
                    if produit == 'JET A1':
                        template = 'report/jeta1report.html'

                        # Resultat Gasoil Fetching data into Database
                        aspect = d.aspect
                        couleursaybolt = d.couleursaybolt
                        aciditetotal = d.aciditetotal
                        soufre = d.soufre
                        soufremercaptan = d.soufremercaptan
                        docteurtest = d.docteurtest
                        distillation = d.distillation
                        pointinitial = d.pointinitial
                        pointfinal = d.pointfinal
                        pointfumee = d.pointfumee
                        pointeclair = d.pointeclair
                        freezingpoint = d.freezingpoint
                        residu = d.residu
                        perte = d.perte
                        massevolumique15 = d.massevolumique15
                        viscosite = d.viscosite
                        pointinflammabilite = d.pointinflammabilite
                        teneureau = d.teneureau
                        corrosion = d.corrosion
                        conductivite = d.conductivite
                        vol10 = d.vol10
                        vol20 = d.vol20
                        vol30 = d.vol30
                        vol40 = d.vol40
                        vol50 = d.vol50
                        vol60 = d.vol60
                        vol70 = d.vol70
                        vol80 = d.vol80
                        vol90 = d.vol90

                        data = {
                            'numcertificatqualite': numcertificatqualite,
                            'dateanalyse': dateanalyse,
                            'importateur': importateur,
                            # 'declarant': declarant,
                            'entrepot': entrepot,
                            'dateechantillonage': dateechantillonage,
                            'provenance': provenance,
                            'qte': qte,
                            'datereceptionlabo': datereceptionlabo,
                            'codelabo': codelabo,
                            'numdossier': numdossier,
                            'immatriculation': immatriculation,
                            'numrappech': numrappech,
                            'aspect': aspect,
                            'couleursaybolt': couleursaybolt,
                            'aciditetotal': aciditetotal,
                            'soufre': soufre,
                            'soufremercaptan': soufremercaptan,
                            'docteurtest': docteurtest,
                            'distillation': distillation,
                            'pointinitial': pointinitial,
                            'pointfinal': pointfinal,
                            'pointfumee': pointfumee,
                            'freezingpoint': freezingpoint,
                            'residu': residu,
                            'perte': perte,
                            'pointeclair': pointeclair,
                            'massevolumique15': massevolumique15,
                            'viscosite': viscosite,
                            'pointinflammabilite': pointinflammabilite,
                            'teneureau': teneureau,
                            'corrosion': corrosion,
                            'conductivite': conductivite,
                            'vol10': vol10,
                            'vol20': vol20,
                            'vol30': vol30,
                            'vol40': vol40,
                            'vol50': vol50,
                            'vol60': vol60,
                            'vol70': vol70,
                            'vol80': vol80,
                            'vol90': vol90,
                            'produit': produit,
                            'mois': mois,
                            'annee': annee,
                            'province': province,
                        }
                        # Rendered PDF report
                        pdf = render_to_pdf(template, data)
                        return HttpResponse(pdf, content_type='application/pdf')

                    else:
                        if produit == 'PETROLE LAMPANT':
                            template = 'report/petrolereport.html'

                            # Resultat Gasoil Fetching data into Database
                            aspect = d.aspect
                            couleursaybolt = d.couleursaybolt
                            aciditetotal = d.aciditetotal
                            soufre = d.soufre
                            soufremercaptan = d.soufremercaptan
                            docteurtest = d.docteurtest
                            distillation = d.distillation
                            pointinitial = d.pointinitial
                            pointfinal = d.pointfinal
                            pointfumee = d.pointfumee
                            pointeclair = d.pointeclair
                            freezingpoint = d.freezingpoint
                            residu = d.residu
                            perte = d.perte
                            massevolumique15 = d.massevolumique15
                            viscosite = d.viscosite
                            pointinflammabilite = d.pointinflammabilite
                            teneureau = d.teneureau
                            corrosion = d.corrosion
                            conductivite = d.conductivite
                            vol10 = d.vol10
                            vol20 = d.vol20
                            vol30 = d.vol30
                            vol40 = d.vol40
                            vol50 = d.vol50
                            vol60 = d.vol60
                            vol70 = d.vol70
                            vol80 = d.vol80
                            vol90 = d.vol90

                            data = {
                                'numcertificatqualite': numcertificatqualite,
                                'dateanalyse': dateanalyse,
                                'importateur': importateur,
                                # 'declarant': declarant,
                                'entrepot': entrepot,
                                'dateechantillonage': dateechantillonage,
                                'provenance': provenance,
                                'qte': qte,
                                'datereceptionlabo': datereceptionlabo,
                                'codelabo': codelabo,
                                'numdossier': numdossier,
                                'immatriculation': immatriculation,
                                'numrappech': numrappech,
                                'aspect': aspect,
                                'couleursaybolt': couleursaybolt,
                                'aciditetotal': aciditetotal,
                                'soufre': soufre,
                                'soufremercaptan': soufremercaptan,
                                'docteurtest': docteurtest,
                                'distillation': distillation,
                                'pointinitial': pointinitial,
                                'pointfinal': pointfinal,
                                'pointfumee': pointfumee,
                                'freezingpoint': freezingpoint,
                                'residu': residu,
                                'perte': perte,
                                'pointeclair': pointeclair,
                                'massevolumique15': massevolumique15,
                                'viscosite': viscosite,
                                'pointinflammabilite': pointinflammabilite,
                                'teneureau': teneureau,
                                'corrosion': corrosion,
                                'conductivite': conductivite,
                                'vol10': vol10,
                                'vol20': vol20,
                                'vol30': vol30,
                                'vol40': vol40,
                                'vol50': vol50,
                                'vol60': vol60,
                                'vol70': vol70,
                                'vol80': vol80,
                                'vol90': vol90,
                                'produit': produit,
                                'mois': mois,
                                'annee': annee,
                                'province': province,
                            }

                            # Rendered PDF report
                            pdf = render_to_pdf(template, data)
                            return HttpResponse(pdf, content_type='application/pdf')
                    return redirect('logout')
        else:
            return redirect('logout')

    # Validation du responsable service Labo PP
    @login_required(login_url='login')
    def validationv1(request, pk):
        user = request.user
        role = user.role_id

        if role in (1, 6):
            try:
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)
                    c.etat = "En attente validation 2"
                    c.save(update_fields=['etat'])

                    UserActivityLog.objects.create(
                        user=user,
                        action="Validation 1: Transmission",
                        description=f"Cargaison {pk}: Dossier transmis pour validation Niveau 2.",
                    )
                return redirect('validation1')
            except Cargaison.DoesNotExist:
                return redirect('validation1')
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def refaire(request):
        user = request.user
        role = user.role_id
        url = request.session.get('url', 'validation1')
        pk = request.session.get('pk')

        if not pk:
            return redirect(url)

        if role in (1, 6, 10):
            try:
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)
                    c.etat = "Refaire"
                    c.save(update_fields=['etat'])

                    UserActivityLog.objects.create(
                        user=user,
                        action="Validation: Request Re-analysis",
                        description=f"Cargaison {pk}: User requested re-analysis via legacy view.",
                    )
                return redirect(url)
            except Cargaison.DoesNotExist:
                return redirect(url)
        else:
            return redirect('logout')

    # Validation du responsable Division LABO OCC
    @login_required(login_url='login')
    def conforme(request):
        user = request.user
        role = user.role_id
        url = request.session.get('url', 'validation1')
        pk = request.session.get('pk')

        if not pk:
            return redirect(url)

        # Accommodate both string 'v2' and integer role IDs (1, 6)
        if role == "v2" or role in (1, 6):
            try:
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)
                    c.etat = "Validation en cours 2"
                    c.conformite = "Conforme aux exigences"
                    c.impression = "0"
                    c.save(update_fields=['etat', 'conformite', 'impression'])

                    UserActivityLog.objects.create(
                        user=user,
                        action="Validation 1: CONFORME",
                        description=f"Cargaison {pk}: First validation set to CONFORME via legacy view.",
                    )
                return redirect(url)
            except Cargaison.DoesNotExist:
                return redirect(url)
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def nonconforme(request):
        user = request.user
        role = user.role_id
        url = request.session.get('url', 'validation1')
        pk = request.session.get('pk')

        if not pk:
            return redirect(url)

        if role == "v2" or role in (1, 6):
            try:
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)
                    c.etat = "Validation en cours 2"
                    c.conformite = "Non conforme aux exigences"
                    c.impression = "0"
                    c.save(update_fields=['etat', 'conformite', 'impression'])

                    UserActivityLog.objects.create(
                        user=user,
                        action="Validation 1: NON CONFORME",
                        description=f"Cargaison {pk}: First validation set to NON CONFORME via legacy view.",
                    )
                return redirect(url)
            except Cargaison.DoesNotExist:
                return redirect(url)
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def conforme2(request):
        user = request.user
        role = user.role_id
        pk = request.session.get('pk')

        if not pk:
            return redirect('validation2')

        if role in (1, 10):
            try:
                now = timezone.now()
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)

                    print('CERTIFICAT IMPRIMER :',c.idcargaison)

                    # Check if ImpressionResultat exists for the Cargaison
                    if not ImpressionResultat.objects.filter(idcargaison=c).exists():
                        # Create and save ImpressionResultat
                        ImpressionResultat.objects.create(
                            isConforme=True,
                            isPrinted=False,
                            idcargaison=c
                        )

                        # Update Cargaison fields
                        c.etat = "Conforme aux exigences"
                        c.conformite = "Conforme aux exigences"
                        c.impression = "0"
                        c.dateHeureAnalyseLabo = now
                        c.save(update_fields=['etat', 'impression', 'conformite', 'dateHeureAnalyseLabo'])

                        UserActivityLog.objects.create(
                            user=user,
                            action="Validation 2: CONFORME",
                            description=f"Cargaison {pk}: Final validation set to CONFORME via legacy view.",
                        )

                return redirect('validation2')
            except Cargaison.DoesNotExist:
                return redirect('validation2')
        else:
            return redirect('logout')

    @login_required(login_url='login')
    def nonconforme2(request):
        user = request.user
        pk = request.session.get('pk')
        role = user.role_id

        if not pk:
            return redirect('validation2')

        if role in (1, 10):
            try:
                now = timezone.now()
                with transaction.atomic():
                    c = Cargaison.objects.select_for_update().get(idcargaison=pk)

                    if not ImpressionResultat.objects.filter(idcargaison=c).exists():
                        # Create and save ImpressionResultat
                        ImpressionResultat.objects.create(
                            isConforme=False,
                            isPrinted=False,
                            idcargaison=c
                        )

                        c.etat = "Non conforme aux exigences"
                        c.conformite = "Non conforme aux exigences"
                        c.impression = "0"
                        c.dateHeureAnalyseLabo = now
                        c.save(update_fields=['etat', 'impression', 'conformite', 'dateHeureAnalyseLabo'])

                        UserActivityLog.objects.create(
                            user=user,
                            action="Validation 2: NON CONFORME",
                            description=f"Cargaison {pk}: Final validation set to NON CONFORME via legacy view.",
                        )

                return redirect('validation2')
            except Cargaison.DoesNotExist:
                return redirect('validation2')
        else:
            return redirect('logout')

    # Fonction affichage des resultats sur Validation 2
    @login_required(login_url='login')
    def affichagetableauvalidation2(request):
        if request.user.role_id not in (1, 5, 6, 10):
            return HttpResponse(status=403)
        return render(request, 'labo_validation2.html', {
            'entrepots_list': Entrepot.objects.filter(
                ville__affectationville__username_id=request.user.id
            ).order_by('nomentrepot').distinct(),
            'produits_list': Produit.objects.all().order_by('nomproduit'),
            'can_decide': request.user.role_id in (1, 10),
        })


# Gestion des impression des CQ
class GestionImpressionLabo():

    # Fonction pour affichage tableu impression des certificats
    @login_required(login_url='login')
    def affichagetableauimpression(request):
        if request.user.role_id not in (1, 5):
            return HttpResponse(status=403)
        request.session['url'] = request.get_full_path()
        return render(request, 'labo_impression.html')

    @login_required(login_url='login')
    def archivesImpression(request):
        if request.user.role_id not in (1, 5):
            return HttpResponse(status=403)
        return render(request, 'labo_archives.html')

    @login_required(login_url='login')
    @require_GET
    def impressionFilterOptions(request):
        if request.user.role_id not in (1, 5):
            return JsonResponse({'message': 'Accès refusé'}, status=403)
        allowed_warehouses = Entrepot.objects.filter(
            ville__affectationville__username_id=request.user.id
        ).values_list('pk', flat=True)
        importer_ids = Cargaison.objects.filter(
            entrepot_id__in=allowed_warehouses
        ).values_list('importateur_id', flat=True).distinct()
        return JsonResponse({
            'entrepots': list(Entrepot.objects.filter(pk__in=allowed_warehouses)
                             .order_by('nomentrepot').values('identrepot', 'nomentrepot')),
            'importateurs': list(Importateur.objects.filter(pk__in=importer_ids)
                                .order_by('nomimportateur').values('idimportateur', 'nomimportateur')),
        })

    # Fonction de recherche des certificat à imprimer
    @login_required(login_url='login')
    def recherchecq(request):
        user = request.user
        role = user.role_id
        request.session['url'] = request.get_full_path()
        template = 'labo_impression.html'
        if role == 5 or role == 1 or role == 6 or role == "v2":
            numcode = (request.GET.get('codelabo') or "").strip()
            if numcode != "":
                # Leverage denormalized scoping (Consistent with optimized DataTables view)
                allowed_entrepot_ids = Entrepot.objects.filter(
                    ville__affectationville__username_id=user.id
                ).values_list('identrepot', flat=True)

                search_q = Q(code_labo__icontains=numcode) | \
                           Q(num_certificat_qualite__icontains=numcode) | \
                           Q(nom_importateur__icontains=numcode) | \
                           Q(nom_entrepot__icontains=numcode) | \
                           Q(nom_produit__icontains=numcode) | \
                           Q(immatriculation__icontains=numcode)

                if numcode.isdigit():
                    val = int(numcode)
                    search_q |= Q(code_labo=val) | Q(num_certificat_qualite=val)

                qs = Cargaison.objects.filter(
                    entrepot_id__in=allowed_entrepot_ids,
                ).filter(search_q).annotate(
                    is_ready_to_print=Exists(ImpressionResultat.objects.filter(idcargaison=OuterRef('pk')).exclude(isPrinted=True))
                ).filter(is_ready_to_print=True).annotate(
                    numcertificatqualite=F('num_certificat_qualite'),
                    codelabo=F('code_labo'),
                    nomproduit=F('nom_produit'),
                    nomimportateur=F('nom_importateur'),
                    nomentrepot=F('nom_entrepot')
                )

                table = AffichageTableauImpression(qs, prefix='2_')
                RequestConfig(request, paginate={"per_page": 10}).configure(table)
                context = {'labo': table}
                return render(request, template, context)
            else:
                return redirect('impression')
        else:
            return redirect('logout')

    # Fonction de recherche des certificat à Re-imprimer
    @login_required(login_url='login')
    def recherchecqr(request):
        user = request.user
        role = user.role_id
        request.session['url'] = request.get_full_path()
        if role == 5 or role == 1 or role == "v1" or role == "v2":
            numcode = (request.GET.get('codelabo') or "").strip()
            if numcode != "":
                # Leverage denormalized scoping (Consistent with optimized DataTables view)
                allowed_entrepot_ids = Entrepot.objects.filter(
                    ville__affectationville__username_id=user.id
                ).values_list('identrepot', flat=True)

                search_q = Q(code_labo__icontains=numcode) | \
                           Q(num_certificat_qualite__icontains=numcode) | \
                           Q(nom_importateur__icontains=numcode) | \
                           Q(nom_entrepot__icontains=numcode) | \
                           Q(nom_produit__icontains=numcode) | \
                           Q(immatriculation__icontains=numcode)

                if numcode.isdigit():
                    val = int(numcode)
                    search_q |= Q(code_labo=val) | Q(num_certificat_qualite=val)

                qs = Cargaison.objects.filter(
                    entrepot_id__in=allowed_entrepot_ids,
                ).filter(search_q).annotate(
                    has_been_printed=Exists(ImpressionResultat.objects.filter(idcargaison=OuterRef('pk'), isPrinted=True))
                ).filter(has_been_printed=True).annotate(
                    numcertificatqualite=F('num_certificat_qualite'),
                    codelabo=F('code_labo'),
                    nomproduit=F('nom_produit'),
                    nomimportateur=F('nom_importateur'),
                    nomentrepot=F('nom_entrepot')
                )

                table = AffichageTableauImpression(qs)

                RequestConfig(request, paginate={"per_page": 10}).configure(table)

                return render(request, 'labo_impression.html',
                              {
                                  'labo': table,
                              })
            else:
                return redirect('impression')
        else:
            return redirect('logout')


    @login_required(login_url='login')
    def reimpressioncertificat(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        url = request.session['url']
        if role == 5 or role == 1:
            a = Cargaison.objects.get(idcargaison=pk)
            a.impression = "1"
            a.save(update_fields=['impression'])
            mark_certificate_as_printed(pk)
            UserActivityLog.objects.create(
                user=user,
                action="Certificat Imprimé (Réimpression)",
                object_id=str(pk),
                description=f"Certificat pour cargaison {pk} réimprimé par {user.get_full_name()}."
            )
            province = ""
            if a.entrepot and a.entrepot.ville:
                province = (a.entrepot.ville.province or "").upper()
            return render_certificate_pdf_response(
                cargaison=a,
                request=request,
                province=province,
                date_impression_document=timezone.localdate(),
            )
            td = datetime.today()
            today = td.date()

            # Récuperation des dates
            cargaison = Cargaison.objects.get(idcargaison=pk)
            if cargaison.date_reception_labo:
                mois = cargaison.date_reception_labo.month
                annee = cargaison.date_reception_labo.year
            else:
                mois = datetime.today().month
                annee = datetime.today().year

            # Recuperation du produit de la cargaison
            p = Produit.objects.get(cargaison=pk)
            produit = p.nomproduit

            # Fecthing object with pk corresponding into database
            a = Cargaison.objects.get(idcargaison=pk)
            b = Entrepot_echantillon.objects.get(idcargaison=pk)
            c = LaboReception.objects.get(idcargaison=pk)
            d = Resultat.objects.get(idcargaison=pk)
            ensure_certificate_verification_token(a)
            certificate_verification_url = get_certificate_verification_url(a, request=request)
            certificate_qr_data_uri = build_certificate_qr_data_uri(certificate_verification_url)

            # Fetching into DBS general results
            numcertificatqualite = c.numcertificatqualite
            codelabo = c.codelabo
            dateanalyse = d.dateanalyse
            importateur = a.importateur
            declarant = a.declarant
            dateechantillonage = b.dateechantillonage
            entrepot = a.entrepot
            provenance = a.provenance.name
            qte = b.qte
            datereceptionlabo = c.datereceptionlabo
            codelabo = c.codelabo
            numdossier = a.numdossier
            immatriculation = a.immatriculation
            numrappech = b.numrappech

            # Putting printing counter to 1
            a.impression = "1"
            a.save(update_fields=['impression'])

            # Keep the original first-print date when reprinting archived certificates
            mark_certificate_as_printed(pk)
            UserActivityLog.objects.create(
                user=user,
                action="Certificat Imprimé (Réimpression)",
                object_id=str(pk),
                description=f"Certificat pour cargaison {pk} réimprimé par {user.get_full_name()}."
            )

            # # Saving print date into DBS
            # d.dateimpression = today
            # d.save(update_fields=['dateimpression'])
            #
            dateimpression = d.dateimpression

            # Test pour afficher les differents rapports
            if produit == 'GASOIL':
                template = 'report/rapportvalide/gasoilreport.html'

                # Resultat Gasoil Fetching data into Database
                couleurastm = d.couleurastm
                aciditetotal = d.aciditetotal
                soufre = d.soufre
                massevolumique = d.massevolumique
                massevolumique15 = d.massevolumique15
                distillation = d.distillation
                distillation10 = d.distillation10
                distillation20 = d.distillation20
                distillation50 = d.distillation50
                distillation90 = d.distillation90
                pointinitial = d.pointinitial
                pointfinal = d.pointfinal
                pointeclair = d.pointeclair
                viscosite = d.viscosite
                pointecoulement = d.pointecoulement
                teneureau = d.teneureau
                sediment = d.sediment
                corrosion = d.corrosion
                indicecetane = d.indicecetane
                densite = d.densite
                recuperation362 = d.recuperation362
                cendre = d.cendre

                data = {
                    'numcertificatqualite': numcertificatqualite,
                    'dateanalyse': dateanalyse,
                    'dateimpression': dateimpression,
                    'date_resultat': a.date_resultat,
                    'date_impression_document': timezone.localdate(),
                    'certificate_verification_url': certificate_verification_url,
                    'certificate_qr_data_uri': certificate_qr_data_uri,
                    'importateur': importateur,
                    'declarant': declarant,
                    'entrepot': entrepot,
                    'dateechantillonage': dateechantillonage,
                    'provenance': provenance,
                    'qte': qte,
                    'datereceptionlabo': datereceptionlabo,
                    'codelabo': codelabo,
                    'numdossier': numdossier,
                    'immatriculation': immatriculation,
                    'couleurastm': couleurastm,
                    'aciditetotal': aciditetotal,
                    'soufre': soufre,
                    'massevolumique': massevolumique,
                    'distillation': distillation,
                    'distillation10': distillation10,
                    'distillation20': distillation20,
                    'distillation50': distillation50,
                    'distillation90': distillation90,
                    'pointfinal': pointfinal,
                    'pointeclair': pointeclair,
                    'pointinitial': pointinitial,
                    'viscosite': viscosite,
                    'pointecoulement': pointecoulement,
                    'teneureau': teneureau,
                    'sediment': sediment,
                    'corrosion': corrosion,
                    'indicecetane': indicecetane,
                    'densite': densite,
                    'recuperation362': recuperation362,
                    'cendre': cendre,
                    'massevolumique15': massevolumique15,
                    'numrappech': numrappech,
                    'produit': produit,
                    'mois': mois,
                    'annee': annee
                }

                # Rendered PDF report
                pdf = render_to_pdf(template, data)
                return HttpResponse(pdf, content_type='application/pdf')

            else:
                if produit == 'MOGAS':
                    template = 'report/rapportvalide/mogasreport.html'
                    # Resultat Gasoil Fetching data into Database
                    aspect = d.aspect
                    odeur = d.odeur
                    couleursaybolt = d.couleursaybolt
                    soufre = d.soufre
                    distillation = d.distillation
                    pointfinal = d.pointfinal
                    residu = d.residu
                    corrosion = d.corrosion
                    pourcent10 = d.pourcent10
                    pourcent20 = d.pourcent20
                    pourcent50 = d.pourcent50
                    pourcent70 = d.pourcent70
                    pourcent90 = d.pourcent90
                    tensionvapeur = d.tensionvapeur
                    difftemperature = d.difftemperature
                    plomb = d.plomb
                    indiceoctane = d.indiceoctane
                    massevolumique15 = d.massevolumique15

                    data = {
                        'numcertificatqualite': numcertificatqualite,
                        'dateanalyse': dateanalyse,
                        'dateimpression': dateimpression,
                        'date_resultat': a.date_resultat,
                        'date_impression_document': timezone.localdate(),
                        'certificate_verification_url': certificate_verification_url,
                        'certificate_qr_data_uri': certificate_qr_data_uri,
                        'importateur': importateur,
                        'declarant': declarant,
                        'entrepot': entrepot,
                        'dateechantillonage': dateechantillonage,
                        'provenance': provenance,
                        'qte': qte,
                        'datereceptionlabo': datereceptionlabo,
                        'codelabo': codelabo,
                        'numdossier': numdossier,
                        'immatriculation': immatriculation,
                        'numrappech': numrappech,
                        'aspect': aspect,
                        'odeur': odeur,
                        'couleursaybolt': couleursaybolt,
                        'soufre': soufre,
                        'distillation': distillation,
                        'pointfinal': pointfinal,
                        'residu': residu,
                        'corrosion': corrosion,
                        'pourcent10': pourcent10,
                        'pourcent20': pourcent20,
                        'pourcent50': pourcent50,
                        'pourcent70': pourcent70,
                        'pourcent90': pourcent90,
                        'tensionvapeur': tensionvapeur,
                        'difftemperature': difftemperature,
                        'plomb': plomb,
                        'indiceoctane': indiceoctane,
                        'massevolumique15': massevolumique15,
                        'produit': produit,
                        'mois': mois,
                        'annee': annee
                    }

                    # Rendered PDF report
                    pdf = render_to_pdf(template, data)
                    return HttpResponse(pdf, content_type='application/pdf')
                else:
                    if produit == 'JET A1':
                        template = 'report/rapportvalide/jeta1report.html'

                        # Resultat Gasoil Fetching data into Database
                        aspect = d.aspect
                        couleursaybolt = d.couleursaybolt
                        aciditetotal = d.aciditetotal
                        soufre = d.soufre
                        soufremercaptan = d.soufremercaptan
                        docteurtest = d.docteurtest
                        distillation = d.distillation
                        pointinitial = d.pointinitial
                        pointfinal = d.pointfinal
                        pointfumee = d.pointfumee
                        pointeclair = d.pointeclair
                        freezingpoint = d.freezingpoint
                        residu = d.residu
                        perte = d.perte
                        massevolumique15 = d.massevolumique15
                        viscosite = d.viscosite
                        pointinflammabilite = d.pointinflammabilite
                        teneureau = d.teneureau
                        corrosion = d.corrosion
                        conductivite = d.conductivite
                        vol10 = d.vol10
                        vol20 = d.vol20
                        vol30 = d.vol30
                        vol40 = d.vol40
                        vol50 = d.vol50
                        vol60 = d.vol60
                        vol70 = d.vol70
                        vol80 = d.vol80
                        vol90 = d.vol90

                        data = {
                            'numcertificatqualite': numcertificatqualite,
                            'dateanalyse': dateanalyse,
                            'dateimpression': dateimpression,
                            'date_resultat': a.date_resultat,
                            'date_impression_document': timezone.localdate(),
                            'certificate_verification_url': certificate_verification_url,
                            'certificate_qr_data_uri': certificate_qr_data_uri,
                            'importateur': importateur,
                            'declarant': declarant,
                            'entrepot': entrepot,
                            'dateechantillonage': dateechantillonage,
                            'provenance': provenance,
                            'qte': qte,
                            'datereceptionlabo': datereceptionlabo,
                            'codelabo': codelabo,
                            'numdossier': numdossier,
                            'immatriculation': immatriculation,
                            'numrappech': numrappech,
                            'aspect': aspect,
                            'couleursaybolt': couleursaybolt,
                            'aciditetotal': aciditetotal,
                            'soufre': soufre,
                            'soufremercaptan': soufremercaptan,
                            'docteurtest': docteurtest,
                            'distillation': distillation,
                            'pointinitial': pointinitial,
                            'pointfinal': pointfinal,
                            'pointfumee': pointfumee,
                            'freezingpoint': freezingpoint,
                            'residu': residu,
                            'perte': perte,
                            'pointeclair': pointeclair,
                            'massevolumique15': massevolumique15,
                            'viscosite': viscosite,
                            'pointinflammabilite': pointinflammabilite,
                            'teneureau': teneureau,
                            'corrosion': corrosion,
                            'conductivite': conductivite,
                            'vol10': vol10,
                            'vol20': vol20,
                            'vol30': vol30,
                            'vol40': vol40,
                            'vol50': vol50,
                            'vol60': vol60,
                            'vol70': vol70,
                            'vol80': vol80,
                            'vol90': vol90,
                            'produit': produit,
                            'mois': mois,
                            'annee': annee
                        }
                        # Rendered PDF report
                        pdf = render_to_pdf(template, data)
                        return HttpResponse(pdf, content_type='application/pdf')

                    else:
                        if produit == 'PETROLE LAMPANT':
                            template = 'report/rapportvalide/petrolereport.html'

                            # Resultat Gasoil Fetching data into Database
                            aspect = d.aspect
                            couleursaybolt = d.couleursaybolt
                            aciditetotal = d.aciditetotal
                            soufre = d.soufre
                            soufremercaptan = d.soufremercaptan
                            docteurtest = d.docteurtest
                            distillation = d.distillation
                            pointinitial = d.pointinitial
                            pointfinal = d.pointfinal
                            pointfumee = d.pointfumee
                            pointeclair = d.pointeclair
                            freezingpoint = d.freezingpoint
                            residu = d.residu
                            perte = d.perte
                            massevolumique15 = d.massevolumique15
                            viscosite = d.viscosite
                            pointinflammabilite = d.pointinflammabilite
                            teneureau = d.teneureau
                            corrosion = d.corrosion
                            conductivite = d.conductivite
                            vol10 = d.vol10
                            vol20 = d.vol20
                            vol30 = d.vol30
                            vol40 = d.vol40
                            vol50 = d.vol50
                            vol60 = d.vol60
                            vol70 = d.vol70
                            vol80 = d.vol80
                            vol90 = d.vol90

                            data = {
                                'numcertificatqualite': numcertificatqualite,
                                'dateanalyse': dateanalyse,
                                'dateimpression': dateimpression,
                                'date_resultat': a.date_resultat,
                                'date_impression_document': timezone.localdate(),
                                'certificate_verification_url': certificate_verification_url,
                                'certificate_qr_data_uri': certificate_qr_data_uri,
                                'importateur': importateur,
                                'declarant': declarant,
                                'entrepot': entrepot,
                                'dateechantillonage': dateechantillonage,
                                'provenance': provenance,
                                'qte': qte,
                                'datereceptionlabo': datereceptionlabo,
                                'codelabo': codelabo,
                                'numdossier': numdossier,
                                'immatriculation': immatriculation,
                                'numrappech': numrappech,
                                'aspect': aspect,
                                'couleursaybolt': couleursaybolt,
                                'aciditetotal': aciditetotal,
                                'soufre': soufre,
                                'soufremercaptan': soufremercaptan,
                                'docteurtest': docteurtest,
                                'distillation': distillation,
                                'pointinitial': pointinitial,
                                'pointfinal': pointfinal,
                                'pointfumee': pointfumee,
                                'freezingpoint': freezingpoint,
                                'residu': residu,
                                'perte': perte,
                                'pointeclair': pointeclair,
                                'massevolumique15': massevolumique15,
                                'viscosite': viscosite,
                                'pointinflammabilite': pointinflammabilite,
                                'teneureau': teneureau,
                                'corrosion': corrosion,
                                'conductivite': conductivite,
                                'vol10': vol10,
                                'vol20': vol20,
                                'vol30': vol30,
                                'vol40': vol40,
                                'vol50': vol50,
                                'vol60': vol60,
                                'vol70': vol70,
                                'vol80': vol80,
                                'vol90': vol90,
                                'produit': produit,
                                'mois': mois,
                                'annee': annee
                            }

                            # Rendered PDF report
                            pdf = render_to_pdf(template, data)
                            return HttpResponse(pdf, content_type='application/pdf')
                    return redirect('logout')
        else:
            return redirect('logout')

    # Fontion pour impression des fiches de resultats
    @login_required(login_url='login')
    def impressionficheresultat(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 5 or role == 1 or role == 6 or role == "v2":
            cargaison = Cargaison.objects.get(idcargaison=pk)
            province = ""
            if cargaison.entrepot and cargaison.entrepot.ville:
                province = (cargaison.entrepot.ville.province or "").upper()
            return render_certificate_pdf_response(
                cargaison=cargaison,
                request=request,
                province=province,
                date_impression_document=timezone.localdate(),
            )

            # Récuperation des dates
            cargaison = Cargaison.objects.get(idcargaison=pk)
            if cargaison.date_reception_labo:
                mois = cargaison.date_reception_labo.month
                annee = cargaison.date_reception_labo.year
            else:
                mois = datetime.today().month
                annee = datetime.today().year
            # Recuperation du produit de la cargaison
            p = Produit.objects.get(cargaison=pk)
            produit = p.nomproduit

            # Fecthing object with pk corresponding into database
            a = Cargaison.objects.get(idcargaison=pk)
            b = Entrepot_echantillon.objects.get(idcargaison=pk)
            c = LaboReception.objects.get(idcargaison=pk)
            d = Resultat.objects.get(idcargaison=pk)

            # Fetching into DBS general results
            numcertificatqualite = c.numcertificatqualite
            codelabo = c.codelabo
            dateanalyse = d.dateanalyse
            importateur = a.importateur
            declarant = a.declarant
            dateechantillonage = b.dateechantillonage
            entrepot = a.entrepot
            provenance = a.provenance.name
            qte = b.qte
            datereceptionlabo = c.datereceptionlabo
            codelabo = c.codelabo
            numdossier = a.numdossier
            immatriculation = a.immatriculation
            numrappech = b.numrappech

            # Test pour afficher les differents rapports
            if produit == 'GASOIL':
                template = 'report/encodage/gasoilreport.html'

                # Resultat Gasoil Fetching data into Database
                couleurastm = d.couleurastm
                aciditetotal = d.aciditetotal
                soufre = d.soufre
                massevolumique = d.massevolumique
                massevolumique15 = d.massevolumique15
                distillation = d.distillation
                distillation10 = d.distillation10
                distillation20 = d.distillation20
                distillation50 = d.distillation50
                distillation90 = d.distillation90
                pointinitial = d.pointinitial
                pointfinal = d.pointfinal
                pointeclair = d.pointeclair
                viscosite = d.viscosite
                pointecoulement = d.pointecoulement
                teneureau = d.teneureau
                sediment = d.sediment
                corrosion = d.corrosion
                indicecetane = d.indicecetane
                densite = d.densite
                recuperation362 = d.recuperation362
                cendre = d.cendre

                data = {
                    'numcertificatqualite': numcertificatqualite,
                    'dateanalyse': dateanalyse,
                    'importateur': importateur,
                    'declarant': declarant,
                    'entrepot': entrepot,
                    'dateechantillonage': dateechantillonage,
                    'provenance': provenance,
                    'qte': qte,
                    'datereceptionlabo': datereceptionlabo,
                    'codelabo': codelabo,
                    'numdossier': numdossier,
                    'immatriculation': immatriculation,
                    'couleurastm': couleurastm,
                    'aciditetotal': aciditetotal,
                    'soufre': soufre,
                    'massevolumique': massevolumique,
                    'distillation': distillation,
                    'distillation10': distillation10,
                    'distillation20': distillation20,
                    'distillation50': distillation50,
                    'distillation90': distillation90,
                    'pointfinal': pointfinal,
                    'pointeclair': pointeclair,
                    'pointinitial': pointinitial,
                    'viscosite': viscosite,
                    'pointecoulement': pointecoulement,
                    'teneureau': teneureau,
                    'sediment': sediment,
                    'corrosion': corrosion,
                    'indicecetane': indicecetane,
                    'densite': densite,
                    'recuperation362': recuperation362,
                    'cendre': cendre,
                    'massevolumique15': massevolumique15,
                    'numrappech': numrappech,
                    'produit': produit,
                    'mois': mois,
                    'annee': annee
                }

                # Rendered PDF report
                pdf = render_to_pdf(template, data)
                return HttpResponse(pdf, content_type='application/pdf')

            else:
                if produit == 'MOGAS':
                    template = 'report/encodage/mogasreport.html'
                    # Resultat Gasoil Fetching data into Database
                    aspect = d.aspect
                    odeur = d.odeur
                    couleursaybolt = d.couleursaybolt
                    soufre = d.soufre
                    distillation = d.distillation
                    pointfinal = d.pointfinal
                    residu = d.residu
                    corrosion = d.corrosion
                    pourcent10 = d.pourcent10
                    pourcent20 = d.pourcent20
                    pourcent50 = d.pourcent50
                    pourcent70 = d.pourcent70
                    pourcent90 = d.pourcent90
                    tensionvapeur = d.tensionvapeur
                    difftemperature = d.difftemperature
                    plomb = d.plomb
                    indiceoctane = d.indiceoctane
                    massevolumique15 = d.massevolumique15

                    data = {
                        'numcertificatqualite': numcertificatqualite,
                        'dateanalyse': dateanalyse,
                        'importateur': importateur,
                        'declarant': declarant,
                        'entrepot': entrepot,
                        'dateechantillonage': dateechantillonage,
                        'provenance': provenance,
                        'qte': qte,
                        'datereceptionlabo': datereceptionlabo,
                        'codelabo': codelabo,
                        'numdossier': numdossier,
                        'immatriculation': immatriculation,
                        'numrappech': numrappech,
                        'aspect': aspect,
                        'odeur': odeur,
                        'couleursaybolt': couleursaybolt,
                        'soufre': soufre,
                        'distillation': distillation,
                        'pointfinal': pointfinal,
                        'residu': residu,
                        'corrosion': corrosion,
                        'pourcent10': pourcent10,
                        'pourcent20': pourcent20,
                        'pourcent50': pourcent50,
                        'pourcent70': pourcent70,
                        'pourcent90': pourcent90,
                        'tensionvapeur': tensionvapeur,
                        'difftemperature': difftemperature,
                        'plomb': plomb,
                        'indiceoctane': indiceoctane,
                        'massevolumique15': massevolumique15,
                        'produit': produit,
                        'mois': mois,
                        'annee': annee
                    }

                    # Rendered PDF report
                    pdf = render_to_pdf(template, data)
                    return HttpResponse(pdf, content_type='application/pdf')
                else:
                    if produit == 'JET A1':
                        template = 'report/encodage/jeta1report.html'

                        # Resultat Gasoil Fetching data into Database
                        aspect = d.aspect
                        couleursaybolt = d.couleursaybolt
                        aciditetotal = d.aciditetotal
                        soufre = d.soufre
                        soufremercaptan = d.soufremercaptan
                        docteurtest = d.docteurtest
                        distillation = d.distillation
                        pointinitial = d.pointinitial
                        pointfinal = d.pointfinal
                        pointfumee = d.pointfumee
                        pointeclair = d.pointeclair
                        freezingpoint = d.freezingpoint
                        residu = d.residu
                        perte = d.perte
                        massevolumique15 = d.massevolumique15
                        viscosite = d.viscosite
                        pointinflammabilite = d.pointinflammabilite
                        teneureau = d.teneureau
                        corrosion = d.corrosion
                        conductivite = d.conductivite
                        vol10 = d.vol10
                        vol20 = d.vol20
                        vol30 = d.vol30
                        vol40 = d.vol40
                        vol50 = d.vol50
                        vol60 = d.vol60
                        vol70 = d.vol70
                        vol80 = d.vol80
                        vol90 = d.vol90

                        data = {
                            'numcertificatqualite': numcertificatqualite,
                            'dateanalyse': dateanalyse,
                            'importateur': importateur,
                            'declarant': declarant,
                            'entrepot': entrepot,
                            'dateechantillonage': dateechantillonage,
                            'provenance': provenance,
                            'qte': qte,
                            'datereceptionlabo': datereceptionlabo,
                            'codelabo': codelabo,
                            'numdossier': numdossier,
                            'immatriculation': immatriculation,
                            'numrappech': numrappech,
                            'aspect': aspect,
                            'couleursaybolt': couleursaybolt,
                            'aciditetotal': aciditetotal,
                            'soufre': soufre,
                            'soufremercaptan': soufremercaptan,
                            'docteurtest': docteurtest,
                            'distillation': distillation,
                            'pointinitial': pointinitial,
                            'pointfinal': pointfinal,
                            'pointfumee': pointfumee,
                            'freezingpoint': freezingpoint,
                            'residu': residu,
                            'perte': perte,
                            'pointeclair': pointeclair,
                            'massevolumique15': massevolumique15,
                            'viscosite': viscosite,
                            'pointinflammabilite': pointinflammabilite,
                            'teneureau': teneureau,
                            'corrosion': corrosion,
                            'conductivite': conductivite,
                            'vol10': vol10,
                            'vol20': vol20,
                            'vol30': vol30,
                            'vol40': vol40,
                            'vol50': vol50,
                            'vol60': vol60,
                            'vol70': vol70,
                            'vol80': vol80,
                            'vol90': vol90,
                            'produit': produit,
                            'mois': mois,
                            'annee': annee
                        }
                        # Rendered PDF report
                        pdf = render_to_pdf(template, data)
                        return HttpResponse(pdf, content_type='application/pdf')

                    else:
                        if produit == 'PETROLE LAMPANT':
                            template = 'report/encodage/petrolereport.html'

                            # Resultat Gasoil Fetching data into Database
                            aspect = d.aspect
                            couleursaybolt = d.couleursaybolt
                            aciditetotal = d.aciditetotal
                            soufre = d.soufre
                            soufremercaptan = d.soufremercaptan
                            docteurtest = d.docteurtest
                            distillation = d.distillation
                            pointinitial = d.pointinitial
                            pointfinal = d.pointfinal
                            pointfumee = d.pointfumee
                            pointeclair = d.pointeclair
                            freezingpoint = d.freezingpoint
                            residu = d.residu
                            perte = d.perte
                            massevolumique15 = d.massevolumique15
                            viscosite = d.viscosite
                            pointinflammabilite = d.pointinflammabilite
                            teneureau = d.teneureau
                            corrosion = d.corrosion
                            conductivite = d.conductivite
                            vol10 = d.vol10
                            vol20 = d.vol20
                            vol30 = d.vol30
                            vol40 = d.vol40
                            vol50 = d.vol50
                            vol60 = d.vol60
                            vol70 = d.vol70
                            vol80 = d.vol80
                            vol90 = d.vol90

                            data = {
                                'numcertificatqualite': numcertificatqualite,
                                'dateanalyse': dateanalyse,
                                'importateur': importateur,
                                'declarant': declarant,
                                'entrepot': entrepot,
                                'dateechantillonage': dateechantillonage,
                                'provenance': provenance,
                                'qte': qte,
                                'datereceptionlabo': datereceptionlabo,
                                'codelabo': codelabo,
                                'numdossier': numdossier,
                                'immatriculation': immatriculation,
                                'numrappech': numrappech,
                                'aspect': aspect,
                                'couleursaybolt': couleursaybolt,
                                'aciditetotal': aciditetotal,
                                'soufre': soufre,
                                'soufremercaptan': soufremercaptan,
                                'docteurtest': docteurtest,
                                'distillation': distillation,
                                'pointinitial': pointinitial,
                                'pointfinal': pointfinal,
                                'pointfumee': pointfumee,
                                'freezingpoint': freezingpoint,
                                'residu': residu,
                                'perte': perte,
                                'pointeclair': pointeclair,
                                'massevolumique15': massevolumique15,
                                'viscosite': viscosite,
                                'pointinflammabilite': pointinflammabilite,
                                'teneureau': teneureau,
                                'corrosion': corrosion,
                                'conductivite': conductivite,
                                'vol10': vol10,
                                'vol20': vol20,
                                'vol30': vol30,
                                'vol40': vol40,
                                'vol50': vol50,
                                'vol60': vol60,
                                'vol70': vol70,
                                'vol80': vol80,
                                'vol90': vol90,
                                'produit': produit,
                                'mois': mois,
                                'annee': annee
                            }

                            # Rendered PDF report
                            pdf = render_to_pdf(template, data)
                            return HttpResponse(pdf, content_type='application/pdf')
                    return redirect('logout')
        else:
            return redirect('logout')


# Systèmes de bypass pour l'envoi du GO à la cellule Hydro

class EnvoiGoHydro():

    def gohydro(request):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 6 or role == 1:
            table = TableEnvoiGo(
                Resultat.objects.filter(idcargaison__idcargaison__idcargaison__etat="En attente validation 2",
                                        idcargaison__idcargaison__idcargaison__entrepot_id__ville_id=user.ville))
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 10}).configure(table)
            return render(request, 'labo_validation2.html', {'labo': table})
        else:
            return redirect('logout')


@login_required(login_url='login')
def labdashboard(request):
    user = request.user
    role = user.role_id
    id = user.id
    u = user.username
    username = user.username
    ville = AffectationVille.objects.get(username=id)
    ville = ville.ville_id
    template = 'labodashboard.html'
    form = RapportLabo()

    # compteur de nombre de cargaison en attente de reception

    data = {'form': form}
    return render(request, template, data)


@login_required(login_url='login')
def labdashboardrapport(request):
    user = request.user
    id = user.id
    ville = AffectationVille.objects.get(username=id)
    v_id = ville.ville_id
    template = 'labodashboardrapport.html'

    if request.method == 'POST':
        datedebut = request.POST['datedebut']
        datefin = request.POST['datefin']
        request.session['datedebut'] = datedebut
        request.session['datefin'] = datefin
    else:
        datedebut = request.session.get('datedebut')
        datefin = request.session.get('datefin')

    if not datedebut or not datefin:
        # Fallback if no dates in session or post
        return render(request, template, {'table': None})

    # Use Cargaison with denormalized fields
    qs = Cargaison.objects.filter(
        entrepot__ville_id=v_id,
        date_reception_labo__date__range=(datedebut, datefin)
    ).only(
        'idcargaison',
        'date_echantillon',
        'date_reception_labo',
        'nom_importateur',
        'nom_entrepot',
        'immatriculation',
        'numdossier',
        'codecargaison',
        'entrepot_echantillon__numrappech',
        'code_labo',
        'date_analyse',
        'resultat__dateimpression',
        'num_certificat_qualite'
    ).order_by('-date_reception_labo')

    table1 = RapportLaboTable(qs, prefix='1_')
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table1)

    if request.method == 'GET':
        export_format = request.GET.get('_export', None)
        if TableExport.is_valid_format(export_format):
            exporter = TableExport(export_format, table1)
            return exporter.response('table.{}'.format(export_format))

    return render(request, template, {'table': table1})


@login_required(login_url='login')
def echantCount(request):
    user = request.user
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)

    template = 'validationCompteur.html'
    qs = LaboReception.objects.filter(
        idcargaison__idcargaison__entrepot_id__in=allowed_entrepot_ids,
        idcargaison__idcargaison__etat='Echantillonner'
    ).select_related('idcargaison', 'idcargaison__idcargaison').order_by('-datereceptionlabo')
    
    table = EchantReception(qs, prefix='1_')
    RequestConfig(request, paginate={"per_page": 20}).configure(table)
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def echantAnalyse(request):
    user = request.user
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)

    template = 'AnalyseCompteur.html'
    qs = LaboReception.objects.filter(
        idcargaison__idcargaison__entrepot_id__in=allowed_entrepot_ids,
        idcargaison__idcargaison__etat='Analyse Labo en cours'
    ).select_related('idcargaison', 'idcargaison__idcargaison').order_by('-datereceptionlabo')
    
    table = EchantReception(qs, prefix='1_')
    RequestConfig(request, paginate={"per_page": 20}).configure(table)
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def natureProduitLabo(request, pk):
    user = request.user.id
    template = 'natureProduitLaboratoire.html'
    cargaison = Cargaison.objects.get(idcargaison=pk)
    form = NatureProduitLaboratoire(request.POST or None)
    if request.method == 'POST':
        if form.is_valid():
            produit = request.POST['natureProduit']
            if int(produit) == int(cargaison.produit.idproduit):
                return redirect('reception', pk=pk)
            else:
                produit = Produit.objects.get(idproduit=produit)
                try:
                    c = ControlNatureProduit.objects.get(idcargaison=pk)
                    c.natureProduitLabo = produit.nomproduit
                    c.userLabo = user
                    c.save(update_fields=['natureProduitLabo', 'userLabo'])

                    UserActivityLog.objects.create(
                        user=user,
                        action="Product denomination update",
                        description=f"User has changed the nature of the product for the record {cargaison.idcargaison}"
                    )

                    return redirect('reception', pk=pk)
                except:
                    c = ControlNatureProduit(idcargaison=cargaison, natureProduitLabo=produit.nomproduit, userLabo=user)
                    c.save()

                    UserActivityLog.objects.create(
                        user=user,
                        action="Product denomination update",
                        description=f"User has changed the nature of the product for the record {cargaison.idcargaison}"
                    )

                    return redirect('reception', pk=pk)
    else:
        context = {'form': form}
        return render(request, template, context)


# Saisie saisieResultat
@login_required(login_url='login')
def saisieResultat(request, pk):
    template = 'labo_analyse_form.html'
    request.session['pk'] = pk
    e = Entrepot_echantillon.objects.get(idcargaison=pk)
    a = LaboReception.objects.get(idcargaison=e)
    a = a.codelabo
    # c = Cargaison.objects.get(idcargaison=pk)

    qs = ParametresProduits.objects.raw('SELECT pp.idParametre, c.idcargaison, p.nomproduit, pp.nomParametre, r.valeurResultat, r.valeurResultatChar \
            FROM enreg_cargaison c \
            LEFT JOIN enreg_produit p \
            ON c.produit_id = p.idproduit \
            LEFT JOIN enreg_affectationparametre a \
            ON p.idproduit = a.idproduit_id \
            LEFT JOIN enreg_parametresproduits pp \
            ON a.idParametre_id = pp.idParametre \
            LEFT JOIN enreg_resultatanalyse r \
            ON pp.idParametre = r.idParametre_id \
            AND r.idcargaison_id = c.idcargaison \
            WHERE c.idcargaison = %s \
            ORDER BY a.id ASC', [pk, ])

    table = SaisieResultat(qs)
    # RequestConfig(request, paginate={"per_page": 10}).configure(table)
    context = {
        'table': table,
        'codeLabo': a,
    }
    return render(request, template, context)


@login_required(login_url='login')
def saisieResultatParametre(request, pk):
    user = request.user
    id = request.session['pk']
    cargaison = Cargaison.objects.get(idcargaison=id)
    parametre = ParametresProduits.objects.get(idParametre=pk)
    if request.method == 'POST':
        valeurResultat = request.POST['valeurResultat']
        if parametre.idParametre == 2 or parametre.idParametre == 8 or parametre.idParametre == 22:
            try:
                r = ResultatAnalyse.objects.get(idParametre=parametre, idcargaison=cargaison)
                r.valeurResultatChar = valeurResultat
                r.save(update_fields=['valeurResultatChar'])

                UserActivityLog.objects.create(
                    user=user,
                    action="Test result input",
                    description=f"User has input the test result for the record {cargaison.idcargaison}",
                )
                # print('OK')
                return redirect('saisieResultat', id)
            except:
                r = ResultatAnalyse(valeurResultatChar=valeurResultat, idParametre=parametre, idcargaison=cargaison)
                r.save()
                UserActivityLog.objects.create(
                    user=user,
                    action="Test result input",
                    description=f"User has input the test result for the record {cargaison.idcargaison}",
                )
                # print('OK')
                return redirect('saisieResultat', id)
        else:
            try:
                r = ResultatAnalyse.objects.get(idParametre=parametre, idcargaison=cargaison)
                r.valeurResultat = valeurResultat
                r.save(update_fields=['valeurResultat'])
                UserActivityLog.objects.create(
                    user=user,
                    action="Test result input",
                    description=f"User has input the test result for the record {cargaison.idcargaison}",
                )
                # print('OK')
                return redirect('saisieResultat', id)
            except:
                r = ResultatAnalyse(valeurResultat=valeurResultat, idParametre=parametre, idcargaison=cargaison)
                r.save()
                UserActivityLog.objects.create(
                    user=user,
                    action="Test result input",
                    description=f"User has input the test result for the record {cargaison.idcargaison}",
                )
                # print('OK')
                return redirect('saisieResultat', id)
    else:
        return redirect('saisieResultat', id)


@login_required(login_url='login')
@require_POST
def validationResulat(request):
    cargaison = _analysis_cargo(request, request.POST.get('idcargaison'))
    if cargaison is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)
    with transaction.atomic():
        updated = Cargaison.objects.filter(
            pk=cargaison.pk, etat__in=('Analyse Labo en cours', 'Refaire')
        ).update(etat='Validation en cours 1', date_resultat=Case(
            When(date_resultat__isnull=True, then=Value(timezone.now())),
            default=F('date_resultat'), output_field=models.DateTimeField(),
        ))
        if not updated:
            return JsonResponse({'message': 'Ce dossier a déjà changé d’état.'}, status=409)
        UserActivityLog.objects.create(
            user=request.user, action='Test result form confirmation',
            object_id=str(cargaison.pk),
            description=f'User {request.user.get_full_name()} confirmed results for cargaison {cargaison.pk}',
        )
    return JsonResponse({'status': 'success'})


@login_required(login_url='login')
@require_POST
def laboManagementReportKPIs(request):
    """
    Vue optimisée pour le Rapport de Gestion du Laboratoire.
    Basé sur les exigences strictes de la base de données actuelle.
    """
    user_id = request.user.id
    role = request.user.role_id

    # Accès restreint au management et labo (Roles 1: Admin, 6: Chef Sce, 10: Chef Labo, 5: Labo)
    if role not in (1, 5, 6, 10):
        return JsonResponse({"success": False, "error": "Accès refusé"}, status=403)
    
    try:
        params = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Filtres invalides'}, status=400)
    if not isinstance(params, dict) and not hasattr(params, 'get'):
        return JsonResponse({'success': False, 'error': 'Filtres invalides'}, status=400)
    date_range = params.get('date_range')
    entrepot_id = params.get('entrepot_id')
    produit_id = params.get('produit_id')
    importateur_id = params.get('importateur_id')

    for raw_id in (entrepot_id, produit_id, importateur_id):
        if raw_id not in (None, '', 'all') and _validation_cargo_id(raw_id) is None:
            return JsonResponse({'success': False, 'error': 'Identifiant de filtre invalide'}, status=400)
    if not isinstance(date_range, str) or len(date_range) > 24:
        return JsonResponse({'success': False, 'error': 'Période invalide'}, status=400)
    try:
        dates = date_range.split(' to ')
        if len(dates) not in (1, 2):
            raise ValueError
        start_date = datetime.strptime(dates[0], '%Y-%m-%d').date()
        end_date = datetime.strptime(dates[-1], '%Y-%m-%d').date()
        if end_date < start_date or (end_date - start_date).days > 366:
            raise ValueError
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Période invalide'}, status=400)
    start_time = timezone.make_aware(datetime.combine(start_date, time.min))
    end_time = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min))

    # Scoping par entrepôts autorisés
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)
    
    base_qs = Cargaison.objects.filter(entrepot_id__in=allowed_entrepot_ids)

    base_qs = base_qs.filter(date_reception_labo__gte=start_time, date_reception_labo__lt=end_time)

    if entrepot_id and entrepot_id != 'all':
        base_qs = base_qs.filter(entrepot_id=entrepot_id)
    if produit_id and produit_id != 'all':
        base_qs = base_qs.filter(produit_id=produit_id)
    if importateur_id and importateur_id != 'all':
        base_qs = base_qs.filter(importateur_id=importateur_id)

    # 1) Suivi des Échantillons (Table Cargaison)
    # Robust calculation: samples sampled but not yet received (date_reception_labo is null)
    # We include etat="Echantillonner", rapechctrl=1 and date_echantillon to be super robust.
    # We NO LONGER filter waiting samples by date_range to show the full current backlog
    # as requested by users who want to see everything awaiting lab reception.
    waiting_reception_qs = Cargaison.objects.filter(
        entrepot_id__in=allowed_entrepot_ids,
        date_reception_labo__isnull=True
    ).filter(Q(etat="Echantillonner") | Q(rapechctrl=1) | Q(date_echantillon__isnull=False))
    
    if entrepot_id and entrepot_id != 'all':
        waiting_reception_qs = waiting_reception_qs.filter(entrepot_id=entrepot_id)
    if produit_id and produit_id != 'all':
        waiting_reception_qs = waiting_reception_qs.filter(produit_id=produit_id)
    if importateur_id and importateur_id != 'all':
        waiting_reception_qs = waiting_reception_qs.filter(importateur_id=importateur_id)

    waiting_reception = waiting_reception_qs.count()
    received = base_qs.filter(date_reception_labo__isnull=False).count()

    # New KPIs for Lab Pipeline
    en_cours_analyse = base_qs.filter(
        date_reception_labo__isnull=False
    ).filter(
        Q(etat="En attente Resultat") | 
        Q(etat="Analyse Labo en cours") | 
        Q(etat="Refaire")
    ).count()

    attente_val2 = base_qs.filter(etat="Validation en cours 2").count()

    conforming = base_qs.filter(etat="Conforme aux exigences").count()

    # Répartitions
    breakdown_produit = list(base_qs.values('nom_produit').annotate(count=Count('idcargaison')).order_by('-count')[:10])
    breakdown_importateur = list(base_qs.values('nom_importateur').annotate(count=Count('idcargaison')).order_by('-count')[:10])
    breakdown_entrepot = list(base_qs.values('nom_entrepot').annotate(count=Count('idcargaison')).order_by('-count')[:10])

    # 2) Suivi des Certificats et de l'Impression (Table ImpressionResultat)
    # On utilise Exists pour vérifier la présence d'une entrée dans ImpressionResultat
    cert_exists = ImpressionResultat.objects.filter(idcargaison=OuterRef('pk'))
    
    # Nombre de dossiers sans certificat généré
    no_cert = base_qs.annotate(has_cert=Exists(cert_exists)).filter(has_cert=False).count()
    
    # Nombre de certificats générés
    cert_generated = base_qs.annotate(has_cert=Exists(cert_exists)).filter(has_cert=True).count()
    
    # Détails Impression (uniquement pour ceux qui ont un certificat)
    printed_exists = ImpressionResultat.objects.filter(idcargaison=OuterRef('pk'), isPrinted=True)
    waiting_print_exists = ImpressionResultat.objects.filter(idcargaison=OuterRef('pk'), isPrinted=False)
    
    cert_printed = base_qs.annotate(is_printed=Exists(printed_exists)).filter(is_printed=True).count()
    cert_waiting_print = base_qs.annotate(is_waiting=Exists(waiting_print_exists)).filter(is_waiting=True).count()

    # 3) Répartition par Statut (pour le graphique)
    status_mapping = {
        "Echantillonner": "En attente Réception",
        "En attente Resultat": "Reçu / Attente Analyse",
        "Analyse Labo en cours": "En cours d'Analyse",
        "Validation en cours 1": "Validation Chef Sce",
        "Validation en cours 2": "Validation Chef Labo",
        "Conforme aux exigences": "Certifié Conforme",
        "Non conforme aux exigences": "Certifié Non Conforme",
        "Refaire": "A Refaire"
    }
    
    raw_status_counts = base_qs.values('etat').annotate(count=Count('idcargaison'))
    processed_status_counts = []
    mapped_counts = {}
    
    for item in raw_status_counts:
        etat_tech = item['etat']
        label = status_mapping.get(etat_tech, etat_tech)
        mapped_counts[label] = mapped_counts.get(label, 0) + item['count']
    
    for label, count in mapped_counts.items():
        processed_status_counts.append({'etat': label, 'count': count})

    return JsonResponse({
        "success": True,
        "pipeline": {
            "waiting_reception": waiting_reception,
            "received": received,
            "en_cours_analyse": en_cours_analyse,
            "attente_val2": attente_val2,
            "conforming": conforming
        },
        "breakdowns": {
            "produit": breakdown_produit,
            "importateur": breakdown_importateur,
            "entrepot": breakdown_entrepot
        },
        "certification": {
            "no_cert": no_cert,
            "produced": cert_generated,
            "printed": cert_printed,
            "waiting_print": cert_waiting_print
        },
        "status_breakdown": processed_status_counts
    })


# KPI details (Dashboard modal, POST-only JSON)
@login_required(login_url='login')
@require_POST
def laboValidationKPIs(request):
    if request.user.role_id not in (1, 5, 6, 10):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    stage = request.POST.get('stage', 'all')
    if stage not in ('1', '2', 'all'):
        return JsonResponse({'message': 'Niveau invalide'}, status=400)

    now = timezone.now()
    today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = now - timedelta(days=1)
    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=request.user.id
    ).values_list('identrepot', flat=True)
    response = {}

    if stage in ('1', 'all'):
        level_one = Cargaison.objects.filter(
            etat='Validation en cours 1', entrepot_id__in=allowed_warehouses
        ).aggregate(
            pending=Count('pk'),
            late=Count('pk', filter=Q(date_reception_labo__lt=yesterday)),
        )
        decisions_today = UserActivityLog.objects.filter(
            user_id=request.user.id,
            action__in=(
                'Validation 1: CONFORME', 'Validation 1: NON CONFORME',
                'Bulk Validation 1: CONFORME', 'Bulk Validation 1: NON CONFORME',
            ),
            timestamp__gte=today_start,
        ).count()
        response['lvl1'] = {
            'pending': level_one['pending'],
            'late': level_one['late'],
            'done_today': decisions_today,
        }

    if stage in ('2', 'all'):
        response['lvl2'] = {
            'pending': Cargaison.objects.filter(
                etat='Validation en cours 2', entrepot_id__in=allowed_warehouses
            ).count(),
            'done_today': Cargaison.objects.filter(
                etat__in=('Conforme aux exigences', 'Non conforme aux exigences'),
                dateHeureAnalyseLabo__gte=today_start,
                entrepot_id__in=allowed_warehouses,
            ).count(),
        }
    return JsonResponse(response)


@login_required(login_url='login')
@require_POST
def laboImpressionKPIs(request):
    if request.user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    cache_key = f'labo_impression_kpis_{request.user.id}'
    cached_counts = cache.get(cache_key)
    if cached_counts is not None:
        return JsonResponse(cached_counts)
    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=request.user.id
    ).values_list('pk', flat=True)
    counts = ImpressionResultat.objects.filter(
        idcargaison__entrepot_id__in=allowed_warehouses
    ).aggregate(
        total=Count('idcargaison_id', distinct=True),
        completed=Count('idcargaison_id', filter=Q(isPrinted=True), distinct=True),
        remaining=Count('idcargaison_id', filter=Q(isPrinted=False) | Q(isPrinted__isnull=True), distinct=True),
    )
    cache.set(cache_key, counts, timeout=15)
    return JsonResponse(counts)


def _render_validation_details(request, pk, state):
    cargaison = _validation_scope(request.user, state).only(
        'idcargaison', 'produit_id', 'code_labo'
    ).filter(pk=pk).first()
    if cargaison is None:
        return HttpResponse('Dossier indisponible', status=404)

    assignments = AffectationParametre.objects.filter(
        idproduit_id=cargaison.produit_id
    ).select_related('idParametre').order_by('id')
    results = {
        result.idParametre_id: result
        for result in ResultatAnalyse.objects.filter(idcargaison_id=cargaison.pk)
    }
    details = []
    status_counts = {'conforme': 0, 'hors_norme': 0, 'en_attente': 0}
    for assignment in assignments:
        parameter = assignment.idParametre
        result = results.get(parameter.pk)
        is_alpha = parameter.pk in (2, 8, 22)
        value = (result.valeurResultatChar if is_alpha else result.valeurResultat) if result else None
        status = 'En attente'
        if value is not None and value != '':
            status = 'Conforme'
            if not is_alpha and ((assignment.valeurMin is not None and value < assignment.valeurMin) or
                                 (assignment.valeurMax is not None and value > assignment.valeurMax)):
                status = 'Hors norme'
        details.append({
            'name': parameter.nomParametre,
            'min': assignment.valeurMin,
            'max': assignment.valeurMax,
            'value': value,
            'status': status,
        })
        status_counts[{'Conforme': 'conforme', 'Hors norme': 'hors_norme', 'En attente': 'en_attente'}[status]] += 1
    return render(request, 'laboDetailsResultat.html', {
        'code_labo': cargaison.code_labo, 'details': details,
        'status_counts': status_counts,
    })


@login_required(login_url='login')
@require_GET
@never_cache
def affichageDetailsResultats(request, pk):
    if request.user.role_id not in (1, 5, 6):
        return HttpResponse(status=403)
    return _render_validation_details(request, pk, 'Validation en cours 1')


@login_required(login_url='login')
@require_GET
@never_cache
def affichageDetailsResultatsDroite(request, pk):
    if request.user.role_id not in (1, 5, 6, 10):
        return HttpResponse(status=403)
    return _render_validation_details(request, pk, 'Validation en cours 2')


@login_required(login_url='login')
def receptionRapports(request):
    template = 'laboReceptionRapports.html'
    form = FiltresDate()
    context = {'form': form}
    return render(request, template, context)


@login_required(login_url='login')
@require_POST
def receptionRapportsResponse(request):
    user_id = request.user.id
    params = request.POST

    # ---------- Helpers ----------
    def _s(key, default=""):
        return (params.get(key) or default).strip()

    def _i(key, default=0):
        try:
            return int(params.get(key, default))
        except Exception:
            return default

    def _parse_date_range(value: str):
        """
        Expects: 'YYYY-MM-DD - YYYY-MM-DD'
        Returns: (start_date, end_date) as date objects, or (None, None)
        """
        try:
            if not value or " - " not in value:
                return None, None
            a, b = value.split(" - ", 1)
            start = datetime.strptime(a.strip(), "%Y-%m-%d").date()
            end = datetime.strptime(b.strip(), "%Y-%m-%d").date()
            return start, end
        except Exception:
            return None, None

    # ---------- Base scope ----------
    # Leverage denormalized scoping to avoid deep joins in the main QuerySet
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        entrepot_id__in=allowed_entrepot_ids,
        date_reception_labo__isnull=False
    )

    # recordsTotal BEFORE filters/search
    records_total = qs.count()

    # ---------- Filters from modal ----------
    date_type = _s("date_type", "reception")  # 'reception' | 'echantillon'
    date_range = _s("date_range")  # 'YYYY-MM-DD - YYYY-MM-DD'
    entrepot = _s("entrepot")
    num_re = _s("num_re")
    immat = _s("immatriculation")
    code_labo_param = _s("code_labo")

    # Date range filter (mandatory on frontend)
    start_date, end_date = _parse_date_range(date_range)
    if start_date and end_date:
        if date_type == "echantillon":
            # Using __date on DateTimeField triggers a join or DB-specific extraction.
            # However, start_date/end_date are date objects, and date_echantillon is a DateTimeField.
            # Using range with date objects on a DateTimeField works efficiently in Django.
            qs = qs.filter(date_echantillon__date__range=(start_date, end_date))
        else:
            qs = qs.filter(date_reception_labo__date__range=(start_date, end_date))

    # Other filters (leveraging denormalized fields)
    if entrepot:
        qs = qs.filter(nom_entrepot__iexact=entrepot)
    if num_re:
        # Check if we have a denormalized num_re? In models.py Entrepot_echantillon has numrappechauto.
        # Cargaison doesn't seem to have numrappechauto denormalized yet, but it HAS it via Entrepot_echantillon (OneToOne).
        # Wait, I should check models.py again.
        qs = qs.filter(entrepot_echantillon__numrappechauto__iexact=num_re)
    if immat:
        qs = qs.filter(immatriculation__iexact=immat)
    if code_labo_param:
        qs = qs.filter(code_labo__iexact=code_labo_param)

    # ---------- Global search (DataTables) ----------
    search_value = _s("search[value]")
    if search_value:
        qs = qs.filter(
            Q(numdos__iexact=search_value) |
            Q(entrepot_echantillon__numrappechauto__iexact=search_value) |
            Q(code_labo__iexact=search_value) |
            Q(nom_entrepot__iexact=search_value) |
            Q(nom_importateur__iexact=search_value) |
            Q(immatriculation__iexact=search_value) |
            Q(nom_produit__iexact=search_value)
        )

    # ---------- Ordering (DataTables) ----------
    order_col = _s("order[0][column]")
    order_dir = _s("order[0][dir]", "desc").lower()

    ordering_map = {
        "0": "numdos",
        "1": "entrepot_echantillon__numrappechauto",
        "2": "code_labo",
        "3": "date_echantillon",
        "4": "date_reception_labo",
        "5": "nom_entrepot",
        "6": "nom_importateur",
        "7": "immatriculation",
        "8": "nom_produit",
    }

    order_field = ordering_map.get(order_col, "date_reception_labo")
    if order_dir == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field)

    # ---------- Export (POST) ----------
    export = _s("export")
    if export == "excel":
        rows = qs.values(
            'numdos',
            'entrepot_echantillon__numrappechauto',
            'code_labo',
            'date_echantillon',
            'date_reception_labo',
            'nom_entrepot',
            'nom_importateur',
            'immatriculation',
            'nom_produit',
        )

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Rapports"

        header_row = [
            'NUM.DOSS', 'NUM.RE', 'CODE LABO', 'DATE ECHANT.',
            'DATE RECEP.', 'ENTREPOT', 'FOURNISSEUR',
            'IMMATRICULATION', 'PRODUIT'
        ]
        sheet.append(header_row)

        for r in rows:
            sheet.append([
                r['numdos'],
                r['entrepot_echantillon__numrappechauto'],
                r['code_labo'],
                r['date_echantillon'].date() if r['date_echantillon'] else None,
                r['date_reception_labo'].date() if r['date_reception_labo'] else None,
                r['nom_entrepot'],
                r['nom_importateur'],
                r['immatriculation'],
                r['nom_produit'],
            ])

        excel_stream = io.BytesIO()
        workbook.save(excel_stream)
        excel_stream.seek(0)

        response = HttpResponse(
            excel_stream.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="rapport_reception.xlsx"'
        return response

    # recordsFiltered AFTER filters/search (Moved after export check to avoid double count if exporting)
    records_filtered = qs.count()

    # Apply values BEFORE pagination to avoid AttributeError on sliced QuerySet
    qs = qs.values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon',
        'date_reception_labo',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
    )

    # ---------- Pagination (server-side) ----------
    draw = _i("draw", 1)
    start = max(_i("start", 0), 0)
    length = _i("length", 25)

    if length <= 0:
        return JsonResponse({
            "data": [],
            "draw": draw,
            "recordsTotal": records_total,
            "recordsFiltered": records_filtered,
        })

    length = min(length, 200)

    # Use LazyPaginator
    paginator = LazyPaginator(qs, length)
    current_page = (start // length) + 1

    try:
        page = paginator.page(current_page)
    except (PageNotAnInteger, EmptyPage):
        page = paginator.page(1)

    # Convert the page object to a list of dictionaries (already dicts because of .values())
    data = list(page.object_list)

    # Rename keys for frontend compatibility
    for r in data:
        r["entrepot_echantillon__laboreception__codelabo"] = r.pop("code_labo", None)

        # Convert DateTime to Date for frontend
        dt_echantillon = r.pop("date_echantillon", None)
        r["entrepot_echantillon__dateechantillonage__date"] = dt_echantillon.date() if dt_echantillon else None

        dt_reception = r.pop("date_reception_labo", None)
        r[
            "entrepot_echantillon__laboreception__datereceptionlabo__date"] = dt_reception.date() if dt_reception else None

        r["entrepot__nomentrepot"] = r.pop("nom_entrepot", None)
        r["importateur__nomimportateur"] = r.pop("nom_importateur", None)
        r["produit__nomproduit"] = r.pop("nom_produit", None)

    return JsonResponse({
        "data": data,
        "draw": draw,
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
    })


# ===================== Async Excel export endpoints for Reception Rapports =====================
@login_required(login_url='login')
@require_POST
def receptionRapportsExportStart(request):
    """Start Celery export task for Reception Rapports. Accepts same POST params as the data endpoint.
    Returns { task_id } for polling.
    """

    # Accept both form and JSON
    def get_payload():
        ct = (request.headers.get("Content-Type") or "").lower()
        if "application/json" in ct:
            try:
                return json.loads(request.body.decode("utf-8") or "{}") or {}
            except Exception:
                return {}
        return request.POST

    params = get_payload()

    # Only pass the filters we support
    filters = {
        "date_type": (params.get("date_type") or "reception").strip(),
        "date_range": (params.get("date_range") or "").strip(),
        "entrepot": (params.get("entrepot") or "").strip(),
        "num_re": (params.get("num_re") or "").strip(),
        "immatriculation": (params.get("immatriculation") or "").strip(),
        "code_labo": (params.get("code_labo") or "").strip(),
        # optional global search
        "search": (params.get("search[value]") or params.get("search") or "").strip(),
    }

    user_id = request.user.id
    async_result = export_reception_rapports_to_xlsx.delay(user_id, filters)
    return JsonResponse({"task_id": async_result.id})


@login_required(login_url='login')
def receptionRapportsExportStatus(request, task_id: str):
    """Poll Celery task state and return progress. When finished, include a time-limited
    pre-signed download URL to the XLSX stored in S3-compatible storage.
    """
    result = AsyncResult(task_id, app=app)
    state = result.state
    meta = result.info or {}
    # Support both legacy "progress" (int) and new {percent, done, total}
    percent = 0
    if isinstance(meta, dict):
        if 'percent' in meta:
            try:
                percent = float(meta.get('percent') or 0)
            except Exception:
                percent = 0
        elif 'progress' in meta:
            try:
                percent = float(meta.get('progress') or 0)
            except Exception:
                percent = 0

    payload = {
        "state": state,
        "progress": percent,
        "ready": result.successful(),
    }
    # Optionally echo done/total if available
    if isinstance(meta, dict):
        if 'done' in meta: payload['done'] = meta.get('done')
        if 'total' in meta: payload['total'] = meta.get('total')
    if result.successful():
        # Prefer storage_key for S3/Spaces
        storage_key = None
        file_url = None
        if isinstance(meta, dict):
            storage_key = meta.get("storage_key") or meta.get("key")
            file_url = meta.get("file_url")
        # Some Celery backends may store the return value separately
        if not storage_key and hasattr(result, 'result') and isinstance(result.result, dict):
            storage_key = result.result.get("storage_key")
            if not file_url:
                file_url = result.result.get("file_url")

        # Try to provide a download URL
        # 1. Use default_storage.url() - it handles prefixes and pre-signing automatically
        if storage_key:
            try:
                payload["download_url"] = default_storage.url(storage_key)
            except Exception as e:
                print(f"default_storage.url failed: {storage_key}, error: {e}")

        # 2. Try manual S3 presigned URL as a fallback or if default_storage.url() didn't work as expected
        if not payload.get("download_url") and storage_key:
            try:
                import boto3
                expires = 24 * 3600
                bucket = getattr(settings, 'SPACE_NAME', getattr(settings, 'AWS_STORAGE_BUCKET_NAME', None))
                region = getattr(settings, 'SPACE_REGION', getattr(settings, 'AWS_S3_REGION_NAME', None))
                endpoint = getattr(settings, 'AWS_S3_ENDPOINT_URL', None)
                if not endpoint:
                    space_endpoint = getattr(settings, 'SPACE_ENDPOINT', 'digitaloceanspaces.com')
                    if region:
                        endpoint = f"https://{region}.{space_endpoint}"

                access_key = getattr(settings, 'AWS_ACCESS_KEY_ID', getattr(settings, 'SPACE_ACCESS_KEY', None))
                secret_key = getattr(settings, 'AWS_SECRET_ACCESS_KEY', getattr(settings, 'SPACE_SECRET', None))

                if access_key and secret_key and bucket:
                    s3 = boto3.client(
                        's3',
                        endpoint_url=endpoint,
                        aws_access_key_id=access_key,
                        aws_secret_access_key=secret_key,
                        region_name=region,
                    )

                    # Robust key handling for manual S3 presigning
                    full_key = storage_key
                    # Prepend 'media/' if using MediaRootS3BotoStorage and it's missing
                    if not full_key.startswith("media/") and getattr(settings, 'DEFAULT_FILE_STORAGE', '').endswith(
                            'MediaRootS3BotoStorage'):
                        full_key = f"media/{full_key}"

                    url = s3.generate_presigned_url(
                        ClientMethod='get_object',
                        Params={'Bucket': bucket, 'Key': full_key},
                        ExpiresIn=expires,
                    )
                    payload["download_url"] = url
            except Exception as e:
                # Log but don't fail, we have other options
                print(f"S3 presign failed: {e}")

        # 2. Use file_url from task result if no download_url yet
        if not payload.get("download_url") and file_url:
            payload["download_url"] = file_url

        # 3. Last resort: legacy fallback to local /tmp path served by Django
        if not payload.get("download_url"):
            download_url = request.build_absolute_uri(
                reverse('receptionRapportsExportDownload', kwargs={"task_id": task_id})
            )
            payload["download_url"] = download_url
    elif result.failed():
        payload["error"] = str(meta.get("error", "Export failed")) if isinstance(meta, dict) else "Export failed"
    return JsonResponse(payload)


@login_required(login_url='login')
def receptionRapportsExportDownload(request, task_id: str):
    """Serve the generated XLSX for a completed export task if owned by the current user."""
    user_id = request.user.id
    # Our task saves file to system temp dir with pattern rapport_reception_{user_id}_{task_id}.xlsx
    fname = f"rapport_reception_{user_id}_{task_id}.xlsx"
    fpath = os.path.join(tempfile.gettempdir(), fname)
    if not os.path.exists(fpath):
        return JsonResponse({"error": "File not found or not ready yet"}, status=404)

    with open(fpath, 'rb') as fh:
        data = fh.read()
    resp = HttpResponse(data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="rapport_reception.xlsx"'
    return resp


@login_required(login_url='login')
def receptionRapportsGenerate(request):
    template = 'laboReceptionRapportsFiltres.html'
    # Get the search value from the request's GET parameters
    if request.method == 'POST':
        date_d = request.POST['date_d']
        date_f = request.POST['date_f']

        request.session['date_d'] = date_d
        request.session['date_f'] = date_f

        form = FiltresDate()
        context = {'form': form}
        return render(request, template, context)
    else:
        return redirect('receptionRapports')


@login_required(login_url='login')
def receptionRapportsResponseFiltres(request):
    user = request.user.id
    ville = AffectationVille.objects.filter(username_id=user).values_list('ville_id', flat=True)
    qs = Cargaison.objects.filter(
        entrepot__ville__affectationville__username_id=user,
    ).values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon__date',
        'date_reception_labo__date',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
    ).order_by('-dateheurecargaison')

    date_d = request.session['date_d']
    date_f = request.session['date_f']

    # Apply search filter to the QuerySet
    if date_d and date_f:
        qs = qs.filter(
            date_reception_labo__date__range=(date_d, date_f)
        )

    if date_d:
        qs = qs.filter(
            date_reception_labo__date=(date_d)
        )
        print(date_d)

    if date_f:
        qs = qs.filter(
            date_reception_labo__date=(date_f)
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

    export = request.GET.get('export', None)
    if export == 'excel':
        # Retrieve all data (no lazy pagination) and store it in a list
        data = list(qs)

        # Create a new Excel workbook
        workbook = Workbook()
        sheet = workbook.active

        # Write headers to the Excel file
        header_row = ['NUM.DOSS', 'NUM.RE', 'CODE LABO', 'DATE ECHANT.', 'DATE RECEP.', 'ENTREPOT',
                      'FOURNISSEUR',
                      'IMMATRICULATION', 'PRODUIT']

        # Combine header and data rows using zip
        all_rows = [header_row] + [
            [
                row['numdos'],
                row['entrepot_echantillon__numrappechauto'],
                row['code_labo'],
                row['date_echantillon__date'],
                row['date_reception_labo__date'],
                row['nom_entrepot'],
                row['nom_importateur'],
                row['immatriculation'],
                row['nom_produit'],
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


### Ajax Handlers
def _validation_scope(user, state):
    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('identrepot', flat=True)
    return Cargaison.objects.filter(etat=state, entrepot_id__in=allowed_warehouses)


def _validation_cargo_id(raw_id):
    try:
        value = int(raw_id)
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= 2147483647 else None


def _validation_bulk_ids(request):
    raw_ids = request.POST.getlist('selectedRowIds[]')
    if not raw_ids or len(raw_ids) > 100:
        return None
    ids = [_validation_cargo_id(raw_id) for raw_id in raw_ids]
    if any(value is None for value in ids) or len(set(ids)) != len(ids):
        return None
    return ids


def _validation1_decision(request, decision):
    if request.user.role_id not in (1, 6):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    cargo_id = _validation_cargo_id(request.POST.get('idcargaison'))
    if cargo_id is None:
        return JsonResponse({'message': 'Dossier invalide'}, status=400)
    with transaction.atomic():
        changes = {'etat': 'Refaire'} if decision == 'refaire' else {
            'etat': 'Validation en cours 2',
            'conformite': 'Conforme aux exigences' if decision == 'conforme' else 'Non conforme aux exigences',
            'impression': False,
        }
        updated = _validation_scope(request.user, 'Validation en cours 1').filter(pk=cargo_id).update(**changes)
        if not updated:
            return JsonResponse({'message': 'Dossier indisponible ou déjà traité'}, status=409)
        UserActivityLog.objects.create(
            user=request.user,
            action={'refaire': 'Validation: Request Re-analysis',
                    'conforme': 'Validation 1: CONFORME',
                    'nonconforme': 'Validation 1: NON CONFORME'}[decision],
            object_id=str(cargo_id),
            description=f'Cargaison {cargo_id}: validation niveau 1 ({decision}).',
        )
    return JsonResponse({'status': 'success', 'updated': 1})


def _validation1_bulk_decision(request, decision):
    if request.user.role_id not in (1, 6):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    ids = _validation_bulk_ids(request)
    if ids is None:
        return JsonResponse({'message': 'Sélection invalide (100 dossiers maximum)'}, status=400)
    with transaction.atomic():
        queryset = _validation_scope(request.user, 'Validation en cours 1').select_for_update().filter(pk__in=ids)
        available_ids = list(queryset.values_list('pk', flat=True))
        if len(available_ids) != len(ids):
            return JsonResponse({'message': 'La sélection contient un dossier indisponible ou déjà traité'}, status=409)
        changes = {'etat': 'Refaire'} if decision == 'refaire' else {
            'etat': 'Validation en cours 2',
            'conformite': 'Conforme aux exigences' if decision == 'conforme' else 'Non conforme aux exigences',
            'impression': False,
        }
        Cargaison.objects.filter(pk__in=available_ids, etat='Validation en cours 1').update(**changes)
        UserActivityLog.objects.create(
            user=request.user,
            action={'refaire': 'Bulk Validation: REFAIRE',
                    'conforme': 'Bulk Validation 1: CONFORME',
                    'nonconforme': 'Bulk Validation 1: NON CONFORME'}[decision],
            description=f'User processed {len(ids)} samples at level 1 ({decision}). IDs: {", ".join(map(str, ids))}',
        )
    return JsonResponse({'status': 'success', 'updated': len(ids)})


@login_required(login_url='login')
@require_POST
def refaireAjx(request):
    if request.user.role_id not in (1, 6, 10):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    cargo_id = _validation_cargo_id(request.POST.get('idcargaison'))
    if cargo_id is None:
        return JsonResponse({'message': 'Dossier invalide'}, status=400)
    states = ('Validation en cours 1', 'Validation en cours 2') if request.user.role_id == 1 else (
        ('Validation en cours 1',) if request.user.role_id == 6 else ('Validation en cours 2',)
    )
    with transaction.atomic():
        updated = _validation_scope(request.user, states[0]).filter(pk=cargo_id).update(etat='Refaire')
        if not updated and len(states) == 2:
            updated = _validation_scope(request.user, states[1]).filter(pk=cargo_id).update(etat='Refaire')
        if not updated:
            return JsonResponse({'message': 'Dossier indisponible ou déjà traité'}, status=409)
        UserActivityLog.objects.create(
            user=request.user, action='Validation: Request Re-analysis', object_id=str(cargo_id),
            description=f'Cargaison {cargo_id}: user requested re-analysis.',
        )
    return JsonResponse({'status': 'success', 'updated': 1})

# Validation du responsable Division LABO OCC
@login_required(login_url='login')
@require_POST
def conformeAjx(request):
    return _validation1_decision(request, 'conforme')

@login_required(login_url='login')
@require_POST
def nonconformeAjx(request):
    return _validation1_decision(request, 'nonconforme')

@login_required(login_url='login')
@require_POST
def affichagetableauvalidation1Response(request):
    if request.user.role_id not in (1, 5, 6):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    params = request.POST
    try:
        draw = int(params.get('draw', 0))
        start = int(params.get('start', 0))
        length = int(params.get('length', 10))
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    if not (0 <= draw <= 2147483647 and 0 <= start <= 1000000 and 1 <= length <= 100):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    search_value = (params.get('search[value]') or '').strip()
    if len(search_value) > 100:
        return JsonResponse({'message': 'Recherche trop longue'}, status=400)

    queryset = _validation_scope(request.user, 'Validation en cours 1')
    records_total = queryset.count()
    if search_value:
        if search_value.isascii() and search_value.isdecimal():
            queryset = queryset.filter(
                Q(code_labo=int(search_value)) | Q(num_certificat_qualite=int(search_value))
            ) if len(search_value) <= 10 and int(search_value) <= 2147483647 else queryset.none()
        else:
            queryset = queryset.filter(
                Q(nom_importateur__istartswith=search_value) |
                Q(nom_entrepot__istartswith=search_value) |
                Q(nom_produit__istartswith=search_value) |
                Q(immatriculation__istartswith=search_value)
            )
        records_filtered = queryset.count()
    else:
        records_filtered = records_total

    rows = list(queryset.order_by('-date_reception_labo', '-pk').values(
        'idcargaison', 'date_reception_labo', 'nom_importateur', 'nom_entrepot',
        'code_labo', 'num_certificat_qualite', 'nom_produit'
    )[start:start + length])
    for row in rows:
        received = row.pop('date_reception_labo')
        row['entrepot_echantillon__laboreception__datereceptionlabo__date'] = received.date() if received else None
        row['importateur__nomimportateur'] = row.pop('nom_importateur')
        row['entrepot__nomentrepot'] = row.pop('nom_entrepot')
        row['entrepot_echantillon__laboreception__codelabo'] = row.pop('code_labo')
        row['entrepot_echantillon__laboreception__numcertificatqualite'] = row.pop('num_certificat_qualite')
        row['produit__nomproduit'] = row.pop('nom_produit')
    return JsonResponse({
        'draw': draw, 'data': rows,
        'recordsTotal': records_total, 'recordsFiltered': records_filtered,
    })


@login_required(login_url='login')
@require_POST
def affichagetableauvalidation2Response(request):
    if request.user.role_id not in (1, 5, 6, 10):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    params = request.POST
    try:
        draw = int(params.get('draw', 0))
        start = int(params.get('start', 0))
        length = int(params.get('length', 10))
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    if not (0 <= draw <= 2147483647 and 0 <= start <= 1000000 and 1 <= length <= 100):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    search_value = (params.get('search[value]') or '').strip()
    if len(search_value) > 100:
        return JsonResponse({'message': 'Recherche trop longue'}, status=400)

    queryset = _validation_scope(request.user, 'Validation en cours 2')
    records_total = queryset.count()
    if search_value:
        if search_value.isascii() and search_value.isdecimal():
            queryset = queryset.filter(
                Q(code_labo=int(search_value)) | Q(num_certificat_qualite=int(search_value))
            ) if len(search_value) <= 10 and int(search_value) <= 2147483647 else queryset.none()
        else:
            queryset = queryset.filter(
                Q(nom_importateur__istartswith=search_value) |
                Q(nom_entrepot__istartswith=search_value) |
                Q(nom_produit__istartswith=search_value) |
                Q(immatriculation__istartswith=search_value)
            )
        records_filtered = queryset.count()
    else:
        records_filtered = records_total

    rows = list(queryset.order_by('-date_reception_labo', '-pk').values(
        'idcargaison', 'date_reception_labo', 'nom_importateur', 'nom_entrepot',
        'code_labo', 'num_certificat_qualite', 'nom_produit'
    )[start:start + length])
    for row in rows:
        received = row.pop('date_reception_labo')
        row['entrepot_echantillon__laboreception__datereceptionlabo__date'] = received.date() if received else None
        row['importateur__nomimportateur'] = row.pop('nom_importateur')
        row['entrepot__nomentrepot'] = row.pop('nom_entrepot')
        row['entrepot_echantillon__laboreception__codelabo'] = row.pop('code_labo')
        row['entrepot_echantillon__laboreception__numcertificatqualite'] = row.pop('num_certificat_qualite')
        row['produit__nomproduit'] = row.pop('nom_produit')
    return JsonResponse({
        'draw': draw, 'data': rows,
        'recordsTotal': records_total, 'recordsFiltered': records_filtered,
    })


def _validation2_decision(request, decision):
    if request.user.role_id not in (1, 10):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    cargo_id = _validation_cargo_id(request.POST.get('idcargaison'))
    if cargo_id is None:
        return JsonResponse({'message': 'Dossier invalide'}, status=400)
    with transaction.atomic():
        cargo = _validation_scope(request.user, 'Validation en cours 2').select_for_update().filter(pk=cargo_id).first()
        if cargo is None or ImpressionResultat.objects.filter(idcargaison_id=cargo_id).exists():
            return JsonResponse({'message': 'Dossier indisponible ou déjà traité'}, status=409)
        conforming = decision == 'conforme'
        state = 'Conforme aux exigences' if conforming else 'Non conforme aux exigences'
        ImpressionResultat.objects.create(idcargaison_id=cargo_id, isConforme=conforming, isPrinted=False)
        Cargaison.objects.filter(pk=cargo_id).update(
            etat=state, conformite=state, impression='0', dateHeureAnalyseLabo=timezone.now(),
        )
        UserActivityLog.objects.create(
            user=request.user, action=f'Validation 2: {"CONFORME" if conforming else "NON CONFORME"}',
            object_id=str(cargo_id), description=f'Cargaison {cargo_id}: validation finale ({decision}).',
        )
    return JsonResponse({'status': 'success', 'updated': 1})


@login_required(login_url='login')
@require_POST
def conformeAjx2(request):
    return _validation2_decision(request, 'conforme')


@login_required(login_url='login')
@require_POST
def nonconformeAjx2(request):
    return _validation2_decision(request, 'nonconforme')


@login_required(login_url='login')
@require_POST
def responseAffichagetableauimpression(request):
    if request.user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    try:
        params = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'message': 'Filtres invalides'}, status=400)
    if not hasattr(params, 'get'):
        return JsonResponse({'message': 'Filtres invalides'}, status=400)
    try:
        draw = int(params.get('draw', 0))
        start = int(params.get('start', 0))
        length = int(params.get('length', 10))
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    if not (0 <= draw <= 2147483647 and 0 <= start <= 1000000 and 1 <= length <= 100):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    printed_status = params.get('printed_status', 'not_printed')
    if printed_status not in ('not_printed', 'printed', 'all'):
        return JsonResponse({'message': 'Statut invalide'}, status=400)
    search = params.get('search')
    search_value = search.get('value') if isinstance(search, dict) else params.get('search[value]')
    search_value = search_value or params.get('q') or ''
    if not isinstance(search_value, str) or len(search_value) > 100:
        return JsonResponse({'message': 'Recherche invalide'}, status=400)
    search_value = search_value.strip()
    dates = []
    for name in ('date_start', 'date_end'):
        value = params.get(name) or ''
        if not isinstance(value, str) or len(value) > 10:
            return JsonResponse({'message': 'Date invalide'}, status=400)
        try:
            dates.append(datetime.strptime(value, '%Y-%m-%d').date() if value else None)
        except ValueError:
            return JsonResponse({'message': 'Date invalide'}, status=400)
    if dates[0] and dates[1] and dates[0] > dates[1]:
        return JsonResponse({'message': 'Période invalide'}, status=400)

    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=request.user.id
    ).values_list('pk', flat=True)
    print_ids = ImpressionResultat.objects.values('idcargaison_id')
    if printed_status == 'not_printed':
        print_ids = print_ids.exclude(isPrinted=True)
    elif printed_status == 'printed':
        print_ids = print_ids.filter(isPrinted=True)
    base = Cargaison.objects.filter(
        entrepot_id__in=allowed_warehouses, pk__in=print_ids
    )
    records_total = base.count()
    queryset = base
    if dates[0]:
        queryset = queryset.filter(date_reception_labo__gte=timezone.make_aware(datetime.combine(dates[0], time.min)))
    if dates[1]:
        queryset = queryset.filter(date_reception_labo__lt=timezone.make_aware(datetime.combine(dates[1] + timedelta(days=1), time.min)))
    if search_value:
        if search_value.isascii() and search_value.isdecimal():
            if len(search_value) <= 10 and int(search_value) <= 2147483647:
                queryset = queryset.filter(Q(code_labo=int(search_value)) | Q(num_certificat_qualite=int(search_value)))
            else:
                queryset = queryset.none()
        else:
            queryset = queryset.filter(
                Q(nom_importateur__istartswith=search_value) |
                Q(nom_entrepot__istartswith=search_value) |
                Q(nom_produit__istartswith=search_value) |
                Q(immatriculation__istartswith=search_value) |
                Q(nom_frontiere__istartswith=search_value)
            )
    records_filtered = queryset.count() if search_value or any(dates) else records_total
    rows = list(queryset.order_by('date_reception_labo', 'pk').values(
        'idcargaison', 'date_reception_labo', 'num_certificat_qualite',
        'code_labo', 'nom_produit', 'nom_importateur', 'nom_entrepot', 'immatriculation'
    )[start:start + length])
    for row in rows:
        received = row.pop('date_reception_labo')
        row['dateReceptionLabo'] = received.date() if received else None
        for source, target in (
            ('code_labo', 'codelabo'), ('num_certificat_qualite', 'numcertificatqualite'),
            ('nom_produit', 'nomproduit'), ('nom_importateur', 'nomimportateur'),
            ('nom_entrepot', 'nomentrepot'),
        ):
            row[target] = row.pop(source)
    return JsonResponse({
        'data': rows, 'draw': draw,
        'recordsTotal': records_total, 'recordsFiltered': records_filtered,
    })


@login_required(login_url='login')
@require_POST
def responseArchivesTableau(request):
    if request.user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    params = request.POST
    try:
        draw = int(params.get('draw', 0))
        start = int(params.get('start', 0))
        length = int(params.get('length', 10))
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    if not (0 <= draw <= 2147483647 and 0 <= start <= 1000000 and 1 <= length <= 100):
        return JsonResponse({'message': 'Pagination invalide'}, status=400)
    code = (params.get('code_labo') or '').strip()
    certificate = (params.get('num_certificat') or '').strip()
    search = (params.get('search[value]') or '').strip()
    if any(len(value) > 100 for value in (code, certificate, search)):
        return JsonResponse({'message': 'Recherche trop longue'}, status=400)
    dates = []
    for name in ('date_start', 'date_end'):
        value = params.get(name) or ''
        if len(value) > 10:
            return JsonResponse({'message': 'Date invalide'}, status=400)
        try:
            dates.append(datetime.strptime(value, '%Y-%m-%d').date() if value else None)
        except ValueError:
            return JsonResponse({'message': 'Date invalide'}, status=400)
    if dates[0] and dates[1] and dates[0] > dates[1]:
        return JsonResponse({'message': 'Période invalide'}, status=400)
    if not any((code, certificate, search, *dates)):
        return JsonResponse({'message': 'Ajoutez un critère de recherche'}, status=400)
    for value in (code, certificate):
        if value and (not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) > 2147483647):
            return JsonResponse({'message': 'Code invalide'}, status=400)

    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=request.user.id
    ).values_list('pk', flat=True)
    printed = ImpressionResultat.objects.filter(isPrinted=True)
    if dates[0]:
        printed = printed.filter(printDate__gte=dates[0])
    if dates[1]:
        printed = printed.filter(printDate__lte=dates[1])
    queryset = Cargaison.objects.filter(
        entrepot_id__in=allowed_warehouses,
        pk__in=printed.values('idcargaison_id'),
    )
    if code:
        queryset = queryset.filter(code_labo=int(code))
    if certificate:
        queryset = queryset.filter(num_certificat_qualite=int(certificate))
    if search:
        if search.isascii() and search.isdecimal():
            queryset = queryset.filter(
                Q(code_labo=int(search)) | Q(num_certificat_qualite=int(search))
            ) if len(search) <= 10 and int(search) <= 2147483647 else queryset.none()
        else:
            queryset = queryset.filter(
                Q(nom_importateur__istartswith=search) |
                Q(nom_entrepot__istartswith=search) |
                Q(nom_produit__istartswith=search) |
                Q(immatriculation__istartswith=search)
            )
    count = queryset.count()
    latest_print_date = printed.filter(
        idcargaison_id=OuterRef('pk')
    ).order_by('-idImpression').values('printDate')[:1]
    rows = list(queryset.annotate(print_date_val=Subquery(latest_print_date))
                .order_by('-print_date_val', '-pk').values(
                    'idcargaison', 'print_date_val', 'code_labo', 'num_certificat_qualite',
                    'nom_importateur', 'nom_entrepot', 'immatriculation', 'nom_produit',
                )[start:start + length])
    for row in rows:
        row['impressionresultat__printDate'] = row.pop('print_date_val')
        for source, target in (
            ('code_labo', 'codelabo'), ('num_certificat_qualite', 'numcertificatqualite'),
            ('nom_importateur', 'nomimportateur'), ('nom_entrepot', 'nomentrepot'),
            ('nom_produit', 'nomproduit'),
        ):
            row[target] = row.pop(source)
    return JsonResponse({'data': rows, 'draw': draw,
                         'recordsTotal': count, 'recordsFiltered': count})


@login_required(login_url='login')
@require_POST
def responseImpressionReport(request):
    if request.user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    try:
        filters = parse_impression_report_filters(request.POST)
    except ValueError as exc:
        return JsonResponse({'message': str(exc)}, status=400)
    try:
        task = generate_impression_report_task.delay(request.user.id, filters)
    except Exception:
        logger.exception('Impression report dispatch failed')
        return JsonResponse({'message': 'Impossible de lancer le rapport'}, status=503)
    cache.set(f'impression_report_owner_{task.id}', request.user.id, timeout=86400)
    UserActivityLog.objects.create(
        user=request.user, action='Impression Report Task', object_id=task.id,
        description=f"Rapport d’impressions {filters['date_start']}–{filters['date_end']} lancé.",
    )
    return JsonResponse({'task_id': task.id}, status=202)


def _user_owns_impression_report(user, task_id):
    if cache.get(f'impression_report_owner_{task_id}') == user.id:
        return True
    return UserActivityLog.objects.filter(
        user_id=user.id, action='Impression Report Task', object_id=task_id,
    ).exists()


@login_required(login_url='login')
@require_GET
def impressionReportStatus(request, task_id):
    if len(task_id) > 100 or request.user.role_id not in (1, 5) or not _user_owns_impression_report(request.user, task_id):
        return JsonResponse({'message': 'Tâche indisponible'}, status=404)
    task = AsyncResult(task_id, app=app)
    state = task.state
    response = {'state': state, 'phase': 'queued', 'percent': 0, 'message': 'En attente du traitement…'}
    if state == 'PROGRESS':
        info = task.info if isinstance(task.info, dict) else {}
        phase = info.get('phase', 'filtering')
        response.update({
            'phase': phase, 'percent': info.get('percent', 0),
            'message': {
                'filtering': 'Recherche des impressions…',
                'loading': 'Préparation des données…',
                'rendering': 'Création du document…',
                'saving': 'Enregistrement du fichier…',
            }.get(phase, 'Génération en cours…'),
        })
    elif state == 'SUCCESS':
        result = task.result if isinstance(task.result, dict) else {}
        if result.get('storage_key'):
            response.update({
                'phase': 'ready', 'percent': 100, 'message': 'Rapport prêt.',
                'format': result.get('format'), 'total': result.get('total', 0),
                'download_url': reverse('impressionReportDownload', kwargs={'task_id': task_id}),
            })
        else:
            response.update({'state': 'FAILURE', 'phase': 'failed',
                             'message': result.get('error', 'Le rapport n’a pas pu être généré.')})
    elif state in ('FAILURE', 'REVOKED'):
        response.update({'state': 'FAILURE', 'phase': 'failed',
                         'message': 'Échec de génération. Réessayez avec une période plus courte.'})
    return JsonResponse(response)


@login_required(login_url='login')
@require_GET
def impressionReportDownload(request, task_id):
    if len(task_id) > 100 or request.user.role_id not in (1, 5) or not _user_owns_impression_report(request.user, task_id):
        return HttpResponse('Document indisponible', status=404)
    task = AsyncResult(task_id, app=app)
    if task.state != 'SUCCESS':
        return HttpResponse('Le rapport n’est pas prêt', status=400)
    result = task.result if isinstance(task.result, dict) else {}
    storage_key = result.get('storage_key')
    extension = result.get('format')
    storage = generated_document_storage(default_storage)
    if not storage_key or extension not in ('pdf', 'xlsx') or not storage.exists(storage_key):
        return HttpResponse('Fichier introuvable', status=404)
    content_type = ('application/pdf' if extension == 'pdf'
                    else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    try:
        return FileResponse(
            storage.open(storage_key, 'rb'), content_type=content_type,
            as_attachment=extension != 'pdf' or request.GET.get('inline') != '1',
            filename=result.get('file_name', f'rapport_impressions.{extension}'),
        )
    except Exception:
        logger.exception('Impression report download failed')
        return HttpResponse('Téléchargement impossible', status=500)


@login_required(login_url='login')
@require_POST
def confirm_print(request):
    if request.user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'message': 'Données invalides'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'message': 'Données invalides'}, status=400)
    raw_ids = payload.get('selectedRowIds') or [payload.get('idcargaison')]
    if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
        return JsonResponse({'message': 'Sélection invalide'}, status=400)
    ids = [_validation_cargo_id(value) for value in raw_ids]
    if any(value is None for value in ids) or len(set(ids)) != len(ids):
        return JsonResponse({'message': 'Sélection invalide'}, status=400)
    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=request.user.id
    ).values_list('pk', flat=True)
    eligible_ids = ImpressionResultat.objects.exclude(isPrinted=True).values('idcargaison_id')
    available = Cargaison.objects.filter(
        pk__in=ids, entrepot_id__in=allowed_warehouses
    ).filter(pk__in=eligible_ids).count()
    if available != len(ids):
        return JsonResponse({'message': 'Certificat indisponible ou déjà imprimé'}, status=409)
    for cargo_id in ids:
        lock_key = f'print_lock_confirm_{cargo_id}_{request.user.id}'
        if not idempotency_check(lock_key):
            return JsonResponse({'message': 'Impression déjà en cours'}, status=409)
        mark_certificate_as_printed(cargo_id)
        UserActivityLog.objects.create(
            user=request.user, action='Certificat Imprimé (Confirmé)', object_id=str(cargo_id),
            description=f'Impression confirmée via l’interface pour la cargaison {cargo_id}.',
        )
    cache.delete(f'labo_impression_kpis_{request.user.id}')
    return JsonResponse({'status': 'success', 'updated': len(ids)})


# Fonction pour impression Certificat
@login_required(login_url='login')
@require_POST
def impressioncertificat(request):
    user = request.user
    if user.role_id not in (1, 5):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'message': 'Données invalides'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'message': 'Données invalides'}, status=400)
    cargo_id = _validation_cargo_id(payload.get('idcargaison'))
    marks_printed = payload.get('mark_printed', True)
    if cargo_id is None or not isinstance(marks_printed, bool):
        return JsonResponse({'message': 'Certificat invalide'}, status=400)

    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('pk', flat=True)
    cargo = Cargaison.objects.filter(
        pk=cargo_id, entrepot_id__in=allowed_warehouses
    ).values('idcargaison', 'entrepot__ville_id').first()
    if cargo is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)
    impressions = ImpressionResultat.objects.filter(idcargaison_id=cargo_id)
    eligible = impressions.exclude(isPrinted=True) if marks_printed else impressions.filter(isPrinted=True)
    if not eligible.exists():
        return JsonResponse({'message': 'Certificat indisponible pour cette action'}, status=409)

    city_id = cargo['entrepot__ville_id']
    assignment = AffectationVille.objects.select_related('ville').filter(
        username_id=user.id, ville_id=city_id
    ).first()
    if assignment is None:
        return JsonResponse({'message': 'Ville non autorisée'}, status=403)
    sign_left = sign_right = lab = None
    for signing in AffectationLaboratoire.objects.filter(ville_id=city_id).select_related('userId', 'idLaboratoire'):
        if signing.signGauche and sign_left is None:
            sign_left = signing.userId
        elif not signing.signGauche and sign_right is None:
            sign_right = signing.userId
            lab = signing.idLaboratoire
    if not sign_left or not sign_right or not lab:
        return JsonResponse({'message': 'Signataires ou laboratoire non configurés pour cette ville'}, status=400)

    def signer_data(signer):
        return {key: getattr(signer, key) for key in ('first_name', 'last_name', 'poste', 'fonction')}

    lock_key = f'print_lock_gen_{cargo_id}_{user.id}_{int(marks_printed)}'
    if not cache.add(lock_key, True, timeout=120):
        return JsonResponse({'message': 'Impression déjà en cours'}, status=409)
    try:
        task = generate_certificates_pdf_task.delay(
            [str(cargo_id)], (assignment.ville.province or '').upper(),
            signer_data(sign_left), signer_data(sign_right), lab.denominationLaboratoire,
            marks_printed=marks_printed, user_id=user.id,
        )
    except Exception:
        cache.delete(lock_key)
        logger.exception('Single certificate task dispatch failed')
        return JsonResponse({'message': 'Impossible de lancer la génération'}, status=503)
    cache.set(f'bulk_print_owner_{task.id}', user.id, timeout=86400)
    cache.set(f'print_task_lock_{task.id}', lock_key, timeout=86400)
    UserActivityLog.objects.create(
        user=user, action='Bulk Certificate Print Task', object_id=task.id,
        description=f'{"Impression" if marks_printed else "Réimpression"} du certificat {cargo_id} lancée.',
    )
    return JsonResponse({'task_id': task.id, 'status': 'queued'}, status=202)


# Ajax response
@login_required(login_url='login')
@require_POST
def responseAffichageanalyse(request):
    user = request.user
    id = user.id
    role = user.role_id
    if role == 5 or role == 1:
        # ---------------------------
        # Read POST payload safely
        # ---------------------------
        def get_payload():
            ct = (request.headers.get("Content-Type") or "").lower()
            if "application/json" in ct:
                try:
                    return json.loads(request.body.decode("utf-8") or "{}") or {}
                except Exception:
                    return {}
            # regular form POST
            return request.POST

        params = get_payload()

        # Get filter parameters
        date_debut = params.get('date_debut')
        date_fin = params.get('date_fin')
        code_labo_filter = params.get('code_labo_filter')

        # Leverage denormalized scoping to avoid deep joins in the main QuerySet
        allowed_entrepot_ids = Entrepot.objects.filter(
            ville__affectationville__username_id=id
        ).values_list('identrepot', flat=True)

        # Subqueries to calculate completion percentage
        total_params_sq = AffectationParametre.objects.filter(
            idproduit=OuterRef('produit_id')
        ).values('idproduit').annotate(count=Count('idParametre')).values('count')

        done_params_sq = ResultatAnalyse.objects.filter(
            idcargaison=OuterRef('pk')
        ).values('idcargaison').annotate(count=Count('idParametre')).values('count')

        qs = Cargaison.objects.filter(
            etat='Analyse Labo en cours',
            entrepot_id__in=allowed_entrepot_ids
        ).annotate(
            total_params=Coalesce(Subquery(total_params_sq), 0),
            done_params=Coalesce(Subquery(done_params_sq), 0)
        )

        # Apply filters (leveraging denormalized fields)
        has_filter = False
        if date_debut:
            qs = qs.filter(date_reception_labo__gte=date_debut)
            has_filter = True
        if date_fin:
            qs = qs.filter(date_reception_labo__date__lte=date_fin)
            has_filter = True
        if code_labo_filter:
            if code_labo_filter.isdigit():
                qs = qs.filter(code_labo=int(code_labo_filter))
            else:
                qs = qs.filter(code_labo__icontains=code_labo_filter)
            has_filter = True

        # recordsTotal for DataTables (count before search/filters but within scope)
        recordsTotal = qs.count()

        # Get the search value from the request's GET parameters
        search_value = params.get('search', {}).get('value') if isinstance(params.get('search'), dict) else params.get('search[value]')
        search_value = search_value or params.get('q')

        # If no filter is applied, return empty data (as requested "before display... a filter has to be applied")
        if not has_filter and not search_value:
            return JsonResponse({
                'data': [],
                'draw': int(params.get('draw', 1)),
                'recordsTotal': recordsTotal,
                'recordsFiltered': 0,
            })

        # Apply search filter to the QuerySet (leveraging denormalized fields and indexes)
        if search_value:
            search_q = Q(immatriculation__icontains=search_value) | \
                       Q(nom_produit__icontains=search_value) | \
                       Q(nom_importateur__icontains=search_value) | \
                       Q(nom_entrepot__icontains=search_value)
            
            if search_value.isdigit():
                val = int(search_value)
                search_q |= Q(code_labo=val) | Q(numdos=val)
            else:
                search_q |= Q(code_labo__icontains=search_value)
                
            qs = qs.filter(search_q)

        # recordsFiltered for DataTables
        recordsFiltered = qs.count()

        qs = qs.values(
            'idcargaison',
            'date_reception_labo',
            'code_labo',
            'entrepot_echantillon__numrappechauto',
            'numdos',
            'immatriculation',
            'nom_produit',
            'total_params',
            'done_params'
        ).order_by('date_reception_labo')

        # Pagination parameters
        draw = int(params.get('draw', 1))
        start = int(params.get('start', 0))
        length = int(params.get('length', 13))

        if length <= 0:
            return JsonResponse({
                'data': [],
                'draw': draw,
                'recordsTotal': recordsTotal,
                'recordsFiltered': recordsFiltered,
            })

        # Use direct slicing for performance
        data = list(qs[start:start+length])

        # Rename keys for frontend compatibility
        for r in data:
            # Date handling
            dt_rec = r.pop("date_reception_labo", None)
            if dt_rec:
                r["date_reception_labo__date"] = dt_rec.date()
                r["entrepot_echantillon__laboreception__datereceptionlabo__date"] = dt_rec.date()
            else:
                r["date_reception_labo__date"] = None
                r["entrepot_echantillon__laboreception__datereceptionlabo__date"] = None

            # Keep both original and legacy keys for compatibility
            r["entrepot_echantillon__laboreception__codelabo"] = r.get("code_labo")
            r["produit__nomproduit"] = r.get("nom_produit")

            # Completion Percentage
            total = r.pop("total_params", 0) or 0
            done = r.pop("done_params", 0) or 0
            r["completion_percent"] = round((done / total * 100), 1) if total > 0 else 0
            r["completion_text"] = f"{done}/{total}"

        # Return JSON response with the data
        return JsonResponse({
            'data': data,
            'draw': draw,
            'recordsTotal': recordsTotal,
            'recordsFiltered': recordsFiltered,
        })

    else:
        return redirect('logout')


# Saisie saisieResultat Ajax
def _analysis_cargo(request, raw_id):
    """Limit modal operations to the lab user's assigned warehouses and active work."""
    try:
        cargo_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    if cargo_id <= 0 or request.user.role_id not in (1, 5):
        return None
    return Cargaison.objects.filter(
        idcargaison=cargo_id,
        etat__in=('Analyse Labo en cours', 'Refaire'),
        entrepot__ville__affectationville__username_id=request.user.id,
    ).first()


@login_required(login_url='login')
@require_POST
def saisieResultatAjax(request):
    pk = request.POST.get('idcargaison', '')
    cargaison = _analysis_cargo(request, pk)
    if cargaison is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)

    nom_produit = cargaison.nom_produit
    code_labo = cargaison.code_labo

    # Get all parameters assigned to this product
    params_qs = AffectationParametre.objects.filter(
        idproduit=cargaison.produit_id
    ).select_related('idParametre').order_by('id')

    # Fetch existing results for this cargaison to avoid N+1 in the loop
    results = ResultatAnalyse.objects.filter(idcargaison_id=pk).values('idParametre_id', 'valeurResultat', 'valeurResultatChar')
    results_dict = {r['idParametre_id']: r for r in results}

    data = []
    for ap in params_qs:
        param = ap.idParametre
        res = results_dict.get(param.idParametre)

        data.append({
            'idParametre': param.idParametre,
            'idcargaison': cargaison.idcargaison,
            'nomproduit': nom_produit,
            'nomParametre': param.nomParametre,
            'valeurResultat': res['valeurResultat'] if res else None,
            'valeurResultatChar': res['valeurResultatChar'] if res else None
        })

    # Return JSON response with the data
    return JsonResponse({
        'data': data,
        'codeLabo': code_labo,
    })


@login_required(login_url='login')
@require_POST
def saisieResultatParametreAjax(request):
    user = request.user
    parametre_id = request.POST.get('idParametre')
    idcargaison = request.POST.get('idcargaison')
    input_value = request.POST.get('inputValue')

    cargaison = _analysis_cargo(request, idcargaison)
    if cargaison is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)
    try:
        parametre_id = int(parametre_id)
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Paramètre invalide'}, status=400)
    if not AffectationParametre.objects.filter(idproduit_id=cargaison.produit_id, idParametre_id=parametre_id).exists():
        return JsonResponse({'message': 'Paramètre non affecté à ce produit'}, status=400)

    # Determine which field to update based on parametreId
    # Hardcoded IDs 2, 8, 22 use valeurResultatChar (string)
    # Others use valeurResultat (float)
    defaults = {}
    if parametre_id in (2, 8, 22):
        if input_value is None or len(input_value.strip()) > 64:
            return JsonResponse({'message': 'Valeur invalide (64 caractères maximum)'}, status=400)
        defaults['valeurResultatChar'] = input_value.strip()
        defaults['valeurResultat'] = None
    else:
        try:
            number = float(input_value) if input_value not in (None, '') else None
            if number is not None and not math.isfinite(number):
                raise ValueError
            defaults['valeurResultat'] = number
            defaults['valeurResultatChar'] = None
        except (TypeError, ValueError):
            return JsonResponse({'message': 'Valeur numérique invalide'}, status=400)

    ResultatAnalyse.objects.update_or_create(
        idcargaison_id=cargaison.pk,
        idParametre_id=parametre_id,
        defaults=defaults
    )

    UserActivityLog.objects.create(
        user=user,
        action="Test result input",
        object_id=str(idcargaison),
        description=f"User {user.get_full_name()} input result for param {parametre_id} on cargaison {idcargaison}",
    )

    return JsonResponse({'status': 'success', 'completed': bool(defaults['valeurResultatChar'] if parametre_id in (2, 8, 22) else defaults['valeurResultat'] is not None)})


@login_required(login_url='login')
def affichageAnalyseRefaire(request):
    user = request.user
    role = user.role_id
    template = 'labo_analyse_refaire.html'
    if role == 5 or role == 1:
        count = Cargaison.objects.filter(
            etat='Refaire',
            entrepot__ville__affectationville__username_id=user.id
        ).count()
        print(count)
        context = {
            'count': count
        }
        return render(request, template, context)
    else:
        return redirect('logout')


@login_required(login_url='login')
@require_POST
def affichageAnalyseRefaireResponse(request):
    user = request.user
    id = user.id
    role = user.role_id
    if role == 5 or role == 1:
        # ---------------------------
        # Read POST payload safely
        # ---------------------------
        def get_payload():
            ct = (request.headers.get("Content-Type") or "").lower()
            if "application/json" in ct:
                try:
                    return json.loads(request.body.decode("utf-8") or "{}") or {}
                except Exception:
                    return {}
            # regular form POST
            return request.POST

        params = get_payload()

        # Leverage denormalized scoping to avoid deep joins in the main QuerySet
        allowed_entrepot_ids = Entrepot.objects.filter(
            ville__affectationville__username_id=id
        ).values_list('identrepot', flat=True)

        qs = Cargaison.objects.filter(
            etat="Refaire",
            entrepot_id__in=allowed_entrepot_ids
        ).values(
            'idcargaison',
            'date_reception_labo',
            'code_labo',
            'entrepot_echantillon__numrappechauto',
            'numdos',
            'immatriculation',
            'nom_produit',
        ).order_by('date_echantillon')

        # Get the search value from the request's GET parameters
        search_value = params.get('search[value]', '')

        # Apply search filter to the QuerySet (leveraging denormalized fields and indexes)
        if search_value:
            search_q = Q(immatriculation__icontains=search_value) | \
                       Q(nom_produit__icontains=search_value)
            
            if search_value.isdigit():
                val = int(search_value)
                search_q |= Q(code_labo=val) | Q(numdos=val)
            else:
                search_q |= Q(code_labo__icontains=search_value)
                
            qs = qs.filter(search_q)

        # recordsTotal / recordsFiltered for DataTables
        total_count = qs.count()

        # Pagination parameters
        draw = int(params.get('draw', 1))
        start = int(params.get('start', 0))
        length = int(params.get('length', 10))

        if length <= 0:
            return JsonResponse({
                'data': [],
                'draw': draw,
                'recordsTotal': total_count,
                'recordsFiltered': total_count,
            })

        # Use direct slicing for performance
        data = list(qs[start:start+length])

        # Rename keys for frontend compatibility
        for r in data:
            if r.get("date_reception_labo"):
                r["date_reception_labo__date"] = r.pop("date_reception_labo").date()
            else:
                r["date_reception_labo__date"] = r.pop("date_reception_labo", None)

            # Ensure compatibility with redo-table expectations
            r["code_labo"] = r.get("code_labo", None)
            r["entrepot_echantillon__numrappechauto"] = r.get("entrepot_echantillon__numrappechauto", None)
            r["nom_produit"] = r.get("nom_produit", None)

        # Since DataTables and the redo-count badge require the total count,
        # we still perform a count, but we've optimized the QuerySet above.
        total_count = qs.count()

        # Return JSON response with the data
        return JsonResponse({
            'data': data,
            'draw': draw,
            'recordsTotal': total_count,
            'recordsFiltered': total_count,
        })


@login_required(login_url='login')
def echantillonRecus(request):
    user = request.user
    role = user.role_id
    if role == 5 or role == 1 or role == 6:
        template = 'labo_rapport.html'
        context = {}
        return render(request, template, context)
    else:
        return redirect('logout')


@login_required(login_url='login')
def echantillonRecusResponse(request):
    user = request.user
    role = user.role_id
    if role == 5 or role == 1 or role == 6:
        qs = Cargaison.objects.filter(
            etat="Analyse Labo en cours",
            entrepot__ville__affectationville__username_id=user.id
        ).values(
            'dateheurecargaison__date',
            'date_echantillon__date',
            'date_reception_labo__date',
            'code_labo',
            'entrepot_echantillon__numrappechauto',
            'num_certificat_qualite',
            'nom_produit',
            'numdos',
        ).order_by('date_reception_labo')

        # Get the search value from the request's GET parameters
        search_value = request.GET.get('search[value]', '')

        # Apply search filter to the QuerySet
        if search_value:
            qs = qs.filter(
                Q(code_labo__iexact=search_value)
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
@require_POST
def correctionNature(request):
    cargaison = _analysis_cargo(request, request.POST.get('idcargaison'))
    if cargaison is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)
    form = CorrectionProduit(request.POST)
    if not form.is_valid():
        return JsonResponse({'message': 'Sélectionnez un produit valide.'}, status=400)
    produit = form.cleaned_data['produit']
    if cargaison.produit_id == produit.pk:
        return JsonResponse({'message': 'Produit déjà sélectionné', 'changed': False})
    with transaction.atomic():
        cargaison.produit = produit
        cargaison.save()
        UserActivityLog.objects.create(
            user=request.user, action='Correction Nature Produit',
            object_id=str(cargaison.pk),
            description=f'User {request.user.get_full_name()} corrected product for cargaison {cargaison.pk} to product ID {produit.pk}.',
        )
    return JsonResponse({'message': 'Produit corrigé', 'changed': True})


@login_required(login_url='login')
@require_POST
def clearSaisie(request):
    cargaison = _analysis_cargo(request, request.POST.get('idcargaison'))
    if cargaison is None:
        return JsonResponse({'message': 'Dossier indisponible'}, status=404)
    try:
        parametre_id = int(request.POST.get('rowId'))
    except (TypeError, ValueError):
        return JsonResponse({'message': 'Paramètre invalide'}, status=400)
    if not AffectationParametre.objects.filter(idproduit_id=cargaison.produit_id, idParametre_id=parametre_id).exists():
        return JsonResponse({'message': 'Paramètre non affecté à ce produit'}, status=400)
    ResultatAnalyse.objects.filter(
        idcargaison_id=cargaison.pk, idParametre_id=parametre_id
    ).update(valeurResultat=None, valeurResultatChar=None)
    UserActivityLog.objects.create(
        user=request.user, action='Clear test result', object_id=str(cargaison.pk),
        description=f'User {request.user.get_full_name()} cleared result for param {parametre_id} on cargaison {cargaison.pk}',
    )
    return JsonResponse({'status': 'success'})


@login_required(login_url='login')
def enchAttenteReception(request):
    user_id = request.user.id
    template = 'laboRapport.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Echantillonner',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'numdos', 'entrepot_echantillon__numrappechauto', 'date_echantillon',
        'nom_entrepot', 'nom_importateur',
        'nom_produit', 'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteReception(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchAttenteReception2(request):
    user_id = request.user.id
    template = 'laboRapport2.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Echantillonner',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'numdos', 'entrepot_echantillon__numrappechauto', 'date_echantillon',
        'nom_entrepot', 'nom_importateur',
        'nom_produit', 'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteReception(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchAttenteReceptionExport(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Echantillonner',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'numdos', 'entrepot_echantillon__numrappechauto', 'date_echantillon',
        'nom_entrepot', 'nom_importateur',
        'nom_produit', 'entrepot_echantillon__qte'
    )
    
    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def enchAttenteReceptionExport2(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Echantillonner',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'numdos', 'entrepot_echantillon__numrappechauto', 'date_echantillon',
        'nom_entrepot', 'nom_importateur',
        'nom_produit', 'entrepot_echantillon__qte'
    )
    
    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def enchAttenteResultat(request):
    user_id = request.user.id
    template = 'laboRapportEnAttenteAnalyse.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Analyse Labo en cours',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'nom_entrepot',
        'nom_importateur', 'nom_produit',
        'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteResultat(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchAttenteResultat2(request):
    user_id = request.user.id
    template = 'laboRapportEnAttenteAnalyse2.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Analyse Labo en cours',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'nom_entrepot',
        'nom_importateur', 'nom_produit',
        'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteResultat(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchAttenteResultatExport(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Analyse Labo en cours',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'nom_entrepot',
        'nom_importateur', 'nom_produit',
        'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteResultat(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_Attente_Res', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def enchAttenteResultatExport2(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Analyse Labo en cours',
        entrepot_id__in=allowed_entrepot_ids
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'nom_entrepot',
        'nom_importateur', 'nom_produit',
        'entrepot_echantillon__qte'
    )
    table = RapportLaboratoireEnAttenteResultat(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_Attente_Res', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def enchAttenteValidation(request):
    user_id = request.user.id
    template = 'laboRapportEnAttenteValidation.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Validation en cours 2',
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur',
        'nom_produit'
    )
    table = RapportLaboratoireEnAttenteValidation(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchAttenteValidation2(request):
    user_id = request.user.id
    template = 'laboRapportEnAttenteValidation2.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        etat='Validation en cours 2',
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur',
        'nom_produit'
    )
    table = RapportLaboratoireEnAttenteValidation(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchPrintedCert(request):
    user_id = request.user.id
    template = 'laboRapportCertImprimer.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        impressionresultat__isPrinted=1,
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur', 'impressionresultat__printDate',
        'nom_produit'
    )
    table = RapportLaboratoireEnchPrintedCert(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchPrintedCert2(request):
    user_id = request.user.id
    template = 'laboRapportCertImprimer2.html'
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        impressionresultat__isPrinted=1,
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur', 'impressionresultat__printDate',
        'nom_produit'
    )
    table = RapportLaboratoireEnchPrintedCert(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))

    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enchPrintedCertExport(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        impressionresultat__isPrinted=1,
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur', 'impressionresultat__printDate',
        'nom_produit'
    )
    
    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_cert_imprimer', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def enchPrintedCertExport2(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        impressionresultat__isPrinted=1,
        entrepot_id__in=allowed_entrepot_ids,
    ).values(
        'date_echantillon', 'date_reception_labo', 'numdos',
        'entrepot_echantillon__numrappechauto', 'code_labo', 'num_certificat_qualite',
        'nom_entrepot', 'nom_importateur', 'impressionresultat__printDate',
        'nom_produit'
    )
    
    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_cert_imprimer', args=[export_format, serialized_qs])

    return JsonResponse({'task_id': result.id})


@login_required(login_url='login')
def rapportCq(request):
    template = 'laboRapportsCq.html'
    form = FiltresDate()
    context = {'form': form}
    return render(request, template, context)


@login_required(login_url='login')
def rapportCq2(request):
    template = 'laboRapportsCq2.html'
    form = FiltresDate()
    context = {'form': form}
    return render(request, template, context)


@login_required(login_url='login')
def rapportCqResponse(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        entrepot_id__in=allowed_entrepot_ids,
        date_reception_labo__isnull=False
    ).annotate(
        conformiteProduit=Case(
            When(impressionresultat__isConforme__isnull=True, then=Value('EN ATTENTE')),
            When(impressionresultat__isConforme=False, then=Value('NON CONFORME')),
            When(impressionresultat__isConforme=True, then=Value('CONFORME')),
            default=Value('AUTRE CAS'),  # Handle other cases if necessary
            output_field=CharField()
        )
    ).values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon__date',
        'num_certificat_qualite',
        'date_reception_labo__date',
        'conformiteProduit',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit'
    ).order_by('-date_reception_labo')

    # Number of items to show per page
    items_per_page = 20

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


@login_required(login_url='login')
def rapportCQExport(request):
    user_id = request.user.id
    
    allowed_entrepot_ids = Entrepot.objects.filter(
        ville__affectationville__username_id=user_id
    ).values_list('identrepot', flat=True)

    qs = Cargaison.objects.filter(
        entrepot_id__in=allowed_entrepot_ids,
        date_reception_labo__isnull=False
    ).annotate(
        conformiteProduit=Case(
            When(impressionresultat__isConforme__isnull=True, then=Value('EN ATTENTE')),
            When(impressionresultat__isConforme=False, then=Value('NON CONFORME')),
            When(impressionresultat__isConforme=True, then=Value('CONFORME')),
            default=Value('AUTRE CAS'),  # Handle other cases if necessary
            output_field=CharField()
        )
    ).values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon',
        'num_certificat_qualite',
        'date_reception_labo',
        'conformiteProduit',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
    ).order_by('-date_reception_labo')

    table = rapportActiviteCQ(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_rapport_cq', args=[export_format, serialized_qs])

    # Retrieve the task ID
    task_id = result.id

    message = "Export task started. Task ID: {}".format(task_id)
    return JsonResponse({'task_id': task_id})


@login_required(login_url='login')
def rapportCqfiltres(request):
    template = 'laboRapportsCQFiltres.html'
    # Get the search value from the request's GET parameters
    if request.method == 'POST':
        date_d = request.POST['date_d']
        date_f = request.POST['date_f']

        request.session['date_d'] = date_d
        request.session['date_f'] = date_f

        form = FiltresDate()
        context = {'form': form}
        return render(request, template, context)
    else:
        return redirect('receptionRapports')


@login_required(login_url='login')
def rapportCqfiltres2(request):
    template = 'laboRapportsCQFiltres2.html'
    # Get the search value from the request's GET parameters
    if request.method == 'POST':
        date_d = request.POST['date_d']
        date_f = request.POST['date_f']

        request.session['date_d'] = date_d
        request.session['date_f'] = date_f

        form = FiltresDate()
        context = {'form': form}
        return render(request, template, context)
    else:
        return redirect('receptionRapports')


@login_required(login_url='login')
def rapportCqfiltresResponse(request):
    user = request.user.id
    ville = AffectationVille.objects.filter(username_id=user).values_list('ville_id', flat=True)
    qs = Cargaison.objects.filter(
        entrepot__ville__affectationville__username_id=user,
        date_reception_labo__isnull=False
        # impressionresultat__isnull=False
    ).annotate(
        conformiteProduit=Case(
            When(impressionresultat__isConforme__isnull=True, then=Value('EN ATTENTE')),
            When(impressionresultat__isConforme=False, then=Value('NON CONFORME')),
            When(impressionresultat__isConforme=True, then=Value('CONFORME')),
            default=Value('AUTRE CAS'),  # Handle other cases if necessary
            output_field=CharField()
        )
    ).values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon',
        'num_certificat_qualite',
        'date_reception_labo',
        'conformiteProduit',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
    ).order_by('-date_reception_labo')

    date_d = request.session['date_d']
    date_f = request.session['date_f']

    # Apply search filter to the QuerySet
    if date_d and date_f:
        qs = qs.filter(
            date_reception_labo__date__range=(date_d, date_f)
        )
    else:
        if date_d:
            qs = qs.filter(
                date_reception_labo__date=(date_d)
            )
        else:
            if date_f:
                qs = qs.filter(
                    date_reception_labo__date=(date_f)
                )

    # Number of items to show per page
    items_per_page = 20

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


@login_required(login_url='login')
def rapportCqfiltresResponseExport(request):
    user = request.user.id
    ville = AffectationVille.objects.filter(username_id=user).values_list('ville_id', flat=True)
    qs = Cargaison.objects.filter(
        entrepot__ville__affectationville__username_id=user,
        date_reception_labo__isnull=False
        # impressionresultat__isnull=False
    ).annotate(
        conformiteProduit=Case(
            When(impressionresultat__isConforme__isnull=True, then=Value('EN ATTENTE')),
            When(impressionresultat__isConforme=False, then=Value('NON CONFORME')),
            When(impressionresultat__isConforme=True, then=Value('CONFORME')),
            default=Value('AUTRE CAS'),  # Handle other cases if necessary
            output_field=CharField()
        )
    ).values(
        'numdos',
        'entrepot_echantillon__numrappechauto',
        'code_labo',
        'date_echantillon',
        'num_certificat_qualite',
        'date_reception_labo',
        'conformiteProduit',
        'nom_entrepot',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
    ).order_by('-date_reception_labo')

    date_d = request.session['date_d']
    date_f = request.session['date_f']

    # Apply search filter to the QuerySet
    if date_d and date_f:
        qs = qs.filter(
            entrepot_echantillon__laboreception__datereceptionlabo__date__range=(date_d, date_f)
        )
    else:
        if date_d:
            qs = qs.filter(
                entrepot_echantillon__laboreception__datereceptionlabo__date=(date_d)
            )
        else:
            if date_f:
                qs = qs.filter(
                    entrepot_echantillon__laboreception__datereceptionlabo__date=(date_f)
                )

    table = rapportActiviteCQ(qs)
    RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 20}).configure(table)

    export_format = 'xlsx'
    serialized_qs = list(qs)

    # Start Celery task to export report asynchronously
    result = app.send_task('labo.tasks.export_report_task_rapport_cq', args=[export_format, serialized_qs])

    # Retrieve the task ID
    task_id = result.id

    message = "Export task started. Task ID: {}".format(task_id)
    return JsonResponse({'task_id': task_id})


@login_required(login_url='login')
@require_POST
def bulkConforme1(request):
    return _validation1_bulk_decision(request, 'conforme')

@login_required(login_url='login')
@require_POST
def bulkNonConforme1(request):
    return _validation1_bulk_decision(request, 'nonconforme')

@login_required(login_url='login')
@require_POST
def bulkRefaire1(request):
    return _validation1_bulk_decision(request, 'refaire')

def _validation2_bulk_decision(request, decision):
    if request.user.role_id not in (1, 10):
        return JsonResponse({'message': 'Accès refusé'}, status=403)
    ids = _validation_bulk_ids(request)
    if ids is None:
        return JsonResponse({'message': 'Sélection invalide (100 dossiers maximum)'}, status=400)
    with transaction.atomic():
        available_ids = list(
            _validation_scope(request.user, 'Validation en cours 2')
            .select_for_update().filter(pk__in=ids).values_list('pk', flat=True)
        )
        if len(available_ids) != len(ids):
            return JsonResponse({'message': 'La sélection contient un dossier indisponible ou déjà traité'}, status=409)
        if decision == 'refaire':
            Cargaison.objects.filter(pk__in=available_ids).update(etat='Refaire')
        else:
            if ImpressionResultat.objects.filter(idcargaison_id__in=available_ids).exists():
                return JsonResponse({'message': 'La sélection contient un dossier déjà traité'}, status=409)
            conforming = decision == 'conforme'
            state = 'Conforme aux exigences' if conforming else 'Non conforme aux exigences'
            ImpressionResultat.objects.bulk_create([
                ImpressionResultat(idcargaison_id=cargo_id, isConforme=conforming, isPrinted=False)
                for cargo_id in available_ids
            ])
            Cargaison.objects.filter(pk__in=available_ids).update(
                etat=state, conformite=state, impression='0', dateHeureAnalyseLabo=timezone.now(),
            )
        UserActivityLog.objects.create(
            user=request.user,
            action={'conforme': 'Bulk Validation 2: CONFORME',
                    'nonconforme': 'Bulk Validation 2: NON CONFORME',
                    'refaire': 'Bulk Validation 2: REFAIRE'}[decision],
            description=f'Validation niveau 2 ({decision}) de {len(ids)} dossiers. IDs: {", ".join(map(str, ids))}',
        )
    return JsonResponse({'status': 'success', 'updated': len(ids)})


@login_required(login_url='login')
@require_POST
def bulkConforme2(request):
    return _validation2_bulk_decision(request, 'conforme')


@login_required(login_url='login')
@require_POST
def bulkNonConforme2(request):
    return _validation2_bulk_decision(request, 'nonconforme')


@login_required(login_url='login')
@require_POST
def bulkRefaire2(request):
    return _validation2_bulk_decision(request, 'refaire')


# Fonction pour impression Certificat
@login_required(login_url='login')
@require_POST
def impressionCertificatBulk(request):
    user = request.user
    role = user.role_id

    # Check authorized roles (Admin or Labo)
    if role not in (1, 5):
        return JsonResponse({'status': 'failure', 'message': 'Unauthorized'}, status=403)

    selected_ids = _validation_bulk_ids(request)
    if selected_ids is None:
        return JsonResponse({'message': 'Sélection invalide (100 certificats maximum)'}, status=400)
    allowed_warehouses = Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).values_list('pk', flat=True)
    pending_ids = ImpressionResultat.objects.exclude(isPrinted=True).values('idcargaison_id')
    cargos = Cargaison.objects.filter(
        pk__in=selected_ids, entrepot_id__in=allowed_warehouses
    ).filter(pk__in=pending_ids).values_list('pk', 'entrepot__ville_id')
    available = list(cargos)
    if len(available) != len(selected_ids) or len({city for _, city in available}) != 1:
        return JsonResponse({'message': 'Sélection indisponible ou répartie sur plusieurs villes'}, status=409)

    try:
        # Get user's assigned ville and province
        try:
            ville_id = available[0][1]
            aff_ville = AffectationVille.objects.select_related('ville').filter(username_id=user.id, ville_id=ville_id).first()
            if aff_ville is None:
                return JsonResponse({'message': 'Ville non autorisée'}, status=403)
            ville_obj = aff_ville.ville
            province = (ville_obj.province or "").upper()
        except (AffectationVille.DoesNotExist, Ville.DoesNotExist):
            return JsonResponse({'status': 'failure', 'message': 'User not assigned to a city or city not found.'}, status=400)

        # Get signers and lab data
        try:
            # Check for multiple or missing assignments
            aff_gauche = AffectationLaboratoire.objects.filter(ville_id=ville_id, signGauche=True)
            aff_droite = AffectationLaboratoire.objects.filter(ville_id=ville_id, signGauche=False)

            if not aff_gauche.exists():
                return JsonResponse({'status': 'failure', 'message': f'Signataire GAUCHE non configuré pour la ville {ville_obj.nomville}.'}, status=400)
            if not aff_droite.exists():
                return JsonResponse({'status': 'failure', 'message': f'Signataire DROIT non configuré pour la ville {ville_obj.nomville}.'}, status=400)

            affect2 = aff_gauche.first()
            affect1 = aff_droite.first()
            
            signDroite = affect1.userId
            signGauche = affect2.userId

            lab_data = affect1.idLaboratoire
            lab_name = lab_data.denominationLaboratoire
        except Exception as e:
            logger.error(f"Config error in impressionCertificatBulk: {str(e)}")
            return JsonResponse({'status': 'failure', 'message': f'Erreur de configuration: {str(e)}'}, status=400)

        sign_gauche_payload = {
            'first_name': signGauche.first_name,
            'last_name': signGauche.last_name,
            'poste': signGauche.poste,
            'fonction': signGauche.fonction,
        }
        sign_droite_payload = {
            'first_name': signDroite.first_name,
            'last_name': signDroite.last_name,
            'poste': signDroite.poste,
            'fonction': signDroite.fonction,
        }

        # Idempotency check for bulk
        lock_key = f"print_lock_bulk_{user.id}"
        if not idempotency_check(lock_key, timeout=30):
            logger.warning(f"Duplicate bulk print request ignored: user={user.username}")
            return JsonResponse({'status': 'error', 'message': 'A bulk print request is already in progress.'})

        # Start Celery task to export report asynchronously
        # We use the imported task and .delay() for robustness
        logger.info(f"Starting bulk print task for user {user.username} with {len(selected_ids)} certificates")
        try:
            result = generate_certificates_pdf_task.delay(
                [str(cargo_id) for cargo_id in selected_ids],
                province, 
                sign_gauche_payload, 
                sign_droite_payload, 
                lab_name,
                user_id=user.id
            )
            logger.info(f"Task started: {result.id}")
            cache.set(f'bulk_print_owner_{result.id}', user.id, timeout=86400)
            UserActivityLog.objects.create(
                user=user, action='Bulk Certificate Print Task', object_id=result.id,
                description=f'Génération groupée de {len(selected_ids)} certificats lancée.',
            )
        except Exception as celery_err:
            logger.error(f"Celery task delay failed: {str(celery_err)}")
            return JsonResponse({'status': 'failure', 'message': 'Impossible de lancer la génération'}, status=500)

        return JsonResponse({'task_id': result.id})

    except Exception as e:
        logger.exception('Bulk certificate generation failed')
        return JsonResponse({'status': 'failure', 'message': 'Impossible de lancer la génération'}, status=500)


def _user_owns_print_task(user, task_id):
    if cache.get(f'bulk_print_owner_{task_id}') == user.id:
        return True
    return UserActivityLog.objects.filter(
        user_id=user.id, action='Bulk Certificate Print Task', object_id=task_id,
    ).exists()


@login_required(login_url='login')
@require_GET
def bulkPrintStatus(request, task_id):
    """
    Poll the status of a bulk print Celery task.
    """
    if len(task_id) > 100 or request.user.role_id not in (1, 5) or not _user_owns_print_task(request.user, task_id):
        return JsonResponse({'message': 'Tâche indisponible'}, status=404)
    task = AsyncResult(task_id, app=app)
    state = task.state
    if state in ('SUCCESS', 'FAILURE', 'REVOKED'):
        lock_key = cache.get(f'print_task_lock_{task_id}')
        if lock_key:
            cache.delete(lock_key)
            cache.delete(f'print_task_lock_{task_id}')
    
    response_data = {
        'state': state,
        'current': 0,
        'total': 0,
        'percent': 0,
        'message': 'En attente du traitement…',
        'phase': 'queued',
        'failed': 0,
    }

    if state == 'PROGRESS':
        meta = task.info if isinstance(task.info, dict) else {}
        phase = meta.get('phase', 'rendering')
        labels = {
            'preparing': 'Préparation des certificats…',
            'rendering': 'Génération des pages PDF…',
            'assembling': 'Assemblage du document…',
            'saving': 'Enregistrement du PDF…',
            'finalizing': 'Finalisation des impressions…',
        }
        response_data.update({
            'current': meta.get('done', 0),
            'total': meta.get('total', 0),
            'percent': meta.get('percent', 0),
            'failed': meta.get('failed', 0),
            'phase': phase,
            'message': labels.get(phase, 'Génération en cours…'),
        })
    elif state == 'SUCCESS':
        result = task.result if isinstance(task.result, dict) else {}
        response_data.update({
            'percent': 100,
            'current': result.get('done', 0),
            'total': result.get('total', 0),
            'failed': result.get('failed', 0),
            'phase': 'ready',
            'message': 'Document prêt.' if result.get('storage_key') else 'Aucun document disponible.',
            'download_url': reverse('downloadCertificatesBulk', kwargs={'task_id': task_id}) if result.get('storage_key') else None,
        })
    elif state in ('FAILURE', 'REVOKED'):
        response_data['state'] = 'FAILURE'
        response_data['phase'] = 'failed'
        response_data['message'] = 'Échec de génération. Veuillez réessayer.'
    elif state == 'STARTED':
        response_data['phase'] = 'preparing'
        response_data['message'] = 'Préparation des certificats…'

    return JsonResponse(response_data)


@login_required(login_url='login')
@require_GET
def downloadCertificatesBulk(request, task_id):
    """
    Download the generated bulk PDF.
    """
    user = request.user
    if len(task_id) > 100 or user.role_id not in (1, 5) or not _user_owns_print_task(user, task_id):
        return HttpResponse("Document indisponible", status=404)

    task = AsyncResult(task_id, app=app)
    if task.state != 'SUCCESS':
        return HttpResponse("Le document n'est pas encore prêt ou a échoué.", status=400)

    result = task.result
    if not isinstance(result, dict) or not result.get('storage_key'):
        return HttpResponse("Fichier introuvable.", status=404)

    storage_key = result['storage_key']
    file_name = result.get('file_name', f"certificats_bulk_{timezone.now().strftime('%Y%m%d')}.pdf")

    storage = generated_document_storage(default_storage)
    if not storage.exists(storage_key):
        return HttpResponse("Le fichier n'existe plus.", status=404)

    try:
        return FileResponse(
            storage.open(storage_key, 'rb'),
            content_type='application/pdf',
            as_attachment=request.GET.get('inline') != '1',
            filename=file_name,
        )
    except Exception:
        logger.exception('Bulk certificate download failed')
        return HttpResponse('Téléchargement impossible', status=500)
