import re

from django.test import TestCase
from django.urls import reverse

from accounts.models import MyUser, Roles


class HelpGuideTests(TestCase):
    def setUp(self):
        role = Roles.objects.create(role='Guide')
        self.user = MyUser.objects.create_user(
            username='guideuser', role=role, password='password123'
        )

    def test_guide_requires_login(self):
        response = self.client.get(reverse('help_guide'))
        self.assertEqual(response.status_code, 302)

    def test_guide_is_read_only(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(reverse('help_guide')).status_code, 405)

    def test_guide_renders_modules_and_matching_navigation(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('help_guide'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        sections = set(re.findall(r'<div id="([^"]+)" class="help-card[^\"]*help-section"', html))
        anchors = set(re.findall(r'<a href="#([^"]+)" class="toc-link"', html))
        self.assertEqual(sections, anchors)
        self.assertIn('facturation', sections)
        self.assertIn('administration', sections)
        self.assertContains(response, reverse('impressionArchives'))
        self.assertContains(response, reverse('facturations'))
