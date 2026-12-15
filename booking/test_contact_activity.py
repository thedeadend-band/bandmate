from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from calendar_integrations.services.google import ProviderError
from player.models import Group, GroupMembership
from .models import (BookingContact, BookingContactActivity, BookingContactLocation, BookingContactSync,
    BookingEvidence, BookingGmailConnection, BookingLocation, BookingOpportunity, BookingSettings)
from .services.connections import GMAIL_READ_SCOPE
from .services.contact_activity import email_key
from .services.jobs import process_batch


class ContactActivityTests(TestCase):
    def setUp(self):
        self.group = Group.objects.create(name='Local')
        self.other = Group.objects.create(name='Other')
        self.admin = User.objects.create_user('admin', is_staff=True)
        GroupMembership.objects.create(group=self.group, user=self.admin)
        BookingSettings.objects.create(group=self.group, enabled=True)
        self.client.force_login(self.admin)
        session = self.client.session
        session['active_group_id'] = self.group.pk
        session.save()
        self.connection = BookingGmailConnection.objects.create(group=self.group, mailbox='band@example.org',
            is_connected=True, connected_by=self.admin, granted_scopes=[GMAIL_READ_SCOPE],
            oauth_client_id='client', oauth_secret_ciphertext='secret',
            oauth_redirect_uri='https://band.example/booking/gmail/callback/')
        self.contact = BookingContact.objects.create(group=self.group, name='Jamie', email='booker@example.org')
        self.venue = self.link(self.contact)
        self.event = BookingOpportunity.objects.create(group=self.group, name='Summer sounds',
            venue=self.venue, contact=self.contact, event_year=2027, event_date=date(2027, 7, 5))
        self.url = reverse('booking:gmail_contact_sync')
        self.history = '123'
        self.pages = {}
        self.mail = {}
        self.queries = []
        self.now = timezone.now().replace(microsecond=0)

    def link(self, contact):
        venue = BookingLocation.objects.create(group=self.group, name='Venue ' + contact.name)
        BookingContactLocation.objects.create(group=self.group, location=venue, contact=contact)
        return venue

    def test_location_checks_only_for_digital_channels(self):
        for name, fields in [('Phone', {'phone': '555-1234', 'website': 'https://example.org/'}),
                             ('Booking', {'booking_form': 'https://example.org/form'}),
                             ('Web', {'contact_form': 'https://example.org/contact'}),
                             ('Social', {'facebook': 'https://facebook.com/example'}),
                             ('Imported', {}), ('Contact page', {})]:
            contact = BookingContact.objects.create(group=self.group, name=name, **fields)
            self.link(contact)
            if not fields:
                key = 'social_media_url' if name == 'Imported' else 'contact_url'
                BookingEvidence.objects.create(group=self.group, record_identity=contact.identity, field_name='discovery',
                    source_type='lead_import', import_fields={key: 'https://example.com/channel'})
        BookingLocation.objects.create(group=self.group, name='Empty')
        result = self.client.get(reverse('booking:locations'), {'sort': 'contact_info', 'dir': 'desc'})
        self.assertContains(result, 'Contact Info')
        self.assertContains(result, 'class="contact-channel"', count=6)
        self.assertContains(result, 'aria-label="Social media for Imported"')
        self.assertContains(result, 'aria-label="Contact page for Contact page"')
        self.assertEqual([len(r.contact_channels) for r in result.context['page']], [1] * 6 + [0, 0])
        self.assertEqual({r.name for r in result.context['page'] if not r.contact_channels}, {'Empty', 'Venue Phone'})

    def test_location_icons_prefer_the_saved_method_and_show_each_channel_once(self):
        self.contact.booking_form = 'https://example.org/book'
        self.contact.contact_form = 'https://example.org/general'
        self.contact.facebook = 'https://facebook.com/venue'
        self.contact.instagram = 'https://instagram.com/venue'
        for preference, order, form in [
            ('general_form', ['form', 'email', 'social'], 'general'),
            ('artist_form', ['form', 'email', 'social'], 'book'),
            ('official_social', ['social', 'email', 'form'], 'book'),
            ('public_email', ['email', 'form', 'social'], 'book'),
            ('phone_fallback', ['email', 'form', 'social'], 'book'),
        ]:
            with self.subTest(preference=preference):
                self.contact.contact_preference = preference
                self.contact.save()
                response = self.client.get(reverse('booking:locations'))
                channels = response.context['page'][0].contact_channels
                self.assertEqual([item['kind'] for item in channels], order)
                self.assertEqual(channels[0]['preferred'], preference != 'phone_fallback')
                self.assertContains(response, 'class="contact-channel"', count=3)
                self.assertContains(response, f'href="https://example.org/{form}"')
                self.assertContains(response, 'href="mailto:booker@example.org"')
                self.assertContains(response, 'href="https://facebook.com/venue"')
        self.contact.contact_preference = 'hold_no_pitch'
        self.contact.save()
        response = self.client.get(reverse('booking:locations'))
        self.assertContains(response, 'Outreach on hold', count=3)
        self.assertNotContains(response, 'href="mailto:')
        self.assertNotContains(response, 'href="https://example.org/book"')

    def enable(self):
        response = self.client.post(self.url, {'generation': self.connection.generation, 'sync': 'enable'})
        self.assertEqual(response.status_code, 302)
        return BookingContactSync.objects.get(connection=self.connection)

    def provider(self, url, **kwargs):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.path.endswith('/token'):
            return {'access_token': 'test'}
        if parts.path.endswith('/profile'):
            return {'emailAddress': self.connection.mailbox, 'historyId': self.history}
        if parts.path.endswith('/messages'):
            self.queries.append(query['q'][0])
            return self.pages.get(query.get('pageToken', [''])[0], {})
        self.assertEqual(query['format'], ['metadata'])
        self.assertEqual(query['metadataHeaders'], ['From', 'To', 'Cc', 'Bcc'])
        self.assertEqual(query['fields'], ['internalDate,labelIds,payload(headers)'])
        return self.mail[parts.path.split('/')[-1]]

    def run_due(self):
        BookingContactSync.objects.filter(connection=self.connection).update(next_run_at=timezone.now())
        with patch('booking.services.gmail.gmail_refresh_parameters', return_value={}), \
                patch('booking.services.gmail.http_json', side_effect=self.provider):
            process_batch()
        sync = BookingContactSync.objects.get(connection=self.connection)
        self.assertEqual(sync.error_code, '')
        return sync

    def metadata(self, labels, days, **headers):
        return {'internalDate': str(int((self.now - timedelta(days=days)).timestamp() * 1000)), 'labelIds': labels,
            'payload': {'headers': [{'name': key, 'value': value} for key, value in headers.items()]}}

    def test_history_unread_and_recent_outgoing_on_all_pages(self):
        self.assertContains(self.client.get(reverse('admin_home')), 'Enable contact sync')
        self.enable()
        BookingContact.objects.create(group=self.other, email='private@example.org', name='Other')
        self.mail = {
            'received': self.metadata(['INBOX', 'UNREAD'], 3, From='Jamie <BOOKER@example.org>'),
            'sent': self.metadata(['SENT'], 2, Cc=self.contact.email),
            'archived': self.metadata(['UNREAD'], 5, From=self.contact.email),
            'copy': self.metadata(['INBOX'], 1, From='someone@example.org', To=self.contact.email),
            'draft': self.metadata(['DRAFT'], 0, To=self.contact.email),
        }
        self.pages = {'': {'messages': [{'id': 'received'}, {'id': 'archived'}], 'nextPageToken': 'two'},
                      'two': {'messages': [{'id': key} for key in ('sent', 'copy', 'draft')]}}
        sync = self.run_due()
        self.assertIsNotNone(sync.synced_at)
        self.assertIn('from:"booker@example.org"', self.queries[0])
        self.assertNotIn('private@example.org', self.queries[0])
        expected = self.now - timedelta(days=2)
        for kind, record in [('locations', self.venue), ('contacts', self.contact), ('opportunities', self.event)]:
            directory = self.client.get(reverse('booking:directory', args=[kind]), {'sort': 'last_contacted'})
            self.assertEqual(directory.context['page'][0].last_contacted, expected)
            self.assertContains(directory, 'data-date-only')
            detail = self.client.get(reverse('booking:record_detail', args=[kind, record.pk]))
            for response in (directory, detail):
                self.assertContains(response, 'Date Last Contacted')
                self.assertContains(response, 'Unread email from this contact')
        self.run_due()
        self.assertEqual(len(self.queries), 2)
        self.history = '124'
        self.mail['received']['labelIds'] = ['INBOX']
        self.run_due()
        self.assertIn('after:', self.queries[-1])
        activity = BookingContactActivity.objects.get()
        self.assertEqual(activity.gmail_at, expected)
        self.assertFalse(activity.unread_inbox)
        self.contact.email = 'different@example.org'
        self.contact.save()
        self.assertIsNone(self.client.get(reverse('booking:locations')).context['page'][0].last_contacted)
        self.pages = {}
        self.run_due()
        self.assertIn('from:"different@example.org"', self.queries[-1])
        self.assertNotIn('after:', self.queries[-1])

    def test_later_inbound_and_outreach_fallback_on_disconnect(self):
        self.enable()
        old = self.now - timedelta(days=10)
        activity = BookingContactActivity.objects.create(group=self.group, email_key=email_key(self.contact.email),
            outreach_at=old)
        self.pages = {'': {'messages': [{'id': 'new'}]}}
        self.mail = {'new': self.metadata(['INBOX', 'UNREAD'], 0, From=self.contact.email)}
        self.run_due()
        self.assertEqual(self.client.get(reverse('booking:locations')).context['page'][0].last_contacted, self.now)
        self.client.post(reverse('booking:gmail_disconnect'))
        self.assertFalse(BookingContactSync.objects.exists())
        activity.refresh_from_db()
        self.assertFalse(activity.unread_inbox)
        self.assertIsNone(activity.gmail_at)
        self.assertEqual(self.client.get(reverse('booking:locations')).context['page'][0].last_contacted, old)

    def test_authorization_and_connection_changes(self):
        self.assertEqual(self.client.post(self.url, {'generation': 0, 'sync': 'enable'}).status_code, 400)
        with patch('booking.services.gmail.http_json') as http:
            process_batch()
            self.enable()
            self.admin.is_staff = False
            self.admin.save()
            self.assertEqual(self.client.post(self.url, {'generation': 1, 'sync': 'enable'}).status_code, 404)
            process_batch()
        http.assert_not_called()
        self.assertEqual(BookingContactSync.objects.get().error_code, 'authorization_changed')

    def test_partial_scan_keeps_previous_state_and_resumes_after_error(self):
        self.enable()
        activity = BookingContactActivity.objects.create(group=self.group, email_key=email_key(self.contact.email),
            gmail_at=self.now - timedelta(days=15), unread_inbox=True)
        self.pages = {'': {'messages': [{'id': 'sent'}], 'nextPageToken': 'more'}}
        self.mail = {'sent': self.metadata(['SENT'], 1, To=self.contact.email)}
        def failing(url, **kwargs):
            if 'pageToken=more' in url:
                raise ProviderError('google_transport')
            return self.provider(url, **kwargs)
        with patch('booking.services.gmail.gmail_refresh_parameters', return_value={}), \
                patch('booking.services.gmail.http_json', side_effect=failing):
            process_batch()
        activity.refresh_from_db()
        self.assertTrue(activity.unread_inbox)
        self.assertEqual(BookingContactSync.objects.get().error_code, 'google_transport')
        self.run_due()
        self.assertEqual(len(self.queries), 2)
        activity.refresh_from_db()
        self.assertFalse(activity.unread_inbox)
        self.assertEqual(activity.gmail_at, self.now - timedelta(days=1))
