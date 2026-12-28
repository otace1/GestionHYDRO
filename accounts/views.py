import base64
import csv
import datetime
import io
import json
import secrets
import string

from django.contrib.auth import (
    authenticate,
    login,
    logout,
)
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db.models import Q, Exists, OuterRef, Subquery
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden
from django.http import StreamingHttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache
from celery.result import AsyncResult
from .tasks import purge_old_logs
from jsignature.utils import draw_signature
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from django.utils.http import url_has_allowed_host_and_scheme
from accounts.models import (
    Roles, MyUser, AffectationEntrepot, AffectationVille, SignaturesModel,
    ListeLaboratoire, AffectationLaboratoire, UserActivityLog, AuditLog
)
from enreg.models import Ville, Entrepot
from django.utils import timezone
from django.core.cache import cache
from rest_framework_simplejwt.tokens import RefreshToken
from .services import log_action
from .signature_service import (
    SignatureError,
    get_user_signature,
    normalize_canvas_data_url,
    normalize_uploaded_png,
    save_user_signature,
)
from .forms import (
    UserLoginForm, UserEdit, UserRegisterForm, Affectation_Entrepot,
    Affectation_Ville, SignatureForm, Affectation_Role, Affectation_Labo
)
from .tables import ListeUtilisateurs, DetailsAffectation, DetailsVille, SignatureTable


# Fonction pour authemntifier les utilisateurs
@ensure_csrf_cookie
@csrf_protect
def login_user(request):
    template = 'accounts/login.html'
    next = request.GET.get('next')
    form = UserLoginForm(request.POST or None)
    username = password = ''

    if request.POST:
        username = request.POST['username']
        password = request.POST['password']
        user = authenticate(username=username, password=password)
        if user is not None:
            if user.is_active:
                login(request, user)
                re = request.user
                role = re.role_id

                if next and url_has_allowed_host_and_scheme(url=next, allowed_hosts={request.get_host()}):
                    return redirect(next)

                # Roles frontière
                if role == 2:
                    return redirect('cargaison')
                else:
                    # Rôle administration
                    if role == 1 or role == 8:
                        return redirect('dashboard')
                    else:
                        # rôle HYDROCARBURES
                        if role == 7:
                            return redirect('tableaudeBordHydro')
                        else:
                            # rôle Encodeur entrepot
                            if role == 3:
                                return redirect('entrepot')
                            else:
                                # rôle reception au labo
                                if role == 4:
                                    return redirect('labo')
                                else:
                                    # rôle encodage labo
                                    if role == 5:
                                        return redirect('analyse')
                                    else:
                                        # rôle validation chef de service labo
                                        if role == 6:
                                            return redirect('validation1')
                                        else:
                                            # rôle validation chef de division labo
                                            if role == 10:
                                                return redirect('validation2')
                                            else:
                                                # rôle particulier Sans Labo
                                                if role == 9:
                                                    return redirect('entrepot')
                                                else:
                                                    if role == 11:
                                                        return redirect('codification')
                                                    else:
                                                        if role == 13:
                                                            return redirect('rapportActivite')

    # print('TEST LOGOUT')
    context = {
        'form': form
    }
    return render(request, template, context)


@login_required(login_url='login')
# Fontion pour logout les utilisateurs
def logout_user(request):
    reason = request.GET.get('reason')
    next_url = request.GET.get('next')
    logout(request)

    response_url = '/'
    params = []
    if reason:
        params.append(f'reason={reason}')
    if next_url:
        params.append(f'next={next_url}')

    if params:
        response_url += '?' + '&'.join(params)

    return redirect(response_url)


@login_required(login_url='login')
@require_POST
def toggle_user_status(request):
    if request.user.role_id != 1:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)
    
    user_id = request.POST.get('user_id', '')
    status_value = request.POST.get('status')
    if not _valid_account_id(user_id) or status_value not in ('true', 'false'):
        return JsonResponse({'status': 'error', 'message': 'Requête invalide.'}, status=400)
    if int(user_id) == request.user.pk and status_value == 'false':
        return JsonResponse({'status': 'error', 'message': 'Vous ne pouvez pas désactiver votre propre compte.'}, status=400)
    user_to_toggle = get_object_or_404(MyUser, pk=user_id)
    status = status_value == 'true'
    if user_to_toggle.is_active != status:
        user_to_toggle.is_active = status
        user_to_toggle.save(update_fields=['is_active'])
        action = "Activated" if status else "Deactivated"
        UserActivityLog.objects.create(
            user=request.user,
            action=f"USER_{action.upper()}",
            description=f"User {user_to_toggle.username} (ID: {user_id}) has been {action.lower()} by administrator."
        )
        
    return JsonResponse({'status': 'success', 'message': 'Statut mis à jour.'})


@login_required(login_url='login')
# fonctions pour afficher la liste des utilisateurs
def listeutilisateurs(request):
    if request.user.role_id != 1:
        return HttpResponseForbidden('Accès refusé.')
    return render(request, 'accounts/userslist.html', {
        'roles': Roles.objects.all().order_by('role'),
    })


def _users_list_int(value, default, minimum, maximum):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return default if parsed < minimum else min(parsed, maximum)


def _valid_account_id(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 18


def _excel_text(value):
    value = ILLEGAL_CHARACTERS_RE.sub('', str(value or ''))
    # Spreadsheet clients treat these prefixes as formulas, even in exported text.
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value



@login_required(login_url='login')
@require_POST
def listeutilisateursResponse(request):
    user = request.user
    if user.role_id != 1:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    # Base QuerySet
    base_qs = MyUser.objects.all()
    records_total = base_qs.count()

    # Get DataTables parameters
    draw = _users_list_int(request.POST.get('draw'), 1, 0, 2_147_483_647)
    start = _users_list_int(request.POST.get('start'), 0, 0, 1_000_000)
    length = _users_list_int(request.POST.get('length'), 20, 1, 100)

    # Filters
    search_value = request.POST.get('search[value]', '').strip()[:100]
    role_id = request.POST.get('role')
    status = request.POST.get('status')
    lab_only = request.POST.get('lab_only') == 'true'

    qs = base_qs

    laboratory_assignments = AffectationLaboratoire.objects.filter(userId_id=OuterRef('pk'))
    if lab_only:
        qs = qs.filter(Exists(laboratory_assignments))

    if status == 'active':
        qs = qs.filter(is_active=True)
    elif status == 'inactive':
        qs = qs.filter(is_active=False)

    if role_id:
        if not _valid_account_id(role_id):
            return JsonResponse({'error': 'Rôle invalide.'}, status=400)
        qs = qs.filter(role_id=int(role_id))

    if search_value:
        qs = qs.filter(
            Q(first_name__icontains=search_value) |
            Q(last_name__icontains=search_value) |
            Q(username__icontains=search_value)
        )
    
    records_filtered = qs.count() if (lab_only or status in ('active', 'inactive') or role_id or search_value) else records_total

    # Values to fetch
    lab_name = laboratory_assignments.order_by('idAffectation').values('idLaboratoire__denominationLaboratoire')[:1]
    qs = qs.order_by('-id').annotate(lab_name=Subquery(lab_name)).values(
        'id', 'first_name', 'last_name', 'username', 'role__role', 'last_login',
        'fonction', 'poste', 'is_admin', 'is_staff', 'lab_name', 'is_active'
    )

    # Export check
    export = request.POST.get('export')
    if export == 'excel':
        if records_filtered > 10000:
            return JsonResponse({'error': 'Export limité à 10 000 utilisateurs. Affinez les filtres.'}, status=400)
        workbook = Workbook(write_only=True)
        sheet = workbook.active
        if sheet is None:
            sheet = workbook.create_sheet('Utilisateurs')
        
        # Headers
        header_row = ['ID UTILISATEUR', 'PRÉNOM', 'NOM', 'NOM D\'UTILISATEUR', 'NIVEAU DE DROITS', 'DERNIÈRE CONNEXION']
        sheet.append(header_row)

        # Data rows
        for row in qs.iterator(chunk_size=500):
            sheet.append([
                row['id'],
                _excel_text(row['first_name']),
                _excel_text(row['last_name']),
                _excel_text(row['username']),
                _excel_text(row.get('role__role') or '-'),
                row['last_login'].strftime('%d/%m/%Y %H:%M') if row['last_login'] else '-'
            ])

        excel_stream = io.BytesIO()
        workbook.save(excel_stream)
        excel_stream.seek(0)

        response = HttpResponse(
            excel_stream,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="rapport_utilisateurs.xlsx"'
        return response

    # Pagination
    data = list(qs[start:start + length])

    # Convert datetime to string for JSON serialization (optional, but good for consistency)
    # JsonResponse with DjangoJSONEncoder already does this, but we can do it manually if needed.

    return JsonResponse({
        'data': data,
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
    })



@login_required(login_url='login')
# fonction pour ajout des utilisateurs
def ajoututilisateurs(request):
    if request.user.role_id != 1:
        return HttpResponseForbidden('Accès refusé.')
    form = UserRegisterForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        new_user = form.save()
        return redirect('edit', pk=new_user.pk)
    return render(request, 'accounts/usersadd.html', {'form': form})



@login_required(login_url='login')
@require_POST
def addUser(request):
    if request.user.role_id != 1:
        return JsonResponse({'success': False, 'errors': 'Unauthorized'}, status=403)
        
    form = UserRegisterForm(request.POST)
    if form.is_valid():
        form.save()
        return JsonResponse({'success': True}, status=200)
    return JsonResponse({'success': False, 'errors': form.errors.as_json()}, status=400)




@login_required(login_url='login')
# Fonction details des affectations entrepots
def detailsaffectation(request,pk):
    user = request.user
    role = user.role_id
    if role == 1:
        template = 'accounts/detailsaffectation.html'
        table = DetailsAffectation(AffectationEntrepot.objects.filter(username_id=pk))
        table.paginate(page=request.GET.get('page', 1), per_page=15)
        args = {'table':table}
        return render(request, template, args)
    else:
        return redirect('logout')


@login_required(login_url='login')
def editionutilisateurs(request, pk):
    if request.user.role_id != 1:
        return HttpResponseForbidden('Accès refusé.')
    instance = get_object_or_404(MyUser.objects.select_related('role'), pk=pk)
    form = UserEdit(request.POST or None, instance=instance)
    if request.method == 'POST' and form.is_valid():
        if pk == request.user.pk and (form.cleaned_data['role'].pk != 1 or not form.cleaned_data['is_active']):
            form.add_error(None, 'Vous ne pouvez pas retirer votre propre accès administrateur.')
        else:
            form.save()
            return redirect('edit', pk=pk)
    return render(request, 'accounts/profile.html', {
        'form': form,
        'user_instance': instance,
        'affectationRol': Affectation_Role(),
        'affectationEntr': Affectation_Entrepot(),
        'affectationVil': Affectation_Ville(),
        'affectationLab': Affectation_Labo(),
        'role_assignment': instance.role,
        'entrepot_assignments': AffectationEntrepot.objects.filter(username_id=pk).select_related('entrepot').order_by('pk')[:200],
        'ville_assignments': AffectationVille.objects.filter(username_id=pk).select_related('ville').order_by('pk')[:200],
        'labo_assignments': AffectationLaboratoire.objects.filter(userId_id=pk).select_related('idLaboratoire').order_by('pk')[:200],
    })


@login_required(login_url='login')
@require_POST
def effacerutilisateurs(request, pk):
    if request.user.role_id != 1:
        return JsonResponse({'error': 'Permission refusée.'}, status=403)
    if pk == request.user.pk:
        return JsonResponse({'error': 'Vous ne pouvez pas supprimer votre propre compte.'}, status=400)
    user_to_delete = get_object_or_404(MyUser, pk=pk)
    # Preserve the existing deletion policy; protected business records may still
    # prevent deletion and are intentionally not removed here.
    from django.db import transaction
    from django.db.models import ProtectedError
    try:
        with transaction.atomic():
            AffectationLaboratoire.objects.filter(userId_id=pk).delete()
            AffectationVille.objects.filter(username_id=pk).delete()
            AffectationEntrepot.objects.filter(username_id=pk).delete()
            user_to_delete.delete()
    except ProtectedError:
        return JsonResponse({'error': 'Cet utilisateur possède des dossiers liés et ne peut pas être supprimé.'}, status=409)
    return JsonResponse({'status': 'Utilisateur supprimé.'})


@login_required(login_url='login')
@require_POST
@never_cache
def reset_password(request, pk):
    """
    Securely resets a user's password and returns the new temporary password.
    Restricted to Admin (role_id=1).
    """
    if request.user.role_id != 1:
        return JsonResponse({'success': False, 'error': 'Permission refusée'}, status=403)

    try:
        target_user = get_object_or_404(MyUser, id=pk)

        # Generate a secure random password (14 characters)
        alphabet = string.ascii_letters + string.digits
        generated_password = ''.join(secrets.choice(alphabet) for i in range(14))

        # Update password using Django's best practices
        target_user.set_password(generated_password)
        target_user.save()

        # Audit logging
        log_action(
            request,
            action="PASSWORD_RESET",
            description=f"Admin a réinitialisé le mot de passe pour l'utilisateur : {target_user.username}",
            obj=target_user
        )

        return JsonResponse({
            'success': True,
            'password': generated_password,
            'username': target_user.username,
            'full_name': target_user.get_full_name()
        })
    except Exception:
        return JsonResponse({'success': False, 'error': 'Réinitialisation impossible.'}, status=500)



@login_required(login_url='login')
@require_POST
# fonction pour affectation dans les entrepots
def affectationentreprot(request):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    pk, entrepot = request.POST.get('dataRow', ''), request.POST.get('entrepot', '')
    if not _valid_account_id(pk) or not _valid_account_id(entrepot):
        return JsonResponse({'error': 'Affectation invalide.'}, status=400)
    user = get_object_or_404(MyUser, pk=pk)
    warehouse = get_object_or_404(Entrepot, pk=entrepot)
    AffectationEntrepot.objects.get_or_create(username=user, entrepot=warehouse)
    return JsonResponse({'status': 200})




@login_required(login_url='login')
@require_POST
# fonction pour affectation dans les entrepots
def affectationlabo(request):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    pk, labo_id = request.POST.get('dataRow', ''), request.POST.get('laboratoire', '')
    if not _valid_account_id(pk) or not _valid_account_id(labo_id):
        return JsonResponse({'error': 'Affectation invalide.'}, status=400)
    user = get_object_or_404(MyUser, pk=pk)
    laboratory = get_object_or_404(ListeLaboratoire, pk=labo_id)
    city = AffectationVille.objects.filter(username_id=pk).order_by('pk').values_list('ville_id', flat=True).first()
    if city is None:
        return JsonResponse({'error': 'Affectez d’abord une ville à cet utilisateur.'}, status=400)
    AffectationLaboratoire.objects.get_or_create(userId=user, idLaboratoire=laboratory, ville_id=city)
    return JsonResponse({'status': 200})




@login_required(login_url='login')
@require_POST
def affectationrole(request):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    pk, role_id = request.POST.get('dataRow', ''), request.POST.get('role', '')
    if not _valid_account_id(pk) or not _valid_account_id(role_id):
        return JsonResponse({'error': 'Rôle invalide.'}, status=400)
    if int(pk) == request.user.pk:
        return JsonResponse({'error': 'Vous ne pouvez pas modifier votre propre rôle.'}, status=400)
    user = get_object_or_404(MyUser, pk=pk)
    role = get_object_or_404(Roles, pk=role_id)
    if user.role_id != role.pk:
        user.role = role
        user.save(update_fields=['role'])
    return JsonResponse({'status': 200})




@login_required(login_url='login')
@require_POST
# fonction pour affectation dans les Ville
def affectationville(request):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    pk, city_id = request.POST.get('dataRow', ''), request.POST.get('ville', '')
    if not _valid_account_id(pk) or not _valid_account_id(city_id):
        return JsonResponse({'error': 'Affectation invalide.'}, status=400)
    user = get_object_or_404(MyUser, pk=pk)
    city = get_object_or_404(Ville, pk=city_id)
    AffectationVille.objects.get_or_create(username=user, ville=city)
    return JsonResponse({'status': 200})



@login_required(login_url='login')
@require_POST
#Retrait des affectations entrepots
def retireraffectationEntrepot(request, pk):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    assignment = get_object_or_404(AffectationEntrepot, pk=pk)
    assignment.delete()
    return JsonResponse({'status': 200})



@login_required(login_url='login')
@require_POST
#Retrait des affectations entrepots
def retireraffectationLabo(request, pk):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    assignment = get_object_or_404(AffectationLaboratoire, pk=pk)
    assignment.delete()
    return JsonResponse({'status': 200})



@login_required(login_url='login')
@require_POST
# Retrait des affectations entrepots
def retireraffectationville(request, pk):
    if request.user.role_id != 1:
        return JsonResponse({'status': 403}, status=403)
    assignment = get_object_or_404(AffectationVille, pk=pk)
    assignment.delete()
    return JsonResponse({'status': 200})


@login_required(login_url='login')
@require_POST
def retireraffectationRole(request, pk):
    user = request.user
    role = user.role_id
    if role == 1:
        if pk == request.user.pk:
            return JsonResponse({'status': 400, 'error': 'Vous ne pouvez pas retirer votre propre rôle.'}, status=400)
        target_user = get_object_or_404(MyUser, id=pk)
        target_user.role = None
        target_user.save(update_fields=['role'])
        return JsonResponse({'status': 200})
    else:
        return JsonResponse({'status': 403})


@login_required(login_url='login')
# Affectation des signatures
def affectation_signature(request):
    template = 'accounts/profileville.html'
    table = SignatureTable(MyUser.objects.all())
    table.paginate(page=request.GET.get('page', 1), per_page=12)

    context = {
        'table': table,
    }
    return render(request, template, context)


@login_required(login_url='login')
def sign_it(request, pk):
    template = 'accounts/signit.html'
    form = SignatureForm()
    if form.is_valid():
        signature = form.cleaned_data.get('signature')
        if signature:
            # as an image
            signature_picture = draw_signature(signature)

    context = {'form': form}
    return render(request, template, context)


@login_required(login_url='login')
@require_POST
@never_cache
def createToken(request, pk):
    """
    Génère des jetons JWT Django pour un utilisateur spécifique.
    Accès réservé aux administrateurs (role_id=1).
    """
    if request.user.role_id != 1:
        return JsonResponse({'success': False, 'error': 'Permission refusée'}, status=403)

    try:
        # Get the user instance or return a 404 if not found
        user = get_object_or_404(MyUser, pk=pk)
        if not user.is_active:
            return JsonResponse({'success': False, 'error': 'Le compte est inactif.'}, status=400)

        # Generate Django JWT tokens
        refresh = RefreshToken.for_user(user)
        
        # Add custom claims
        refresh['username'] = user.username
        refresh['role'] = user.role.role if user.role else None

        # Audit logging
        log_action(
            request,
            action="JWT_TOKEN_GEN",
            description=f"Admin a généré des jetons JWT pour l'utilisateur : {user.username}",
            obj=user
        )

        # Return a JsonResponse with the tokens
        return JsonResponse({
            'success': True,
            'message': 'Jetons JWT créés avec succès',
            'token': str(refresh.access_token), # Legacy field for compatibility
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'username': user.username,
            'full_name': user.get_full_name()
        }, status=201)

    except Exception:
        return JsonResponse({'success': False, 'error': 'Génération impossible.'}, status=500)


@login_required(login_url='login')
@require_POST
def ajoutSignature(request):
    """
    Saves or updates a user signature through the shared signature service.
    """
    user_id = request.POST.get('dataRow')
    if not _valid_account_id(user_id):
        return JsonResponse({'error': 'ID utilisateur invalide'}, status=400)

    if request.user.role_id != 1 and request.user.id != int(user_id):
        return JsonResponse({'error': 'Permission refusée'}, status=403)

    try:
        target_user = MyUser.objects.get(id=user_id)
    except MyUser.DoesNotExist:
        return JsonResponse({'error': 'Utilisateur non trouvé'}, status=404)

    try:
        normalized_signature = None
        signature_image_data = request.POST.get('signature_image_data')
        if signature_image_data:
            normalized_signature = normalize_canvas_data_url(signature_image_data)
        elif 'image' in request.FILES:
            normalized_signature = normalize_uploaded_png(request.FILES['image'])

        # Legacy jsignature support while old clients are phased out.
        if normalized_signature is None:
            signature_json = request.POST.get('signature')
            if signature_json:
                try:
                    signature_data = json.loads(signature_json)
                except Exception as exc:
                    raise SignatureError("Invalid legacy signature payload.") from exc

                if isinstance(signature_data, str) and signature_data.startswith('data:image'):
                    normalized_signature = normalize_canvas_data_url(signature_data)
                else:
                    if isinstance(signature_data, dict) and 'lines' in signature_data:
                        signature_data = signature_data['lines']
                    if not isinstance(signature_data, list) or not signature_data:
                        raise SignatureError("Legacy signature data is empty or invalid.")
                    signature_img = draw_signature(signature_data)
                    if not signature_img:
                        raise SignatureError("Unable to render legacy signature data.")
                    buffer = io.BytesIO()
                    signature_img.save(buffer, format='PNG')
                    normalized_signature = normalize_canvas_data_url(
                        'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('utf-8')
                    )

        if normalized_signature is None:
            return JsonResponse({'error': 'Aucune donnée de signature fournie'}, status=400)

        signature = save_user_signature(target_user, normalized_signature)
        image_url = request.build_absolute_uri(reverse('getSignatureImage', kwargs={'pk': target_user.id}))
        return JsonResponse({
            'message': 'Signature enregistrée avec succès',
            'signature': {
                'exists': True,
                'image_url': image_url,
                'content_type': signature.content_type,
                'file_name': signature.file_name,
                'updated_at': signature.updated_at.strftime('%d/%m/%Y %H:%M'),
                'source': signature.source,
                'width': signature.width,
                'height': signature.height,
                'byte_size': signature.byte_size,
                'sha256': signature.sha256,
            }
        }, status=200)
    except SignatureError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


@login_required(login_url='login')
def getSignature(request, pk):
    """
    Returns signature metadata for a user, not the binary image itself.
    """
    if request.user.role_id != 1 and request.user.id != pk:
        return JsonResponse({'success': False, 'error': 'Permission refusée'}, status=403)

    signature = get_user_signature(pk)
    if not signature:
        return JsonResponse({'success': False, 'error': 'Aucune signature trouvée'}, status=200)

    image_url = request.build_absolute_uri(reverse('getSignatureImage', kwargs={'pk': pk}))
    return JsonResponse({
        'success': True,
        'signature': {
            'exists': True,
            'image_url': image_url,
            'content_type': signature.content_type,
            'file_name': signature.file_name,
            'updated_at': signature.updated_at.strftime('%d/%m/%Y %H:%M'),
            'source': signature.source,
            'width': signature.width,
            'height': signature.height,
            'byte_size': signature.byte_size,
            'sha256': signature.sha256,
        }
    }, status=200)


@login_required(login_url='login')
def getSignatureImage(request, pk):
    """
    Streams the saved signature image for a user.
    """
    if request.user.role_id != 1 and request.user.id != pk:
        return JsonResponse({'success': False, 'error': 'Permission refusée'}, status=403)

    signature = get_user_signature(pk)
    if not signature or not signature.signatureData:
        return HttpResponse(status=404)

    response = HttpResponse(signature.signatureData, content_type=signature.content_type or 'image/png')
    response['Content-Length'] = len(signature.signatureData)
    response['Cache-Control'] = 'no-store'
    if signature.file_name:
        response['Content-Disposition'] = f'inline; filename="{signature.file_name}"'
    return response

@login_required(login_url='login')
def detailsAffectationUtilisateur(request,pk):
    if request.user.role_id != 1:
        return JsonResponse({'error': 'Permission refusée.'}, status=403)
    # qs = MyUser.objects.filter(id=pk).annotate(
    #     roleaff=F('role__role'),
    #     nomentrepot=F('affectationentrepot__entrepot__nomentrepot'),
    #     denominationLaboratoire=F('affectationlaboratoire__idLaboratoire__denominationLaboratoire'),
    #     nomville=F('affectationentrepot__entrepot__ville__nomville')
    # ).values(
    #     'id',
    #     'first_name',
    #     'last_name',
    #     'roleaff',
    #     'nomentrepot',
    #     'denominationLaboratoire',
    #     'nomville'
    # )

    qs = AffectationEntrepot.objects.filter(username_id=pk).values(
        'username_id','idaffectation_entrepot',
        'username__first_name',
        'username__last_name',
        'username__role__role',
        'entrepot__nomentrepot',
        'entrepot__ville'
    )

    return JsonResponse({'data': list(qs.order_by('idaffectation_entrepot')[:200])})




@login_required(login_url='login')
def detailsAffectationLabo(request,pk):
    if request.user.role_id != 1:
        return JsonResponse({'error': 'Permission refusée.'}, status=403)
    qs = AffectationLaboratoire.objects.filter(userId=pk).values(
        'userId_id',
        'userId__first_name',
        'userId__last_name',
        'userId__role__role',
        'idLaboratoire__denominationLaboratoire',
        'idAffectation'
    )

    return JsonResponse({'data': list(qs.order_by('idAffectation')[:200])})



@login_required(login_url='login')
def detailsAffectationVille(request,pk):
    if request.user.role_id != 1:
        return JsonResponse({'error': 'Permission refusée.'}, status=403)
    qs = AffectationVille.objects.filter(username_id=pk).values(
        'username_id',
        'username__first_name',
        'username__last_name',
        'username__role__role',
        'ville__nomville',
        'idaffectation_ville',
    )

    return JsonResponse({'data': list(qs.order_by('idaffectation_ville')[:200])})


@login_required(login_url='login')
def detailsAffectationRole(request, pk):
    if request.user.role_id != 1:
        return JsonResponse({'error': 'Permission refusée.'}, status=403)
    target_user = get_object_or_404(MyUser, id=pk)
    data = []
    if target_user.role:
        data.append({
            'id': target_user.id,
            'role_name': target_user.role.role,
        })
    return JsonResponse({'data': data})


@login_required(login_url='login')
@require_GET
def help_guide(request):
    return render(request, 'accounts/help_guide.html')


@login_required(login_url='login')
def privacyPolicy(request):
    template = 'privacyPolicy.html'
    context = {}
    return render(request,template,context)



@login_required(login_url='login')
@never_cache
def activityLog(request):
    return render(request, 'activityLog.html', {
        'can_view_audit': request.user.role_id == 1 or request.user.is_admin,
        'default_date_from': timezone.localdate() - datetime.timedelta(days=30),
        'default_date_to': timezone.localdate(),
        'retention_days': settings.AUDIT_LOG_RETENTION_DAYS,
        'purge_time': f'{settings.AUDIT_LOG_PURGE_HOUR:02d}:{settings.AUDIT_LOG_PURGE_MINUTE:02d}',
        'purge_enabled': settings.AUDIT_LOG_PURGE_ENABLED,
    })


def _activity_log_queryset(request, params):
    """Return one bounded, validated log scope for list and export."""
    can_view_audit = request.user.role_id == 1 or request.user.is_admin
    source = params.get('source', 'audit' if can_view_audit else 'activity')
    if source not in ('audit', 'activity'):
        raise ValueError('Source invalide.')
    if source == 'audit' and not can_view_audit:
        raise PermissionError('Accès refusé.')
    model = AuditLog if source == 'audit' else UserActivityLog
    qs = model.objects.all()
    if not can_view_audit:
        qs = qs.filter(user_id=request.user.pk)

    fields = {key: (params.get(key) or '').strip() for key in
              ('q', 'user', 'action', 'module', 'ip', 'date_from', 'date_to', 'status', 'only_mine')}
    for key, limit in (('q', 100), ('user', 50), ('action', 40), ('module', 60), ('ip', 45)):
        if len(fields[key]) > limit:
            raise ValueError('Filtre trop long.')
    if fields['status'] not in ('', 'success', 'failure'):
        raise ValueError('Statut invalide.')
    if fields['only_mine'] not in ('', '0', '1'):
        raise ValueError('Filtre invalide.')
    try:
        date_from = datetime.date.fromisoformat(fields['date_from']) if fields['date_from'] else None
        date_to = datetime.date.fromisoformat(fields['date_to']) if fields['date_to'] else None
    except ValueError as exc:
        raise ValueError('Date invalide.') from exc
    if date_from and date_to and date_from > date_to:
        raise ValueError('La date de début doit précéder la date de fin.')
    if any(date and date.year < 1000 for date in (date_from, date_to)) or date_to == datetime.date.max:
        raise ValueError('Date hors limites.')
    if date_from:
        qs = qs.filter(timestamp__gte=timezone.make_aware(datetime.datetime.combine(date_from, datetime.time.min)))
    if date_to:
        end = date_to + datetime.timedelta(days=1)
        qs = qs.filter(timestamp__lt=timezone.make_aware(datetime.datetime.combine(end, datetime.time.min)))

    if fields['only_mine'] == '1':
        qs = qs.filter(**{'actor_id' if source == 'audit' else 'user_id': request.user.pk})
    if fields['status']:
        qs = qs.filter(status=fields['status'])
    if fields['ip']:
        qs = qs.filter(ip_address__icontains=fields['ip'])
    if fields['action']:
        qs = qs.filter(action__iexact=fields['action'])
    if fields['module']:
        qs = qs.filter(**{'model_name__icontains' if source == 'audit' else 'module__icontains': fields['module']})
    if fields['user']:
        name = fields['user']
        if source == 'audit':
            qs = qs.filter(Q(actor_username_snapshot__icontains=name) | Q(actor__username__icontains=name))
        else:
            qs = qs.filter(Q(username_snapshot__icontains=name) | Q(user__username__icontains=name))
    if fields['q']:
        query = fields['q']
        if source == 'audit':
            qs = qs.filter(
                Q(actor_username_snapshot__icontains=query) |
                Q(action__icontains=query) |
                Q(model_name__icontains=query) |
                Q(object_repr__icontains=query)
            )
        else:
            qs = qs.filter(
                Q(username_snapshot__icontains=query) |
                Q(action__icontains=query) |
                Q(description__icontains=query) |
                Q(module__icontains=query)
            )
    return source, model, qs, fields, can_view_audit


def _activity_log_rows(source, qs, compact=True):
    if source == 'audit':
        columns = ('id', 'timestamp', 'actor_username_snapshot', 'actor__username',
                   'action', 'model_name', 'object_repr', 'ip_address', 'status')
    else:
        columns = ('id', 'timestamp', 'username_snapshot', 'user__username',
                   'action', 'description', 'module', 'ip_address', 'status')
    for item in qs.values(*columns).iterator(chunk_size=200):
        if source == 'audit':
            username = item['actor_username_snapshot'] or item['actor__username'] or 'Système'
            description = '{} · {} : {}'.format(item['action'], item['model_name'], item['object_repr'] or '—')
            module = item['model_name']
        else:
            username = item['username_snapshot'] or item['user__username'] or 'Système'
            description = item['description'] or ''
            module = item['module'] or ''
        yield {
            'id': item['id'],
            'user__username': username,
            'timestamp': timezone.localtime(item['timestamp']).strftime('%d/%m/%Y %H:%M'),
            'action': item['action'],
            'description': description[:180] if compact else description,
            'module': module,
            'ip_address': item['ip_address'] or '',
            'status': item['status'],
        }


@login_required(login_url='login')
@require_POST
@never_cache
def activityLogResponse(request):
    try:
        source, model, qs, fields, can_view_audit = _activity_log_queryset(request, request.POST)
    except PermissionError:
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    draw = _users_list_int(request.POST.get('draw'), 1, 0, 2_147_483_647)
    start = _users_list_int(request.POST.get('start'), 0, 0, 100_000)
    length = _users_list_int(request.POST.get('length'), 25, 1, 100)
    # The source count changes less often than pagination and search requests.
    if can_view_audit:
        key = 'activity_log_count_' + source
        total = cache.get(key)
        if total is None:
            total = model.objects.count()
            cache.set(key, total, 20)
    else:
        total = model.objects.filter(user_id=request.user.pk).count()
    has_filters = any(value for key, value in fields.items() if key != 'only_mine') or fields['only_mine'] == '1'
    filtered = qs.count() if has_filters else total
    total = max(total, filtered)
    rows = list(_activity_log_rows(source, qs.order_by('-timestamp', '-id')[start:start + length]))
    return JsonResponse({'draw': draw, 'recordsTotal': total, 'recordsFiltered': filtered, 'data': rows})


@login_required(login_url='login')
@never_cache
def activityLogDetail(request, source, pk):
    if source not in ('audit', 'activity'):
        return HttpResponse(status=404)
    can_view_audit = request.user.role_id == 1 or request.user.is_admin
    if source == 'audit' and not can_view_audit:
        return HttpResponseForbidden('Accès refusé.')
    model = AuditLog if source == 'audit' else UserActivityLog
    qs = model.objects.select_related('actor' if source == 'audit' else 'user')
    if not can_view_audit:
        qs = qs.filter(user_id=request.user.pk)
    entry = get_object_or_404(qs, pk=pk)
    details = {
        'changes': entry.changes,
        'new_state': entry.new_state,
        'old_state': entry.old_state,
    } if source == 'audit' else {'description': entry.description, 'extra': entry.extra}
    return render(request, 'accounts/activity_log_detail.html', {
        'entry': entry, 'source': source, 'details': json.dumps(details, ensure_ascii=False, indent=2, default=str),
        'actor_name': ((entry.actor_username_snapshot or (entry.actor.username if entry.actor_id else 'Système'))
                       if source == 'audit' else
                       (entry.username_snapshot or (entry.user.username if entry.user_id else 'Système'))),
    })


@login_required(login_url='login')
@require_POST
@never_cache
def activityLogExport(request):
    try:
        source, _, qs, _, _ = _activity_log_queryset(request, request.POST)
    except PermissionError:
        return JsonResponse({'error': 'Accès refusé.'}, status=403)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    export_format = request.POST.get('format', 'csv')
    if export_format not in ('csv', 'xlsx'):
        return JsonResponse({'error': 'Format invalide.'}, status=400)
    if qs.count() > 10_000:
        return JsonResponse({'error': 'Export limité à 10 000 événements. Réduisez la période.'}, status=400)
    rows = _activity_log_rows(source, qs.order_by('-timestamp', '-id'), compact=False)
    headers = ['ID', 'Utilisateur', 'Date/heure', 'Action', 'Description', 'Module', 'IP', 'Statut']
    def cells(row):
        return [_excel_text(row[key]) for key in
                ('id', 'user__username', 'timestamp', 'action', 'description', 'module', 'ip_address', 'status')]
    if export_format == 'csv':
        def stream():
            buffer = io.StringIO()
            writer = csv.writer(buffer, delimiter=';')
            yield '\ufeff'
            for values in [headers]:
                writer.writerow(values)
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
            for row in rows:
                writer.writerow(cells(row))
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
        response = StreamingHttpResponse(stream(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="journal_activites.csv"'
        return response
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('Journal')
    sheet.append(headers)
    for row in rows:
        sheet.append(cells(row))
    output = io.BytesIO()
    workbook.save(output)
    response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="journal_activites.xlsx"'
    return response


@login_required(login_url='login')
@require_POST
def activityLogPurge(request):
    """
    Initiate asynchronous purge of old audit logs.
    """
    if not (request.user.role_id == 1 or request.user.is_admin):
        return JsonResponse({'status': 'error', 'message': 'Permission refusée.'}, status=403)
    try:
        task = purge_old_logs.delay(user_id=request.user.id)
    except Exception:
        return JsonResponse({'status': 'error', 'message': 'Le service de tâches est indisponible.'}, status=503)
    request.session['purge_task_id'] = task.id

    return JsonResponse({
        'status': 'success',
        'task_id': task.id,
        'retention_days': settings.AUDIT_LOG_RETENTION_DAYS,
    })


@login_required(login_url='login')
def get_task_status(request, task_id):
    """
    Check the status of a Celery task.
    """
    if not (request.user.role_id == 1 or request.user.is_admin) or request.session.get('purge_task_id') != task_id:
        return JsonResponse({'status': 'error', 'message': 'Permission refusée.'}, status=403)
    task_result = AsyncResult(task_id)
    
    # When a task fails, task_result.result is an Exception object, which is not JSON serializable.
    res_data = task_result.result
    if isinstance(res_data, Exception):
        res_data = str(res_data)

    result = {
        "task_id": task_id,
        "task_status": task_result.status,
        "task_result": res_data,
    }
    return JsonResponse(result, status=200)


@login_required(login_url='login')
@require_POST
def session_keep_alive(request):
    """
    Refreshes the session to prevent expiration.
    SESSION_SAVE_EVERY_REQUEST = True ensures the session cookie is updated.
    """
    return JsonResponse({'status': 'ok'})
