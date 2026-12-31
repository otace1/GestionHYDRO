from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.views.decorators.cache import never_cache
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_GET
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth import update_session_auth_hash, get_user_model
from .forms import (
    UserProfileForm, BureauDGDAForm, BanqueForm, LiquidationModelForm,
    ImportateurForm, EntrepotForm, VilleForm, ProduitForm, VoieForm,
    ReportConfigurationForm, CertificatePrintSettingsForm, DocumentPrintProfileForm
)
from .models import CertificatePrintSettings, DocumentPrintProfile, ReportConfiguration
from .document_print import ACTIVE_PRINT_TEMPLATES, logo_bytes, printable_templates
from enreg.models import (
    Cargaison, Importateur, Entrepot, BureauDGDA, Banques, LiquidationModel,
    Ville, Produit, Voie
)
import django
import sys
import platform

User = get_user_model()

REFERENCE_TYPES = {
    'bureau': (BureauDGDA, BureauDGDAForm, 'codebureau', 'bureaus'),
    'banque': (Banques, BanqueForm, 'nombanque', 'banques'),
    'modele': (LiquidationModel, LiquidationModelForm, 'liquidationModel', 'modeles'),
    'importateur': (Importateur, ImportateurForm, 'nomimportateur', 'importateurs'),
    'entrepot': (Entrepot, EntrepotForm, 'nomentrepot', 'entrepots'),
    'ville': (Ville, VilleForm, 'nomville', 'villes'),
    'produit': (Produit, ProduitForm, 'nomproduit', 'produits'),
    'voie': (Voie, VoieForm, 'nomvoie', 'voies'),
}


def _settings_url(tab, section=None):
    url = f'{reverse("app_settings")}?tab={tab}'
    return f'{url}&section={section}' if section else url


def _form_error_message(form):
    return ' '.join(
        f'{form.fields[name].label or name} : {", ".join(errors)}'
        for name, errors in form.errors.items() if name in form.fields
    )[:500] or 'Vérifiez les données saisies.'

@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
def app_settings(request):
    user = request.user
    admin = bool(user.is_admin)
    allowed_tabs = {'profile', 'security'} | ({'maintenance', 'referentials', 'system', 'reporting'} if admin else set())
    active_tab = request.GET.get('tab', 'profile')
    if active_tab not in allowed_tabs:
        active_tab = 'profile'
    section = request.GET.get('section', 'bureau')
    if section not in REFERENCE_TYPES:
        section = 'bureau'
    profile_form = UserProfileForm(instance=user)
    password_form = PasswordChangeForm(user=user)

    if request.method == 'POST':
        actions = [name for name in request.POST if name in (
            'update_profile', 'change_password', 'clear_cache',
            'add_report_config', 'edit_report_config', 'delete_report_config',
            *(f'{verb}_{kind}' for kind in REFERENCE_TYPES for verb in ('add', 'edit', 'delete')),
        )]
        if len(actions) != 1:
            return HttpResponseBadRequest('Action invalide.')
        action = actions[0]
        if action == 'update_profile':
            active_tab = 'profile'
            profile_form = UserProfileForm(request.POST, instance=user)
            if profile_form.is_valid():
                profile_form.save()
                messages.success(request, 'Profil mis à jour.')
                return redirect(_settings_url('profile'))
            messages.error(request, _form_error_message(profile_form))
        elif action == 'change_password':
            active_tab = 'security'
            password_form = PasswordChangeForm(user=user, data=request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)
                messages.success(request, 'Mot de passe mis à jour.')
                return redirect(_settings_url('security'))
            messages.error(request, 'Vérifiez le mot de passe actuel et les règles du nouveau mot de passe.')
        else:
            if not admin:
                return HttpResponseForbidden('Accès refusé.')
            if action == 'clear_cache':
                cache.clear()
                messages.success(request, 'Cache système vidé.')
                return redirect(_settings_url('maintenance'))
            if action.endswith('report_config'):
                model, form_class, tab, target_section = ReportConfiguration, ReportConfigurationForm, 'reporting', None
                verb = action.split('_', 1)[0]
            else:
                verb, kind = action.split('_', 1)
                if kind not in REFERENCE_TYPES:
                    return HttpResponseBadRequest('Action invalide.')
                model, form_class, _, _ = REFERENCE_TYPES[kind]
                tab, target_section = 'referentials', kind
            if verb not in ('add', 'edit', 'delete'):
                return HttpResponseBadRequest('Action invalide.')
            instance = None
            if verb != 'add':
                raw_pk = request.POST.get('pk', '')
                if not raw_pk.isascii() or not raw_pk.isdecimal() or len(raw_pk) > 18:
                    return HttpResponseBadRequest('Identifiant invalide.')
                instance = get_object_or_404(model, pk=raw_pk)
            if verb == 'delete':
                try:
                    with transaction.atomic():
                        instance.delete()
                    messages.success(request, 'Élément supprimé.')
                except (ProtectedError, IntegrityError):
                    messages.error(request, 'Cet élément est utilisé dans un dossier et ne peut pas être supprimé.')
            else:
                form = form_class(request.POST, instance=instance)
                if form.is_valid():
                    try:
                        with transaction.atomic():
                            form.save()
                        messages.success(request, 'Modifications enregistrées.')
                    except IntegrityError:
                        messages.error(request, 'Enregistrement impossible : cette valeur existe déjà ou est liée à une autre donnée.')
                else:
                    messages.error(request, _form_error_message(form))
            return redirect(_settings_url(tab, target_section))

    context = {
        'profile_form': profile_form,
        'password_form': password_form,
        'active_tab': active_tab,
        'active_section': section,
        'is_settings_admin': admin,
    }
    if admin and active_tab == 'referentials':
        for _, _, _, context_key in REFERENCE_TYPES.values():
            context[context_key] = []
        model, _, order_field, context_key = REFERENCE_TYPES[section]
        search = request.GET.get('q', '').strip()[:80]
        queryset = model.objects.order_by(order_field, 'pk')
        if search:
            queryset = queryset.filter(**{f'{order_field}__istartswith': search})
        if section == 'entrepot':
            queryset = queryset.select_related('ville')
        page = Paginator(queryset, 30).get_page(request.GET.get('page'))
        context[context_key] = page.object_list
        context.update({'reference_page': page, 'reference_search': search,
                        'bureau_form': BureauDGDAForm(), 'banque_form': BanqueForm(),
                        'modele_form': LiquidationModelForm(), 'importateur_form': ImportateurForm(),
                        'entrepot_form': EntrepotForm(lazy_city_choices=True), 'ville_form': VilleForm(),
                        'produit_form': ProduitForm(), 'voie_form': VoieForm()})
    elif admin and active_tab == 'reporting':
        context['report_form'] = ReportConfigurationForm(lazy_user_choices=True)
        context['reports'] = Paginator(
            ReportConfiguration.objects.only('id', 'name', 'recipient_emails', 'report_format',
                                             'include_attachment', 'is_active', 'activity_types')
            .order_by('-id'), 30
        ).get_page(request.GET.get('page'))
    elif admin and active_tab == 'system':
        context['stats'] = {
            'cargaisons_count': Cargaison.objects.count(),
            'importateurs_count': Importateur.objects.count(),
            'entrepots_count': Entrepot.objects.count(),
            'users_count': User.objects.count(),
        }
        context['system_info'] = {
            'django_version': django.get_version(),
            'python_version': platform.python_version(),
            'os': platform.system(),
            'server_time': django.utils.timezone.now(),
        }
    return render(request, 'app_settings.html', context)


@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
@never_cache
def document_print_settings(request):
    if not request.user.is_admin:
        return HttpResponseForbidden('Accès refusé.')

    config = CertificatePrintSettings.objects.filter(pk=1).first() or CertificatePrintSettings(pk=1)
    choices = [(name, ACTIVE_PRINT_TEMPLATES[name]) for name in sorted(printable_templates())]
    selected_profile = None
    profile_id = request.POST.get('profile_id') if request.method == 'POST' else request.GET.get('profile')
    if profile_id and not str(profile_id).isdecimal():
        return HttpResponseBadRequest('Identifiant de document invalide.')
    if profile_id:
        selected_profile = get_object_or_404(
            DocumentPrintProfile, pk=profile_id, template_name__in=printable_templates(),
        )
    config_form = CertificatePrintSettingsForm(instance=config)
    profile_form = DocumentPrintProfileForm(instance=selected_profile, template_choices=choices)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'save_branding':
            config_form = CertificatePrintSettingsForm(request.POST, request.FILES, instance=config)
            if config_form.is_valid():
                config_form.save()
                messages.success(request, 'Configuration des documents enregistrée.')
                return redirect('settings_documents')
        elif action == 'save_profile':
            profile_form = DocumentPrintProfileForm(request.POST, instance=selected_profile, template_choices=choices)
            if profile_form.is_valid():
                try:
                    profile_form.save()
                except IntegrityError:
                    profile_form.add_error('template_name', 'Ce document possède déjà une configuration.')
                else:
                    messages.success(request, 'Format du document enregistré.')
                    return redirect('settings_documents')
        elif action == 'delete_profile' and selected_profile:
            selected_profile.delete()
            messages.success(request, 'Configuration particulière supprimée.')
            return redirect('settings_documents')
        else:
            return HttpResponseBadRequest('Action invalide.')

    return render(request, 'app_settings/document_print.html', {
        'config_form': config_form,
        'certificate_fields': [config_form[name] for name in (
            'document_reference', 'province_prefix', 'laboratory_name', 'report_title',
            'report_copy_count', 'copy_watermark_text',
            'product_heading', 'sample_heading', 'analysis_heading', 'requirements_label',
            'results_label', 'method_label', 'decision_rule', 'result_scope_text', 'footer_text',
        )],
        'sampling_fields': [config_form[name] for name in (
            'sampling_report_title', 'sampling_agent_heading', 'sampling_client_heading',
            'sampling_goods_heading',
        )],
        'inspection_fields': [config_form[name] for name in (
            'inspection_report_title', 'inspection_seals_heading', 'inspection_arrival_heading',
            'inspection_specifications_heading', 'inspection_inspector_heading',
        )],
        'profile_form': profile_form,
        'profiles': DocumentPrintProfile.objects.filter(
            template_name__in=printable_templates(),
        ).order_by('template_name'),
        'selected_profile': selected_profile,
        'has_custom_logo': bool(config.logo),
    })


@login_required(login_url='login')
@require_GET
@never_cache
def document_logo_preview(request):
    if not request.user.is_admin:
        return HttpResponseForbidden('Accès refusé.')
    config = CertificatePrintSettings.objects.filter(pk=1).first() or CertificatePrintSettings()
    image = logo_bytes(config)
    if image is None:
        return HttpResponse(status=204)
    content, mime = image
    response = HttpResponse(content, content_type=mime)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Disposition'] = 'inline; filename="logo-document"'
    return response


@login_required(login_url='login')
@require_GET
@never_cache
def report_user_options(request):
    if not request.user.is_admin:
        return HttpResponseForbidden('Accès refusé.')
    search = request.GET.get('q', '').strip()[:40]
    if len(search) < 2:
        return JsonResponse({'users': []})
    users = User.objects.filter(username__istartswith=search).order_by('username').values('id', 'username')[:25]
    return JsonResponse({'users': list(users)})


@login_required(login_url='login')
@require_GET
@never_cache
def report_config_detail(request, pk):
    if not request.user.is_admin:
        return HttpResponseForbidden('Accès refusé.')
    report = get_object_or_404(ReportConfiguration, pk=pk)
    return JsonResponse({
        'users': list(report.monitor_users.order_by('username').values('id', 'username')),
        'roles': list(report.monitor_roles.values_list('pk', flat=True)),
    })


@login_required(login_url='login')
@require_GET
@never_cache
def city_options(request):
    if not request.user.is_admin:
        return HttpResponseForbidden('Accès refusé.')
    search = request.GET.get('q', '').strip()[:40]
    if len(search) < 2:
        return JsonResponse({'cities': []})
    cities = Ville.objects.filter(nomville__istartswith=search).order_by('nomville').values('pk', 'nomville')[:25]
    return JsonResponse({'cities': list(cities)})
