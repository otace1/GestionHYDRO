from django.test import TestCase
from django.urls import reverse

from accounts.models import MyUser, Roles


class LoginSafetyTests(TestCase):
    def setUp(self):
        role = Roles.objects.create(idrole=13, role='Rapports')
        self.user = MyUser.objects.create_user(
            username='rapporteur', role=role, password='valid-password'
        )

    def test_timeout_page_keeps_only_local_return_path(self):
        response = self.client.get('/', {
            'reason': 'timeout', 'next': '/shydro/rapportActivite/'
        })
        self.assertContains(response, 'Votre session a expiré')
        self.assertContains(response, 'name="next" value="/shydro/rapportActivite/"')

        response = self.client.get('/', {'next': 'https://example.org/steal'})
        self.assertNotContains(response, 'name="next"')

    def test_login_uses_validated_post_destination(self):
        response = self.client.post(reverse('login'), {
            'username': 'rapporteur', 'password': 'valid-password',
            'next': '/shydro/rapportActivite/',
        })
        self.assertRedirects(response, '/shydro/rapportActivite/', fetch_redirect_response=False)

    def test_login_rejects_external_and_malformed_destinations(self):
        for destination in ('//example.org/steal', 'https://example.org/steal', '/\\example.org/steal'):
            self.client.logout()
            response = self.client.post(reverse('login'), {
                'username': 'rapporteur', 'password': 'valid-password',
                'next': destination,
            })
            self.assertNotEqual(response['Location'], destination)
            self.assertTrue(response['Location'].startswith('/'))

    def test_missing_credentials_show_generic_error(self):
        response = self.client.post(reverse('login'), {'username': 'rapporteur'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Connexion impossible')

    def test_logout_encodes_only_allowed_parameters(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('logout'), {
            'reason': 'timeout', 'next': '/shydro/rapportActivite/?page=2&tri=date',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            '/?reason=timeout&next=%2Fshydro%2FrapportActivite%2F%3Fpage%3D2%26tri%3Ddate',
        )

    def test_timeout_logout_works_after_session_has_already_expired(self):
        response = self.client.get(reverse('logout'), {
            'reason': 'timeout', 'next': '/shydro/rapportActivite/',
        })
        self.assertEqual(
            response['Location'],
            '/?reason=timeout&next=%2Fshydro%2FrapportActivite%2F',
        )
