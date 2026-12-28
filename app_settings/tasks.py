import csv
import io
from datetime import timedelta
from django.utils import timezone
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.db.models import Q, Count
from celery import shared_task
from accounts.models import UserActivityLog, MyUser
from enreg.models import Cargaison
from .models import ReportConfiguration

@shared_task
def generate_and_send_daily_reports():
    now = timezone.now()
    yesterday = now - timedelta(days=1)
    
    active_configs = ReportConfiguration.objects.filter(is_active=True)
    
    for config in active_configs:
        try:
            send_report_for_config(config, yesterday, now)
        except Exception as e:
            # In a production environment, you should log this error
            import traceback
            print(f"Error sending report for config {config.name}: {str(e)}")
            traceback.print_exc()

def send_report_for_config(config, start_date, end_date):
    # Base queryset for activities in the last 24h
    activities = UserActivityLog.objects.filter(timestamp__range=(start_date, end_date))
    
    # Filter by users or roles
    user_filters = Q()
    monitored_user_ids = []
    if config.monitor_users.exists():
        monitored_user_ids.extend(config.monitor_users.values_list('id', flat=True))
        user_filters |= Q(user__in=config.monitor_users.all())
    
    if config.monitor_roles.exists():
        role_users = MyUser.objects.filter(role__in=config.monitor_roles.all())
        monitored_user_ids.extend(role_users.values_list('id', flat=True))
        user_filters |= Q(user__role__in=config.monitor_roles.all())
    
    if user_filters:
        activities = activities.filter(user_filters)
    
    # Filter by activity types
    activity_types = config.get_activity_types_list()
    if activity_types:
        activities = activities.filter(action__in=activity_types)
    
    # Summary of activities per user
    summary = activities.values('user__id', 'user__first_name', 'user__last_name', 'user__username', 'action').annotate(count=Count('id')).order_by('user__username', 'action')
    
    # Executive Cargo Summary
    # We want to know how many shipments each user worked on
    # Mapping modules to fields in Cargaison model or activity log patterns
    # Modules: Frontalier (enreg), Echantillonnage, Inspection, Dechargement, Codification, Correction
    
    user_summary = {}
    
    # Pre-populate user_summary for monitored users to ensure they appear even with no activity logs
    if monitored_user_ids:
        users = MyUser.objects.filter(id__in=monitored_user_ids)
        for u in users:
            user_summary[u.username] = {
                'id': u.id,
                'name': f"{u.first_name} {u.last_name}" if u.username else 'System',
                'actions': [],
                'cargo_stats': {
                    'total_worked': 0,
                    'modules': {
                        'Enregistrement': 0,
                        'Echantillonnage': 0,
                        'Inspection': 0,
                        'Dechargement': 0,
                        'Codification': 0,
                        'Correction': 0,
                    }
                }
            }

    for entry in summary:
        user_key = entry['user__username'] or 'System/Unknown'
        user_id = entry['user__id']
        if user_key not in user_summary:
            user_summary[user_key] = {
                'id': user_id,
                'name': f"{entry['user__first_name']} {entry['user__last_name']}" if entry['user__username'] else 'System',
                'actions': [],
                'cargo_stats': {
                    'total_worked': 0,
                    'modules': {
                        'Enregistrement': 0,
                        'Echantillonnage': 0,
                        'Inspection': 0,
                        'Dechargement': 0,
                        'Codification': 0,
                        'Correction': 0,
                    }
                }
            }
        user_summary[user_key]['actions'].append({
            'action': entry['action'],
            'count': entry['count']
        })

    # Enrich with cargo stats if users are monitored
    if monitored_user_ids:
        # Enregistrement
        enreg_counts = Cargaison.objects.filter(
            dateheurecargaison__range=(start_date, end_date),
            user__in=[str(uid) for uid in monitored_user_ids]
        ).values('user').annotate(count=Count('idcargaison'))
        
        for item in enreg_counts:
            try:
                uid = int(item['user'])
                user_obj = MyUser.objects.get(id=uid)
                if user_obj.username in user_summary:
                    user_summary[user_obj.username]['cargo_stats']['modules']['Enregistrement'] = item['count']
            except (ValueError, MyUser.DoesNotExist):
                continue

        # Use Activity Logs to count other modules more accurately if possible
        # Or use the date fields in Cargaison
        
        # Sampling (Echantillonnage)
        sampling_counts = Cargaison.objects.filter(
            date_echantillon__range=(start_date, end_date)
            # Note: We might not have a direct user field for WHO did the sampling in Cargaison
            # Usually we check UserActivityLog for module='Echantillonnage'
        )
        
        # Mapping modules from Activity Log
        module_mapping = {
            'Echantillonnage': 'Echantillonnage',
            'Inspection': 'Inspection',
            'Dechargement': 'Dechargement',
            'Codification': 'Codification',
            'Correction': 'Correction',
            'Enregistrement': 'Enregistrement',
        }
        
        module_activity = activities.values('user__username', 'module').annotate(count=Count('id'))
        for item in module_activity:
            uname = item['user__username']
            mod = item['module']
            if uname in user_summary and mod in module_mapping:
                user_summary[uname]['cargo_stats']['modules'][module_mapping[mod]] += item['count']

        # Calculate totals
        for uname in user_summary:
            stats = user_summary[uname]['cargo_stats']
            stats['total_worked'] = sum(stats['modules'].values())

    # Prepare Email
    context = {
        'config': config,
        'user_summary': user_summary,
        'start_date': start_date,
        'end_date': end_date,
        'now': timezone.now(),
        'activities': activities if config.report_format in ['detailed', 'both'] else None
    }
    
    subject = f"Rapport d'activité quotidien - {config.name}"
    html_content = render_to_string('app_settings/emails/daily_activity_report.html', context)
    
    email = EmailMessage(
        subject,
        html_content,
        settings_email_from(),
        config.get_recipient_list()
    )
    email.content_subtype = "html"
    
    # CSV Attachment
    if config.include_attachment:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Timestamp', 'User', 'Action', 'Module', 'Description', 'IP Address'])
        
        for act in activities:
            user_str = act.username_snapshot or (act.user.username if act.user else 'System')
            writer.writerow([
                act.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                user_str,
                act.action,
                act.module,
                act.description,
                act.ip_address
            ])
        
        email.attach(f"activity_report_{config.name}_{start_date.strftime('%Y%m%d')}.csv", output.getvalue(), 'text/csv')
    
    email.send()

def settings_email_from():
    from django.conf import settings
    return getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@gestionhydro.com')
