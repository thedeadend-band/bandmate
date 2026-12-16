from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from calendar_integrations.services.google import ProviderError
from player.models import Group, GroupAccessAudit, GroupMembership
from .models import (BookingContact, BookingContactActivity, BookingContactLocation, BookingContactSync,
    BookingManualOutreach, BookingJob,
    BookingEvidence, BookingGmailConnection, BookingLocation, BookingOpportunity, BookingSettings)
from .services.connections import GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE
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

    def log(self, url, day, channel='form', note=''):
        return self.client.post(url, {'action': 'log_outreach', 'contacted_on': day, 'channel': channel,
            'note': note, 'zone': 'America/Los_Angeles'})

    def test_manual_outreach_without_contact_or_gmail_and_removal(self):
        self.connection.delete()
        venue = BookingLocation.objects.create(group=self.group, name='Community festival')
        url = reverse('booking:location_detail', args=[venue.pk])
        self.assertContains(self.client.get(url), 'Log outreach')
        day = self.now.date() - timedelta(days=3)
        for _ in range(2):
            self.assertEqual(self.log(url, day).status_code, 302)
        entry = BookingManualOutreach.objects.get()
        self.assertEqual(entry.location, venue)
        self.assertIsNone(entry.contact)
        self.assertEqual(self.client.get(url).context['record'].last_manual, entry)
        directory = self.client.get(reverse('booking:locations'), {'sort': 'last_contacted', 'dir': 'desc'})
        self.assertEqual(directory.context['page'][0].pk, venue.pk)
        removal = {'action': 'remove_outreach', 'entry': entry.pk}
        self.assertEqual(self.client.post(reverse('booking:location_detail', args=[self.venue.pk]), removal).status_code, 404)
        self.assertEqual(self.client.post(url, removal).status_code, 302)
        self.assertIsNone(self.client.get(url).context['record'].last_contacted)
        self.assertFalse(BookingJob.objects.exists())

    def test_manual_opportunity_updates_location_contact_and_campaign_filters(self):
        self.connection.granted_scopes = [GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE]
        self.connection.save()
        venue_url = reverse('booking:location_detail', args=[self.venue.pk])
        url = reverse('booking:record_detail', args=['opportunities', self.event.pk])
        first = date(2025, 3, 8)
        day = date(2025, 3, 9)
        self.log(venue_url, first)
        self.assertEqual(self.client.get(url).context['record'].last_manual.contacted_on, first)
        response = self.log(url, day, 'social', 'Instagram <hello>')
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(url), 'Instagram &lt;hello&gt;')
        for page in (url, venue_url, reverse('booking:contact_detail', args=[self.contact.pk])):
            response = self.client.get(page)
            self.assertContains(response, 'Social media')
            self.assertEqual(response.context['record'].last_manual.contacted_on, day)
        other_venue = self.link(self.contact)
        other_event = BookingOpportunity.objects.create(group=self.group, venue=self.venue, contact=self.contact,
            name='Fall series', event_year=2027, event_date=date(2027, 10, 6))
        self.assertEqual(self.client.get(reverse('booking:record_detail', args=['opportunities',
            other_event.pk])).context['record'].last_manual.contacted_on, first)
        campaign = reverse('booking:campaign_new')
        self.assertEqual([row.pk for row in self.client.get(campaign, {'contacted':'never'}).context['locations']],
            [other_venue.pk])
        response = self.client.get(campaign, {'contacted':'since', 'date':day, 'zone':'Pacific/Honolulu'})
        self.assertContains(response, 'data-last="2025-03-09"')
        self.assertEqual([row.pk for row in response.context['locations']], [self.venue.pk])
        self.assertFalse(BookingContactActivity.objects.exists())
        self.assertFalse(BookingJob.objects.exists())
        self.event.refresh_from_db()
        self.assertEqual(self.event.stage, BookingOpportunity.Stage.REVIEW)

    def test_manual_history_preserves_newer_email_and_unread_state(self):
        self.enable()
        url = reverse('booking:location_detail', args=[self.venue.pk])
        old_email = self.now - timedelta(days=7)
        activity = BookingContactActivity.objects.create(group=self.group, email_key=email_key(self.contact.email),
            gmail_at=old_email, unread_inbox=True)
        self.log(url, self.now.date()-timedelta(days=10))
        self.assertEqual(self.client.get(url).context['record'].last_contacted, old_email)
        self.log(url, self.now.date()-timedelta(days=2), 'social')
        response = self.client.get(url)
        self.assertContains(response, 'Unread email')
        self.assertEqual(response.context['record'].last_manual.channel, 'social')
        activity.outreach_at = self.now
        activity.save()
        self.assertEqual(self.client.get(url).context['record'].last_contacted, self.now)
        self.client.post(self.url, {'generation': self.connection.generation, 'sync': 'disable'})
        self.assertEqual(BookingManualOutreach.objects.count(), 2)

    def test_manual_outreach_validates_local_day_permissions_and_archived_records(self):
        from datetime import datetime, timezone as tz
        url = reverse('booking:location_detail', args=[self.venue.pk])
        with patch('django.utils.timezone.now', return_value=datetime(2026, 1, 3, 2, tzinfo=tz.utc)):
            self.assertContains(self.log(url, '2026-01-03'), 'Choose today or an earlier date')
            self.assertEqual(self.log(url, '2026-01-02', 'phone').status_code, 302)
        self.log(url, '2025-01-01', 'invalid')
        self.assertEqual(BookingManualOutreach.objects.count(), 1)
        other = BookingLocation.objects.create(group=self.other, name='Unrelated')
        self.assertEqual(self.log(reverse('booking:location_detail', args=[other.pk]), '2025-01-01').status_code, 404)
        self.venue.is_archived = True
        self.venue.save()
        self.assertEqual(self.log(url, '2025-01-01').status_code, 404)
        self.assertNotContains(self.client.get(url), 'Log outreach')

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
        self.assertContains(result, 'aria-label="Booking form for Booking"')
        self.assertContains(result, 'aria-label="Contact form for Web"')
        self.assertContains(result, 'aria-label="Social media for Imported"')
        self.assertContains(result, 'aria-label="Contact page for Contact page"')
        self.assertEqual([len(r.contact_channels) for r in result.context['page']], [1] * 6 + [0, 0])
        self.assertEqual({r.name for r in result.context['page'] if not r.contact_channels}, {'Empty', 'Venue Phone'})

    def test_campaign_has_sortable_columns_and_the_same_channels_as_locations(self):
        self.connection.granted_scopes = [GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE]
        self.connection.save()
        self.contact.contact_preference = 'official_social'
        self.contact.booking_form = 'https://example.org/book'
        self.contact.save()
        self.link(BookingContact.objects.create(group=self.group, name='Form only',
            booking_form='https://example.org/other'))
        BookingEvidence.objects.create(group=self.group, record_identity=self.contact.identity,
            field_name='discovery', source_type='lead_import', import_fields={
                'contact_url': 'https://example.org/contact', 'social_media_url': 'https://instagram.com/venue'})
        response = self.client.get(reverse('booking:campaign_new'))
        self.assertEqual([row.pk for row in response.context['locations']], [self.venue.pk])
        channels = response.context['locations'][0].contact_channels
        self.assertEqual([channel['kind'] for channel in channels], ['social', 'email', 'booking_form', 'contact_page'])
        self.assertContains(response, 'href="https://instagram.com/venue"')
        self.assertContains(response, 'href="mailto:booker@example.org"')
        self.assertContains(response, 'href="https://example.org/book"')
        self.assertContains(response, 'href="https://example.org/contact"')
        self.assertContains(response, 'aria-label="Booking form for Jamie"')
        self.assertContains(response, 'aria-label="Contact page for Jamie"')
        self.assertContains(response, 'data-channels="4"')
        for key in ('selected', 'name', 'type', 'contact', 'contact_info', 'distance', 'day'):
            self.assertContains(response, f'type="button" data-sort="{key}"', count=1)

    def test_preferred_contact_page_is_independent_of_booking_form(self):
        self.contact.booking_form = 'https://example.org/book'
        self.contact.contact_preference = 'contact_page'
        self.contact.save()
        response = self.client.get(reverse('booking:locations'))
        self.assertContains(response, 'aria-label="Booking form for Jamie"')
        self.assertNotContains(response, 'Contact page for Jamie')
        self.contact.website = 'https://example.org/contact'
        self.contact.save()
        response = self.client.get(reverse('booking:locations'))
        channels = response.context['page'][0].contact_channels
        self.assertEqual([item['kind'] for item in channels], ['contact_page', 'email', 'booking_form'])
        self.assertContains(response, 'aria-label="Contact page for Jamie (preferred)"')
        self.assertContains(response, 'href="https://example.org/contact"')
        self.assertContains(response, 'href="https://example.org/book"')

    def test_location_icons_prefer_the_saved_method_and_show_each_channel_once(self):
        self.contact.booking_form = 'https://example.org/book'
        self.contact.contact_form = 'https://example.org/general'
        self.contact.facebook = 'https://facebook.com/venue'
        self.contact.instagram = 'https://instagram.com/venue'
        for preference, order in [
            ('general_form', ['contact_page', 'email', 'booking_form', 'social']),
            ('artist_form', ['booking_form', 'email', 'contact_page', 'social']),
            ('official_social', ['social', 'email', 'booking_form', 'contact_page']),
            ('public_email', ['email', 'booking_form', 'contact_page', 'social']),
            ('phone_fallback', ['email', 'booking_form', 'contact_page', 'social']),
        ]:
            with self.subTest(preference=preference):
                self.contact.contact_preference = preference
                self.contact.save()
                response = self.client.get(reverse('booking:locations'))
                channels = response.context['page'][0].contact_channels
                self.assertEqual([item['kind'] for item in channels], order)
                self.assertEqual(channels[0]['preferred'], preference != 'phone_fallback')
                self.assertContains(response, 'class="contact-channel"', count=4)
                self.assertContains(response, 'href="https://example.org/book"')
                self.assertContains(response, 'href="https://example.org/general"')
                self.assertContains(response, 'href="mailto:booker@example.org"')
                self.assertContains(response, 'href="https://facebook.com/venue"')
        self.contact.contact_preference = 'hold_no_pitch'
        self.contact.save()
        response = self.client.get(reverse('booking:locations'))
        self.assertContains(response, 'Outreach on hold', count=4)
        self.assertNotContains(response, 'href="mailto:')
        self.assertNotContains(response, 'href="https://example.org/book"')
        self.assertNotContains(response, 'href="https://example.org/general"')

    def enable(self):
        response = self.client.post(self.url, {'generation': self.connection.generation, 'sync': 'enable'})
        self.assertEqual(response.status_code, 302)
        return BookingContactSync.objects.get(connection=self.connection)

    def test_manual_refresh_is_shared_and_preserves_admin_consent_and_last_success(self):
        outreach = reverse('booking:drafts')
        self.assertContains(self.client.get(outreach), 'Gmail contact sync is off')
        self.enable()
        sync = self.run_due()
        url = reverse('booking:gmail_contact_sync_progress', args=[sync.pk, sync.generation])
        for page in (outreach, reverse('admin_home')):
            response = self.client.get(page)
            self.assertContains(response, 'Sync now', count=1)
            self.assertContains(response, url)
            self.assertContains(response, 'Last synced')
            self.assertContains(response, 'data-local-time')
            self.assertContains(response, 'booking/contact_sync.js')
        member = User.objects.create_user('bandmate')
        GroupMembership.objects.create(group=self.group, user=member)
        self.client.force_login(member)
        self.assertEqual(self.client.post(self.url, {'generation': 1, 'sync': 'disable'}).status_code, 404)
        self.assertContains(self.client.get(outreach), 'Sync now')
        status = self.client.get(url)
        self.assertIn('no-store', status['Cache-Control'])
        self.assertEqual(status.json()['state'], 'idle')
        for _ in range(2):
            response = self.client.post(url, HTTP_ACCEPT='application/json')
            self.assertEqual(response.json()['state'], 'queued')
            self.assertEqual(response.json()['synced_at'], status.json()['synced_at'])
        self.assertEqual(GroupAccessAudit.objects.filter(actor=member, action='booking.gmail.contact_sync_requested').count(), 1)
        sync.refresh_from_db()
        self.assertEqual(sync.approved_by, self.admin)
        self.assertLessEqual(sync.next_run_at, timezone.now())
        # A manual check queries recent activity even if Gmail reports an unchanged history ID.
        self.run_due()
        self.assertEqual(len(self.queries), 2)
        self.assertIn('after:', self.queries[-1])
        self.assertEqual(self.client.get(url).json()['state'], 'idle')

    def test_sync_progress_is_band_and_authorization_scoped(self):
        sync = self.enable()
        url = reverse('booking:gmail_contact_sync_progress', args=[sync.pk, sync.generation])
        BookingSettings.objects.create(group=self.other, enabled=True)
        session = self.client.session
        session['active_group_id'] = self.other.pk
        session.save()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        session['active_group_id'] = self.group.pk
        session.save()
        self.connection.generation += 1
        self.connection.save()
        self.assertEqual(self.client.post(url).status_code, 404)
        self.connection.generation -= 1
        self.connection.save()
        self.client.post(self.url, {'generation': self.connection.generation, 'sync': 'disable'})
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertFalse(BookingContactSync.objects.exists())

    def test_live_progress_counts_pages_without_exposing_checkpoint_or_restarting(self):
        sync = self.enable()
        url = reverse('booking:gmail_contact_sync_progress', args=[sync.pk, sync.generation])
        self.assertContains(self.client.get(reverse('booking:drafts')), 'Waiting for the Booking worker')
        self.mail = {str(i): self.metadata(['SENT'], i, To=self.contact.email) for i in range(12)}
        self.pages = {'': {'messages': [{'id': key} for key in self.mail], 'nextPageToken': 'private-cursor'}}
        sync = self.run_due()
        status = self.client.get(url)
        self.assertEqual(status.json()['state'], 'running')
        self.assertTrue(status.json()['busy'])
        self.assertEqual((status.json()['completed'], status.json()['total']), (0, 1))
        self.assertIn('12 message checks', status.json()['label'])
        for secret in ('private-cursor', self.contact.email, email_key(self.contact.email), self.connection.mailbox):
            self.assertNotContains(status, secret)
        self.assertEqual(self.client.post(url, HTTP_ACCEPT='application/json').json(), status.json())
        self.assertEqual(BookingContactSync.objects.get().checkpoint, sync.checkpoint)
        self.run_due()
        self.assertEqual(self.client.get(url).json()['state'], 'idle')
        self.assertEqual(BookingContactActivity.objects.get().gmail_at, self.now)

    def test_address_progress_advances_across_worker_turns_and_stalls_are_visible(self):
        sync = self.enable()
        url = reverse('booking:gmail_contact_sync_progress', args=[sync.pk, sync.generation])
        BookingContactSync.objects.filter(pk=sync.pk).update(next_run_at=self.now - timedelta(minutes=5))
        self.assertIn('longer than usual', self.client.get(url).json()['label'])
        self.run_due()
        BookingContact.objects.bulk_create([BookingContact(group=self.group, name=f'Booker {i}',
            email=f'booker{i}@example.org') for i in range(65)])
        self.run_due()
        status = self.client.get(url).json()
        self.assertEqual((status['state'], status['completed'], status['total']), ('running', 65, 66))
        self.run_due()
        self.assertEqual(self.client.get(url).json()['state'], 'idle')
        self.assertEqual(BookingContactActivity.objects.count(), 66)
        self.assertFalse(any(self.contact.email in query for query in self.queries[1:]))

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
        sync = BookingContactSync.objects.get()
        self.assertEqual(sync.error_code, 'google_transport')
        url = reverse('booking:gmail_contact_sync_progress', args=[sync.pk, sync.generation])
        self.assertEqual(self.client.get(url).json()['state'], 'error')
        self.assertRedirects(self.client.post(url, {'source': 'settings'}), reverse('admin_home') + '#gmail-settings',
            fetch_redirect_response=False)
        self.assertEqual(BookingContactSync.objects.get().checkpoint, sync.checkpoint)
        self.run_due()
        self.assertEqual(len(self.queries), 2)
        activity.refresh_from_db()
        self.assertFalse(activity.unread_inbox)
        self.assertEqual(activity.gmail_at, self.now - timedelta(days=1))
