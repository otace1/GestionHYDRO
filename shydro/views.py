import base64
import datetime
import io
import json
import logging
import uuid
from datetime import date

import pandas as pd
from celery.result import AsyncResult
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage
from django.db import transaction
from django.db.models import Q, Sum, Prefetch, Value, Max, OuterRef, Subquery, Exists, Count, F, ExpressionWrapper, Avg, DateTimeField
from django.db.models.fields import CharField, DateField, DurationField
from django.db.models.functions import Round, Coalesce, Cast
from django.forms import FloatField, DecimalField
from django.http import FileResponse, JsonResponse
from django.core.files.storage import default_storage
from labo.generated_document_storage import generated_document_storage
from django.urls import reverse
from django.shortcuts import render, redirect, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_GET
try:
    from django_tables2 import RequestConfig  # type: ignore
    from django_tables2.export.export import TableExport  # type: ignore
    from django_tables2.paginators import LazyPaginator  # type: ignore
except Exception:  # django_tables2 may be unavailable on some workers
    RequestConfig = None  # type: ignore
    TableExport = None  # type: ignore
    LazyPaginator = None  # type: ignore
from openpyxl import Workbook
from django.utils import timezone
from ads.utils import get_current_year

from accounts.models import *
from enreg.models import Entrepot   # for per-user entrepôt scoping
from enreg.uploadToStorage import download_file_from_space
from entrepot.calculs import densite15, vcf, gsv, mta
from hydrocarbures.celery import app
from shydro.utils import render_to_pdf, render_to_pdf_content
from .forms import *
from .numact import num_cert_inspection
# from .numact import numeroactcurrent
from .numdossier import next_dossier_number
from .filtering import CargoFilterForm
from . import rapport_activite
from .tables import *

from django.core.cache import cache
import hashlib


# Class de gestion des codifacations des cargaisons
@login_required(login_url='login')
def affichageTableau(request):
    user = request.user
    uid = user.id
    role = user.role_id

    # Roles 7, 1, 11 are allowed. 
    if role not in (7, 1, 11):
        return render(request, 'shydro.html', {})

    template = 'shydro.html'
    city_ids = list(AffectationVille.objects.filter(username_id=uid)
                    .order_by('ville_id').values_list('ville_id', flat=True))
    city_signature = hashlib.sha256(json.dumps(city_ids).encode('utf-8')).hexdigest()
    
    # 1. Dashboard Metrics Caching
    cache_key_metrics = f"shydro:metrics:{cache.get('shydro:pending:version', 'initial')}:{uid}:{city_signature}"
    metrics = cache.get(cache_key_metrics)
    
    if metrics is None:
        try:
            # Optimize counting using aggregates where possible
            # base_qs filtered by user's assigned cities
            base_qs = Cargaison.objects.filter(
                entrepot__ville_id__in=city_ids
            )
            
            # Aggregated counts for Cargaison
            agg_cargaison = base_qs.aggregate(
                c=Count('idcargaison'),
                e=Count('idcargaison', filter=Q(etat="En attente d'echantillonage")),
                l=Count('idcargaison', filter=Q(etat="Analyse Labo en cours")),
                i=Count('idcargaison', filter=Q(etatInspection=True))
            )
            
            # Counts for ImpressionResultat (related to user's assigned cargo)
            agg_impression = ImpressionResultat.objects.filter(
                idcargaison__entrepot__ville_id__in=city_ids
            ).aggregate(
                d=Count('idImpression', filter=Q(idcargaison__etat="Conforme aux exigences")),
                n=Count('idImpression', filter=Q(isConforme=0, control=0))
            )
            
            # Count for Entrepot_echantillon
            p = Entrepot_echantillon.objects.filter(
                idcargaison__etat='Echantillonner',
                idcargaison__entrepot__ville_id__in=city_ids
            ).count()
            
            metrics = {
                'e': agg_cargaison['e'],
                'l': agg_cargaison['l'],
                'i': agg_cargaison['i'],
                'c': agg_cargaison['c'],
                'd': agg_impression['d'],
                'n': agg_impression['n'],
                'p': p
            }
            cache.set(cache_key_metrics, metrics, 300) # 5 minutes
        except Exception:
            logging.exception('Shydro dashboard metrics failed')
            metrics = {'e':0,'l':0,'i':0,'c':0,'d':0,'n':0,'p':0}

    # 2. Dropdown Options Caching
    # Global lists (Ville, Importateur, Produit) - cache for 15 mins
    frontieres = cache.get("shydro:options:frontieres")
    if frontieres is None:
        frontieres = list(Ville.objects.all().order_by('nomville').values('pk', 'nomville'))
        cache.set("shydro:options:frontieres", frontieres, 900)
        
    fournisseurs = cache.get("shydro:options:fournisseurs")
    if fournisseurs is None:
        fournisseurs = list(Importateur.objects.all().order_by('nomimportateur').values('pk', 'nomimportateur'))
        cache.set("shydro:options:fournisseurs", fournisseurs, 900)
        
    produits = cache.get("shydro:options:produits")
    if produits is None:
        produits = list(Produit.objects.all().order_by('nomproduit').values('pk', 'nomproduit'))
        cache.set("shydro:options:produits", produits, 900)

    # User-specific list (Entrepot) - cache for 15 mins
    cache_key_entrepots = f"shydro:options:entrepots:{uid}:{city_signature}"
    entrepots = cache.get(cache_key_entrepots)
    if entrepots is None:
        entrepots = list(Entrepot.objects.filter(
            ville_id__in=city_ids
        ).order_by('nomentrepot').values('pk', 'nomentrepot'))
        cache.set(cache_key_entrepots, entrepots, 900)

    context = {
        **metrics,
        'frontieres': frontieres,
        'fournisseurs': fournisseurs,
        'entrepots': entrepots,
        'produits': produits,
    }
    return render(request, template, context)



@login_required(login_url='login')
@require_POST
def responseAffichageTableau(request):
    params = request.POST
    uid = request.user.id

    if request.user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)

    form_data = params.copy()
    for key, default in (('draw', '1'), ('start', '0'), ('length', '20')):
        if key not in form_data:
            form_data[key] = default
    form_data['search_value'] = params.get('search[value]', '')
    form = CargoFilterForm(form_data)
    if not form.is_valid():
        message = next(iter(form.errors.values()))[0]
        return JsonResponse({'error': message}, status=400)

    values = form.cleaned_data
    draw, start, length = (values[key] for key in ('draw', 'start', 'length'))
    df, dt = values['flt_date_from'], values['flt_date_to']
    fr, imp, ent, prd = (values[key] for key in (
        'flt_frontiere', 'flt_importateur', 'flt_entrepot', 'flt_produit'))
    imm, dec, dos, search = (values[key] for key in (
        'flt_immat', 'flt_declaration', 'flt_numdos', 'search_value'))

    has_any_filter = any([df, dt, fr, imp, ent, prd, imm, dec, dos])
    if not has_any_filter and not search:
        return JsonResponse({'draw': draw, 'recordsTotal': 0, 'recordsFiltered': 0, 'data': []})

    # Resolve assignments on every request; a cached permission list would
    # remain valid after an administrator revokes a city assignment.
    allowed_entrepots = list(Entrepot.objects.filter(
        ville__affectationville__username_id=uid
    ).order_by('pk').values_list('pk', flat=True))
    if not allowed_entrepots:
        return JsonResponse({'draw': draw, 'recordsTotal': 0, 'recordsFiltered': 0, 'data': []})
    qs = (
        Cargaison.objects
        .filter(etat="En attente requisition", entrepot_id__in=allowed_entrepots)
    )

    # Inclusive date range using the indexed datetime column.
    if df:
        qs = qs.filter(dateheurecargaison__gte=timezone.make_aware(
            datetime.datetime.combine(df, datetime.time.min)))

    if dt:
        qs = qs.filter(dateheurecargaison__lte=timezone.make_aware(
            datetime.datetime.combine(dt, datetime.time.max)))

    # Foreign keys are indexed and remain stable when display names change.
    if fr: qs = qs.filter(frontiere_id=fr)
    if imp: qs = qs.filter(importateur_id=imp)
    if ent: qs = qs.filter(entrepot_id=ent)
    if prd: qs = qs.filter(produit_id=prd)

    if imm: qs = qs.filter(immatriculation__istartswith=imm)
    if dec: qs = qs.filter(declaration__istartswith=dec)
    
    if dos:
        d_q = Q(numdossier__istartswith=dos) | Q(numreq__istartswith=dos)
        if dos.isascii() and dos.isdigit() and len(dos) <= 10 and int(dos) <= 2147483647:
            d_q |= Q(numdos=int(dos))
        qs = qs.filter(d_q)

    if search:
        s = search
        search_q = Q(declaration__istartswith=s) | \
                   Q(immatriculation__istartswith=s) | \
                   Q(nom_importateur__istartswith=s) | \
                   Q(nom_entrepot__istartswith=s) | \
                   Q(nom_produit__istartswith=s) | \
                   Q(nom_frontiere__istartswith=s) | \
                   Q(numreq__istartswith=s)
        
        if s.isascii() and s.isdigit() and len(s) <= 10 and int(s) <= 2147483647:
            search_q |= Q(numdos=int(s))
            
        qs = qs.filter(search_q)

    # Count (briefly cached)
    version = cache.get('shydro:pending:version', 'initial')
    permission_digest = hashlib.sha256(json.dumps(allowed_entrepots).encode('utf-8')).hexdigest()
    filter_digest = hashlib.sha256(json.dumps(
        [df.isoformat() if df else '', dt.isoformat() if dt else '',
         fr, imp, ent, prd, imm, dec, dos, search],
        ensure_ascii=False,
    ).encode('utf-8')).hexdigest()
    count_key = f"shydro:cnt:{version}:{uid}:{permission_digest}:{filter_digest}"
    records_filtered = cache.get(count_key)
    if records_filtered is None:
        records_filtered = qs.count()
        cache.set(count_key, records_filtered, 60)

    # recordsTotal (cached)
    records_total_key = f"shydro:total_count_active:{version}:{uid}:{permission_digest}"
    records_total = cache.get(records_total_key)
    if records_total is None:
        records_total = Cargaison.objects.filter(etat="En attente requisition", entrepot_id__in=allowed_entrepots).count()
        cache.set(records_total_key, records_total, 300)

    # Page fetch
    rows = (
        qs.order_by('-dateheurecargaison', '-idcargaison')
          .values(
              'idcargaison', 'dateheurecargaison',
              'nom_importateur', 'nom_entrepot',
              'nom_produit', 'volume',
              'immatriculation', 'declaration', 'numreq'
          )[start:start+length]
    ) if start < records_filtered else []

    data = []
    for r in rows:
        dtv = r.get('dateheurecargaison')
        data.append({
            'date_entree_display': dtv.strftime('%d/%m/%Y') if dtv else '',
            'importateur__nomimportateur': r.get('nom_importateur') or '',
            'entrepot__nomentrepot': r.get('nom_entrepot') or '',
            'produit__nomproduit': r.get('nom_produit') or '',
            'volume': r.get('volume') if r.get('volume') is not None else '',
            'immatriculation': r.get('immatriculation') or '',
            'declaration': r.get('declaration') or '',
            'numreq': r.get('numreq') or '',
            'idcargaison': r.get('idcargaison'),
        })

    return JsonResponse({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data
    })



# Fonction numrequisition
@login_required(login_url='login')
@require_POST
def numreq(request):
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)

    try:
        data = json.loads(request.body)
    except (ValueError, TypeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Données JSON invalides'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Données JSON invalides'}, status=400)
    reference = data.get('jsonData')
    cargo_id = data.get('idcargaison')
    if not isinstance(reference, str) or not reference.strip() or len(reference.strip()) > 255:
        return JsonResponse({'error': 'Référence de réquisition invalide'}, status=400)
    if (isinstance(cargo_id, bool) or not isinstance(cargo_id, (str, int))
            or len(str(cargo_id)) > 10 or not str(cargo_id).isdigit() or int(cargo_id) < 1):
        return JsonResponse({'error': 'Cargaison invalide'}, status=400)

    try:
        with transaction.atomic():
            c = Cargaison.objects.select_related('entrepot').select_for_update().get(pk=int(cargo_id))
            if not AffectationVille.objects.filter(username_id=user.id, ville_id=c.entrepot.ville_id).exists():
                return JsonResponse({'error': 'Accès refusé'}, status=403)
            if c.etat != "En attente requisition":
                return JsonResponse({'error': 'Cette cargaison a déjà été traitée'}, status=409)
            if (c.nom_importateur or '').strip().upper() == "AUTRES":
                return JsonResponse({'error': "Veuillez envoyer a la regularisation pour correction du nom d'importateur."}, status=400)

            num_dos = next_dossier_number(c.entrepot.ville_id, c.dateheurecargaison)
            Cargaison.objects.filter(pk=c.pk).update(
                numdos=num_dos,
                numreq=reference.strip().upper(),
                requisitiondackdate=timezone.now(),
                requisitionack=user.username,
                etat="En attente d'echantillonage",
            )
            UserActivityLog.objects.create(
                user=user,
                action="Control order data creation",
                description=f"User has authorized a control on record {c.pk} (Dossier: {num_dos})",
            )

        try:
            cache.set('shydro:pending:version', uuid.uuid4().hex, None)
        except Exception:
            logging.exception('Shydro cache invalidation failed after requisition registration')
        return JsonResponse({'num': num_dos})
    except Cargaison.DoesNotExist:
        return JsonResponse({'error': 'Cargaison not found'}, status=404)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception:
        logging.exception('Requisition registration failed')
        return JsonResponse({'error': "L'enregistrement de la réquisition a échoué"}, status=500)


# Fonction codecam
@login_required(login_url='login')
def codecam(request, pk):
    user = request.user
    id = user.id
    role = user.role_id
    url = request.session['url']
    if role == 7 or role == 1:
        if request.method == 'POST':
            codecargaison = request.POST['codecargaison']
            c = Cargaison.objects.get(pk=pk)
            c.codecargaison = codecargaison
            c.save(update_fields=['codecargaison'])
            return redirect(url)
        else:
            return redirect(url)
    else:
        return redirect('logout')


# Methode pour la codification d'une cargaison
@login_required(login_url='login')
@require_POST
def lineupdate(request, pk):
    return JsonResponse({'error': 'Utilisez le formulaire de réquisition'}, status=410)


# Methode pour l'affichage des details d'un ligne
@login_required(login_url='login')
def linedetails(request, pk):
    user = request.user
    id = user.id
    role = user.role_id
    if role == 7 or role == 1:
        a = Cargaison.objects.get(pk=pk)
        return render(request, 'shydroview.html')
    else:
        return redirect('logout')


# Gestion des Go apres avoir obtenu le statut de la cargaison
class GestionResultatLabo():
    # Methode pour l'affichage des resultats venant Labo conforme
    @login_required(login_url='login')
    def affichagetableauresultat(request):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            table = ResultatGoLabo(Cargaison.objects.raw('SELECT c.idcargaison,r.dateanalyse, c.importateur_id ,c.immatriculation, c.entrepot_id, c.immatriculation, c.produit_id, c.numdossier, c.codecargaison, c.conformite \
                                                          FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_resultat r,  hydro_occ.accounts_affectationville a \
                                                          WHERE c.idcargaison = r.idcargaison_id \
                                                          AND c.frontiere_id = a.ville_id \
                                                          AND a.username_id = %s \
                                                          AND c.etat = "Conforme aux exigences" \
                                                          ORDER BY r.dateanalyse DESC', [id, ]))

            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            return render(request, 'shydro_result.html', {'cargaison': table})
        else:
            return redirect('logout')

    # Methode pour l'affichage des resultats venant du Labo Avarie
    @login_required(login_url='login')
    def affichageNonConforme(request):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            qs1 = Entrepot_echantillon.objects.filter(idcargaison__etat="Non conforme aux exigences",
                                                      idcargaison__entrepot__ville__affectationville__username=id,
                                                      idcargaison__impressionresultat__isConforme=0,
                                                      idcargaison__impressionresultat__control=0)

            # table = NonConformeOrganoleptique(qs)
            table1 = NonConformeLaboratoire(qs1)
            # RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table1)
            context = {
                # 'table': table,
                'table1': table1,
            }
            return render(request, 'shydro_avarie.html', context)
        else:
            return redirect('logout')


# Class pour la gestion des dechargements
class GestionDecharger():
    # Methode pour l'envoi du Go de dechargement aux entrepots
    @login_required(login_url='login')
    def godechargement(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            c = Cargaison.objects.get(idcargaison=pk)
            c.etat = "En attente de dechargement"
            c.save(update_fields=['etat'])
            return redirect('laboresult')
        else:
            return redirect('logout')

    # Methode pour l'affichage des elements dont les ACT sont prets a etre imprimer
    @login_required(login_url='login')
    def gestionact(request):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            table = Act(Cargaison.objects.raw('SELECT c.idcargaison, d.datedechargement, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                   FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l, hydro_occ.accounts_affectationville a\
                                                   WHERE c.idcargaison = d.idcargaison_id \
                                                   AND l.idcargaison_id = d.idcargaison_id \
                                                   AND c.frontiere_id = a.ville_id \
                                                   AND a.username_id = %s \
                                                   AND c.numact IS NULL \
                                                   ORDER BY d.datedechargement DESC', [id, ]), prefix="100_")

            table1 = Act2(Cargaison.objects.raw('SELECT c.idcargaison, c.printactdate, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                   FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l,hydro_occ.accounts_affectationville a\
                                                   WHERE c.idcargaison = d.idcargaison_id \
                                                   AND l.idcargaison_id = d.idcargaison_id \
                                                   AND c.frontiere_id = a.ville_id \
                                                   AND a.username_id = %s \
                                                   AND c.numact IS NOT NULL \
                                                   ORDER BY c.printactdate DESC', [id, ]), prefix="200_")

            RequestConfig(request, paginate={"per_page": 15}).configure(table)
            RequestConfig(request, paginate={"per_page": 15}).configure(table1)

            return render(request, 'shydro_act.html', {
                'act': table,
                'act1': table1,
            })
        else:
            return redirect('logout')

    # Impression des ACT
    @login_required(login_url='login')
    def printact(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            template = 'report/act.html'

            # Recuperation Cargaison
            c = Cargaison.objects.get(idcargaison=pk)
            d = Dechargement.objects.get(idcargaison=pk)
            e = Entrepot.objects.get(cargaison=pk)
            r = Resultat.objects.get(idcargaison=pk)
            p = Produit.objects.get(cargaison=pk)
            i = Importateur.objects.get(cargaison=pk)
            en = Entrepot_echantillon.objects.get(idcargaison=pk)
            re = LaboReception.objects.get(idcargaison=pk)

            # Elements de l'ACT
            t1d = c.t1d
            codecargaison = c.codecargaison
            numdossier = c.numdossier
            importateur = i.nomimportateur
            addressimport = i.adresseimportateur
            provenance = c.provenance
            produit = p.nomproduit
            immatriculation = c.immatriculation
            voldecl = c.volume
            voldecl15 = c.volume_decl15
            entrepot = e.nomentrepot
            chauffeur = c.nomchauffeur
            nationalite = c.nationalite
            numrappech = en.numrappech
            dateech = en.dateechantillonage
            datedech = d.datedechargement
            nature = p.nomproduit
            gov = d.gov
            gsv = d.gsv
            diffvolume = round(((gov - gsv) / (gov)) * 100, 2)
            numerore = re.numcertificatqualite
            datecert = r.dateanalyse

            # Numéro ACT
            numact = numeroactcurrent(pk)
            year = c.dateheurecargaison
            year = datetime.datetime.date(year)
            year = year.year

            # Date impression ACT
            now = date.today()
            printactdate = now

            c.printactdate = printactdate
            c.numact = numact
            c.impression = "1"
            c.save(update_fields=['impression', 'printactdate', 'numact'])

            data = {
                'year': year,
                'numact': numact,
                't1d': t1d,
                'codecargaison': codecargaison,
                'numdossier': numdossier,
                'importateur': importateur,
                'addressimport': addressimport,
                'provenance': provenance,
                'produit': produit,
                'immatriculation': immatriculation,
                'voldecl': voldecl,
                'voldecl15': voldecl15,
                'entrepot': entrepot,
                'chauffeur': chauffeur,
                'nationalite': nationalite,
                'numrappech': numrappech,
                'dateech': dateech,
                'datedech': datedech,
                'nature': nature,
                'gov': gov,
                'gsv': gsv,
                'numerore': numerore,
                'datecert': datecert,
                # 'diffvolume':diffvolume,
                'printactdate': printactdate
            }

            # Render PDF report
            pdf = render_to_pdf(template, data)
            return HttpResponse(pdf, content_type='application/pdf')
        else:
            return redirect('logout')

    # Impression des ACT
    @login_required(login_url='login')
    def reprintact(request, pk):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            template = 'report/act.html'

            # Recuperation Cargaison
            c = Cargaison.objects.get(idcargaison=pk)
            d = Dechargement.objects.get(idcargaison=pk)
            e = Entrepot.objects.get(cargaison=pk)
            r = Resultat.objects.get(idcargaison=pk)
            p = Produit.objects.get(cargaison=pk)
            i = Importateur.objects.get(cargaison=pk)
            en = Entrepot_echantillon.objects.get(idcargaison=pk)
            re = LaboReception.objects.get(idcargaison=pk)

            # Elements de l'ACT
            t1d = c.t1d
            codecargaison = c.codecargaison
            numdossier = c.numdossier
            importateur = i.nomimportateur
            addressimport = i.adresseimportateur
            provenance = c.provenance
            produit = p.nomproduit
            immatriculation = c.immatriculation
            voldecl = c.volume
            voldecl15 = c.volume_decl15
            entrepot = e.nomentrepot
            chauffeur = c.nomchauffeur
            nationalite = c.nationalite
            numrappech = en.numrappech
            dateech = en.dateechantillonage
            datedech = d.datedechargement
            nature = p.nomproduit
            gov = d.gov
            gsv = d.gsv
            diffvolume = round(((gov - gsv) / (gov)) * 100, 2)
            numerore = re.numcertificatqualite
            datecert = r.dateanalyse
            numact = c.numact
            printactdate = c.printactdate

            # Year Num
            year = c.dateheurecargaison
            year = datetime.datetime.date(year)
            year = year.year

            data = {
                'year': year,
                'numact': numact,
                't1d': t1d,
                'codecargaison': codecargaison,
                'numdossier': numdossier,
                'importateur': importateur,
                'addressimport': addressimport,
                'provenance': provenance,
                'produit': produit,
                'immatriculation': immatriculation,
                'voldecl': voldecl,
                'voldecl15': voldecl15,
                'entrepot': entrepot,
                'chauffeur': chauffeur,
                'nationalite': nationalite,
                'numrappech': numrappech,
                'dateech': dateech,
                'datedech': datedech,
                'nature': nature,
                'gov': gov,
                'gsv': gsv,
                'numerore': numerore,
                'datecert': datecert,
                'diffvolume': diffvolume,
                'printactdate': printactdate
            }

            # Render PDF report
            pdf = render_to_pdf(template, data)
            return HttpResponse(pdf, content_type='application/pdf')
        else:
            return redirect('logout')

    # Recherche ACT par numéro dossier, Codecargaison, Numéro ACT
    def rechercheact(request):
        user = request.user
        id = user.id
        role = user.role_id
        if role == 7 or role == 1:
            if request.method == 'GET':
                q = request.GET.get('valeur')

                if q == '':
                    table = Act(Cargaison.objects.raw('SELECT c.idcargaison, d.datedechargement, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                                                   FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l\
                                                                                   WHERE c.idcargaison = d.idcargaison_id \
                                                                                   AND l.idcargaison_id = d.idcargaison_id \
                                                                                   AND c.numact IS NULL \
                                                                                   ORDER BY d.datedechargement ASC '),
                                prefix="1_")

                    table1 = Act2(Cargaison.objects.raw('SELECT c.idcargaison, c.printactdate, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                                       FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l\
                                                                       WHERE c.idcargaison = d.idcargaison_id \
                                                                       AND l.idcargaison_id = d.idcargaison_id \
                                                                       AND c.numact IS NOT NULL \
                                                                       ORDER BY c.printactdate DESC '), prefix="2_")

                    RequestConfig(request, paginate={"per_page": 10}).configure(table)
                    RequestConfig(request, paginate={"per_page": 10}).configure(table1)

                    return render(request, 'shydro_act.html', {
                        'act': table,
                        'act1': table1,
                    })
                else:

                    table = Act(Cargaison.objects.raw('SELECT c.idcargaison, d.datedechargement, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                                       FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l, hydro_occ.accounts_affectationville a\
                                                                       WHERE c.idcargaison = d.idcargaison_id \
                                                                       AND l.idcargaison_id = d.idcargaison_id \
                                                                       AND c.numact IS NULL \
                                                                       AND frontiere_id = a.ville_id \
                                                                       AND a.username_id = %s \
                                                                       ORDER BY d.datedechargement ASC', [id, ]),
                                prefix="1_")

                    table1 = Act2(Cargaison.objects.raw('SELECT c.idcargaison, c.printactdate, c.numdossier, c.codecargaison, c.importateur_id , c.entrepot_id, c.immatriculation, l.numcertificatqualite, d.gsv\
                                                                       FROM hydro_occ.enreg_cargaison c, hydro_occ.enreg_dechargement d, hydro_occ.enreg_laboreception l, hydro_occ.accounts_affectationville a\
                                                                       WHERE c.idcargaison = d.idcargaison_id \
                                                                       AND l.idcargaison_id = d.idcargaison_id \
                                                                       AND c.numact IS NOT NULL \
                                                                       AND frontiere_id = a.ville_id \
                                                                       AND a.username_id = %s \
                                                                       AND ((c.numdossier = %s) \
                                                                       OR (c.codecargaison = %s) \
                                                                       OR (c.numact = %s)) \
                                                                       ORDER BY c.printactdate DESC ', [q, q, q]),
                                  prefix="2_")

                    RequestConfig(request, paginate={"per_page": 10}).configure(table)
                    RequestConfig(request, paginate={"per_page": 10}).configure(table1)

                    return render(request, 'shydro_act.html', {
                        'act': table,
                        'act1': table1,
                    })
            else:

                return redirect('logout')
        else:
            return redirect('logout')


@login_required(login_url='login')
def enAttenteEchantillonnage(request):
    user = request.user.id
    template = 'enAttenteEchantillonnage.html'
    qs = Cargaison.objects.filter(etat="En attente d'echantillonage",
                                  entrepot__ville__affectationville__username_id=user).order_by('-requisitiondackdate')
    table = EnAttenteEchantillonage(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteEchantillonnage1(request):
    user = request.user.id
    template = 'enAttenteEchantillonnage1.html'
    qs = Cargaison.objects.filter(etat="En attente d'echantillonage",
                                  entrepot__ville__affectationville__username_id=user).order_by('-requisitiondackdate')
    table = EnAttenteEchantillonage(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteDechargement(request):
    user = request.user.id
    template = 'enAttenteDechargement.html'
    # qs = ImpressionResultat.objects.filter(idcargaison__etat="Conforme aux exigences",idcargaison__entrepot__ville__affectationville__username_id=user)
    qs = ImpressionResultat.objects.raw("SELECT ei.idImpression ,ei.idcargaison_id, ec.numdos, ec.declaration , i.nomimportateur, ec.immatriculation, ee.nomentrepot, ep.nomproduit, ec.requisitiondackdate, eee.dateechantillonage, el.datereceptionlabo, ei.printDate \
            FROM enreg_impressionresultat ei, enreg_cargaison ec, enreg_importateur i, enreg_entrepot ee, enreg_produit ep, enreg_entrepot_echantillon eee, enreg_laboreception el, accounts_affectationville aa  \
            WHERE ei.idcargaison_id = ec.idcargaison \
            AND ec.importateur_id = i.idimportateur \
            AND ec.entrepot_id = ee.identrepot \
            AND ec.produit_id = ep.idproduit \
            AND ec.idcargaison = eee.idcargaison_id \
            AND eee.idcargaison_id = el.idcargaison_id \
            AND ec.etat = 'Conforme aux exigences' \
            AND aa.username_id = %s", [user, ])

    table = EnAttenteDechargement(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteDechargement1(request):
    user = request.user.id
    template = 'enAttenteDechargement1.html'
    # qs = ImpressionResultat.objects.filter(idcargaison__etat="Conforme aux exigences",idcargaison__entrepot__ville__affectationville__username_id=user)
    qs = ImpressionResultat.objects.raw("SELECT ei.idImpression ,ei.idcargaison_id, ec.numdos, ec.declaration , i.nomimportateur, ec.immatriculation, ee.nomentrepot, ep.nomproduit, ec.requisitiondackdate, eee.dateechantillonage, el.datereceptionlabo, ei.printDate \
            FROM enreg_impressionresultat ei, enreg_cargaison ec, enreg_importateur i, enreg_entrepot ee, enreg_produit ep, enreg_entrepot_echantillon eee, enreg_laboreception el, accounts_affectationville aa  \
            WHERE ei.idcargaison_id = ec.idcargaison \
            AND ec.importateur_id = i.idimportateur \
            AND ec.entrepot_id = ee.identrepot \
            AND ec.produit_id = ep.idproduit \
            AND ec.idcargaison = eee.idcargaison_id \
            AND eee.idcargaison_id = el.idcargaison_id \
            AND ec.etat = 'Conforme aux exigences' \
            AND aa.username_id = %s", [user, ])

    table = EnAttenteDechargement(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteResultatLabo(request):
    user = request.user.id
    template = 'enAttenteResultatLabo.html'
    qs = LaboReception.objects.filter(idcargaison__idcargaison__etat="Analyse Labo en cours",
                                      idcargaison__idcargaison_id__entrepot__ville__affectationville__username_id=user)
    table = EnAttenteResultatLabo(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteResultatLabo1(request):
    user = request.user.id
    template = 'enAttenteResultatLabo1.html'
    qs = LaboReception.objects.filter(idcargaison__idcargaison__etat="Analyse Labo en cours",
                                      idcargaison__idcargaison_id__entrepot__ville__affectationville__username_id=user)
    table = EnAttenteResultatLabo(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteReceptionLabo(request):
    user = request.user.id
    template = 'enAttenteReceptionLabo.html'
    qs = Entrepot_echantillon.objects.filter(
        idcargaison__etat="Echantillonner",
        idcargaison__entrepot__ville__affectationville__username_id=user,
    ).values(
        'idcargaison__numdos',
        'idcargaison__declaration',
        'idcargaison__importateur__nomimportateur',
        'idcargaison__entrepot__nomentrepot',
        'idcargaison__produit__nomproduit',
        'idcargaison__immatriculation',
        'idcargaison__requisitiondackdate',
        'dateechantillonage__date',
    )
    table = EnAttenteReceptionLabo(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteReceptionLabo1(request):
    user = request.user.id
    template = 'enAttenteReceptionLabo1.html'
    qs = Entrepot_echantillon.objects.filter(
        idcargaison__etat="Echantillonner",
        idcargaison__entrepot__ville__affectationville__username_id=user,
    ).values(
        'idcargaison__numdos',
        'idcargaison__declaration',
        'idcargaison__importateur__nomimportateur',
        'idcargaison__entrepot__nomentrepot',
        'idcargaison__produit__nomproduit',
        'idcargaison__immatriculation',
        'idcargaison__requisitiondackdate',
        'dateechantillonage__date',
    )
    table = EnAttenteReceptionLabo(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteInspection(request):
    user = request.user.id
    template = 'enAttenteInspection.html'
    qs = Entrepot_echantillon.objects.filter(
        idcargaison__etatInspection=True,
        # idcargaison__inspection__dateinspection__isnull=True,
        idcargaison__entrepot__ville__affectationville__username_id=user,
    ).values(
        'idcargaison__numdos',
        'idcargaison__declaration',
        'idcargaison__importateur__nomimportateur',
        'idcargaison__entrepot__nomentrepot',
        'idcargaison__produit__nomproduit',
        'idcargaison__immatriculation',
        'idcargaison__requisitiondackdate',
        'dateechantillonage__date',
    )
    table = EnAttenteInspection(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
def enAttenteInspection1(request):
    user = request.user.id
    template = 'enAttenteInspection1.html'
    qs = Entrepot_echantillon.objects.filter(
        idcargaison__etatInspection=True,
        # idcargaison__inspection__dateinspection__isnull=True,
        idcargaison__entrepot__ville__affectationville__username_id=user,
    ).values(
        'idcargaison__numdos',
        'idcargaison__declaration',
        'idcargaison__importateur__nomimportateur',
        'idcargaison__entrepot__nomentrepot',
        'idcargaison__produit__nomproduit',
        'idcargaison__immatriculation',
        'idcargaison__requisitiondackdate',
        'dateechantillonage__date',
    )
    table = EnAttenteInspection(qs)
    RequestConfig(request, paginate={"per_page": 15}).configure(table)
    export_format = request.GET.get("_export", None)
    if TableExport.is_valid_format(export_format):
        exporter = TableExport(export_format, table)
        return exporter.response("table.{}".format(export_format))
    context = {'table': table}
    return render(request, template, context)


@login_required(login_url='login')
@never_cache
@require_GET
def rapportActivite(request):
    if request.user.role_id not in (1, 7, 11, 13):
        return HttpResponse('Accès refusé.', status=403)
    return render(request, 'rapportActiviteFirst.html', {
        'can_reinspect': request.user.role_id in (1, 7, 11),
    })


@login_required(login_url='login')
@require_POST
def responseRapportActivite(request):
    if request.user.role_id not in (1, 7, 11, 13):
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    uid = request.user.id
    P = request.POST.get

    # DataTables
    try:
        draw = int(P('draw', 1) or 1)
        start = int(P('start', 0) or 0)
        length = int(P('length', 20) or 20)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Paramètres de pagination invalides.'}, status=400)
    if not (0 <= draw <= 2147483647 and 0 <= start <= 1000000 and 1 <= length <= 100):
        return JsonResponse({'error': 'Paramètres de pagination invalides.'}, status=400)

    def _empty(total=0, filtered=0):
        return JsonResponse({'draw': draw, 'recordsTotal': total, 'recordsFiltered': filtered, 'data': []})

    params = rapport_activite.clean_params(P)

    # Guard: require filters or a 3+ character search
    if not rapport_activite.has_any_filter(params):
        return _empty()

    allowed_entrepots = rapport_activite.allowed_entrepots_for(uid)
    try:
        qs = rapport_activite.filter_queryset(uid, params, allowed_entrepots=allowed_entrepots)
    except rapport_activite.RapportFilterError as exc:
        return JsonResponse({'draw': draw, 'error': str(exc)}, status=400)
    if qs is None:
        return _empty()

    # recordsTotal = count restricted only by user scope (cached)
    scope_digest = hashlib.sha256(json.dumps(allowed_entrepots).encode('utf-8')).hexdigest()
    records_total_key = f"shydro:total_count:scope:{scope_digest}"
    records_total = cache.get(records_total_key)
    if records_total is None:
        records_total = Cargaison.objects.filter(entrepot_id__in=allowed_entrepots).count()
        cache.set(records_total_key, records_total, 300)

    # Count once per filter set: DataTables re-sends the same filters on every page.
    # hashlib (not hash()) so the key is the same in every worker process.
    cnt_key_payload = json.dumps([scope_digest, params], sort_keys=True)
    cnt_key = f"rep:cnt3:{hashlib.sha256(cnt_key_payload.encode('utf-8')).hexdigest()}"
    cached = cache.get(cnt_key)
    if cached is None:
        # One aggregate gives the row count and the totals shown above the table
        agg = qs.order_by().aggregate(
            n=Count('idcargaison'),
            volume=Sum('volume'),
            gsv=Sum('gsv_total', filter=Q(date_inspection__isnull=False)),
            decharges=Count('idcargaison', filter=Q(dateDechargement__isnull=False)),
        )
        cached = {
            'count': agg['n'] or 0,
            'summary': {
                'count': agg['n'] or 0,
                'volume': round(agg['volume'] or 0, 3),
                'gsv': round(agg['gsv'] or 0, 3),
                'decharges': agg['decharges'] or 0,
            },
        }
        cache.set(cnt_key, cached, 300)
    records_filtered = cached['count']
    summary = cached['summary']

    if not records_filtered:
        return JsonResponse({'draw': draw, 'recordsTotal': records_total, 'recordsFiltered': 0, 'data': [], 'summary': summary})

    page_rows = qs.annotate(
        has_sampling_report=Exists(Entrepot_echantillon.objects.filter(idcargaison_id=OuterRef('pk'))),
        has_inspection=Exists(Inspection.objects.filter(idcargaison_id=OuterRef('pk'))),
        has_inspection_report=Exists(Inspection.objects.filter(
            idcargaison_id=OuterRef('pk'), dens__isnull=False, temp__isnull=False,
        )),
    ).values(
        'idcargaison', 'numdos', 'declaration',
        'nom_frontiere', 'nom_entrepot', 'nom_importateur',
        'immatriculation', 'nom_produit',
        'dateheurecargaison', 'volume',
        'densite_inspection', 'temperature_inspection',
        'gov_total', 'gsv_total', 'mta_total', 'mtv_total',
        'date_echantillon', 'date_reception_labo', 'dateHeureAnalyseLabo', 'date_inspection',
        'requisitiondackdate', 'dateDechargement', 'etat', 'conformite',
        'has_sampling_report', 'has_inspection', 'has_inspection_report',
    )[start:start + length]

    def _d(value):
        return timezone.localtime(value).strftime('%d/%m/%Y') if value else ''

    def _iso(value):
        return timezone.localtime(value).isoformat() if value else None

    data = []
    for r in page_rows:
        # gov_total defaults to 0: only show volumes once the cargo has been inspected
        inspected = r['date_inspection'] is not None
        gov = r['gov_total'] or 0
        gsv = r['gsv_total'] or 0
        has_volumes = inspected and gov > 0

        data.append({
            'idcargaison': r['idcargaison'],
            'numdos': r['numdos'] or '',
            'declaration': r['declaration'] or '',
            'frontiere__nomville': r['nom_frontiere'] or '',
            'entrepot__nomentrepot': r['nom_entrepot'] or '',
            'importateur__nomimportateur': r['nom_importateur'] or '',
            'immatriculation': r['immatriculation'] or '',
            'produit__nomproduit': r['nom_produit'] or '',
            'date_entree_display': _d(r['dateheurecargaison']),
            'volume': r['volume'],
            'densite15': rapport_activite.density_kg_m3(r['densite_inspection']),
            'inspection__temp': r['temperature_inspection'],
            'vol_jauge': gov if has_volumes else None,
            'gsv': gsv if has_volumes else None,
            'mta': r['mta_total'] if has_volumes else None,
            'mtv': r['mtv_total'] if has_volumes else None,
            'vcf': round(gsv / gov, 4) if has_volumes else None,
            'date_echant_display': _d(r['date_echantillon']),
            'date_recep_labo_display': _d(r['date_reception_labo']),
            # date_analyse is never synced (Resultat is unused); the lab writes dateHeureAnalyseLabo
            'date_analyse_display': _d(r['dateHeureAnalyseLabo']),
            'date_inspection_display': _d(r['date_inspection']),
            'date_requisition_display': _d(r['requisitiondackdate']),
            'date_dechargement_display': _d(r['dateDechargement']),
            'heure_entree_display': timezone.localtime(r['dateheurecargaison']).strftime('%H:%M') if r['dateheurecargaison'] else '',
            'etat': r['etat'] or '',
            'conformite': r['conformite'] or '',
            'has_sampling_report': r['has_sampling_report'],
            'has_inspection': r['has_inspection'],
            'has_inspection_report': r['has_inspection_report'],
            # ISO timestamps let the page compute the delay between workflow steps
            'steps': {
                'entree': _iso(r['dateheurecargaison']),
                'requisition': _iso(r['requisitiondackdate']),
                'echantillon': _iso(r['date_echantillon']),
                'reception_labo': _iso(r['date_reception_labo']),
                'analyse': _iso(r['dateHeureAnalyseLabo']),
                'inspection': _iso(r['date_inspection']),
                'dechargement': _iso(r['dateDechargement']),
            },
        })

    return JsonResponse({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
        'summary': summary,
    })



@login_required(login_url='login')
@never_cache
@require_GET
def filterOptionsRapportActivite(request):
    """
    Options used by cargo in the current warehouse perimeter.
    Deduplicate the four dimension IDs in one cargo scan, then resolve the
    labels from the small reference tables.
    """
    if request.user.role_id not in (1, 7, 11, 13):
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    try:
        from enreg.models import Ville, Importateur, Entrepot, Produit
        user_id = request.user.id

        allowed_entrepots = rapport_activite.allowed_entrepots_for(user_id)
        scope_digest = hashlib.sha256(json.dumps(allowed_entrepots).encode('utf-8')).hexdigest()
        # Users with the same current warehouse perimeter can share this cache
        # entry; the perimeter is checked afresh before every lookup.
        cache_key = f"rapport_activ:filters:v4:scope:{scope_digest}"
        cached = cache.get(cache_key)
        if cached:
            return JsonResponse(cached)

        payload = {'frontieres': [], 'fournisseurs': [], 'entrepots': [], 'produits': []}
        if allowed_entrepots:
            base = Cargaison.objects.filter(entrepot_id__in=allowed_entrepots)
            dimension_ids = [set(), set(), set(), set()]
            for values in (
                base.order_by()
                .values_list('frontiere_id', 'importateur_id', 'entrepot_id', 'produit_id')
                .distinct()
                .iterator(chunk_size=2000)
            ):
                for ids, value in zip(dimension_ids, values):
                    ids.add(value)

            def options(model, name_field, ids):
                queryset = model.objects.filter(pk__in=ids)
                return [
                    {'id': row['pk'], 'label': row[name_field], 'value': row[name_field]}
                    for row in queryset.order_by(name_field, 'pk').values('pk', name_field)
                ]

            payload['frontieres'] = options(Ville, 'nomville', dimension_ids[0])
            payload['fournisseurs'] = options(Importateur, 'nomimportateur', dimension_ids[1])
            payload['entrepots'] = options(Entrepot, 'nomentrepot', dimension_ids[2])
            payload['produits'] = options(Produit, 'nomproduit', dimension_ids[3])

        cache.set(cache_key, payload, timeout=3600)
        return JsonResponse(payload)
    except Exception as exc:
        logging.getLogger(__name__).exception('filterOptionsRapportActivite failed')
        return JsonResponse({'error': 'Failed to load filter options'}, status=500)


from django.views.decorators.http import require_POST, require_GET


@login_required(login_url='login')
@require_POST
def filterOptionsRapportActiviteAll(request):
    """
    JSON endpoint to populate Filters modal dropdowns for Rapport d'activités (GLOBAL scope).
    Returns ALL available values in the database (not restricted to user's city/perimeter),
    but still derived from existing Cargaison relations to keep only meaningful options.
    Response schema matches the scoped endpoint: { frontieres, fournisseurs, entrepots, produits }
    where each item is { id, label, value } and lists are sorted A–Z.
    """
    from ads.utils import can_view_dashboard
    if not can_view_dashboard(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)

    try:
        from django.core.cache import cache
        from enreg.models import Cargaison

        cache_key = "rapport_activ:filters:all"
        cached = cache.get(cache_key)
        if cached:
            return JsonResponse(cached)

        base = Cargaison.objects.all()

        # FRONTIÈRES / ENTITÉS (global)
        # Modified: Use entrepot__ville instead of frontiere as requested by user
        frontieres = []
        for v in (base
                  .filter(entrepot__ville__isnull=False)
                  .values(id=F('entrepot__ville_id'), label=F('entrepot__ville__nomville'))
                  .order_by('label')
                  .distinct()):
            frontieres.append({
                'id': v['id'],
                'label': v['label'],
                'value': v['label'],
            })

        # IMPORTATEURS (global)
        fournisseurs = []
        for i in (base
                  .exclude(nom_importateur__isnull=True)
                  .values('importateur_id', 'nom_importateur')
                  .order_by('nom_importateur')
                  .distinct()):
            fournisseurs.append({
                'id': i['importateur_id'],
                'label': i['nom_importateur'],
                'value': i['nom_importateur'],
            })

        # ENTREPÔTS (global)
        entrepots = []
        for e in (base
                  .exclude(nom_entrepot__isnull=True)
                  .values('entrepot_id', 'nom_entrepot', ville_id=F('entrepot__ville_id'))
                  .order_by('nom_entrepot')
                  .distinct()):
            entrepots.append({
                'id': e['entrepot_id'],
                'label': e['nom_entrepot'],
                'value': e['nom_entrepot'],
                'ville_id': e['ville_id'],
            })

        # PRODUITS (global)
        produits = []
        for p in (base
                  .exclude(nom_produit__isnull=True)
                  .values('produit_id', 'nom_produit')
                  .order_by('nom_produit')
                  .distinct()):
            produits.append({
                'id': p['produit_id'],
                'label': p['nom_produit'],
                'value': p['nom_produit'],
            })

        payload = {
            'frontieres': frontieres,
            'fournisseurs': fournisseurs,
            'entrepots': entrepots,
            'produits': produits,
        }
        # Cache globally for 1 hour
        cache.set(cache_key, payload, timeout=3600)
        return JsonResponse(payload)
    except Exception as exc:
        logging.getLogger(__name__).exception('filterOptionsRapportActiviteAll failed')
        return JsonResponse({'error': 'Failed to load global filter options'}, status=500)



EXPORT_OWNER_KEY = "export:owner:{}"


@login_required(login_url='login')
@require_POST
def startRapportActiviteExport(request):
    """
    Start the Excel export of Rapport d'activités with the filters applied on screen.
    The task reuses the table's filters and the user's perimeter (shydro.rapport_activite).
    """
    if request.user.role_id not in (1, 7, 11, 13):
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    content_length = str(request.META.get('CONTENT_LENGTH', ''))
    if content_length.isdecimal() and int(content_length) > 16384:
        return JsonResponse({'error': 'Requête trop volumineuse.'}, status=400)
    if len(request.body) > 16384:
        return JsonResponse({'error': 'Requête trop volumineuse.'}, status=400)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Requête invalide.'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'error': 'Requête invalide.'}, status=400)

    search = payload.get('search')
    payload['search'] = (search.get('value') if isinstance(search, dict) else search) or ''
    params = rapport_activite.clean_params(payload.get)

    if not rapport_activite.has_any_filter(params):
        return JsonResponse({'error': 'Sélectionnez au moins un filtre avant d\'exporter.'}, status=400)
    try:
        if rapport_activite.filter_queryset(request.user.id, params, max_days=None) is None:
            return JsonResponse({'error': "Aucun entrepôt n'est affecté à votre compte."}, status=400)
    except rapport_activite.RapportFilterError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    from shydro.tasks import export_rapport_activite_xlsx
    throttle_key = f"shydro:activity-export:queue:{request.user.id}"
    if not cache.add(throttle_key, True, 30):
        return JsonResponse({'error': 'Un export vient d’être demandé. Réessayez dans quelques instants.'}, status=429)
    try:
        res = export_rapport_activite_xlsx.delay(params, request.user.id)
    except Exception:
        cache.delete(throttle_key)
        logging.getLogger(__name__).exception('startRapportActiviteExport: could not queue the export')
        return JsonResponse({'error': "Impossible de démarrer l'export. Réessayez plus tard."}, status=503)

    # Only the user who started the export may read its status and file link
    cache.set(EXPORT_OWNER_KEY.format(res.id), request.user.id, 24 * 3600)
    UserActivityLog.objects.create(
        user=request.user, action='Shydro Export Task', object_id=res.id,
        description='Export du rapport d’activités lancé.',
    )
    return JsonResponse({'task_id': res.id})


@login_required(login_url='login')
def startRapportActiviteExportV2(request):
    """
    Variante qui applique automatiquement le filtre « Entrepôt dans la ville (Entité) » côté serveur.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    return _handle_rapport_export(request, version=2)


def _handle_rapport_export(request, version=1):
    user_id = request.user.id
    try:
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JsonResponse({'error': 'Requête invalide.'}, status=400)

        # Use common helper for parameter normalization
        def P(key, default=''):
            return (payload.get(key) or request.POST.get(key) or request.GET.get(key) or default)

        search_val = (payload.get('search', {}) or {}).get('value') or payload.get('search_value') or request.POST.get('search[value]') or ''
        
        frontiere_val = P('frontiere')
        entite_val = P('entite')
        
        if version == 2 and not frontiere_val and entite_val:
            frontiere_val = entite_val

        params = {
            'search[value]': str(search_val).strip(),
            'date_from': P('date_from'),
            'date_to': P('date_to'),
            'frontiere_id': P('frontiere_id') or P('frontiere'),
            'entite': entite_val,
            'importateur_id': P('importateur_id') or P('importateur'),
            'entrepot_id': P('entrepot_id') or P('entrepot'),
            'produit_id': P('produit_id') or P('produit'),
            'immatriculation': P('immatriculation'),
            'declaration': P('declaration'),
            'numdos': P('numdos'),
            'order': payload.get('order') or [],
        }

        if version == 2 and params.get('frontiere_id') and not params.get('entrepot_id'):
            try:
                from enreg.models import Entrepot
                ville_id = int(params['frontiere_id'])
                params['entrepot_ids'] = list(Entrepot.objects.filter(ville__idville=ville_id).values_list('identrepot', flat=True))
            except Exception:
                pass

        from shydro.tasks import export_rapport_activites_task
        res = export_rapport_activites_task.delay(params, user_id)
        cache.set(EXPORT_OWNER_KEY.format(res.id), user_id, 24 * 3600)
        UserActivityLog.objects.create(
            user=request.user, action='Shydro Export Task', object_id=res.id,
            description='Export du rapport d’activités par ville lancé.',
        )
        return JsonResponse({'task_id': res.id})
    except Exception as exc:
        return JsonResponse({'error': f'Failed to start export (v{version})', 'detail': str(exc)}, status=500)



@login_required(login_url='login')
def regularisation(request):
    if request.user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)
    return render(request, 'regularisation.html', {
        'form3': ImportateurRegularisationForm(),
        'form4': EntrepotRegularisationForm(),
    })


@login_required(login_url='login')
@require_GET
def regularisation_create_form(request):
    if request.user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)
    return render(request, 'regularisation/_new_cargo_fields.html', {
        'form': RegularisationNouvelleEntree(user=request.user),
    })




@login_required(login_url='login')
@require_POST
def regularisation_response(request):
    """Filtered, paginated regularisation rows for the current Hydro assignment."""
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)

    params = request.POST
    form_data = params.copy()
    for key, default in (('draw', '1'), ('start', '0'), ('length', '20')):
        if key not in form_data:
            form_data[key] = default
    form_data['search_value'] = params.get('search[value]', '')
    form = CargoFilterForm(form_data)
    if not form.is_valid():
        return JsonResponse({'error': next(iter(form.errors.values()))[0]}, status=400)

    values = form.cleaned_data
    draw, start, length = (values[key] for key in ('draw', 'start', 'length'))
    date_from, date_to = values['flt_date_from'], values['flt_date_to']
    frontiere, importateur, entrepot, produit = (values[key] for key in (
        'flt_frontiere', 'flt_importateur', 'flt_entrepot', 'flt_produit'))
    immat, declaration, dossier, search = (values[key] for key in (
        'flt_immat', 'flt_declaration', 'flt_numdos', 'search_value'))

    if not any((date_from, date_to, frontiere, importateur, entrepot,
                produit, immat, declaration, dossier, search)):
        return JsonResponse({'data': [], 'draw': draw,
                             'recordsTotal': 0, 'recordsFiltered': 0})

    allowed = list(Entrepot.objects.filter(
        ville__affectationville__username_id=user.id
    ).order_by('pk').values_list('pk', flat=True))
    if not allowed:
        return JsonResponse({'data': [], 'draw': draw,
                             'recordsTotal': 0, 'recordsFiltered': 0})

    qs = Cargaison.objects.filter(
        entrepot_id__in=allowed,
        etat__in=('En attente requisition', "En attente d'echantillonage"),
    )
    if date_from:
        qs = qs.filter(dateheurecargaison__gte=timezone.make_aware(
            datetime.datetime.combine(date_from, datetime.time.min)))
    if date_to:
        qs = qs.filter(dateheurecargaison__lte=timezone.make_aware(
            datetime.datetime.combine(date_to, datetime.time.max)))
    if frontiere:
        qs = qs.filter(frontiere_id=frontiere)
    if importateur:
        qs = qs.filter(importateur_id=importateur)
    if entrepot:
        qs = qs.filter(entrepot_id=entrepot)
    if produit:
        qs = qs.filter(produit_id=produit)
    if immat:
        qs = qs.filter(immatriculation__istartswith=immat)
    if declaration:
        qs = qs.filter(declaration__istartswith=declaration)
    if dossier:
        if not dossier.isascii() or not dossier.isdigit() or len(dossier) > 10 or int(dossier) > 2147483647:
            return JsonResponse({'error': 'Numéro de dossier invalide'}, status=400)
        qs = qs.filter(numdos=int(dossier))

    scope = hashlib.sha256(json.dumps(allowed).encode('utf-8')).hexdigest()
    filter_data = [
        date_from.isoformat() if date_from else '',
        date_to.isoformat() if date_to else '',
        frontiere, importateur, entrepot, produit, immat, declaration, dossier,
    ]
    filter_key = hashlib.sha256(json.dumps(filter_data).encode('utf-8')).hexdigest()
    version = cache.get('shydro:pending:version', 'initial')
    total_key = f'reg:tot:v2:{user.id}:{scope}:{version}:{filter_key}'
    records_total = cache.get(total_key)
    if records_total is None:
        records_total = qs.count()
        cache.set(total_key, records_total, 120)

    if search:
        search_query = (
            Q(immatriculation__istartswith=search) |
            Q(declaration__istartswith=search) |
            Q(nom_importateur__istartswith=search) |
            Q(nom_entrepot__istartswith=search) |
            Q(nom_produit__istartswith=search) |
            Q(nom_frontiere__istartswith=search)
        )
        if search.isascii() and search.isdigit() and len(search) <= 10 and int(search) <= 2147483647:
            search_query |= Q(numdos=int(search))
        qs = qs.filter(search_query)
        filtered_key = f'reg:fil:v2:{user.id}:{scope}:{version}:{filter_key}:{hashlib.sha256(search.encode()).hexdigest()}'
        records_filtered = cache.get(filtered_key)
        if records_filtered is None:
            records_filtered = qs.count()
            cache.set(filtered_key, records_filtered, 120)
    else:
        records_filtered = records_total

    rows = (
        qs.order_by('-dateheurecargaison', '-idcargaison')
        .values('dateheurecargaison', 'nom_importateur', 'nom_entrepot',
                'nom_produit', 'volume', 'immatriculation', 'declaration',
                'idcargaison')[start:start + length]
    ) if start < records_filtered else []

    data = [{
        'dateheurecargaison__date': row['dateheurecargaison'].strftime('%d/%m/%Y')
        if row['dateheurecargaison'] else '',
        'importateur__nomimportateur': row['nom_importateur'] or '',
        'entrepot__nomentrepot': row['nom_entrepot'] or '',
        'produit__nomproduit': row['nom_produit'] or '',
        'volume': row['volume'] if row['volume'] is not None else '',
        'immatriculation': row['immatriculation'] or '',
        'declaration': row['declaration'] or '',
        'idcargaison': row['idcargaison'],
    } for row in rows]
    return JsonResponse({'data': data, 'draw': draw,
                         'recordsTotal': records_total,
                         'recordsFiltered': records_filtered})


@login_required(login_url='login')
@require_GET
def regularisation_filter_options(request):
    """Load compact reference lists, with warehouses scoped to current assignments."""
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)

    try:
        limit = min(500, max(1, int(request.GET.get('limit') or 300)))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Limite invalide'}, status=400)

    city_ids = list(AffectationVille.objects.filter(username_id=user.id)
                    .order_by('ville_id').values_list('ville_id', flat=True))
    if not city_ids:
        payload = {'frontieres': [], 'fournisseurs': [], 'entrepots': [], 'produits': []}
    else:
        scope = hashlib.sha256(json.dumps(city_ids).encode('utf-8')).hexdigest()
        reference_version = cache.get('reg:refs:version', 'initial')
        cache_key = f'reg:opts:v2:{reference_version}:{user.id}:{scope}:{limit}'
        payload = cache.get(cache_key)
        if payload is None:
            payload = {
                'frontieres': [
                    {'id': row['idville'], 'label': row['nomville']}
                    for row in Ville.objects.order_by('nomville')
                    .values('idville', 'nomville')[:limit]
                ],
                'fournisseurs': [
                    {'id': row['idimportateur'], 'label': row['nomimportateur']}
                    for row in Importateur.objects.order_by('nomimportateur')
                    .values('idimportateur', 'nomimportateur')[:limit]
                ],
                'entrepots': [
                    {'id': row['identrepot'], 'label': row['nomentrepot']}
                    for row in Entrepot.objects.filter(ville_id__in=city_ids)
                    .order_by('nomentrepot').values('identrepot', 'nomentrepot')[:limit]
                ],
                'produits': [
                    {'id': row['idproduit'], 'label': row['nomproduit']}
                    for row in Produit.objects.order_by('nomproduit')
                    .values('idproduit', 'nomproduit')[:limit]
                ],
            }
            cache.set(cache_key, payload, 900)

    kind = (request.GET.get('type') or '').strip().lower()
    mapping = {'frontiere': 'frontieres', 'importateur': 'fournisseurs',
               'entrepot': 'entrepots', 'produit': 'produits'}
    if kind in mapping:
        return JsonResponse({'items': payload[mapping[kind]]})
    return JsonResponse(payload)


@login_required(login_url='login')
@require_GET
def importateur_options_all(request):
    """
    Return an unfiltered list of all importateurs for the CORRECTION FOURNISSEUR modal.
    Response: { "items": [ {"id": idimportateur, "label": nomimportateur}, ... ] }
    Uses caching for performance on large datasets.
    """
    cache_key = "shydro:importateurs_all_list"
    items = cache.get(cache_key)

    if items is None:
        try:
            from enreg.models import Importateur
            try:
                _limit = int(request.GET.get('limit') or 2000)
            except Exception:
                _limit = 2000

            # Fetch only needed fields and map them in one pass
            items = list(
                Importateur.objects
                .exclude(nomimportateur__isnull=True)
                .exclude(nomimportateur__exact='')
                .order_by('nomimportateur')
                .values('idimportateur', 'nomimportateur')[:_limit]
            )
            # Rename keys to match expected format: id, label
            items = [{"id": r['idimportateur'], "label": r['nomimportateur']} for r in items]
            
            # Cache for 15 minutes
            cache.set(cache_key, items, 15 * 60)
        except Exception as exc:
            return JsonResponse({"error": "Failed to load importateurs", "detail": str(exc)}, status=500)

    return JsonResponse({"items": items})


@login_required(login_url='login')
@require_GET
def produit_options_all(request):
    """
    Return an unfiltered list of all produits for the CORRECTION NATURE PRODUIT modal.
    Response: { "items": [ {"id": idproduit, "label": nomproduit}, ... ] }
    Uses caching for performance on large datasets.
    """
    cache_key = "shydro:produits_all_list"
    items = cache.get(cache_key)

    if items is None:
        try:
            # Try known locations for Produit model
            try:
                from enreg.models import Produit  # type: ignore
            except Exception:
                try:
                    from hydrocarbures.models import Produit  # type: ignore
                except Exception:
                    Produit = None  # type: ignore

            if Produit is None:
                return JsonResponse({"error": "Produit model not found"}, status=500)

            try:
                _limit = int(request.GET.get('limit') or 1000)
            except Exception:
                _limit = 1000

            items = list(
                Produit.objects
                .exclude(nomproduit__isnull=True)
                .exclude(nomproduit__exact='')
                .order_by('nomproduit')
                .values('idproduit', 'nomproduit')[:_limit]
            )
            # Rename keys to match expected format: id, label
            items = [{"id": r['idproduit'], "label": r['nomproduit']} for r in items]
            
            # Cache for 15 minutes
            cache.set(cache_key, items, 15 * 60)
        except Exception as exc:
            return JsonResponse({"error": "Failed to load produits", "detail": str(exc)}, status=500)

    return JsonResponse({"items": items})



@login_required(login_url='login')
def regularisationDestination(request):
    """
    Update cargo destination (entrepot).
    Ensures data consistency and handles city mismatch with confirmation.
    """
    user = request.user
    if request.method != 'POST' or request.META.get('HTTP_X_REQUESTED_WITH') != 'XMLHttpRequest':
        return redirect('regularisation')

    pk = request.POST.get('pk')
    nouvelle_destination_id = request.POST.get('nouvelleDestination')
    confirm = request.POST.get('confirm')

    if not pk or not nouvelle_destination_id:
        return JsonResponse({'status': 'error', 'message': 'Paramètres manquants.'}, status=400)

    try:
        with transaction.atomic():
            # Lock the record for update to handle concurrent changes
            cargaison = Cargaison.objects.select_for_update().select_related('entrepot').get(idcargaison=pk)
            entrepot = Entrepot.objects.select_related('ville').get(identrepot=nouvelle_destination_id)

            # Check user's assigned city
            try:
                affectation = AffectationVille.objects.select_related('ville').get(username=user)
                user_ville_id = affectation.ville_id
            except AffectationVille.DoesNotExist:
                return JsonResponse({'status': 'error', 'message': 'Utilisateur non affecté à une ville.'}, status=403)

            if user_ville_id != entrepot.ville_id:
                if not confirm:
                    return JsonResponse({
                        'status': 'warning',
                        'message': "La ville de la nouvelle destination ne correspond pas à votre ville assignée. Confirmez-vous ?"
                    })

            cargaison.entrepot = entrepot
            cargaison.save(update_fields=['entrepot', 'nom_entrepot'])

            UserActivityLog.objects.create(
                user=user,
                action="Regularisation: Change Destination",
                description=f"Cargaison {pk} moved to Entrepot {entrepot.nomentrepot} ({entrepot.ville.nomville})"
            )

        return JsonResponse({'status': 'success'})

    except Cargaison.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Cargaison introuvable.'}, status=404)
    except Entrepot.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Nouvel entrepôt introuvable.'}, status=404)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Erreur: {str(e)}'}, status=500)


@login_required(login_url='login')
def transbordement(request):
    """
    Update cargo immatriculation and volume.
    Atomic and multi-user safe.
    """
    user = request.user
    if request.method != 'POST' or request.META.get('HTTP_X_REQUESTED_WITH') != 'XMLHttpRequest':
        return redirect('regularisation')

    pk = request.POST.get('pk')
    nouvelle_immatriculation = (request.POST.get('nouvelleImmatriculation') or '').strip()
    nouveau_volume = request.POST.get('nouveauVolume')

    if not pk:
        return JsonResponse({'status': 'error', 'message': 'ID cargaison manquant.'}, status=400)

    try:
        with transaction.atomic():
            cargaison = Cargaison.objects.select_for_update().get(idcargaison=pk)
            
            old_immat = cargaison.immatriculation
            old_vol = cargaison.volume

            if nouvelle_immatriculation:
                cargaison.immatriculation = nouvelle_immatriculation
            
            if nouveau_volume is not None:
                try:
                    cargaison.volume = float(nouveau_volume)
                except ValueError:
                    return JsonResponse({'status': 'error', 'message': 'Volume invalide.'}, status=400)

            cargaison.save(update_fields=['immatriculation', 'volume'])

            UserActivityLog.objects.create(
                user=user,
                action="Regularisation: Transbordement",
                description=f"Cargaison {pk}: Immat {old_immat}->{cargaison.immatriculation}, Vol {old_vol}->{cargaison.volume}"
            )

        return JsonResponse({'status': 'success'})

    except Cargaison.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Cargaison introuvable.'}, status=404)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Erreur: {str(e)}'}, status=500)



@login_required(login_url='login')
@require_POST
def changementNature(request):
    """
    Update cargo product type.
    Atomic, multi-user safe, and includes activity logging.
    """
    user = request.user
    # Optional: align with your other endpoints (only allow some roles)
    # role = getattr(user, "role_id", None)
    # if role not in (1, 4, 5, 7, ): # Added role 7 (Hydro admin/op) if applicable
    #     return JsonResponse(
    #         {"status": "error", "message": "Accès refusé."},
    #         status=403
    #     )

    # Must be AJAX for this flow
    if request.META.get('HTTP_X_REQUESTED_WITH') != 'XMLHttpRequest':
        return redirect('regularisation')

    pk = (request.POST.get('pk') or '').strip()
    produit_id = (request.POST.get('produit_id') or '').strip()
    # remarks = (request.POST.get('remarks') or '').strip() # Unused for now

    if not pk or not produit_id:
        return JsonResponse({"status": "error", "message": "Paramètres manquants (pk ou produit_id)."}, status=400)

    try:
        with transaction.atomic():
            # select_for_update handles concurrency
            cargaison = Cargaison.objects.select_for_update().select_related('produit').get(idcargaison=pk)
            nouveau_produit = Produit.objects.get(idproduit=produit_id)

            old_produit_name = cargaison.produit.nomproduit if cargaison.produit else "N/A"
            
            if cargaison.produit_id != int(produit_id):
                cargaison.produit = nouveau_produit
                cargaison.save(update_fields=['produit', 'nom_produit'])

                UserActivityLog.objects.create(
                    user=user,
                    action="Regularisation: Change Product",
                    description=f"Cargaison {pk}: Product changed from {old_produit_name} to {nouveau_produit.nomproduit}"
                )

        return JsonResponse({
            "status": "success",
            "message": "Nature du produit mise à jour avec succès."
        })

    except Cargaison.DoesNotExist:
        return JsonResponse({"status": "error", "message": "Cargaison introuvable."}, status=404)
    except Produit.DoesNotExist:
        return JsonResponse({"status": "error", "message": "Produit introuvable."}, status=404)
    except Exception as e:
        return JsonResponse({"status": "error", "message": f"Erreur serveur: {str(e)}"}, status=500)



@login_required(login_url='login')
def del_record(request):
    """
    Delete a cargo record.
    Requires AJAX, confirmation code, and is multi-user safe.
    """
    user = request.user
    if request.method != 'POST' or request.META.get('HTTP_X_REQUESTED_WITH') != 'XMLHttpRequest':
        return redirect('regularisation')

    pk = request.POST.get('pk')
    confirm_code = (request.POST.get('confirm_code') or '').strip()

    # ✅ Server-side expected code
    expected_code = str(getattr(settings, 'DELETE_CONFIRMATION_CODE', '1234')).strip()

    if not pk:
        return JsonResponse({'status': 'error', 'message': 'PK manquant.'}, status=400)

    if confirm_code != expected_code:
        return JsonResponse({'status': 'error', 'message': 'Code de confirmation incorrect.'}, status=400)

    try:
        with transaction.atomic():
            # Use select_for_update to ensure we have an exclusive lock before deletion
            cargaison = Cargaison.objects.select_for_update().get(idcargaison=pk)
            
            # Log before deletion
            UserActivityLog.objects.create(
                user=user,
                action="Regularisation: Delete Record",
                description=f"Cargaison {pk} (Immat: {cargaison.immatriculation}, Dossier: {cargaison.numdos}) deleted by {user.username}"
            )
            
            cargaison.delete()

        return JsonResponse({'status': 'success'})

    except Cargaison.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Enregistrement introuvable.'}, status=404)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Erreur: {str(e)}'}, status=500)



def _owns_shydro_export(user, task_id):
    if cache.get(EXPORT_OWNER_KEY.format(task_id)) == user.id:
        return True
    return UserActivityLog.objects.filter(
        user_id=user.id, action='Shydro Export Task', object_id=task_id,
    ).exists()


def _export_scope_is_current(user_id, result):
    scope_ids = result.get('scope_entrepot_ids')
    if scope_ids is None:
        return True  # Exports created before scope snapshots were added.
    if not isinstance(scope_ids, (list, tuple)):
        return False
    return set(scope_ids).issubset(set(rapport_activite.allowed_entrepots_for(user_id)))


@login_required(login_url='login')
@never_cache
@require_GET
def checkExportTaskStatus(request, task_id):
    if len(task_id) > 100 or not _owns_shydro_export(request.user, task_id):
        return JsonResponse({'error': 'Export introuvable.'}, status=404)
    task = AsyncResult(task_id, app=app)
    state = task.state or 'PENDING'
    response = {'state': state, 'progress': 0, 'meta': None, 'result': None, 'error': None}
    if state == 'PROGRESS':
        meta = task.info if isinstance(task.info, dict) else {}
        if not _export_scope_is_current(request.user.id, meta):
            return JsonResponse({'error': 'Export introuvable.'}, status=404)
        percent = meta.get('percent', 0)
        response['progress'] = max(0, min(99, float(percent))) if isinstance(percent, (int, float)) else 0
        response['meta'] = {key: meta[key] for key in ('phase', 'done', 'total') if key in meta}
    elif state == 'SUCCESS':
        result = task.result if isinstance(task.result, dict) else {}
        if not _export_scope_is_current(request.user.id, result):
            return JsonResponse({'error': 'Export introuvable.'}, status=404)
        if result.get('error'):
            response.update({'state': 'FAILURE', 'error': 'Échec de génération. Réduisez les filtres ou réessayez.'})
        elif result.get('storage_key'):
            response.update({
                'progress': 100,
                'result': {
                    'file_url': reverse('downloadRapportActiviteExport', kwargs={'task_id': task_id}),
                    'file_name': result.get('file_name', 'rapport_activite.xlsx'),
                    'rows': result.get('rows', 0),
                },
            })
        elif result.get('file_url'):
            # Older exports still return a storage URL; ownership is checked above.
            response.update({'progress': 100, 'result': {
                'file_url': result['file_url'],
                'file_name': result.get('file_name', 'export.xlsx'),
                'rows': result.get('rows', 0),
            }})
        else:
            response.update({'state': 'FAILURE', 'error': 'Fichier indisponible.'})
    elif state in ('FAILURE', 'REVOKED'):
        response.update({'state': 'FAILURE', 'error': 'Échec de génération. Réduisez les filtres ou réessayez.'})
    return JsonResponse(response)


@login_required(login_url='login')
@never_cache
@require_GET
def downloadRapportActiviteExport(request, task_id):
    if len(task_id) > 100 or not _owns_shydro_export(request.user, task_id):
        return HttpResponse('Fichier introuvable', status=404)
    task = AsyncResult(task_id, app=app)
    if task.state != 'SUCCESS':
        return HttpResponse('Export non disponible', status=400)
    result = task.result if isinstance(task.result, dict) else {}
    if not _export_scope_is_current(request.user.id, result):
        return HttpResponse('Fichier introuvable', status=404)
    storage_key = result.get('storage_key')
    if not storage_key:
        return HttpResponse('Fichier introuvable', status=404)
    try:
        return FileResponse(
            generated_document_storage(default_storage).open(storage_key, 'rb'),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            filename=result.get('file_name', 'rapport_activite.xlsx'),
        )
    except FileNotFoundError:
        return HttpResponse('Fichier introuvable', status=404)
    except Exception as exc:
        error_code = getattr(exc, 'response', {}).get('Error', {}).get('Code')
        if error_code in ('404', 'NoSuchKey', 'NotFound'):
            return HttpResponse('Fichier introuvable', status=404)
        logging.getLogger(__name__).exception('Activity report download failed')
        return HttpResponse('Téléchargement impossible', status=500)


@login_required(login_url='login')
def rapportActiviteFiltrePost(request):
    user = request.user.id
    template = 'rapportActivite.html'
    form = Filters(user=user)

    if request.method == 'POST':
        fournisseur = request.session['fournisseur']
        entrepot = request.session['entrepot']
        dateDebut = request.session['dateDebut']
        dateFin = request.session['dateFin']

        qs = Cargaison.objects.annotate(
            volConst=Sum('inspection__compartiment__gov'),
            gsvT=Sum('inspection__compartiment__gsv'),
            mtaTotal=Sum('inspection__compartiment__mta'),
            mtvTotal=Sum('inspection__compartiment__mtv')
        ).values(
            'inspection__idinspection',  # Group by idinspection_id
            'idcargaison', 'numdos', 'declaration', 'frontiere__nomville', 'inspection__dens', 'inspection__temp',
            'entrepot__nomentrepot', 'inspection__dateinspection', 'importateur__nomimportateur', 'immatriculation',
            'produit__nomproduit', 'dateheurecargaison', 'requisitiondackdate',
            'entrepot_echantillon__dateechantillonage__date',
            'entrepot_echantillon__laboreception__datereceptionlabo__date', 'impressionresultat__printDate', 'volume',
            'volConst', 'gsvT', 'mtaTotal', 'mtvTotal'
        ).order_by('-inspection__dateinspection')

        if fournisseur and entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur:
            qs = qs.filter(
                entrepot__ville__affectationville__username_id=user,
                importateur_id=fournisseur,
            )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = 'xlsx'
            if TableExport.is_valid_format(export_format):
                serialized_qs = list(qs)

                # Start Celery task to export report asynchronously
                result = app.send_task('shydro.tasks.export_report_task', args=[export_format, serialized_qs])

                # Retrieve the task ID
                task_id = result.id

                message = "Export task started. Task ID: {}".format(task_id)
                return JsonResponse({'task_id': task_id})

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)


@login_required(login_url='login')
def rapportActiviteFiltre(request):
    user = request.user.id
    template = 'rapportActivite.html'
    form = Filters(user=user)

    if request.method == 'POST':
        fournisseur = request.POST['fournisseur']
        entrepot = request.POST['entrepot']
        dateDebut = request.POST['dateDebut']
        dateFin = request.POST['dateFin']

        request.session['fournisseur'] = fournisseur
        request.session['entrepot'] = entrepot
        request.session['dateDebut'] = dateDebut
        request.session['dateFin'] = dateFin

        qs = Cargaison.objects.annotate(
            volConst=Sum('inspection__compartiment__gov'),
            gsvT=Sum('inspection__compartiment__gsv'),
            mtaTotal=Sum('inspection__compartiment__mta'),
            mtvTotal=Sum('inspection__compartiment__mtv')
        ).values(
            'inspection__idinspection',  # Group by idinspection_id
            'idcargaison', 'numdos', 'declaration', 'frontiere__nomville', 'inspection__dens', 'inspection__temp',
            'entrepot__nomentrepot', 'inspection__dateinspection', 'importateur__nomimportateur', 'immatriculation',
            'produit__nomproduit', 'dateheurecargaison', 'requisitiondackdate',
            'entrepot_echantillon__dateechantillonage__date',
            'entrepot_echantillon__laboreception__datereceptionlabo__date', 'impressionresultat__printDate', 'volume',
            'volConst', 'gsvT', 'mtaTotal', 'mtvTotal'
        ).order_by('-inspection__dateinspection')

        if fournisseur and entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        # Filter-first policy: if no valid filter branch matched above,
        # render page with filters only (no table data).
        return render(request, template, { 'form': form })


    else:
        fournisseur = request.session['fournisseur']
        entrepot = request.session['entrepot']
        dateDebut = request.session['dateDebut']
        dateFin = request.session['dateFin']

        qs = Cargaison.objects.annotate(
            volConst=Sum('inspection__compartiment__gov'),
            gsvT=Sum('inspection__compartiment__gsv'),
            mtaTotal=Sum('inspection__compartiment__mta'),
            mtvTotal=Sum('inspection__compartiment__mtv')
        ).values(
            'inspection__idinspection',  # Group by idinspection_id
            'idcargaison', 'numdos', 'declaration', 'frontiere__nomville', 'inspection__dens', 'inspection__temp',
            'entrepot__nomentrepot', 'inspection__dateinspection', 'importateur__nomimportateur', 'immatriculation',
            'produit__nomproduit', 'dateheurecargaison', 'requisitiondackdate',
            'entrepot_echantillon__dateechantillonage__date',
            'entrepot_echantillon__laboreception__datereceptionlabo__date', 'impressionresultat__printDate', 'volume',
            'volConst', 'gsvT', 'mtaTotal', 'mtvTotal'
        ).order_by('-inspection__dateinspection')

        if fournisseur and entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           ).annotate(
                volConst=Sum('inspection__compartiment__gov'),
                gsvT=Sum('inspection__compartiment__gsv'),
                mtaTotal=Sum('inspection__compartiment__mta'),
                mtvTotal=Sum('inspection__compartiment__mtv'),
            ).values('inspection__compartiment__vcf',
                     'idcargaison', 'numdos', 'declaration', 'frontiere__nomville', 'inspection__idinspection',
                     'entrepot__ville__nomville',
                     'inspection__dateinspection', 'importateur__nomimportateur', 'entrepot__nomentrepot',
                     'immatriculation',
                     'produit__nomproduit', 'dateheurecargaison__date', 'requisitiondackdate__date',
                     'entrepot_echantillon__dateechantillonage__date', 'inspection__dens', 'inspection__temp',
                     'entrepot_echantillon__laboreception__datereceptionlabo__date', 'mtaTotal', 'mtvTotal',
                     'impressionresultat__printDate', 'inspection__dateinspection', 'volume', 'volConst', 'gsvT'
                     ).order_by('-inspection__dateinspection')

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)

            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if fournisseur:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           importateur_id=fournisseur,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if entrepot:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           entrepot_id=entrepot,
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut and dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date__range=[dateDebut, dateFin]
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateDebut:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateDebut
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        if dateFin:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user,
                           dateheurecargaison__date=dateFin
                           )

            table = RapportActivite(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            export_format = request.GET.get("_export", None)
            if TableExport.is_valid_format(export_format):
                exporter = TableExport(export_format, table)
                return exporter.response("table.{}".format(export_format))

            context = {
                'table': table,
                'form': form
            }
            return render(request, template, context)

        qs = qs.filter(entrepot__ville__affectationville__username_id=user)
        table = RapportActivite(qs)
        RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
        export_format = request.GET.get("_export", None)
        if TableExport.is_valid_format(export_format):
            exporter = TableExport(export_format, table)
            return exporter.response("table.{}".format(export_format))

        context = {
            'table': table,
            'form': form
        }
        return render(request, template, context)


@login_required(login_url='login')
def rapportRe(request, pk):
    c = Cargaison.objects.get(idcargaison=pk)
    ville = c.entrepot.ville
    # Generer le rapport d'echantillonage
    template = 'rapportechantillonage.html'
    try:
        e = Entrepot_echantillon.objects.get(idcargaison=pk)
        entrepot = c.entrepot
        dateechantillonage = e.dateechantillonage
        dateech = dateechantillonage
        methodeutilisee = e.methodeutilisee
        matricule = e.matricule
        numdos = c.numdos
        importateur = c.importateur
        adresseimportateur = c.importateur_id
        adresseimportateur = Importateur.objects.get(idimportateur=adresseimportateur).adresseimportateur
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
        }

        # Render PDF Files
        pdf = render_to_pdf(template, data)
        return HttpResponse(pdf, content_type='application/pdf')
    except:
        return redirect('rapportActivite')


@login_required(login_url='login')
def rapportIs(request, pk):
    user = request.user
    ville = AffectationVille.objects.get(username_id=user.id)
    ville = ville.ville_id
    province = Ville.objects.get(idville=ville)
    province = province.province
    province = province.upper()

    template = 'rapport.html'

    # Request to fecth data into database
    cargaison = Cargaison.objects.get(idcargaison=pk)

    print('DEBUG')

    if cargaison.numCertInspection == None:
        numCertInspection = num_cert_inspection(ville)
        cargaison.numCertInspection = numCertInspection
        cargaison.save(update_fields=['numCertInspection'])
    else:
        numCertInspection = cargaison.numCertInspection

    # print('DEBUG')
    # print(numact)

    try:
        inspection = Inspection.objects.get(idcargaison=pk)
        if inspection.meterbefore is None:
            inspection.meterbefore = 0
        if inspection.meterafter is None:
            inspection.meterafter = 0
        seal = InspectionSeal.objects.filter(idcargaison=pk)
        if Resultat.objects.filter(idcargaison_id=pk).exists():
            resultat_data = Resultat.objects.get(idcargaison_id=pk)

        compartiment = Compartiment.objects.filter(
            idinspection=inspection.idinspection)  # Filter Database for all the save compartiment
        govTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('gov', flat=True)), 3))  # gov Total Tanker
        gsvTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('gsv', flat=True)), 3))  # gsv Total Tanker
        mtaTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('mta', flat=True)), 3))  # mta Total Tanker
        mtvTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('mtv', flat=True)), 3))  # mtv Total Tanker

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
        prLtTanker = round((govLtTanker * 100) / govLt, 3)
        if gsvLt == 0:
            gsvLt = 1
        prGsvLtTanker = round((gsvLtTanker * 100) / float(gsvLt), 3)
        if mtaLt == 0:
            mtaLt = 1
        prMtaLtTanker = round((mtaLtTanker / (float(mtaLt)) * 100), 3)
        if mtvLt == 0:
            mtvLt = 1
        prMtvLtTanker = round((mtvLtTanker / (float(mtvLt)) * 100), 3)

        govTankerMeter = float(govTotal) - float(govMeter)  # Difference Tanker/Meter
        gsvTankerMeter = float(gsvTotal) - float(gsvMeter)  # Difference GSV Tanker/Meter
        mtaTankerMeter = round((float(mtaTotal) - mtaMeter), 3)  # Difference MTA Tanker/Meter
        prTankerMeter = round((govTankerMeter * 100) / float(govTotal), 3)

        govLtMeter = govLt - govMeter  # Diff LT/Meter
        gsvLtMeter = round((float(gsvLt) - gsvMeter), 3)  # Diff GSV LT/Meter
        mtaLtMeter = float(mtaLt) - mtaMeter  # Diff mta LT/Meter
        if govLt == 0:
            govLt = 1
        prLtMeter = round((govLtMeter * 100) / govLt, 3)
        if gsvLt == 0:
            gsvLt = 1
        prGsvLtMeter = round((gsvLtMeter * 100) / float(gsvLt), 3)
        if mtaLt == 0:
            mtaLt = 1
        prMtaLtMeter = round((mtaLtMeter * 100) / float(mtaLt), 3)

        # Certified Quantity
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
        if Resultat.objects.filter(idcargaison_id=pk).exists():
            labo_data = Resultat.objects.get(idcargaison=pk)
            color = labo_data.couleurastm
            aspect = labo_data.aspect
            odor = labo_data.odeur
        else:
            color = '-'
            aspect = '-'
            odor = '-'

        # Last 3 Cargo Data Fetch
        lastthreecargo = Cargaison.objects.filter(immatriculation=cargaison.immatriculation).order_by(
            '-dateheurecargaison')[:3]

        data = {
            'cargaison': cargaison,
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
            'province': province,

        }
        # Render PDF Files
        pdf = render_to_pdf(template, data)
        return HttpResponse(pdf, content_type='application/pdf')
    except:
        return redirect('rapportActivite')


@login_required(login_url='login')
def consignation(request, pk):
    c = Cargaison.objects.get(idcargaison=pk)
    i = ImpressionResultat.objects.get(idcargaison=c)
    i.control = 1
    c.toBeConsignated = 1
    i.save(update_fields=['control'])
    c.save(update_fields=['toBeConsignated'])
    return redirect('affichageNonConforme')


@login_required(login_url='login')
@require_POST
def regularisationCargaison(request):
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)
    form = RegularisationNouvelleEntree(request.POST, user=user)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
    instance = form.save(commit=False)
    if not AffectationVille.objects.filter(
        username_id=user.id, ville_id=instance.entrepot.ville_id
    ).exists():
        return JsonResponse({'error': 'Entrepôt hors de vos affectations'}, status=403)
    instance.qrcode = str(uuid.uuid4())
    instance.user = str(user.id)
    instance.etat = "En attente requisition"
    instance.save()
    cache.set('shydro:pending:version', uuid.uuid4().hex, None)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'status': 'success', 'message': 'Cargaison enregistrée.'})
    return redirect('regularisation')


@login_required(login_url='login')
@require_POST
def regularisationImportateur(request):
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)
    form = ImportateurRegularisationForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
    Importateur.objects.create(**form.cleaned_data)
    cache.set('reg:refs:version', uuid.uuid4().hex, None)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'status': 'success', 'message': 'Importateur enregistré.'})
    return redirect('regularisation')


@login_required(login_url='login')
@require_POST
def regularisationEntrepot(request):
    user = request.user
    if user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé'}, status=403)
    form = EntrepotRegularisationForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
    city = form.cleaned_data['ville']
    if not AffectationVille.objects.filter(username_id=user.id, ville_id=city.pk).exists():
        return JsonResponse({'error': 'Ville hors de vos affectations'}, status=403)
    Entrepot.objects.create(
        ville=city,
        nomentrepot=form.cleaned_data['nomentrepot'],
        adresseentrepot=form.cleaned_data['adresseentrepot'],
    )
    cache.set('reg:refs:version', uuid.uuid4().hex, None)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'status': 'success', 'message': 'Entrepôt enregistré.'})
    return redirect('regularisation')



@login_required(login_url='login')
@require_POST
def changementImportateur(request):
    # Only accept AJAX calls (your frontend uses $.ajax)
    if request.headers.get('x-requested-with') != 'XMLHttpRequest':
        return redirect('regularisation')

    pk = (request.POST.get('pk') or '').strip()
    nouvel_importateur = (request.POST.get('importateur_id') or '').strip()
    remarks = (request.POST.get('remarks') or '').strip()  # optional, stored only if you have a field

    if not pk:
        return JsonResponse({'status': 'error', 'message': 'Aucune cargaison sélectionnée.'}, status=400)

    if not nouvel_importateur:
        return JsonResponse({'status': 'error', 'message': 'Veuillez sélectionner un fournisseur.'}, status=400)

    try:
        cargaison = Cargaison.objects.get(idcargaison=pk)
    except Cargaison.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Cargaison introuvable.'}, status=404)

    try:
        imp = Importateur.objects.get(idimportateur=nouvel_importateur)
    except Importateur.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Fournisseur introuvable.'}, status=404)

    # update
    cargaison.importateur = imp

    # If you actually have a "remarks" field in Cargaison, you can save it:
    # if hasattr(cargaison, 'remarks'):
    #     cargaison.remarks = remarks

    cargaison.save(update_fields=['importateur', 'nom_importateur'])

    return JsonResponse({
        'status': 'success',
        'message': 'Fournisseur (importateur) mis à jour avec succès.'
    })



@login_required(login_url='login')
def regularisationRecherche(request):
    user = request.user
    role = user.role_id
    u = user.id
    template = 'regularisation.html'
    form = ChangementDestination()
    form1 = Transbordement()
    form2 = ChangementNatureProduit()
    form3 = ImportateurRegularisationForm()
    form4 = EntrepotRegularisationForm()
    form5 = RegularisationNouvelleEntree()
    form6 = ChangementImportateur()
    if request.method == 'GET':
        search_value = request.GET.get('search_query', '')
        # search_value = request.GET['search_query']
        if search_value:
            qs = Cargaison.objects.filter(
                entrepot__ville__affectationville__username_id=u).filter(
                Q(etat='En attente requisition') | Q(etat="En attente d'echantillonage") | Q(
                    etat="Conforme aux exigences"),
                Q(frontiere__nomville__icontains=search_value) |
                Q(importateur__nomimportateur__icontains=search_value) |
                Q(entrepot__nomentrepot__icontains=search_value) |
                Q(produit__nomproduit__icontains=search_value) |
                Q(immatriculation__icontains=search_value) |
                Q(declaration__icontains=search_value) |
                Q(numreq__icontains=search_value)
            ).order_by('-dateheurecargaison')

            table = Regularisation(qs)
            RequestConfig(request, paginate={"paginator_class": LazyPaginator, "per_page": 15}).configure(table)
            context = {
                'table': table,
                'form': form,
                'form1': form1,
                'form2': form2,
                'form3': form3,
                'form4': form4,
                'form5': form5,
                'form6': form6,
            }
            return render(request, template, context)
        else:
            return redirect('regularisation')
    else:
        return redirect('regularisation')


@login_required(login_url='login')
def rechercheRapportActivite(request):
    user = request.user.id
    search = request.GET.get('search', None)
    print("SEARCH")
    print(search)
    template = 'rapportActiviteFirst.html'
    form = Filters(user=user)
    #
    qs = Cargaison.objects.annotate(
        volConst=Sum('inspection__compartiment__gov'),
        gsvT=Sum('inspection__compartiment__gsv'),
        mtaTotal=Sum('inspection__compartiment__mta'),
        mtvTotal=Sum('inspection__compartiment__mtv'),
    ).values('idcargaison', 'mtvTotal',
             'numdos', 'declaration', 'frontiere__nomville', 'inspection__dens', 'inspection__temp', 'mtaTotal',
             'entrepot__nomentrepot', 'inspection__dateinspection', 'importateur__nomimportateur', 'immatriculation',
             'produit__nomproduit', 'dateheurecargaison',
             'requisitiondackdate', 'entrepot_echantillon__dateechantillonage',
             'entrepot_echantillon__laboreception__datereceptionlabo', 'impressionresultat__printDate',
             'inspection__dateinspection', 'volume', 'volConst', 'gsvT'
             ).order_by('-dateheurecargaison')

    filter = qs.filter(
        Q(immatriculation__icontains=search) |
        Q(declaration__icontains=search) |
        Q(numdos__icontains=search)
    )

    # qs = list(qs)
    table = RapportActivite(filter)
    RequestConfig(request, paginate={"per_page": 7}).configure(table)
    context = {
        'table': table,
        'form': form
    }
    return render(request, template, context)


def _activity_report_row_id(request):
    content_length = str(request.META.get('CONTENT_LENGTH', ''))
    if content_length.isdecimal() and int(content_length) > 4096:
        raise ValueError('Requête trop volumineuse.')
    if len(request.body) > 4096:
        raise ValueError('Requête trop volumineuse.')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise ValueError('Requête invalide.')
    if not isinstance(payload, dict):
        raise ValueError('Requête invalide.')
    row_id = payload.get('rowId')
    if isinstance(row_id, bool) or not isinstance(row_id, (str, int)):
        raise ValueError('Identifiant de cargaison invalide.')
    row_id = str(row_id)
    if (
        len(row_id) > 10 or not row_id.isascii() or not row_id.isdecimal()
        or not 0 < int(row_id) <= 2147483647
    ):
        raise ValueError('Identifiant de cargaison invalide.')
    return int(row_id)


@login_required(login_url='login')
@require_POST
def reInspecter(request):
    if request.user.role_id not in (1, 7, 11):
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    try:
        row_id = _activity_report_row_id(request)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    allowed = rapport_activite.allowed_entrepots_for(request.user.id)
    with transaction.atomic():
        cargo = Cargaison.objects.select_for_update().filter(
            pk=row_id, entrepot_id__in=allowed,
        ).first()
        if cargo is None:
            return JsonResponse({'error': 'Cargaison introuvable.'}, status=404)
        inspection = Inspection.objects.filter(idcargaison_id=row_id).first()
        if inspection is None:
            return JsonResponse({'error': 'Aucune inspection à reprendre.'}, status=409)
        Compartiment.objects.filter(idinspection_id=inspection.pk).delete()
        Cargaison.objects.filter(pk=row_id).update(
            etatInspection=True, gov_total=0, gsv_total=0, mta_total=0, mtv_total=0,
        )
        UserActivityLog.objects.create(
            user=request.user, action='Shydro Reinspection', object_id=str(row_id),
            description='Compartiments supprimés pour une nouvelle inspection.',
        )
    return JsonResponse({'status': 'success'})


def _activity_pdf_response(pdf_content, row_id, accept_header):
    if not pdf_content:
        return JsonResponse({'status': 'error', 'message': 'Erreur de génération PDF.'}, status=500)
    if 'application/pdf' in accept_header:
        return HttpResponse(pdf_content, content_type='application/pdf', headers={
            'Content-Disposition': f'inline; filename="rapport_{row_id}.pdf"',
        })
    return JsonResponse({
        'status': 'success', 'pdf_base64': base64.b64encode(pdf_content).decode('ascii'),
    })


@login_required(login_url='login')
@never_cache
@require_POST
def impressionRappEch(request):
    if request.user.role_id not in (1, 7, 11, 13):
        return JsonResponse({'status': 'error', 'message': 'Accès refusé.'}, status=403)
    try:
        row_id = _activity_report_row_id(request)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    allowed = rapport_activite.allowed_entrepots_for(request.user.id)
    c = Cargaison.objects.select_related('entrepot', 'importateur', 'produit', 'voie').filter(
        pk=row_id, entrepot_id__in=allowed,
    ).first()
    if c is None:
        return JsonResponse({'status': 'error', 'message': 'Cargaison introuvable.'}, status=404)
    e = Entrepot_echantillon.objects.filter(idcargaison_id=row_id).first()
    if e is None:
        return JsonResponse({'status': 'error', 'message': 'Rapport d’échantillonnage indisponible.'}, status=404)
    data = {
        'dateechantillonage': e.dateechantillonage,
        'dateech': e.dateechantillonage,
        'entrepot': c.entrepot,
        'numdos': c.numdos,
        'methodeutilisee': e.methodeutilisee,
        'importateur': c.importateur,
        'adresseimportateur': c.importateur.adresseimportateur,
        'produit': c.produit,
        'volume': c.volume,
        'provenance': getattr(c.provenance, 'name', ''),
        'voie': c.voie.nomvoie,
        'immatriculation': c.immatriculation,
        'matricule': e.matricule,
        'qtelabo': e.qte,
        'numrappechauto': e.numrappechauto,
    }
    try:
        pdf_content = render_to_pdf_content('rapportechantillonage.html', data)
    except Exception:
        logging.getLogger(__name__).exception('Sampling report generation failed for cargo %s', row_id)
        return JsonResponse({'status': 'error', 'message': 'Erreur de génération PDF.'}, status=500)
    return _activity_pdf_response(pdf_content, row_id, request.headers.get('Accept', ''))


@login_required(login_url='login')
@never_cache
@require_POST
def impressionRappInsp(request):
    if request.user.role_id not in (1, 7, 11, 13):
        return JsonResponse({'status': 'error', 'message': 'Accès refusé.'}, status=403)
    try:
        pk = _activity_report_row_id(request)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    allowed = rapport_activite.allowed_entrepots_for(request.user.id)
    cargaison = Cargaison.objects.select_related(
        'voie', 'frontiere', 'produit', 'importateur', 'entrepot__ville',
    ).filter(pk=pk, entrepot_id__in=allowed).first()
    if cargaison is None:
        return JsonResponse({'status': 'error', 'message': 'Cargaison introuvable.'}, status=404)
    inspection = Inspection.objects.filter(idcargaison_id=pk).first()
    if inspection is None:
        return JsonResponse({'status': 'error', 'message': 'Inspection indisponible.'}, status=404)
    if inspection.temp is None or inspection.dens is None:
        return JsonResponse({'status': 'error', 'message': 'Mesures d’inspection incomplètes.'}, status=409)
    ville = cargaison.entrepot.ville_id
    province = (cargaison.entrepot.ville.province or '').upper()
    template = 'rapport.html'
    try:
        voie_entree = cargaison.voie.nomvoie

        if cargaison.numCertInspection is None:
            # Serialize numbering per city. The previous MAX + save could give
            # two concurrent reports the same certificate number.
            with transaction.atomic():
                Ville.objects.select_for_update().get(pk=ville)
                current = Cargaison.objects.select_for_update().get(pk=pk)
                if current.numCertInspection is None:
                    year = timezone.localdate().year
                    start = timezone.make_aware(datetime.datetime(year, 1, 1))
                    end = timezone.make_aware(datetime.datetime(year + 1, 1, 1))
                    last = Cargaison.objects.filter(
                        entrepot__ville_id=ville,
                        dateheurecargaison__gte=start,
                        dateheurecargaison__lt=end,
                    ).aggregate(last=Max('numCertInspection'))['last'] or 0
                    current.numCertInspection = last + 1
                    Cargaison.objects.filter(pk=pk).update(numCertInspection=current.numCertInspection)
                numCertInspection = current.numCertInspection
            cargaison.numCertInspection = numCertInspection
        else:
            numCertInspection = cargaison.numCertInspection

        if inspection.meterbefore is None:
            inspection.meterbefore = 0
        if inspection.meterafter is None:
            inspection.meterafter = 0
        seal = list(InspectionSeal.objects.select_related('sealstate').filter(idcargaison_id=pk))

        compartiment = list(Compartiment.objects.filter(idinspection_id=inspection.pk))
        govTotal = f"{sum(item.gov or 0 for item in compartiment):.3f}"
        gsvTotal = f"{sum(item.gsv or 0 for item in compartiment):.3f}"
        mtaTotal = f"{sum(item.mta or 0 for item in compartiment):.3f}"
        mtvTotal = f"{sum(item.mtv or 0 for item in compartiment):.3f}"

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
        prLtTanker = round((govLtTanker * 100) / govLt, 3) if govLt else 0
        if gsvLt == 0:
            gsvLt = 1
        prGsvLtTanker = round((gsvLtTanker * 100) / float(gsvLt), 3)
        if mtaLt == 0:
            mtaLt = 1
        prMtaLtTanker = round((mtaLtTanker / (float(mtaLt)) * 100), 3)
        if mtvLt == 0:
            mtvLt = 1
        prMtvLtTanker = round((mtvLtTanker / (float(mtvLt)) * 100), 3)

        govTankerMeter = float(govTotal) - float(govMeter)  # Difference Tanker/Meter
        gsvTankerMeter = float(gsvTotal) - float(gsvMeter)  # Difference GSV Tanker/Meter
        mtaTankerMeter = round((float(mtaTotal) - mtaMeter), 3)  # Difference MTA Tanker/Meter
        prTankerMeter = round((govTankerMeter * 100) / float(govTotal), 3) if float(govTotal) else 0

        govLtMeter = govLt - govMeter  # Diff LT/Meter
        gsvLtMeter = round((float(gsvLt) - gsvMeter), 3)  # Diff GSV LT/Meter
        mtaLtMeter = float(mtaLt) - mtaMeter  # Diff mta LT/Meter
        if govLt == 0:
            govLt = 1
        prLtMeter = round((govLtMeter * 100) / govLt, 3)
        if gsvLt == 0:
            gsvLt = 1
        prGsvLtMeter = round((gsvLtMeter * 100) / float(gsvLt), 3)
        if mtaLt == 0:
            mtaLt = 1
        prMtaLtMeter = round((mtaLtMeter * 100) / float(mtaLt), 3)

        # Certified Quantity
        govMax = gsvMax = mtaMax = 0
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

        # Read the laboratory result once, if present.
        labo_data = Resultat.objects.filter(idcargaison_id=pk).first()
        if labo_data is not None:
            color = labo_data.couleurastm
            aspect = labo_data.aspect
            odor = labo_data.odeur
        else:
            color = '-'
            aspect = '-'
            odor = '-'

        data = {
            'voie': voie_entree,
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
            # 'flast': flast,
            # 'slast': slast,
            # 'tlast': tlast,
            'color': color,
            'aspect': aspect,
            'odor': odor,
            'compartiment': compartiment,

        }
        # Render PDF Files
        pdf_content = render_to_pdf_content(template, data)
        return _activity_pdf_response(pdf_content, pk, request.headers.get('Accept', ''))
    except Exception:
        logging.getLogger(__name__).exception('Inspection report generation failed for cargo %s', pk)
        return JsonResponse({'status': 'error', 'message': 'Erreur de génération PDF.'}, status=500)


def tasks(request):
    qs = Cargaison.objects.annotate(
        volConst=Sum('inspection__compartiment__gov'),
        gsvT=Sum('inspection__compartiment__gsv'),
        mtaTotal=Sum('inspection__compartiment__mta'),
        mtvTotal=Sum('inspection__compartiment__mtv'),
    ).values('inspection__compartiment__vcf',
             'idcargaison', 'numdos', 'declaration', 'frontiere__nomville', 'inspection__idinspection',
             'entrepot__ville__nomville',
             'inspection__dateinspection', 'importateur__nomimportateur', 'entrepot__nomentrepot', 'immatriculation',
             'produit__nomproduit', 'dateheurecargaison__date', 'requisitiondackdate__date',
             'entrepot_echantillon__dateechantillonage__date', 'inspection__dens', 'inspection__temp',
             'entrepot_echantillon__laboreception__datereceptionlabo__date', 'mtaTotal', 'mtvTotal',
             'impressionresultat__printDate', 'inspection__dateinspection', 'volume', 'volConst', 'gsvT'
             ).order_by('-inspection__dateinspection')

    # Convert QuerySet to list of dictionaries
    data = list(qs)

    df = pd.DataFrame(list(qs))

    # Rename the columns
    df = df.rename(columns={
        'idcargaison': 'ID CARGAISON',
        'inspection__idinspection': 'ID INSPECTION',
        'numdos': 'NUM.DOSSIER',
        'declaration': 'DECLARATION (T1E OU TR8)',
        'frontiere__nomville': 'FRONTIERE',
        'entrepot__ville__nomville': 'ENTREPOT',
        'frontiere__nomville': 'FRONTIERE',
        'importateur__nomimportateur': 'IMPORTATEUR',
        'entrepot__nomentrepot': 'ENTREPOT',
        'immatriculation': 'IMMATRICULATION',
        'produit__nomproduit': 'PRODUIT',
        'dateheurecargaison__date': 'DATE ENTREE',
        'requisitiondackdate__date': 'DATE REQUISITION',
        'entrepot_echantillon__dateechantillonage__date': 'DATE ECHANTILLONNAGE',
        'entrepot_echantillon__laboreception__datereceptionlabo__date': 'DATE RECEPTION LABO',
        'inspection__dateinspection': 'DATE INSPECTION',
        'inspection__dens': 'DENSITE',
        'inspection__temp': 'TEMPERATURE',
        'volume': 'VOL DECLARE',
        'volConst': 'VOL JAUGE',
        'volConst': 'VOL JAUGE',
        'inspection__compartiment__vcf': 'VCF',
        'gsvT': 'GSV',
        'mtaTotal': 'MTA',
        'mtvTotal': 'MTV',
    })

    # Create a BytesIO object to store the Excel file
    excel_file = pd.ExcelWriter('data.xlsx', engine='xlsxwriter')
    df.to_excel(excel_file, index=False)
    excel_file.save()

    # Open the file for reading
    with open('data.xlsx', 'rb') as file:
        response = HttpResponse(file.read(), content_type='application/vnd.ms-excel')
        response['Content-Disposition'] = 'attachment; filename=data.xlsx'
        return response

    # df = pd.DataFrame(qs)
    # df = df.to_json()
    #
    # # Trigger the Celery task
    # task = export_to_excel.delay(data)
    #
    # # Context
    # context = {'task_id':task.id}
    #
    # # Redirect the user to a page indicating that the export is in progress
    # return JsonResponse(context, status=200)


@csrf_exempt
def get_status(request, task_id):
    task_result = AsyncResult(task_id)
    result = {
        "task_id": task_id,
        "task_status": task_result.status,
        "task_result": task_result.result
    }
    return JsonResponse(result, status=200)


@login_required(login_url='login')
def gestionGo(request):
    # # template = 'display_progress.html'
    template = 'gestionGo.html'
    user = request.user
    id = user.id
    role = user.role_id

    if role == 7 or role == 1:
        e = Cargaison.objects.filter(etat="En attente d'echantillonage",
                                     entrepot__ville__affectationville__username_id=id).count()
        d = ImpressionResultat.objects.filter(isConforme=1, idcargaison__etat="Conforme aux exigences",
                                              idcargaison__entrepot__ville__affectationville__username_id=id).count()
        l = Cargaison.objects.filter(etat="Analyse Labo en cours",
                                     entrepot__ville__affectationville__username_id=id).count()
        n = ImpressionResultat.objects.filter(idcargaison__entrepot__ville__affectationville__username_id=id,
                                              isConforme=0, control=1).count()
        p = Entrepot_echantillon.objects.filter(
            idcargaison__etat='Echantillonner',
            idcargaison__entrepot__ville__affectationville__username_id=id
        ).count()

        c = Cargaison.objects.filter(
            entrepot__ville__affectationville__username_id=id
        ).count()

        context = {
            'e': e,
            'd': d,
            'l': l,
            'n': n,
            'p': p,
            'c': c,

        }
        return render(request, template, context)
    else:
        return redirect('logout')


@login_required(login_url='login')
def gestionGoResponse(request):
    user = request.user
    id = user.id
    qs = Cargaison.objects.filter(
        etat="En attente requisition",
        entrepot__ville__affectationville__username_id=id
    ).select_related(
        'dateheurecargaison',
        'importateur',
        'entrepot',
        'produit'
    ).values(
        'idcargaison',
        'dateheurecargaison__date',
        'importateur__nomimportateur',
        'entrepot__nomentrepot',
        'produit__nomproduit',
        'volume',
        'immatriculation',
        'declaration',
        'numreq'
    ).order_by('-dateheurecargaison', 'frontiere__nomville')

    # Get the search value from the request's GET parameters
    search_value = request.GET.get('search[value]', '')

    # Apply search filter to the QuerySet
    if search_value:
        qs = qs.filter(
            Q(dateheurecargaison__date__icontains=search_value) |
            Q(importateur__nomimportateur__icontains=search_value) |
            Q(entrepot__nomentrepot__icontains=search_value) |
            Q(produit__nomproduit__icontains=search_value) |
            Q(volume__icontains=search_value) |
            Q(immatriculation__icontains=search_value) |
            Q(declaration__icontains=search_value) |
            Q(numreq__icontains=search_value)
        )

    # Number of items to show per page
    items_per_page = 8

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
        sheet.append(header_row)

        # Write data rows to the Excel file
        for row in data:
            sheet.append([
                row['dateheurecargaison__date'],
                row['importateur__nomimportateur'],
                row['entrepot__nomentrepot'],
                row['produit__nomproduit'],
                row['volume'],
                row['immatriculation'],
                row['declaration'],
                row['numreq'],
            ])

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


def _hydro_year_bounds(year):
    return (timezone.make_aware(datetime.datetime(year, 1, 1)),
            timezone.make_aware(datetime.datetime(year + 1, 1, 1)))


@login_required(login_url='login')
def tableaudeBordHydro(request):
    user_id = request.user.id
    current_year = get_current_year()
    city_ids = list(AffectationVille.objects.filter(username_id=user_id)
                    .order_by('ville_id').values_list('ville_id', flat=True).distinct())
    city_signature = hashlib.sha256(json.dumps(city_ids).encode('utf-8')).hexdigest()

    # Metrics depend on the assigned cities, so users with the same scope share them.
    cache_key = f"hydro_dashboard_metrics_{city_signature}_{current_year}"
    context = cache.get(cache_key)

    if context is None:
        # Use a more efficient filtering approach
        base = Cargaison.objects.filter(entrepot__ville_id__in=city_ids)

        # Use helper for date range if available, otherwise fallback to year filter
        year_start, year_end = _hydro_year_bounds(current_year)
        year_qs = base.filter(dateheurecargaison__gte=year_start,
                              dateheurecargaison__lt=year_end)

        # --- NEW: Comparative Data (Previous Year YTD) ---
        last_year = current_year - 1
        today = timezone.localdate(timezone.now())

        # YTD calculation (same month and day last year)
        # Note: If today is Feb 29 on leap year, use Feb 28 last year
        try:
            ly_ytd_end = timezone.make_aware(datetime.datetime(last_year, today.month, today.day)) + datetime.timedelta(days=1)
        except ValueError:
            ly_ytd_end = timezone.make_aware(datetime.datetime(last_year, 2, 28)) + datetime.timedelta(days=1)

        ly_start = timezone.make_aware(datetime.datetime(last_year, 1, 1))
        # YTD last year (for accurate growth trend)
        ly_ytd_qs = base.filter(dateheurecargaison__gte=ly_start, dateheurecargaison__lt=ly_ytd_end)

        ly_ytd_agg = ly_ytd_qs.aggregate(
            totalVolume=Coalesce(Sum('volume'), Value(0.0)),
        )

        ly_ytd_volume = float(ly_ytd_agg['totalVolume'] or 0.0)

        # Annual totals and field delays share one scan of the current year's cargo.
        overdue_limit = timezone.now() - datetime.timedelta(days=14)
        summary_qs = year_qs.annotate(
            delay_entry_req=ExpressionWrapper(
                Cast(F('requisitiondackdate'), output_field=DateTimeField()) -
                Cast(F('dateheurecargaison'), output_field=DateTimeField()),
                output_field=DurationField(),
            ),
            delay_req_samp=ExpressionWrapper(
                Cast(F('date_echantillon'), output_field=DateTimeField()) -
                Cast(F('requisitiondackdate'), output_field=DateTimeField()),
                output_field=DurationField(),
            ),
            delay_samp_insp=ExpressionWrapper(
                Cast(F('date_inspection'), output_field=DateTimeField()) -
                Cast(F('date_echantillon'), output_field=DateTimeField()),
                output_field=DurationField(),
            ),
            delay_insp_dech=ExpressionWrapper(
                Cast(F('dateDechargement'), output_field=DateTimeField()) -
                Cast(F('date_inspection'), output_field=DateTimeField()),
                output_field=DurationField(),
            ),
            delay_full_cycle=ExpressionWrapper(
                Cast(F('dateDechargement'), output_field=DateTimeField()) -
                Cast(F('dateheurecargaison'), output_field=DateTimeField()),
                output_field=DurationField(),
            ),
        )
        agg = summary_qs.aggregate(
            e=Count('idcargaison', filter=Q(etat="En attente d'echantillonage")),
            l=Count('idcargaison', filter=Q(etat="Analyse Labo en cours")),
            p=Count('idcargaison', filter=Q(etat="Echantillonner")),
            i=Count('idcargaison', filter=Q(etatInspection=True)),
            c=Count('idcargaison'),

            gasoilVolume=Coalesce(Sum('volume', filter=Q(produit_id=2)), Value(0.0)),
            mogasVolume=Coalesce(Sum('volume', filter=Q(produit_id=1)), Value(0.0)),
            jetVolume=Coalesce(Sum('volume', filter=Q(produit_id=3)), Value(0.0)),
            petroleVolume=Coalesce(Sum('volume', filter=Q(produit_id=4)), Value(0.0)),
            totalVolume=Coalesce(Sum('volume'), Value(0.0)),
            c_req=Count('idcargaison', filter=Q(requisitiondackdate__isnull=False)),
            c_samp=Count('idcargaison', filter=Q(date_echantillon__isnull=False)),
            c_insp=Count('idcargaison', filter=Q(date_inspection__isnull=False)),
            c_dech=Count('idcargaison', filter=Q(dateDechargement__isnull=False)),
            c_overdue=Count('idcargaison', filter=Q(requisitiondackdate__isnull=True, dateheurecargaison__lt=overdue_limit)),
            avg_er=Avg('delay_entry_req'),
            avg_rs=Avg('delay_req_samp'),
            avg_si=Avg('delay_samp_insp'),
            avg_id=Avg('delay_insp_dech'),
            avg_fc=Avg('delay_full_cycle'),
        )

        total_v = float(agg['totalVolume'] or 0.0)

        # Volume Trend based on YTD (more accurate for leaders)
        volume_trend = round(((total_v - ly_ytd_volume) / ly_ytd_volume * 100), 1) if ly_ytd_volume > 0 else 0

        def pct(x):
            x = float(x or 0.0)
            return round((x/total_v)*100) if total_v else 0

        gasoil_v = float(agg['gasoilVolume'] or 0.0)
        mogas_v = float(agg['mogasVolume'] or 0.0)
        jet_v = float(agg['jetVolume'] or 0.0)
        petrole_v = float(agg['petroleVolume'] or 0.0)

        # --- SECTION 2: Laboratory Performance ---
        # Note: We use the year's work (received/printed in the selected year)
        # instead of filtering by Cargaison.dateheurecargaison which can be from previous year.
        lab_year_filter = Q(date_reception_labo__gte=year_start, date_reception_labo__lt=year_end)
        lab_print_filter = Q(impressionresultat__printDate__gte=year_start, impressionresultat__printDate__lt=year_end, impressionresultat__isPrinted=True)

        # Comparative filters (Previous Year YTD)
        ly_lab_year_filter = Q(date_reception_labo__gte=ly_start, date_reception_labo__lt=ly_ytd_end)
        ly_lab_print_filter = Q(impressionresultat__printDate__gte=ly_start, impressionresultat__printDate__lt=ly_ytd_end, impressionresultat__isPrinted=True)

        # We still want to scope by region if applicable
        # Re-using the base queryset which already has user-scoped region filter
        lab_base_qs = base

        lab_qs = lab_base_qs.filter(lab_year_filter | lab_print_filter | ly_lab_year_filter | ly_lab_print_filter).annotate(
            avg_reception_result=ExpressionWrapper(
                Cast(F('date_resultat'), output_field=DateTimeField()) -
                Cast(F('date_reception_labo'), output_field=DateTimeField()),
                output_field=DurationField()
            ),
            avg_result_printing=ExpressionWrapper(
                Cast(F('impressionresultat__printDate'), output_field=DateTimeField()) -
                Cast(F('date_resultat'), output_field=DateTimeField()),
                output_field=DurationField()
            ),
            avg_full_cycle=ExpressionWrapper(
                Cast(F('impressionresultat__printDate'), output_field=DateTimeField()) -
                Cast(F('date_reception_labo'), output_field=DateTimeField()),
                output_field=DurationField()
            ),
        ).aggregate(
            received=Count('idcargaison', filter=lab_year_filter),
            printed=Count('impressionresultat__idImpression', filter=lab_print_filter),
            avg_rr=Avg('avg_reception_result', filter=Q(date_resultat__isnull=False, date_reception_labo__isnull=False) & lab_year_filter),
            avg_rp=Avg('avg_result_printing', filter=lab_print_filter & Q(impressionresultat__printDate__isnull=False, date_resultat__isnull=False)),
            avg_fc=Avg('avg_full_cycle', filter=lab_print_filter & Q(impressionresultat__printDate__isnull=False, date_reception_labo__isnull=False)),

            # LY YTD Metrics
            ly_received=Count('idcargaison', filter=ly_lab_year_filter),
            ly_printed=Count('impressionresultat__idImpression', filter=ly_lab_print_filter),
            ly_avg_rr=Avg('avg_reception_result', filter=Q(date_resultat__isnull=False, date_reception_labo__isnull=False) & ly_lab_year_filter),
            ly_avg_rp=Avg('avg_result_printing', filter=ly_lab_print_filter & Q(impressionresultat__printDate__isnull=False, date_resultat__isnull=False)),
            ly_avg_fc=Avg('avg_full_cycle', filter=ly_lab_print_filter & Q(impressionresultat__printDate__isnull=False, date_reception_labo__isnull=False)),
        )

        def get_days(td):
            return round(td.total_seconds() / 86400, 1) if td else 0.0

        lab_rr = get_days(lab_qs['avg_rr'])
        lab_rp = get_days(lab_qs['avg_rp'])
        lab_fc = get_days(lab_qs['avg_fc'])

        ly_lab_rr = get_days(lab_qs['ly_avg_rr'])
        ly_lab_rp = get_days(lab_qs['ly_avg_rp'])
        ly_lab_fc = get_days(lab_qs['ly_avg_fc'])

        lab_bottleneck = "Analyse laboratoire" if lab_rr > lab_rp else "Impression certificat"
        lab_completion_rate = round((lab_qs['printed'] / lab_qs['received']) * 100, 1) if lab_qs['received'] else 0.0
        ly_lab_completion_rate = round((lab_qs['ly_printed'] / lab_qs['ly_received']) * 100, 1) if lab_qs['ly_received'] else 0.0

        # Calculate trends
        def get_trend(current, previous):
            if not previous or previous == 0:
                return 0
            return round(((current - previous) / previous) * 100, 1)

        lab_received_trend = get_trend(lab_qs['received'], lab_qs['ly_received'])
        lab_printed_trend = get_trend(lab_qs['printed'], lab_qs['ly_printed'])
        lab_rate_trend = round(lab_completion_rate - ly_lab_completion_rate, 1)

        # Trends for delays (negative is good)
        lab_rr_trend = get_trend(lab_rr, ly_lab_rr)
        lab_rp_trend = get_trend(lab_rp, ly_lab_rp)
        lab_fc_trend = get_trend(lab_fc, ly_lab_fc)

        # Prepare absolute values for template display
        lab_received_trend_abs = abs(lab_received_trend)
        lab_printed_trend_abs = abs(lab_printed_trend)
        lab_rate_trend_abs = abs(lab_rate_trend)
        lab_rr_trend_abs = abs(lab_rr_trend)
        lab_rp_trend_abs = abs(lab_rp_trend)
        lab_fc_trend_abs = abs(lab_fc_trend)

        # Field metrics are included in the annual aggregate above.
        field_qs = {**agg, 'total': agg['c']}

        f_total = field_qs['total']
        field_stats = {
            'total': f_total,
            'c_req': field_qs['c_req'],
            'c_samp': field_qs['c_samp'],
            'c_insp': field_qs['c_insp'],
            'c_dech': field_qs['c_dech'],
            'p_req': round((field_qs['c_req']/f_total)*100,1) if f_total else 0,
            'p_samp': round((field_qs['c_samp']/f_total)*100,1) if f_total else 0,
            'p_insp': round((field_qs['c_insp']/f_total)*100,1) if f_total else 0,
            'p_dech': round((field_qs['c_dech']/f_total)*100,1) if f_total else 0,
            'avg_er': get_days(field_qs['avg_er']),
            'avg_rs': get_days(field_qs['avg_rs']),
            'avg_si': get_days(field_qs['avg_si']),
            'avg_id': get_days(field_qs['avg_id']),
            'avg_fc': get_days(field_qs['avg_fc']),
            'overdue_count': field_qs['c_overdue'],
            'overdue_pct': round((field_qs['c_overdue']/f_total)*100,1) if f_total else 0,
        }

        # --- SECTION 4: Warehouse Breakdown ---
        entrepot_stats = year_qs.values('entrepot__nomentrepot').annotate(
            total=Count('idcargaison'),
            c_req=Count('idcargaison', filter=Q(requisitiondackdate__isnull=False)),
            c_samp=Count('idcargaison', filter=Q(date_echantillon__isnull=False)),
            c_insp=Count('idcargaison', filter=Q(date_inspection__isnull=False)),
            c_dech=Count('idcargaison', filter=Q(dateDechargement__isnull=False)),
            c_wait_dech=Count('idcargaison', filter=Q(dateDechargement__isnull=True, date_inspection__isnull=False)),
            c_overdue=Count('idcargaison', filter=Q(requisitiondackdate__isnull=True, dateheurecargaison__lt=overdue_limit)),
            avg_er=Avg(
                ExpressionWrapper(
                    Cast(F('requisitiondackdate'), output_field=DateTimeField()) -
                    Cast(F('dateheurecargaison'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(requisitiondackdate__isnull=False)
            ),
            avg_rs=Avg(
                ExpressionWrapper(
                    Cast(F('date_echantillon'), output_field=DateTimeField()) -
                    Cast(F('requisitiondackdate'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(date_echantillon__isnull=False, requisitiondackdate__isnull=False)
            ),
            avg_si=Avg(
                ExpressionWrapper(
                    Cast(F('date_inspection'), output_field=DateTimeField()) -
                    Cast(F('date_echantillon'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(date_inspection__isnull=False, date_echantillon__isnull=False)
            ),
            avg_sl=Avg(
                ExpressionWrapper(
                    Cast(F('date_reception_labo'), output_field=DateTimeField()) -
                    Cast(F('date_echantillon'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(date_reception_labo__isnull=False, date_echantillon__isnull=False)
            ),
            avg_lc=Avg(
                ExpressionWrapper(
                    Cast(F('impressionresultat__printDate'), output_field=DateTimeField()) -
                    Cast(F('date_reception_labo'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(impressionresultat__printDate__isnull=False, date_reception_labo__isnull=False)
            ),
            avg_id=Avg(
                ExpressionWrapper(
                    Cast(F('dateDechargement'), output_field=DateTimeField()) -
                    Cast(F('date_inspection'), output_field=DateTimeField()),
                    output_field=DurationField()
                ),
                filter=Q(dateDechargement__isnull=False, date_inspection__isnull=False)
            ),
            avg_fc=Avg(
                ExpressionWrapper(
                    Cast(F('dateDechargement'), output_field=DateTimeField()) -
                    Cast(F('dateheurecargaison'), output_field=DateTimeField()),
                    output_field=DurationField()
                )
            )
        ).order_by('-total')

        entrepot_data = []
        for item in entrepot_stats:
            total = item['total']
            # Determine bottleneck step
            delays = [
                ('Enreg. & Req.', item['avg_er']),
                ('Req. & Echant.', item['avg_rs']),
                ('Echant. & Insp.', item['avg_si']),
                ('Echant. & Rec. Labo', item['avg_sl']),
                ('Rec. Labo & Cert.', item['avg_lc']),
                ('Insp. & Decharg.', item['avg_id']),
            ]

            # Sort by delay descending, ignore None
            valid_delays = [(name, get_days(d)) for name, d in delays if d is not None]
            bottleneck = "Aucun"
            if valid_delays:
                # Get the name of the step with the maximum delay
                bottleneck = max(valid_delays, key=lambda x: x[1])[0]

            entrepot_data.append({
                'name': item['entrepot__nomentrepot'] or "Inconnu",
                'total': total,
                'p_dech': round((item['c_dech'] / total) * 100, 1) if total else 0,
                'avg_er': get_days(item['avg_er']),
                'avg_rs': get_days(item['avg_rs']),
                'avg_si': get_days(item['avg_si']),
                'avg_sl': get_days(item['avg_sl']),
                'avg_lc': get_days(item['avg_lc']),
                'avg_id': get_days(item['avg_id']),
                'avg_fc': get_days(item['avg_fc']),
                'wait_dech': item['c_wait_dech'],
                'overdue': item['c_overdue'],
                'bottleneck': bottleneck,
            })

        context = {
            'e': agg['e'], 'l': agg['l'], 'p': agg['p'], 'i': agg['i'], 'c': agg['c'],
            'gasoilVolume': f"{gasoil_v}",
            'mogasVolume':  f"{mogas_v}",
            'jetVolume':    f"{jet_v}",
            'petroleVolume':f"{petrole_v}",
            'totalVolume':  f"{total_v}",
            'gasoilPercentage':  pct(gasoil_v),
            'mogasPercentage':   pct(mogas_v),
            'jetPercentage':     pct(jet_v),
            'petrolePercentage': pct(petrole_v),
            'current_year': current_year,

            # Labo Performance
            'lab_received': lab_qs['received'],
            'lab_printed': lab_qs['printed'],
            'lab_rate': lab_completion_rate,
            'lab_rr': lab_rr,
            'lab_rp': lab_rp,
            'lab_fc': lab_fc,
            'lab_bottleneck': lab_bottleneck,
            'ly_lab_rr': ly_lab_rr,
            'ly_lab_rp': ly_lab_rp,
            'ly_lab_fc': ly_lab_fc,
            'lab_received_trend': lab_received_trend,
            'lab_received_trend_abs': lab_received_trend_abs,
            'lab_printed_trend': lab_printed_trend,
            'lab_printed_trend_abs': lab_printed_trend_abs,
            'lab_rate_trend': lab_rate_trend,
            'lab_rate_trend_abs': lab_rate_trend_abs,
            'lab_rr_trend': lab_rr_trend,
            'lab_rp_trend': lab_rp_trend,
            'lab_fc_trend': lab_fc_trend,
            'lab_rr_trend_abs': lab_rr_trend_abs,
            'lab_rp_trend_abs': lab_rp_trend_abs,
            'lab_fc_trend_abs': lab_fc_trend_abs,

            # Field Performance
            'field': field_stats,
            'entrepot_data': entrepot_data,
            'volume_trend': volume_trend,
            'last_year': last_year,
        }
        cache.set(cache_key, context, 300)

    return render(request, 'dashboardHydro.html', context)


@login_required(login_url='login')
@require_POST
def kpi_details_hydro(request):
    """
    POST-only endpoint returning paginated rows for KPI details on the Hydro dashboard.
    Request body (form or JSON):
      - kpi: one of [attente_echantillonnage, attente_reception_labo, attente_resultats, attente_inspection, total]
      - page: optional, 1-based page number (default 1)
    Response JSON:
      {
        rows: [ { dateheurecargaison, frontiere, importateur, entrepot, produit, volume } ],
        page: int,
        has_next: bool,
        has_prev: bool
      }
    """

    # Read data from POST supporting JSON or form-encoded
    if len(request.body) > 4096:
        return JsonResponse({'error': 'invalid_request'}, status=400)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}') if request.content_type == 'application/json' else request.POST
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'invalid_request'}, status=400)
    if not isinstance(payload, dict) and not hasattr(payload, 'get'):
        return JsonResponse({'error': 'invalid_request'}, status=400)

    kpi = payload.get('kpi', '')
    if not isinstance(kpi, str):
        return JsonResponse({'error': 'invalid_kpi'}, status=400)
    kpi = kpi.strip()
    try:
        page = int(payload.get('page') or 1)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'invalid_page'}, status=400)
    if not 1 <= page <= 1000:
        return JsonResponse({'error': 'invalid_page'}, status=400)

    user_id = request.user.id
    current_year = get_current_year()

    year_start, year_end = _hydro_year_bounds(current_year)
    city_ids = AffectationVille.objects.filter(username_id=user_id).values('ville_id')
    base = (
        Cargaison.objects
        .filter(entrepot__ville_id__in=city_ids,
                dateheurecargaison__gte=year_start, dateheurecargaison__lt=year_end)
        .order_by('-dateheurecargaison', '-idcargaison')
    )

    # Map KPI to filters (aligned with aggregates in tableaudeBordHydro)
    if kpi == 'attente_echantillonnage':
        qs = base.filter(etat="En attente d'echantillonage")
    elif kpi == 'attente_reception_labo':
        qs = base.filter(etat="Echantillonner")
    elif kpi == 'attente_resultats':
        qs = base.filter(etat="Analyse Labo en cours")
    elif kpi == 'attente_inspection':
        qs = base.filter(etatInspection=True)
    elif kpi == 'total':
        qs = base
    else:
        return JsonResponse({
            'rows': [], 'page': 1, 'has_next': False, 'has_prev': False,
            'error': 'invalid_kpi'
        }, status=400)

    rows_qs = qs.values(
        'dateheurecargaison', 'frontiere__nomville', 'importateur__nomimportateur',
        'entrepot__nomentrepot', 'produit__nomproduit', 'volume',
    )
    paginator = LazyPaginator(rows_qs, per_page=15)
    try:
        page_obj = paginator.page(page)
    except (EmptyPage, PageNotAnInteger):
        return JsonResponse({'error': 'invalid_page'}, status=400)

    rows = page_obj.object_list

    # Format for response
    formatted_rows = []
    for c in rows:
        formatted_rows.append({
            "dateheurecargaison": (c["dateheurecargaison"].isoformat() if c["dateheurecargaison"] else None),
            "frontiere": c["frontiere__nomville"] or "",
            "importateur": c["importateur__nomimportateur"] or "",
            "entrepot": c["entrepot__nomentrepot"] or "",
            "produit": c["produit__nomproduit"] or "",
            "volume": float(c["volume"]) if c["volume"] is not None else None,
        })

    return JsonResponse({
        'rows': formatted_rows,
        'page': page,
        'has_next': page_obj.has_next(),
        'has_prev': page_obj.has_previous(),
    })



@login_required(login_url='login')
@require_POST
def lastrecordShydro(request):
    user = request.user
    user_id = getattr(user, "id", None)
    if not user_id:
        # Not authenticated or no id — return empty dataset
        return JsonResponse({"data": []})

    qs = (
        Cargaison.objects
        .filter(
            etat="En attente requisition",
            entrepot__ville__affectationville__username_id=user_id,
        )
        .order_by("-dateheurecargaison")[:5]
        .annotate(vol_val=F('volume'))
        .values(
            "dateheurecargaison",
            "frontiere__nomville",
            "importateur__nomimportateur",
            "entrepot__nomentrepot",
            "produit__nomproduit",
            "vol_val"
        )
    )

    data = [
        {
            "dateheurecargaison": (
                c["dateheurecargaison"].isoformat() if c["dateheurecargaison"] else None
            ),
            "frontiere__nomville": c["frontiere__nomville"] or "",
            "importateur__nomimportateur": c["importateur__nomimportateur"] or "",
            "entrepot__nomentrepot": c["entrepot__nomentrepot"] or "",
            "produit__nomproduit": c["produit__nomproduit"] or "",
            "volume": float(c["vol_val"]) if c["vol_val"] is not None else None,
        }
        for c in qs
    ]

    return JsonResponse({"data": data})


@login_required(login_url='login')
@require_POST
def topImportersShydro(request):
    user_id = request.user.id
    current_year = get_current_year()
    city_ids = list(AffectationVille.objects.filter(username_id=user_id).order_by('ville_id')
                    .values_list('ville_id', flat=True).distinct())
    city_signature = hashlib.sha256(json.dumps(city_ids).encode('utf-8')).hexdigest()
    cache_key = f"hydro_top_importers_{user_id}_{city_signature}_{current_year}"
    data = cache.get(cache_key)

    if data is None:
        # Get the sum of volume for each importer for the current year
        year_start, year_end = _hydro_year_bounds(current_year)
        top_importers = Cargaison.objects.filter(
            entrepot__ville_id__in=city_ids,
            dateheurecargaison__gte=year_start, dateheurecargaison__lt=year_end,
        ).values('importateur__nomimportateur').annotate(
            total_volume=Round(Sum('volume'), 2)
        ).order_by('-total_volume')[:10]

        data = list(top_importers)
        cache.set(cache_key, data, 1800)  # Cache for 30 minutes

    return JsonResponse({'data': data})


@login_required(login_url='login')
@require_POST
def productCountShydro(request):
    user_id = request.user.id
    current_year = get_current_year()
    city_ids = list(AffectationVille.objects.filter(username_id=user_id).order_by('ville_id')
                    .values_list('ville_id', flat=True).distinct())
    city_signature = hashlib.sha256(json.dumps(city_ids).encode('utf-8')).hexdigest()
    cache_key = f"hydro_product_counts_{user_id}_{city_signature}_{current_year}"
    data = cache.get(cache_key)

    if data is None:
        year_start, year_end = _hydro_year_bounds(current_year)
        counts = Cargaison.objects.filter(
            entrepot__ville_id__in=city_ids,
            dateheurecargaison__gte=year_start, dateheurecargaison__lt=year_end,
        ).aggregate(
            gasoilCount=Count('idcargaison', filter=Q(produit_id=2)),
            mogasCount=Count('idcargaison', filter=Q(produit_id=1)),
            jetCount=Count('idcargaison', filter=Q(produit_id=3)),
            petroleCount=Count('idcargaison', filter=Q(produit_id=4)),
        )
        data = counts
        cache.set(cache_key, data, 1800)  # Cache for 30 minutes

    return JsonResponse({'data': data})


@login_required(login_url='login')
@require_POST
def startKpiExportHydro(request):
    """
    Start a Celery task that exports the full dataset for a given KPI to Excel.
    Optimized to handle JSON/Form-data consistently and ensure efficient task dispatch.
    """
    if len(request.body) > 4096:
        return JsonResponse({'error': 'invalid_request'}, status=400)
    try:
        if request.body:
            try:
                payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
            except (ValueError, UnicodeDecodeError):
                return JsonResponse({'error': 'invalid_request'}, status=400)
        else:
            payload = {}

        if not isinstance(payload, dict) and not hasattr(payload, 'get'):
            return JsonResponse({'error': 'invalid_request'}, status=400)
        kpi = payload.get('kpi') or ''
        if not isinstance(kpi, str):
            return JsonResponse({'error': 'invalid_kpi'}, status=400)
        kpi = kpi.strip()
        if not kpi:
            return JsonResponse({'error': 'KPI identifier is required'}, status=400)

        valid_kpis = {
            'attente_echantillonnage', 'attente_reception_labo', 
            'attente_resultats', 'attente_inspection', 'attente_dechargement', 'total'
        }
        if kpi not in valid_kpis:
            return JsonResponse({'error': f'Invalid KPI: {kpi}'}, status=400)

        # Dispatch Celery task
        from shydro.tasks import export_kpi_details_to_excel
        user_id = request.user.id
        year = get_current_year()
        
        # We don't need to pass the whole user object, just the ID
        res = export_kpi_details_to_excel.delay(user_id, kpi, year)
        cache.set(EXPORT_OWNER_KEY.format(res.id), user_id, 24 * 3600)
        UserActivityLog.objects.create(
            user=request.user, action='Shydro Export Task', object_id=res.id,
            description=f'Export du détail KPI {kpi} lancé.',
        )
        
        return JsonResponse({
            'status': 'success',
            'task_id': res.id
        })
    except Exception:
        logging.exception('Failed to start Hydro KPI export')
        return JsonResponse({'error': 'Failed to start export'}, status=500)


@login_required(login_url='login')
def afficherDossImport(request):
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method."}, status=400)

    try:
        data = json.loads(request.body)
        pk = data.get('rowId')
        if not pk:
             return JsonResponse({'error': "Missing rowId."}, status=400)

        cargaison = Cargaison.objects.only('files_path').get(idcargaison=pk)
        file_path = cargaison.files_path
        if not file_path:
            return JsonResponse({'error': "File path not found for this record."}, status=404)

        # Optimization: Fetch file content from DigitalOcean Space
        # Note: In a production environment with large files, we should ideally 
        # return a pre-signed temporary URL instead of downloading and base64-encoding.
        file_content = download_file_from_space(file_path)

        if file_content:
            # Safely encode the file content as Base64
            encoded_content = base64.b64encode(file_content).decode('utf-8')
            return JsonResponse({'file_content': encoded_content}, status=200)
        else:
            return JsonResponse({'error': "File not found or unable to download from storage."}, status=404)

    except Cargaison.DoesNotExist:
        return JsonResponse({'error': "Cargaison not found."}, status=404)
    except Exception as exc:
        return JsonResponse({'error': "Server error during file retrieval.", "detail": str(exc)}, status=500)


@login_required(login_url='login')
def dataSanitizing(request):
    template='data_sanitizing.html'
    context = {}
    return render( request, template, context)


@login_required(login_url='login')
@csrf_exempt
def data_duplicate(request):
    # template='data_sanitizing.html'
    if request.method == 'POST' and request.FILES.get('excel_file'):
        excel_file = request.FILES['excel_file']

        # Load Excel into pandas
        df = pd.read_excel(excel_file)
        df.columns = df.columns.str.strip()  # Clean column names

        try:
            entry_date_col = df.columns[1]   # Column 2
            decl_col = df.columns[3]         # Column 4
            immatriculation_col = df.columns[6]  # Column 7
            date_req_col = df.columns[8]     # Column 9
        except IndexError:
            return HttpResponse("The Excel file does not contain the required number of columns.", status=400)

        # Identify duplicates
        df['Duplicate'] = df.duplicated(
            subset=[entry_date_col, decl_col, immatriculation_col],
            keep=False
        )

        # Get only duplicates with missing DATE REQ.
        duplicates_missing_req = df[
            (df['Duplicate']) & (df[date_req_col].isna())
        ]

        # Remove from main dataframe
        cleaned_df = df.drop(duplicates_missing_req.index)

        # Save to Excel in memory
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            cleaned_df.drop(columns='Duplicate').to_excel(writer, index=False, sheet_name='Cleaned Data')
            duplicates_missing_req.drop(columns='Duplicate').to_excel(writer, index=False, sheet_name='Removed Duplicates')

        output.seek(0)
        response = HttpResponse(
            output.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename=cleaned_duplicates_report.xlsx'
        return response

    # context = {}
    # return render( request, template, context)


@login_required(login_url='login')
def data_merge(request):
    template='data_sanitizing.html'
    context = {}
    return render( request, template, context)


def _rapport_base_qs(request):
    """
    Build the base queryset with safe float aggregates and explicit subquery types.
    """

    # Aggregate Compartiment per Cargaison through Inspection (O2O):
    #   Compartiment.idinspection -> Inspection
    #   Inspection.idcargaison_id == Cargaison.idcargaison
    comp_agg = (
        Compartiment.objects
        .filter(idinspection__idcargaison_id=OuterRef('idcargaison'))
        .values('idinspection__idcargaison_id')  # group by cargaison
        .annotate(
            # Important: put output_field=FloatField on Coalesce to avoid MySQL issues
            total_gov=Coalesce(Sum('gov'), Value(0.0), output_field=FloatField()),
            total_gsv=Coalesce(Sum('gsv'), Value(0.0), output_field=FloatField()),
            total_mta=Coalesce(Sum('mta'), Value(0.0), output_field=FloatField()),
            total_mtv=Coalesce(Sum('mtv'), Value(0.0), output_field=FloatField()),
        )
    )

    qs = (
        Cargaison.objects
        .select_related('inspection')
        .prefetch_related(
            # reverse O2O + its O2O:
            'entrepot_echantillon',
            'entrepot_echantillon__laboreception',
        )
        .annotate(
            # pull subquery aggregates (force FloatField result)
            volConst = Subquery(comp_agg.values('total_gov')[:1], output_field=FloatField()),
            gsvT     = Subquery(comp_agg.values('total_gsv')[:1], output_field=FloatField()),
            mtaTotal = Subquery(comp_agg.values('total_mta')[:1], output_field=FloatField()),
            mtvTotal = Subquery(comp_agg.values('total_mtv')[:1], output_field=FloatField()),

            # dates along O2O chains
            echantillon_date = Max('entrepot_echantillon__dateechantillonage'),
            labo_recep_date  = Max('entrepot_echantillon__laboreception__datereceptionlabo'),
            print_date       = Max('impressionresultat__printDate'),
        )
        .order_by('-dateheurecargaison')
    )

    # Optional per-user filter (leave wrapped in try in case that relation doesn't exist in your DB)
    user_id = request.user.id if request.user.is_authenticated else None
    if user_id:
        try:
            qs = qs.filter(entrepot__ville__affectationville__username_id=user_id)
        except Exception:
            # If no AffectationVille relation is present, just skip filtering
            pass

    # Optional search (?search=…)
    search = (request.GET.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(immatriculation__icontains=search) |
            Q(numdos__icontains=search) |
            Q(declaration__icontains=search)
        )

    return qs


@login_required
def rapportActiviteData(request):
    """
    JSON endpoint for the JS table.
    Accepts: page, page_size, search (handled in _rapport_base_qs)
    """
    page = int(request.GET.get('page', 1) or 1)
    page_size = int(request.GET.get('page_size', 15) or 15)

    # Only pick the fields your table needs
    qs = _rapport_base_qs(request).values(
        'idcargaison',
        'numdos',
        'declaration',
        'nom_frontiere',
        'inspection__dens',
        'inspection__temp',
        'mtaTotal',
        'mtvTotal',
        'nom_entrepot',
        'inspection__dateinspection',
        'nom_importateur',
        'immatriculation',
        'nom_produit',
        'dateheurecargaison',
        'requisitiondackdate',
        'echantillon_date',
        'labo_recep_date',
        'print_date',
        'volume',
        'volConst',
        'gsvT',
    )

    paginator = Paginator(qs, page_size)
    page_obj = paginator.get_page(page)

    # DjangoJSONEncoder handles date/datetime → string for JsonResponse
    return JsonResponse({
        "results": list(page_obj.object_list),
        "page": page_obj.number,
        "num_pages": paginator.num_pages,
        "has_next": page_obj.has_next(),
        "has_previous": page_obj.has_previous(),
        "next_page_number": page_obj.next_page_number() if page_obj.has_next() else None,
        "previous_page_number": page_obj.previous_page_number() if page_obj.has_previous() else None,
    })
