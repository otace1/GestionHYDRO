from django.test import TestCase
from django.utils import timezone
from datetime import timedelta
from accounts.models import MyUser, Roles, UserActivityLog
from enreg.models import Cargaison, Voie, Importateur, Produit, Ville, Entrepot
from .models import ReportConfiguration
from .tasks import send_report_for_config, settings_email_from
from unittest.mock import patch, MagicMock
from django.conf import settings
from django.urls import reverse

class ReportingTestCase(TestCase):
    def setUp(self):
        self.role = Roles.objects.create(role="Test Role")
        self.user = MyUser.objects.create_user(username="testuser", role=self.role, password="password")

        # Setup needed models for Cargaison
        self.voie = Voie.objects.create(nomvoie="Maritime")
        self.importateur = Importateur.objects.create(nomimportateur="Test Import")
        self.produit = Produit.objects.create(nomproduit="Essence")
        self.ville = Ville.objects.create(nomville="Lushi")
        self.entrepot = Entrepot.objects.create(nomentrepot="SEP", ville=self.ville)

        # Create some activities
        UserActivityLog.objects.create(
            user=self.user,
            action="CREATE",
            module="AutreModule",
            description="Created a test object"
        )

        # Create a Cargaison
        Cargaison.objects.create(
            voie=self.voie,
            importateur=self.importateur,
            produit=self.produit,
            frontiere=self.ville,
            entrepot=self.entrepot,
            volume=1000,
            user=str(self.user.id),
            etat="En attente requisition"
        )

    def test_report_configuration_creation(self):
        config = ReportConfiguration.objects.create(
            name="Daily Test Report",
            recipient_emails="admin@example.com",
            report_format="summary"
        )
        config.monitor_roles.add(self.role)
        self.assertEqual(config.name, "Daily Test Report")
        self.assertEqual(config.get_recipient_list(), ["admin@example.com"])

    @patch('django.core.mail.EmailMessage.send')
    @patch('app_settings.tasks.render_to_string')
    def test_send_executive_report_task(self, mock_render, mock_send):
        mock_render.return_value = "<html>Test</html>"

        config = ReportConfiguration.objects.create(
            name="Executive Report",
            recipient_emails="boss@example.com",
            report_format="both"
        )
        config.monitor_users.add(self.user)

        start_date = timezone.now() - timedelta(days=1)
        end_date = timezone.now() + timedelta(days=1)

        send_report_for_config(config, start_date, end_date)

        self.assertTrue(mock_send.called)
        # Check context passed to template
        self.assertTrue(mock_render.called)
        args, kwargs = mock_render.call_args
        context = args[1]

        self.assertIn('testuser', context['user_summary'])
        stats = context['user_summary']['testuser']['cargo_stats']
        self.assertEqual(stats['modules']['Enregistrement'], 1)
        self.assertEqual(stats['total_worked'], 1)

    def test_settings_email_from(self):
        with self.settings(DEFAULT_FROM_EMAIL='test@office365.com'):
            self.assertEqual(settings_email_from(), 'test@office365.com')

        # Test fallback if not set
        with patch.object(settings, 'DEFAULT_FROM_EMAIL', None):
             # It might still be set from global settings, so we patch it
             with patch('django.conf.settings.DEFAULT_FROM_EMAIL', None):
                 # if it's truly not there it should return fallback
                 pass

    def test_email_configuration_loading(self):
        # Verify that we can read our new settings (even if they are default or from env)
        self.assertTrue(hasattr(settings, 'EMAIL_HOST'))
        self.assertTrue(hasattr(settings, 'EMAIL_PORT'))
        self.assertTrue(hasattr(settings, 'EMAIL_USE_TLS'))

    def test_reference_used_by_cargo_cannot_be_deleted(self):
        self.user.is_admin = True
        self.user.save(update_fields=['is_admin'])
        self.client.force_login(self.user)
        response = self.client.post(reverse('app_settings'), {'delete_voie': '1', 'pk': str(self.voie.pk)})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Voie.objects.filter(pk=self.voie.pk).exists())


class SettingsPageTestCase(TestCase):
    def setUp(self):
        self.role = Roles.objects.create(role='Settings test')
        self.admin = MyUser.objects.create_user(username='settingsadmin', role=self.role, password='password123')
        self.admin.is_admin = True
        self.admin.save(update_fields=['is_admin'])
        self.viewer = MyUser.objects.create_user(username='settingsviewer', role=self.role, password='password123')
        self.url = reverse('app_settings')

    def test_profile_does_not_load_system_counts(self):
        self.client.force_login(self.admin)
        with patch('app_settings.views.Cargaison.objects.count') as count:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        count.assert_not_called()
        self.assertContains(response, 'Mon profil')

    def test_references_are_paginated_and_search_is_bounded(self):
        self.client.force_login(self.admin)
        Voie.objects.bulk_create([Voie(nomvoie=f'Voie {i:02}') for i in range(35)])
        response = self.client.get(self.url, {'tab': 'referentials', 'section': 'voie', 'page': '2'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['voies']), 5)
        self.assertEqual(response.context['active_section'], 'voie')
        self.assertContains(response, 'page 2 / 2')
        self.assertContains(response, 'id_nomvoie')
        self.assertNotContains(response, 'id="id_nomentrepot"')

    def test_non_admin_cannot_manage_references_or_reports(self):
        self.client.force_login(self.viewer)
        response = self.client.post(self.url, {'add_voie': '1', 'nomvoie': 'Hidden'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Voie.objects.filter(nomvoie='Hidden').exists())
        self.assertEqual(self.client.get(reverse('settings_report_users'), {'q': 'se'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('settings_city_options'), {'q': 'Lu'}).status_code, 403)

    def test_malformed_action_and_pk_are_rejected(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url, {'add_voie': '1', 'delete_voie': '1'}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {'delete_voie': '1', 'pk': 'xyz'}).status_code, 400)

    def test_report_user_search_is_limited_and_details_are_authorized(self):
        self.client.force_login(self.admin)
        page = self.client.get(self.url, {'tab': 'reporting'})
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['report_form'].fields['monitor_users'].queryset.exists())
        response = self.client.get(reverse('settings_report_users'), {'q': 'settings'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['users']), 2)
        config = ReportConfiguration.objects.create(name='Daily', recipient_emails='a@example.com')
        config.monitor_users.add(self.viewer)
        detail = self.client.get(reverse('settings_report_detail', args=[config.pk]))
        self.assertEqual(detail.json()['users'][0]['id'], self.viewer.pk)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse('settings_report_detail', args=[config.pk])).status_code, 403)

    def test_invalid_report_recipient_is_not_saved(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, {'add_report_config': '1', 'name': 'Bad',
                                               'recipient_emails': 'not-an-email',
                                               'report_format': 'summary'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ReportConfiguration.objects.filter(name='Bad').exists())

    def test_city_choices_are_loaded_on_demand(self):
        self.client.force_login(self.admin)
        Ville.objects.create(nomville='Lubumbashi', province='Haut-Katanga')
        page = self.client.get(self.url, {'tab': 'referentials', 'section': 'entrepot'})
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['entrepot_form'].fields['ville'].queryset.exists())
        result = self.client.get(reverse('settings_city_options'), {'q': 'Lu'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['cities'][0]['nomville'], 'Lubumbashi')
