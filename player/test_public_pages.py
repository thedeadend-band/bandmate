from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse


class PublicPagesTests(TestCase):
    def test_signed_out_home_links_to_privacy_and_keeps_band_pages_private(self):
        response = self.client.get('/')

        self.assertContains(response, '<h1>BandMate</h1>', html=True)
        self.assertContains(response, '<a href="/privacy/">Privacy Policy</a>', html=True)
        self.assertContains(response, 'Google Calendar')
        self.assertContains(response, 'Gmail')
        self.assertRedirects(self.client.get(reverse('setlist_list')), '/login/?next=/setlists/')

    @override_settings(BANDMATE_PRIVACY_EMAIL='privacy@example.com')
    def test_privacy_available_without_sign_in_or_group_membership(self):
        response = self.client.get('/privacy/')

        self.assertContains(response, 'Limited Use requirements')
        self.assertContains(response, 'Imported email retention')
        self.assertContains(response, 'mailto:privacy@example.com')
        self.assertEqual(self.client.head('/privacy/').status_code, 200)

        self.client.force_login(User.objects.create_user(username='no-band'))
        self.assertContains(self.client.get('/privacy/'), 'BandMate Privacy Policy')
