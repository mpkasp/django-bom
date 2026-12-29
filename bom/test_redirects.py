from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import TestCase, override_settings
from django.urls import reverse

from bom import constants
from bom.helpers import create_some_fake_parts, create_user_and_organization


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class RedirectBackTest(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.profile.role = constants.ROLE_TYPE_ADMIN
        self.profile.save()
        self.client.force_login(self.user, backend='django.contrib.auth.backends.ModelBackend')
        self.home = reverse('bom:home')
        self.page = f"http://testserver{reverse('bom:settings')}"

    def assert_goes_back_only_within_the_site(self, url):
        for referer, expected in ((self.page, self.page), ('https://elsewhere.example/page', self.home), (None, self.home)):
            with self.subTest(url=url, referer=referer):
                headers = {'referer': referer} if referer else {}
                response = self.client.post(url, headers=headers)
                self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_after_an_action(self):
        self.assert_goes_back_only_within_the_site(reverse('bom:part-class-create-starter'))

    def test_after_an_error(self):
        self.assert_goes_back_only_within_the_site(reverse('bom:part-upload-bom', kwargs={'part_id': 0}))

    def test_after_a_refused_permission(self):
        self.profile.role = constants.ROLE_TYPE_VIEWER
        self.profile.save()
        self.assert_goes_back_only_within_the_site(reverse('bom:part-class-create-starter'))


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TableSorterTest(TestCase):
    def test_pages_load_it_from_this_site(self):
        user, organization = create_user_and_organization()
        profile = user.bom_profile(organization=organization)
        profile.role = constants.ROLE_TYPE_ADMIN
        profile.save()
        part = create_some_fake_parts(organization)[0]
        self.client.force_login(user, backend='django.contrib.auth.backends.ModelBackend')
        for url in (reverse('bom:settings'), reverse('bom:part-info', kwargs={'part_id': part.id})):
            response = self.client.get(url)
            self.assertNotContains(response, 'cdnjs.cloudflare.com')
            for name in ('jquery.tablesorter.min.js', 'jquery.tablesorter.widgets.min.js'):
                self.assertContains(response, f'bom/js/{name}')
                self.assertIsNotNone(finders.find(f'bom/js/{name}'))
