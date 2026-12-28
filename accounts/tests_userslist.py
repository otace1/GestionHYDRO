from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import AffectationLaboratoire, ListeLaboratoire, MyUser, Roles
from enreg.models import Ville


class UsersListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_role = Roles.objects.create(role='Administrateur')
        cls.other_role = Roles.objects.create(role='Opérateur')
        cls.admin = MyUser.objects.create_user('admin_list', cls.admin_role, 'test-password')
        cls.other = MyUser.objects.create_user('other_list', cls.other_role, 'test-password')
        cls.admin.role_id = 1
        cls.admin.save(update_fields=['role'])

    def test_list_is_restricted_to_administrators(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('userslist')).status_code, 403)
        self.assertEqual(self.client.post(reverse('listeutilisateursResponse')).status_code, 403)

    def test_pagination_and_malformed_filters_are_bounded(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('userslist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('usersadd')).status_code, 200)
        self.assertEqual(self.client.get(reverse('edit', args=[self.other.pk])).status_code, 200)
        response = self.client.post(reverse('listeutilisateursResponse'), {
            'draw': 'bad', 'start': '-500', 'length': '-1', 'role': '',
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['draw'], 1)
        self.assertEqual(data['recordsTotal'], 2)
        self.assertEqual(len(data['data']), 2)
        self.assertEqual(self.client.post(reverse('listeutilisateursResponse'), {'role': 'abc'}).status_code, 400)
        self.assertEqual(self.client.post(reverse('listeutilisateursResponse'), {'role': '9' * 50}).status_code, 400)

    def test_multiple_laboratories_do_not_duplicate_users(self):
        city = Ville.objects.create(nomville='Testville', province='Test')
        for name in ('Labo A', 'Labo B'):
            laboratory = ListeLaboratoire.objects.create(denominationLaboratoire=name)
            AffectationLaboratoire.objects.create(userId=self.other, idLaboratoire=laboratory, ville=city)
        self.client.force_login(self.admin)
        data = self.client.post(reverse('listeutilisateursResponse'), {'lab_only': 'true'}).json()
        self.assertEqual(data['recordsFiltered'], 1)
        self.assertEqual(len(data['data']), 1)
        self.assertEqual(data['data'][0]['lab_name'], 'Labo A')

    def test_destructive_actions_require_post_and_admin(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('delete_user', args=[self.other.pk])).status_code, 405)
        self.assertEqual(self.client.get(reverse('createToken', args=[self.other.pk])).status_code, 405)
        self.assertEqual(self.client.post(reverse('toggle_user_status'), {
            'user_id': self.admin.pk, 'status': 'false',
        }).status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('affectationrole'), {
            'dataRow': self.admin.pk, 'role': self.other_role.pk,
        }).status_code, 403)

    def test_status_change_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        response = client.post(reverse('toggle_user_status'), {
            'user_id': self.other.pk, 'status': 'false',
        })
        self.assertEqual(response.status_code, 403)
        self.other.refresh_from_db()
        self.assertTrue(self.other.is_active)

    def test_assignment_requests_validate_role_and_city(self):
        laboratory = ListeLaboratoire.objects.create(denominationLaboratoire='Labo test')
        self.client.force_login(self.admin)
        response = self.client.post(reverse('affectationlabo'), {
            'dataRow': self.other.pk, 'laboratoire': laboratory.pk,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('ville', response.json()['error'])
        response = self.client.post(reverse('affectationrole'), {
            'dataRow': self.other.pk, 'role': self.admin_role.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.other.refresh_from_db()
        self.assertEqual(self.other.role_id, self.admin_role.pk)
        self.assertEqual(self.client.post(reverse('affectationrole'), {
            'dataRow': self.admin.pk, 'role': self.other_role.pk,
        }).status_code, 400)
