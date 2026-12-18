import base64
import json
import tempfile
import uuid
from datetime import date, timedelta
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models.deletion import ProtectedError
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from bandmate.credential_vault import seal
from calendar_integrations.models import BandmateLocalCalendar, LocalEvent, GroupCalendarRole, CalendarWriteOperation, CalendarGoogleAccount, ConnectedCalendar
from calendar_integrations.services.google import ProviderError
from player.models import Group, GroupMembership
from .models import (BookingCampaign, BookingContactActivity, BookingSettings, BookingMembershipRole, BookingGmailConnection, BookingOpenAICredential,
    BookingContact, BookingContactLocation, BookingLocation, BookingOpportunity, BookingDraft, BookingTemplateVersion, BookingEmailTemplate,
    BookingOutreachMessage, BookingJob, BookingSuppression, BookingReply, BookingConversationReference,
    BookingAIUsage, BookingBudgetReservation, BookingCalendarPublication, BookingResearchRun)
from .services.connections import GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE, GMAIL_COMPOSE_SCOPE
from .services.outreach import compose, save_template, snapshot, fingerprint, approve_send, queue_read
from .services.jobs import process_batch
from .services.mail_delivery import matches_raw
from .services.research_jobs import new_preview, confirm_preview
from .services.imports import purge_messages
from .services.records import digest


@override_settings(BOOKING_OPENAI_MODELS=('test-model',),
    BOOKING_AI_PRICING={'test-model': {'input': '1', 'output': '2', 'version': 'test'}})
class OutreachTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = Group.objects.create(name='Band A'), Group.objects.create(name='Band B')
        cls.manager = User.objects.create_user('outreach-manager', is_staff=True)
        cls.editor = User.objects.create_user('outreach-editor')
        cls.viewer = User.objects.create_user('outreach-viewer')
        cls.staff = User.objects.create_user('outreach-staff', is_staff=True)
        for group in (cls.a, cls.b):
            BookingSettings.objects.create(group=group, enabled=True, ai_enabled=True, ai_model='test-model',
                monthly_budget_usd=10, daily_request_limit=10)
            for user, role in [(cls.manager, 'booking_manager'), (cls.editor, 'booking_editor'), (cls.viewer, 'booking_viewer')]:
                membership = GroupMembership.objects.create(group=group, user=user)
                BookingMembershipRole.objects.create(membership=membership, role=role)
            contact = BookingContact.objects.create(group=group, name='Booker', email=f'booker{group.pk}@example.com')
            venue = BookingLocation.objects.create(group=group, name='Summer Stage')
            BookingContactLocation.objects.create(group=group, contact=contact, location=venue)
            BookingOpportunity.objects.create(group=group, name='Summer concert', event_year=2027,
                contact=contact, venue=venue, stage='confirmed', event_date=date(2027, 7, 10))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        vault = Path(self.temp.name)/'key'
        vault.write_bytes(Fernet.generate_key()); vault.chmod(0o600)
        config = override_settings(BANDMATE_SECRET_KEY_FILE=str(vault)); config.enable(); self.addCleanup(config.disable)
        for group in (self.a, self.b):
            BookingGmailConnection.objects.create(group=group, mailbox=f'band{group.pk}@example.com',
                oauth_client_id=f'client-{group.pk}',
                oauth_secret_ciphertext=seal(group.pk, 'gmail-oauth-client', f'oauth-secret-{group.pk}'),
                oauth_redirect_uri='https://bandmate.example/booking/gmail/callback/',
                refresh_ciphertext=seal(group.pk, 'gmail-refresh', f'refresh-{group.pk}'),
                is_connected=True, granted_scopes=[GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE])
            BookingOpenAICredential.objects.create(group=group, key_ciphertext=seal(group.pk, 'booking-openai', f'ai-{group.pk}'),
                fingerprint=digest(str(group.pk)), test_status='succeeded', available_models=['test-model'])
        self.login()

    def login(self, user=None, group=None):
        self.client.force_login(user or self.manager)
        session = self.client.session; session['active_group_id'] = (group or self.a).pk; session.save()

    def draft(self, group=None):
        group = group or self.a
        opportunity = BookingOpportunity.objects.get(group=group)
        draft = compose(group, self.editor, opportunity, {'contact': opportunity.contact})
        draft.subject = 'Booking inquiry'
        draft.body = 'Hello Booker,\n\nWe are ' + group.name + '.\n\nThank you.'
        draft.save()
        return draft

    def approved(self, draft=None):
        draft = draft or self.draft()
        account = BookingGmailConnection.objects.get(group=draft.group)
        return approve_send(draft.group, self.manager, draft.pk, draft.revision,
            fingerprint(snapshot(draft, account.mailbox)), uuid.uuid4(), account.generation)

    def http(self, url, **kwargs):
        if url.endswith('/token'):
            return {'access_token': 'access-token'}
        if url.endswith('/profile'):
            return {'emailAddress': f'band{self.a.pk}@example.com'}
        if url.endswith('/messages/send'):
            return {'id': 'gmail-sent-1', 'threadId': 'gmail-thread-1'}
        raise AssertionError('Unexpected provider request')

    def sent(self):
        message = self.approved()
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        message.refresh_from_db()
        self.assertEqual(message.status, 'sent', message.error_code)
        return message

    def campaign_data(self, *locations, action='send'):
        return {'operation_key': uuid.uuid4(), 'name': 'Tour 2027', 'locations': [row.pk for row in locations],
            'year': 2027, 'subject': '{{band_name}} at {{venue_name}}',
            'body': '<p>Hello <strong>{{contact_name}}</strong></p>', 'is_html': 'True', 'action': action}

    def campaign_location(self, name='City Days', email='festival@example.com', **fields):
        location = BookingLocation.objects.create(group=self.a, name=name, location_type='festival', **fields)
        contact = BookingContact.objects.create(group=self.a, name='Jules', email=email)
        BookingContactLocation.objects.create(group=self.a, location=location, contact=contact)
        return location

    def campaign_preview(self, data):
        response = self.client.post(reverse('booking:campaign_new'), data)
        self.assertEqual(response.status_code, 302, str(response.context['form'].errors) if response.status_code == 200 else '')
        page = self.client.get(response.url)
        self.assertTemplateUsed(page, 'booking/campaign_review.html')
        return response.url.split('?')[0], {'action': 'approve', 'token': page.context['token'],
            'confirm': data['action'] + '_exact_campaign'}

    def test_gmail_daily_limit_is_admin_only_per_band_and_independent_of_oauth(self):
        url = reverse('admin_home')
        self.assertContains(self.client.get(url), 'name="gmail_daily_send_limit" value="100"')
        data = {'action': 'gmail_sending', 'gmail_daily_send_limit': 7}
        self.login(self.editor)
        self.assertIn(self.client.post(url, data).status_code, (302, 403, 404))
        self.assertEqual(BookingSettings.objects.get(group=self.a).gmail_daily_send_limit, 100)
        self.login()
        self.client.post(url, {**data, 'gmail_daily_send_limit': 0})
        self.assertEqual(BookingSettings.objects.get(group=self.a).gmail_daily_send_limit, 100)
        self.assertRedirects(self.client.post(url, data), url + '#gmail-settings', fetch_redirect_response=False)
        self.assertEqual(BookingSettings.objects.get(group=self.a).gmail_daily_send_limit, 7)
        self.assertEqual(BookingSettings.objects.get(group=self.b).gmail_daily_send_limit, 100)
        outreach = self.client.get(reverse('booking:drafts'))
        self.assertContains(outreach, 'Up to 7 emails per 24 hours · 0 used.')
        self.assertNotContains(outreach, 'for this band')
        self.login(group=self.b)
        self.assertContains(self.client.get(reverse('booking:drafts')), 'Up to 100 emails per 24 hours')
        account = BookingGmailConnection.objects.get(group=self.a)
        self.assertTrue(account.is_connected)
        self.assertEqual(account.generation, 1)

    def test_campaign_continues_across_rolling_days_and_honors_individual_sends(self):
        BookingSettings.objects.filter(group=self.a).update(gmail_daily_send_limit=1)
        first = self.sent()
        self.assertContains(self.client.get(reverse('booking:drafts')), 'Up to 1 email per 24 hours · 1 used.')
        data = self.campaign_data(self.campaign_location(), self.campaign_location('River Fest', 'river@example.com'))
        url, approval = self.campaign_preview(data)
        self.assertEqual(self.client.post(url, approval).status_code, 302)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http) as http:
            process_batch()
            http.assert_not_called()
            self.assertEqual(BookingJob.objects.filter(status='pending', error_code='daily_send_limit').count(), 2)
            self.assertContains(self.client.get(url), 'Next check')
            self.assertContains(self.client.get(url), 'Delete campaign')
            for day in (1, 2):
                with patch('django.utils.timezone.now', return_value=first.sent_at + timedelta(days=day, minutes=day)):
                    process_batch()
                    process_batch()
                    self.assertEqual(BookingOutreachMessage.objects.filter(status='sent').count(), day+1)
                    self.assertNotContains(self.client.get(url), 'Delete campaign')
                    self.client.post(url, {'action': 'delete', 'confirm': 'delete_draft_campaign'})
                    self.assertTrue(BookingCampaign.objects.exists())
            self.assertEqual(sum(c.args[0].endswith('/messages/send') for c in http.call_args_list), 2)

    def test_campaign_limit_changes_and_uncertain_send_use_capacity(self):
        locations = [self.campaign_location(), self.campaign_location('River Fest', 'river@example.com')]
        url, approval = self.campaign_preview(self.campaign_data(*locations))
        self.client.post(url, approval)
        BookingSettings.objects.filter(group=self.a).update(gmail_daily_send_limit=1)
        def lost(endpoint, **kwargs):
            if endpoint.endswith('/messages/send'):
                raise ProviderError('transport')
            return self.http(endpoint, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=lost):
            process_batch()
        self.assertEqual(BookingOutreachMessage.objects.filter(status='uncertain').count(), 1)
        self.assertEqual(BookingJob.objects.filter(error_code='daily_send_limit').count(), 1)
        self.assertNotContains(self.client.get(url), 'Delete campaign')
        self.client.post(url, {'action': 'delete', 'confirm': 'delete_draft_campaign'})
        self.assertTrue(BookingJob.objects.filter(status='pending', error_code='daily_send_limit').exists())
        self.client.post(reverse('admin_home'), {'action': 'gmail_sending', 'gmail_daily_send_limit': 2})
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        self.assertEqual(BookingOutreachMessage.objects.filter(status='sent').count(), 1)

    def exported_campaign(self):
        account = BookingGmailConnection.objects.get(group=self.a)
        account.granted_scopes = [GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE]
        account.save()
        data = self.campaign_data(BookingLocation.objects.get(group=self.a), action='draft')
        url, approval = self.campaign_preview(data)
        self.client.post(url, approval)
        self.assertContains(self.client.get(url), 'Delete campaign')
        def gmail(endpoint, **kwargs):
            if endpoint.endswith('/drafts'):
                return {'id': 'gmail-draft-id', 'message': {'threadId': 'draft-thread'}}
            return self.http(endpoint, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=gmail):
            process_batch()
        return url, BookingDraft.objects.get().gmail_export

    def test_delete_queued_campaign_cancels_only_its_unsent_messages(self):
        url, approval = self.campaign_preview(self.campaign_data(self.campaign_location(),
            self.campaign_location('River Fest', 'river@example.com')))
        self.client.post(url, approval)
        jobs = BookingJob.objects.filter(kind='gmail_send')
        jobs.update(error_code='daily_send_limit', run_after=timezone.now()+timedelta(days=1))
        self.assertContains(self.client.get(reverse('booking:drafts')), url + '?delete=1#delete-campaign')
        self.assertContains(self.client.get(url, {'delete': '1'}), 'id="delete-campaign" open')
        self.client.post(url, {'action': 'delete'})
        self.assertEqual(jobs.filter(status='pending').count(), 2)
        deletion = {'action': 'delete', 'confirm': 'delete_draft_campaign'}
        first = jobs.first()
        jobs.filter(pk=first.pk).update(status='processing')
        self.assertNotContains(self.client.get(reverse('booking:drafts')), '?delete=1')
        self.assertContains(self.client.post(url, deletion), 'Cannot delete')
        self.assertEqual(jobs.filter(status='pending').count(), 1)
        jobs.filter(pk=first.pk).update(status='pending')
        other = self.approved()
        self.assertEqual(self.client.post(url, deletion).status_code, 302)
        self.assertFalse(BookingCampaign.objects.exists())
        self.assertEqual(BookingOutreachMessage.objects.get().pk, other.pk)
        self.assertEqual(jobs.filter(status='cancelled').count(), 2)
        self.assertEqual(other.job.status, 'pending')
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http) as http:
            process_batch()
        self.assertEqual(sum(c.args[0].endswith('/messages/send') for c in http.call_args_list), 1)

    def test_delete_pending_gmail_export_and_failed_send(self):
        account = BookingGmailConnection.objects.filter(group=self.a)
        account.update(granted_scopes=[GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE])
        venue = BookingLocation.objects.get(group=self.a)
        url, approval = self.campaign_preview(self.campaign_data(venue, action='draft'))
        self.client.post(url, approval)
        deletion = {'action': 'delete', 'confirm': 'delete_draft_campaign'}
        self.assertEqual(self.client.post(url, deletion).status_code, 302)
        self.assertTrue(BookingJob.objects.filter(kind='gmail_draft', status='cancelled').exists())
        url, approval = self.campaign_preview(self.campaign_data(venue))
        self.client.post(url, approval)
        account.update(generation=2)
        with patch('booking.services.mail_delivery.http_json') as http:
            process_batch()
            http.assert_not_called()
        self.assertEqual(BookingOutreachMessage.objects.get().status, 'failed')
        self.assertEqual(self.client.post(url, deletion).status_code, 302)
        self.assertFalse(BookingCampaign.objects.exists())

    def test_delete_draft_only_campaign_does_not_delete_gmail_or_contacts(self):
        url, export = self.exported_campaign()
        self.assertContains(self.client.get(url), 'Delete campaign')
        self.client.post(url, {'action': 'delete'})
        self.assertTrue(BookingCampaign.objects.exists())
        self.login(group=self.b)
        deletion = {'action': 'delete', 'confirm': 'delete_draft_campaign'}
        self.assertEqual(self.client.post(url, deletion).status_code, 404)
        self.login()
        with patch('booking.services.mail_delivery.http_json') as http:
            self.assertEqual(self.client.post(url, deletion).status_code, 302)
            http.assert_not_called()
        self.assertFalse(BookingCampaign.objects.exists())
        self.assertFalse(BookingDraft.objects.filter(pk=export.draft_id).exists())
        self.assertTrue(BookingContact.objects.filter(group=self.a).exists())

    def test_manual_draft_match_needs_sent_metadata_and_counts_once(self):
        from .models import BookingContactSync
        from .services.outreach import send_window
        url, export = self.exported_campaign()
        account = BookingGmailConnection.objects.get(group=self.a)
        self.client.post(reverse('booking:gmail_contact_sync'), {'generation': account.generation, 'sync': 'enable'})
        stamp = timezone.now().replace(microsecond=0) + timedelta(seconds=1)
        marker = export.job.idempotency_key.hex
        headers = {'From': account.mailbox, 'To': export.draft.to, 'X-BandMate-Draft': marker}
        rows = {}
        def read(endpoint, **kwargs):
            if endpoint.endswith('/token'):
                return {'access_token': 'token'}
            if endpoint.endswith('/profile'):
                return {'emailAddress': account.mailbox, 'historyId': str(len(rows))}
            if '/messages?' in endpoint:
                return {'messages': [{'id': key} for key in rows]}
            key = urlparse(endpoint).path.split('/')[-1]
            labels, metadata = rows[key]
            return {'labelIds': labels, 'internalDate': str(int(stamp.timestamp()*1000)),
                'payload': {'headers': [{'name': k, 'value': v} for k, v in metadata.items()]}}
        def sync():
            BookingContactSync.objects.update(next_run_at=timezone.now())
            with patch('booking.services.gmail.http_json', side_effect=read):
                process_batch()
            self.assertEqual(BookingContactSync.objects.get().error_code, '')
            export.refresh_from_db()
        rows.update({'draft': (['DRAFT'], headers), 'incoming': (['INBOX'], headers),
            'unrelated': (['SENT'], {**headers, 'X-BandMate-Draft': uuid.uuid4().hex})})
        sync()
        self.assertIsNone(export.sent_at)
        rows['sent-manually'] = (['SENT'], headers)
        sync()
        self.assertEqual(export.sent_message_id, 'sent-manually')
        self.assertEqual(export.sent_at, stamp)
        self.assertEqual(BookingContactActivity.objects.get().gmail_at, stamp)
        self.assertEqual(send_window(self.a)['used'], 1)
        self.assertContains(self.client.get(url), 'Sent from Gmail')
        self.assertNotContains(self.client.get(url), 'Delete campaign')
        self.client.post(url, {'action': 'delete', 'confirm': 'delete_draft_campaign'})
        self.assertTrue(BookingCampaign.objects.exists())
        self.assertFalse(BookingOutreachMessage.objects.exists())
        with self.assertRaisesMessage(ValidationError, 'last 24 hours'):
            self.approved()

    def test_manual_send_with_rewritten_identifiers_needs_a_matching_non_reply_thread(self):
        from .models import BookingContactSync
        from .services.contact_sync import ContactReader, match_manual_send
        from .services.contact_activity import email_key
        _, export = self.exported_campaign()
        account = BookingGmailConnection.objects.get(group=self.a)
        sync = BookingContactSync.objects.create(connection=account, generation=account.generation, approved_by=self.manager)
        reader = ContactReader(sync)
        recipient = export.draft.to
        batch = {email_key(recipient): recipient}
        headers = [{'name': 'From', 'value': account.mailbox}, {'name': 'To', 'value': recipient},
                   {'name': 'Message-ID', 'value': '<rewritten@example.com>'}]
        data = {'internalDate': int((timezone.now().timestamp()+1)*1000), 'labelIds': ['SENT'],
                'threadId': 'draft-thread', 'payload': {'headers': headers}}
        match_manual_send(reader, 'wrong', {**data, 'threadId': 'different'}, batch)
        match_manual_send(reader, 'reply', {**data, 'payload': {'headers': headers + [
            {'name': 'In-Reply-To', 'value': '<earlier@example.com>'}]}}, batch)
        export.refresh_from_db()
        self.assertIsNone(export.sent_at)
        match_manual_send(reader, 'actual', data, batch)
        export.refresh_from_db()
        self.assertEqual(export.sent_message_id, 'actual')

    def test_campaign_filters_scope_and_eligibility(self):
        from datetime import datetime, timezone as tz
        from .services.contact_activity import record_outreach
        self.login(self.viewer)
        BookingSettings.objects.filter(group=self.a).update(home_latitude=47, home_longitude=-122)
        loc = self.campaign_location(latitude=47, longitude=-122)
        record_outreach(self.a, {'to': 'festival@example.com', 'cc': [], 'bcc': []}, datetime(2027, 1, 2, 3, tzinfo=tz.utc))
        self.campaign_location('Missing', '')
        self.campaign_location('Bad', 'broken')
        self.campaign_location('Suppressed', 'stop@example.com')
        self.campaign_location('Hold', 'hold@example.com')
        BookingContact.objects.filter(email='hold@example.com').update(contact_preference='hold_no_pitch')
        BookingSuppression.objects.create(group=self.a, kind='email', value='stop@example.com', reason='No mail')
        url = reverse('booking:campaign_new')
        self.assertContains(self.client.get(reverse('booking:drafts')), 'Start email campaign')
        self.assertContains(self.client.get(url), 'id="audience-search"')
        def names(**filters):
            return [r.name for r in self.client.get(url, filters).context['locations']]
        self.assertEqual(names(), ['City Days', 'Summer Stage'])
        self.assertEqual(names(type='festival', miles=1, contacted='before', date='2027-01-02',
            zone='America/Los_Angeles'), ['City Days'])
        self.assertEqual(names(contacted='since', date='2027-01-02', zone='America/Los_Angeles'), [])
        self.assertEqual(names(contacted='never'), ['Summer Stage'])
        for row, filters in [(loc, {'type':'venue'}), (BookingLocation.objects.get(group=self.b), {})]:
            self.client.post(url, {**self.campaign_data(row), **filters})
        BookingSettings.objects.filter(group=self.a).update(outreach_radius_miles=10)
        self.assertEqual(names(), ['City Days'])
        self.assertFalse(BookingCampaign.objects.exists())

    def test_campaign_send_mixed_templates_review_and_activity(self):
        self.login(self.editor)
        venue = BookingLocation.objects.get(group=self.a)
        festival = self.campaign_location()
        save_template(self.a, self.editor, {'name':'Pitch', 'category':'venue', 'subject':'Tour {{year}}',
            'body':'See you at {{venue_name}}'})
        data = self.campaign_data(venue, festival)
        data['template_venue'] = BookingEmailTemplate.objects.get().pk
        url, approval = self.campaign_preview(data)
        self.assertEqual(BookingDraft.objects.filter(opportunity=None).count(), 2)
        self.assertEqual(BookingDraft.objects.get(location=venue).body, 'See you at Summer Stage')
        self.assertEqual(BookingDraft.objects.get(location=festival).subject, 'Band A at City Days')
        self.assertEqual(self.client.post(reverse('booking:campaign_new'), data).status_code, 302)
        self.assertEqual(BookingCampaign.objects.count(), 1)
        self.assertFalse(BookingJob.objects.exists())
        self.assertContains(self.client.get(url), 'Awaiting review')
        self.assertContains(self.client.post(url, {**approval, 'confirm':''}), 'Review and confirm')
        self.assertFalse(BookingJob.objects.exists())
        self.assertEqual(self.client.post(url, approval).status_code, 302)
        self.client.post(url, approval)
        self.assertEqual(BookingJob.objects.filter(kind='gmail_send').count(), 2)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        self.assertEqual(BookingContactActivity.objects.filter(outreach_at__isnull=False).count(), 2,
            list(BookingJob.objects.values_list('status', 'error_code')))
        self.assertContains(self.client.get(url), 'Sent')
        self.assertContains(self.client.get(reverse('booking:message', args=[BookingOutreachMessage.objects.get(draft__location=venue).pk])), 'Tour 2027')
        self.login(group=self.b)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_campaign_duplicates_changes_and_atomic_limit(self):
        venue = BookingLocation.objects.get(group=self.a)
        second = BookingLocation.objects.create(group=self.a, name='City Days')
        BookingContactLocation.objects.create(group=self.a, location=second, contact=BookingContact.objects.get(group=self.a))
        response = self.client.post(reverse('booking:campaign_new'), self.campaign_data(venue, second))
        self.assertContains(response, 'one location per address')
        other = BookingContact.objects.create(group=self.a, name='Jules', email='festival@example.com')
        BookingContactLocation.objects.filter(location=second).update(contact=other)
        url, approval = self.campaign_preview(self.campaign_data(venue, second))
        draft = BookingDraft.objects.get(location=venue)
        edit = reverse('booking:draft', args=[draft.pk])
        self.assertEqual(self.client.post(edit, {'revision':draft.revision, 'subject':'Updated',
            'body':'Hi', 'to':'unrelated@example.com'}).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.to, draft.contact.email)
        self.assertContains(self.client.post(url, approval), 'campaign changed')
        self.assertFalse(BookingJob.objects.exists())
        self.approved()
        page = self.client.post(url, {'action':'review', 'drafts':list(BookingDraft.objects.filter(
            campaign__isnull=False).values_list('pk', flat=True))})
        self.assertContains(self.client.post(url, {**approval, 'token':page.context['token']}), 'last 24 hours')
        self.assertEqual(BookingJob.objects.count(), 1)
        self.assertFalse(BookingOutreachMessage.objects.filter(draft__campaign__isnull=False).exists())

    def test_campaign_drafts_explicit_consent_and_gmail_only(self):
        loc = BookingLocation.objects.get(group=self.a)
        data = self.campaign_data(loc, action='draft')
        self.assertContains(self.client.post(reverse('booking:campaign_new'), data), 'authorize Gmail drafts')
        self.assertFalse(BookingCampaign.objects.exists())
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'enable_campaign_drafts'})
        params = parse_qs(urlparse(response.url).query)
        self.assertIn(GMAIL_COMPOSE_SCOPE, params['scope'][0])
        with patch('booking.gmail_views.exchange_gmail_code', return_value={'access_token':'x', 'refresh_token':'new',
                'scope':params['scope'][0]}), patch('booking.gmail_views.gmail_profile', return_value={'emailAddress':f'band{self.a.pk}@example.com'}):
            self.assertEqual(self.client.get(reverse('booking:gmail_callback'), {'state':params['state'][0], 'code':'x'}).status_code, 302)
        url, approval = self.campaign_preview(data)
        draft = BookingDraft.objects.get()
        self.assertEqual(self.client.get(reverse('booking:send', args=[draft.pk])).status_code, 404)
        self.client.post(url, {**approval, 'confirm':'send_exact_campaign'})
        self.assertFalse(BookingJob.objects.exists())
        self.assertEqual(self.client.post(url, approval).status_code, 302)
        self.assertEqual(BookingJob.objects.get().kind, 'gmail_draft')
        def gmail(endpoint, **kwargs):
            return {'id':'gmail-draft-id'} if endpoint.endswith('/drafts') else self.http(endpoint, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=gmail) as http:
            process_batch()
        self.assertEqual(BookingJob.objects.get().status, 'succeeded', BookingJob.objects.get().error_code)
        self.assertTrue(http.call_args.args[0].endswith('/users/me/drafts'))
        raw = http.call_args.kwargs['body']['message']['raw']
        email = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(email['To'], draft.to)
        self.assertEqual(email['X-BandMate-Draft'], draft.gmail_export.job.idempotency_key.hex)
        self.assertIn('<strong>Booker</strong>', email.get_body('html').get_content())
        self.assertEqual(draft.gmail_export.gmail_id, 'gmail-draft-id')
        self.assertContains(self.client.get(url), 'Created in Gmail')
        self.assertFalse(BookingOutreachMessage.objects.exists())
        self.assertFalse(BookingContactActivity.objects.exists())

    def test_campaign_drafts_lost_response_is_never_replayed(self):
        BookingGmailConnection.objects.filter(group=self.a).update(granted_scopes=[GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE])
        url, approval = self.campaign_preview(self.campaign_data(BookingLocation.objects.get(group=self.a), action='draft'))
        self.client.post(url, approval)
        def lost(endpoint, **kwargs):
            if endpoint.endswith('/drafts'):
                raise ProviderError('transport')
            return self.http(endpoint, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=lost) as http:
            process_batch()
            BookingJob.objects.update(status='processing', lease_until=timezone.now()-timedelta(minutes=1))
            process_batch()
        self.assertEqual(sum(c.args[0].endswith('/drafts') for c in http.call_args_list), 1)
        self.assertContains(self.client.get(url), 'Unconfirmed')

    def test_campaign_draft_permission_downgrade_blocks_export(self):
        account = BookingGmailConnection.objects.get(group=self.a)
        account.granted_scopes = [GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE]
        account.save()
        self.assertContains(self.client.get(reverse('admin_home')), 'Gmail drafts and reviewed sending authorized')
        url, approval = self.campaign_preview(self.campaign_data(self.campaign_location(), action='draft'))
        self.assertEqual(self.client.post(url, approval).status_code, 302)
        account.granted_scopes = [GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE]
        account.save()
        with patch('booking.services.mail_delivery.http_json') as http:
            process_batch()
        http.assert_not_called()
        self.assertEqual(BookingJob.objects.get().error_code, 'gmail_authorization_changed')
        self.assertEqual(BookingDraft.objects.get().status, 'gmail_failed')

    @override_settings(BOOKING_JOB_BATCH_SIZE=20)
    def test_campaign_and_individual_sends_share_default_allowance(self):
        locations = [self.campaign_location(f'Stage {i}', f'booking{i}@example.com') for i in range(12)]
        self.assertNotContains(self.client.get(reverse('booking:drafts')), 'send approvals per 24 hours')
        url, approval = self.campaign_preview(self.campaign_data(*locations))
        self.assertEqual(self.client.post(url, approval).status_code, 302)
        self.approved()
        self.assertEqual(BookingJob.objects.filter(kind='gmail_send').count(), 13)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        self.assertEqual(BookingOutreachMessage.objects.filter(status='sent').count(), 13)

    def test_campaign_subset_and_compose_grant_send(self):
        BookingGmailConnection.objects.filter(group=self.a).update(granted_scopes=[GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE])
        loc = BookingLocation.objects.get(group=self.a)
        data = self.campaign_data(loc, self.campaign_location())
        response = self.client.post(reverse('booking:campaign_new'), data)
        url = response.url.split('?')[0]
        self.assertEqual(len(self.client.get(response.url).context['items']), 2)
        chosen = BookingDraft.objects.get(location=loc)
        preview = self.client.post(url, {'action': 'review', 'drafts': [chosen.pk]})
        self.assertEqual(len(preview.context['items']), 1)
        self.assertEqual(self.client.post(url, {'action': 'approve', 'confirm': 'send_exact_campaign',
            'token': preview.context['token']}).status_code, 302)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        self.assertEqual(BookingOutreachMessage.objects.get().status, 'sent')
        self.assertEqual(BookingDraft.objects.filter(status='draft').count(), 1)

    def test_campaign_template_only_and_changed_credentials(self):
        loc = BookingLocation.objects.get(group=self.a)
        template = save_template(self.a, self.manager, {'name': 'Venues', 'category': 'venue',
            'subject': 'Summer', 'body': 'Hello {{contact_name}}'})
        data = self.campaign_data(loc)
        del data['subject'], data['body']
        data['template_venue'] = template.pk
        url, approval = self.campaign_preview(data)
        self.assertEqual(BookingDraft.objects.get().body, 'Hello Booker')
        account = BookingGmailConnection.objects.get(group=self.a)
        account.generation += 1
        account.save()
        self.assertContains(self.client.post(url, approval), 'campaign changed')
        self.assertFalse(BookingJob.objects.exists())

    def test_campaign_connection_and_worker_rechecks(self):
        loc = BookingLocation.objects.get(group=self.a)
        url, approval = self.campaign_preview(self.campaign_data(loc))
        self.client.post(url, approval)
        BookingContact.objects.filter(group=self.a).update(email='changed@example.com')
        with patch('booking.services.mail_delivery.http_json') as http:
            process_batch()
        http.assert_not_called()
        self.assertEqual(BookingJob.objects.get().status, 'failed')
        for connected in (True, False):
            BookingGmailConnection.objects.filter(group=self.a).update(is_connected=connected, granted_scopes=[GMAIL_READ_SCOPE])
            self.assertNotContains(self.client.get(reverse('booking:drafts')), 'Start email campaign')
            self.assertEqual(self.client.get(reverse('booking:campaign_new')).status_code, 302)

    def test_template_versions_missing_placeholders_and_tenant_links(self):
        data = {'name': 'Venue pitch', 'category': 'venue', 'subject': '{{band_name}} at {{venue_name}}',
            'body': 'Hello {{contact_name}},\n\nOur EPK: {{epk_url}}'}
        row = save_template(self.a, self.manager, data)
        data.update(revision=1, subject='{{band_name}} booking inquiry')
        save_template(self.a, self.manager, data, row)
        self.assertEqual(row.versions.count(), 2)
        version = row.versions.first(); version.body = 'Changed'
        with self.assertRaises(ValidationError): version.save()
        opportunity = BookingOpportunity.objects.get(group=self.a)
        with self.assertRaisesMessage(ValidationError, 'epk_url'):
            compose(self.a, self.editor, opportunity, {'contact': opportunity.contact, 'template': row})
        response = self.client.post(reverse('booking:compose', args=[opportunity.pk]),
            {'contact': BookingContact.objects.get(group=self.b).pk})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(BookingDraft.objects.exists())

    def test_website_setting_and_preview_are_band_scoped_and_use_saved_version(self):
        settings = reverse('admin_home')
        self.assertContains(self.client.get(settings), 'name="band_website"')
        site = 'https://music.example/live?ref=booking&band=a'
        data = {'action': 'band_website', 'band_website': site}
        self.assertRedirects(self.client.post(settings, data), settings + '#band-website', fetch_redirect_response=False)
        self.assertEqual(BookingSettings.objects.get(group=self.a).band_website, site)
        self.assertEqual(BookingSettings.objects.get(group=self.b).band_website, '')
        for invalid in ('javascript:alert(1)', 'https://name:secret@music.example/', 'ftp://music.example/'):
            response = self.client.post(settings, dict(data, band_website=invalid))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(BookingSettings.objects.get(group=self.a).band_website, site)
        BookingSettings.objects.filter(group=self.a).update(epk_url='https://music.example/press')
        template = save_template(self.a, self.manager, {'name': 'Venue pitch', 'category': 'venue',
            'subject': 'Old subject', 'body': 'Old text'})
        edit = reverse('booking:template_edit', args=[template.pk])
        editor = self.client.get(edit)
        self.assertContains(editor, 'data-link-placeholder="band_website"')
        self.assertContains(editor, '<option value="band_website">')
        self.assertEqual(self.client.post(edit, {'name': 'Venue pitch', 'category': 'venue', 'revision': 1,
            'subject': '{{band_name}} · {{band_website}}', 'is_html': 'True',
            'body': '<p>Hi {{contact_name}},</p><p><a href="{{ band_website }}">Listen live</a> · '
                    '<a href="{{epk_url}}">Press kit</a></p>'}).status_code, 302)
        preview = reverse('booking:template_preview', args=[template.pk])
        self.login(self.editor)
        self.assertContains(self.client.get(reverse('booking:drafts')), f'href="{preview}"')
        page = self.client.get(preview)
        self.assertContains(page, 'Version 2')
        self.assertNotContains(page, 'Old subject')
        self.assertContains(page, 'Hi Jamie Rivera,')
        self.assertContains(page, 'href="https://music.example/live?ref=booking&amp;band=a"')
        self.assertContains(page, 'href="https://music.example/press"')
        self.assertContains(page, 'Plain-text version')
        self.assertEqual(page.context['subject'], 'Band A · ' + site)
        self.assertFalse(BookingDraft.objects.exists())
        self.assertFalse(BookingJob.objects.exists())
        self.assertEqual(self.client.post(preview).status_code, 405)
        opportunity = BookingOpportunity.objects.get(group=self.a)
        draft = compose(self.a, self.editor, opportunity, {'contact': opportunity.contact, 'template': template})
        self.assertEqual(draft.body, page.context['body'].replace('Jamie Rivera', 'Booker'))
        self.assertEqual(draft.context['band_website'], site)
        self.login(group=self.b)
        self.assertEqual(self.client.get(preview).status_code, 404)
        self.login()
        self.client.post(settings, dict(data, band_website=''))
        self.assertContains(self.client.get(preview), 'No band website is saved')
        with self.assertRaisesMessage(ValidationError, 'band_website'):
            compose(self.a, self.manager, opportunity, {'contact': opportunity.contact, 'template': template})
        draft.refresh_from_db()
        self.assertEqual(draft.subject, 'Band A · ' + site)

    def test_plain_template_preview_with_no_gmail_or_saved_links(self):
        BookingGmailConnection.objects.all().delete()
        template = save_template(self.a, self.manager, {'name': 'Plain', 'category': 'venue',
            'subject': '{{band_name}} at {{venue_name}}', 'body': '<b>Literal</b> {{band_website}} {{epk_url}}'})
        url = reverse('booking:template_preview', args=[template.pk])
        self.login(self.viewer)
        page = self.client.get(url)
        self.assertContains(page, '&lt;b&gt;Literal&lt;/b&gt; [Band website not set] [EPK link not set]')
        self.assertContains(page, 'Ask a site admin')
        self.assertNotContains(page, '#band-website')
        self.assertFalse(BookingDraft.objects.exists())
        BookingSettings.objects.filter(group=self.a).update(band_website='https://band.example')
        page = self.client.get(url)
        self.assertContains(page, '&lt;b&gt;Literal&lt;/b&gt; https://band.example')
        self.assertNotContains(page, 'No band website is saved')
        self.assertFalse(BookingOutreachMessage.objects.exists())

    def test_html_template_draft_preview_and_gmail_delivery(self):
        url = reverse('booking:template_new')
        self.assertContains(self.client.get(url), 'outreach_editor.js')
        data = {'name': 'Summer pitch', 'category': 'venue', 'subject': '{{band_name}} at {{venue_name}}',
            'is_html': 'True', 'body': '<p>Hello <b>{{contact_name}}</b></p><p><a href="{{epk_url}}">Press kit</a></p>'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        template = BookingEmailTemplate.objects.get()
        self.assertTrue(template.versions.get().is_html)
        self.assertContains(self.client.get(reverse('booking:template_edit', args=[template.pk])), '<b>{{contact_name}}</b>')
        opportunity = BookingOpportunity.objects.get(group=self.a)
        contact = opportunity.contact
        contact.name = 'Sam & <strong>Pat</strong>'
        contact.save()
        args = {'contact': contact, 'template': template}
        with self.assertRaisesMessage(ValidationError, 'epk_url'):
            compose(self.a, self.editor, opportunity, args)
        draft = compose(self.a, self.editor, opportunity, dict(args, epk_url='https://band.example/epk?a=1&b=2'))
        self.assertTrue(draft.is_html)
        self.assertIn('<b>Sam &amp; &lt;strong&gt;Pat&lt;/strong&gt;</b>', draft.body)
        self.assertIn('href="https://band.example/epk?a=1&amp;b=2"', draft.body)
        edit = reverse('booking:draft', args=[draft.pk])
        self.assertContains(self.client.get(edit), 'data-rich-body="draft"')
        response = self.client.post(edit, {'revision': draft.revision, 'subject': draft.subject, 'to': draft.to,
            'is_html': 'True', 'body': draft.body + '<ul><li>Live <i>music</i></li></ul><img src="https://tracker.example">'})
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertTrue(draft.is_html)
        self.assertNotIn('tracker', draft.body)
        preview = self.client.get(reverse('booking:send', args=[draft.pk]))
        self.assertContains(preview, '<li>Live <i>music</i></li>')
        self.assertContains(preview, 'Plain-text version')
        message = self.approved(draft)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http) as http:
            process_batch()
        message.refresh_from_db()
        self.assertEqual(message.status, 'sent', message.error_code)
        raw = http.call_args.kwargs['body']['raw']
        self.assertEqual(raw, message.raw)
        self.assertTrue(matches_raw(message, {'labelIds': ['SENT'], 'raw': raw}))
        parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(parsed.get_content_type(), 'multipart/alternative')
        plain = parsed.get_body(('plain',)).get_content()
        self.assertIn('Press kit (https://band.example/epk?a=1&b=2)', plain)
        self.assertIn('• Live music', plain)
        html = parsed.get_body(('html',))
        self.assertEqual(html.get_content().rstrip(), draft.body)
        html.set_content('<b>Changed</b>', subtype='html')
        altered = base64.urlsafe_b64encode(parsed.as_bytes()).decode()
        self.assertFalse(matches_raw(message, {'labelIds': ['SENT'], 'raw': altered}))
        self.assertContains(self.client.get(reverse('booking:message', args=[message.pk])), '<li>Live <i>music</i></li>')

    def test_html_sanitization_and_literal_legacy_text(self):
        url = reverse('booking:template_new')
        data = {'name': 'Pitch', 'category': 'venue', 'subject': 'Hello', 'is_html': 'True'}
        for body in ('<p><br></p>', '<script>alert(1)</script>', '<b>{{unknown}}</b>'):
            self.assertEqual(self.client.post(url, dict(data, body=body)).status_code, 200)
        self.assertFalse(BookingEmailTemplate.objects.exists())
        body = ('<p style="color:red" onclick="alert(1)">Hello</p><script>alert(1)</script>'
            '<a href="java&#x73;cript:alert(1)">Click</a><a href="data:text/html,bad">Bad</a>'
            '<img src="https://tracker.example"><a href="mailto:band@example.com">Email</a>')
        self.assertEqual(self.client.post(url, dict(data, body=body)).status_code, 302)
        self.assertEqual(BookingTemplateVersion.objects.get().body,
            '<p>Hello</p><a>Click</a><a>Bad</a><a href="mailto:band@example.com">Email</a>')
        draft = self.draft()
        draft.body = 'Literal <b>text</b>'
        draft.save()
        preview = self.client.get(reverse('booking:send', args=[draft.pk]))
        self.assertContains(preview, 'Literal &lt;b&gt;text&lt;/b&gt;')
        message = self.approved(draft)
        self.assertNotIn('body_html', message.snapshot)
        self.assertTrue(matches_raw(message, {'labelIds': ['SENT'], 'raw': message.raw}))

    def test_ai_selection_preserves_reviewed_markup(self):
        draft = self.draft()
        draft.is_html = True
        draft.body = '<p>Hello <b>Booker</b></p>\n<p>Optional</p><ol><li>Music</li><li>Videos</li></ol>'
        draft.save()
        run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        confirm_preview(self.a, self.manager, run.pk)
        response = {'status': 'completed', 'usage': {'input_tokens': 100, 'output_tokens': 20},
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': '{"paragraph_ids":["2","0"]}'}]}]}
        with patch('booking.services.draft_ai.http_json', side_effect=[{'input_tokens': 100}, response]) as http:
            process_batch()
        self.assertNotIn('<b>', http.call_args.kwargs['body']['input'])
        draft.refresh_from_db()
        self.assertEqual(draft.ai_suggestion['body'], '<ol><li>Music</li><li>Videos</li></ol><p>Hello <b>Booker</b></p>')

    def test_only_confirmed_outreach_updates_recipients_without_gmail_sync(self):
        from .models import BookingContactActivity
        draft = self.draft()
        draft.cc = ['assistant@example.org']
        draft.bcc = ['agent@example.org']
        draft.save()
        message = self.approved(draft)
        self.assertFalse(BookingContactActivity.objects.exists())
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        message.refresh_from_db()
        self.assertEqual(message.status, 'sent')
        self.assertSetEqual(set(BookingContactActivity.objects.filter(group=self.a,
            outreach_at=message.sent_at).values_list('email_key', flat=True)),
            {digest(address) for address in (draft.to, *draft.cc, *draft.bcc)})
        for kind in ('locations', 'opportunities', 'contacts'):
            records = self.client.get(reverse('booking:directory', args=[kind])).context['page']
            self.assertEqual(records[0].last_contacted, message.sent_at)
        self.login(group=self.b)
        self.assertIsNone(self.client.get(reverse('booking:locations')).context['page'][0].last_contacted)

    def test_preview_is_local_and_requires_explicit_csrf_manager_send(self):
        draft = self.draft()
        with patch('booking.services.mail_delivery.http_json') as http:
            response = self.client.get(reverse('booking:send', args=[draft.pk]))
            self.assertContains(response, 'From:')
            self.assertFalse(BookingJob.objects.exists())
            self.assertEqual(self.client.post(reverse('booking:send', args=[draft.pk]), {}).status_code, 400)
        http.assert_not_called()
        self.login(self.editor)
        self.assertEqual(self.client.get(reverse('booking:send', args=[draft.pk])).status_code, 200)
        client = Client(enforce_csrf_checks=True); client.force_login(self.manager)
        session = client.session; session['active_group_id'] = self.a.pk; session.save()
        self.assertEqual(client.post(reverse('booking:send', args=[draft.pk]), {}).status_code, 403)

    def test_radius_checks_specific_venue_and_every_email_before_approval(self):
        BookingSettings.objects.filter(group=self.a).update(home_latitude=0, home_longitude=0, outreach_radius_miles=10)
        draft = self.draft()
        with self.assertRaisesMessage(ValidationError, 'mapped opportunity'):
            self.approved(draft)
        near = BookingLocation.objects.create(group=self.a, name='Other venue', latitude=0, longitude=0)
        BookingContactLocation.objects.create(group=self.a, location=near, contact=draft.contact)
        venue = BookingLocation.objects.filter(pk=draft.opportunity.venue_id)
        venue.update(latitude=1, longitude=0)
        with self.assertRaisesMessage(ValidationError, 'beyond'):
            self.approved(draft)
        venue.update(latitude=0, longitude=0)
        for field in ('cc', 'bcc', 'to'):
            setattr(draft, field, 'other@example.com' if field == 'to' else ['other@example.com'])
            draft.save()
            with self.assertRaisesMessage(ValidationError, 'other@example.com'):
                self.approved(draft)
            setattr(draft, field, [])
        self.assertFalse(BookingOutreachMessage.objects.exists())

    def test_queued_message_rechecks_home_distance_before_contacting_gmail(self):
        BookingSettings.objects.filter(group=self.a).update(home_latitude=0, home_longitude=0, outreach_radius_miles=100)
        BookingLocation.objects.filter(group=self.a).update(latitude=1, longitude=0)
        message = self.approved()
        BookingSettings.objects.filter(group=self.a).update(outreach_radius_miles=10)
        with patch('booking.services.mail_delivery.http_json') as http:
            process_batch()
        http.assert_not_called()
        message.refresh_from_db()
        self.assertEqual(message.status, 'failed')
        self.assertEqual(message.error_code, 'outreach_distance_limit')

    def test_double_click_creates_one_immutable_approval_and_send(self):
        draft = self.draft()
        page = self.client.get(reverse('booking:send', args=[draft.pk]))
        data = {'confirm': 'send_exact_message', 'revision': draft.revision,
            'generation': page.context['generation'], 'approval_hash': page.context['approval_hash'],
            'operation_key': page.context['operation_key']}
        self.assertEqual(self.client.post(reverse('booking:send', args=[draft.pk]), data).status_code, 302)
        self.assertEqual(self.client.post(reverse('booking:send', args=[draft.pk]), data).status_code, 302)
        self.assertEqual(BookingOutreachMessage.objects.count(), 1)
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http) as http:
            process_batch(); process_batch()
        self.assertEqual(sum(call.args[0].endswith('/messages/send') for call in http.call_args_list), 1)
        message = BookingOutreachMessage.objects.get()
        self.assertEqual(message.status, 'sent')
        message.snapshot['body'] = 'Tampered'
        with self.assertRaises(ValidationError): message.save()
        with self.assertRaises(ProtectedError): draft.delete()

    def test_stale_preview_and_changed_gmail_generation_block_send(self):
        draft = self.draft()
        old_hash = fingerprint(snapshot(draft, f'band{self.a.pk}@example.com'))
        BookingDraft.objects.filter(pk=draft.pk).update(body='New text', revision=2)
        with self.assertRaises(ValidationError):
            approve_send(self.a, self.manager, draft.pk, 1, old_hash, uuid.uuid4(), 1)
        draft.refresh_from_db()
        with self.assertRaises(ValidationError):
            approve_send(self.a, self.manager, draft.pk, 2, fingerprint(snapshot(draft, f'band{self.a.pk}@example.com')), uuid.uuid4(), 99)
        self.assertFalse(BookingOutreachMessage.objects.exists())

    def test_deleting_location_cancels_its_campaign_work_and_retains_history(self):
        venue = self.campaign_location()
        other = self.campaign_location('Park', 'park@example.org')
        campaign, approval = self.campaign_preview(self.campaign_data(venue, other))
        self.client.post(campaign, approval)
        url = reverse('booking:record_delete', args=['locations', venue.pk])
        self.assertContains(self.client.get(url), '1 unsent email will be cancelled')
        self.assertEqual(self.client.post(url, {'confirm': 'yes', 'revision': 1}).status_code, 302)
        self.assertEqual(BookingOutreachMessage.objects.get(draft__location=venue).job.status, 'cancelled')
        with patch('booking.services.mail_delivery.http_json', side_effect=self.http):
            process_batch()
        self.assertEqual(BookingOutreachMessage.objects.get(draft__location=other).status, 'sent')
        self.assertContains(self.client.get(campaign), 'Cancelled')
        self.assertFalse(BookingSuppression.objects.exists())

    def test_delete_opportunity_preserves_sent_mail_and_removes_followup_action(self):
        message = self.sent()
        opportunity = message.draft.opportunity
        opportunity.refresh_from_db()
        response = self.client.post(reverse('booking:record_delete', args=['opportunities', opportunity.pk]),
            {'revision': opportunity.revision, 'confirm': 'yes'})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(reverse('booking:message', args=[message.pk]))
        self.assertContains(page, 'Deleted opportunity')
        self.assertNotContains(page, 'Draft a reviewed follow-up')
        self.assertEqual(BookingOutreachMessage.objects.get(pk=message.pk).status, 'sent')

    def check_bulk_blacklist(self, kind):
        self.login(self.editor)
        event = BookingOpportunity.objects.get(group=self.a)
        message = self.approved()
        record = event if kind == 'opportunities' else event.contact
        url = reverse('booking:bulk_records', args=[kind])
        preview = self.client.post(url, {'action': 'blacklist', 'selected': [record.pk]})
        self.assertEqual(self.client.post(url, {'action': 'blacklist', 'preview': preview.context['preview'],
            'confirm': 'yes', 'reason': 'Outreach declined'}).status_code, 302)
        message.refresh_from_db()
        self.assertEqual(message.status, 'cancelled')
        self.assertEqual(message.job.status, 'cancelled')
        self.assertEqual(list(self.client.get(reverse('booking:locations')).context['page']), [event.venue])
        self.assertFalse(self.client.get(reverse('booking:directory', args=['opportunities'])).context['page'])
        return event

    def test_bulk_blacklist_opportunity_cancels_mail_and_keeps_contact(self):
        event = self.check_bulk_blacklist('opportunities')
        self.assertEqual(list(self.client.get(reverse('booking:contacts')).context['page']), [event.contact])

    def test_bulk_blacklist_contact_cancels_mail_and_hides_opportunity(self):
        self.check_bulk_blacklist('contacts')
        self.assertFalse(self.client.get(reverse('booking:contacts')).context['page'])

    def test_bulk_delete_rechecks_processing_mail_before_archiving_any_opportunity(self):
        self.login()
        event = BookingOpportunity.objects.get(group=self.a)
        message = self.approved()
        other = BookingOpportunity.objects.create(group=self.a, name='Unrelated date', event_year=2027,
            event_date=date(2027, 8, 1), contact=event.contact, venue=event.venue)
        url = reverse('booking:bulk_records', args=['opportunities'])
        selection = {'action': 'delete', 'selected': [other.pk, event.pk]}
        preview = self.client.post(url, selection)
        self.assertContains(preview, '1 unsent email will be cancelled')
        BookingJob.objects.filter(pk=message.job_id).update(status='processing')
        response = self.client.post(url, {'action': 'delete', 'confirm': 'yes', 'preview': preview.context['preview']})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(BookingOpportunity.objects.filter(group=self.a, is_archived=True).exists())
        self.assertContains(self.client.post(url, selection), 'Gmail is processing an email')

    def test_location_blacklist_requires_reason_and_blocks_only_this_location(self):
        event = BookingOpportunity.objects.get(group=self.a)
        venue = event.venue
        other = BookingLocation.objects.create(group=self.a, name='Same promoter')
        BookingContactLocation.objects.create(group=self.a, location=other, contact=event.contact)
        url = reverse('booking:location_detail', args=[venue.pk])
        block = {'action': 'blacklist', 'reason': 'No longer hosts bands'}
        self.login(group=self.b)
        self.assertEqual(self.client.post(url, block).status_code, 404)
        self.login(self.editor)
        self.assertContains(self.client.get(url), 'Blacklist location')
        for reason in ('  ', 'a' * 1001):
            self.assertTrue(self.client.post(url, dict(block, reason=reason)).context['blacklist_form'].errors)
        self.assertFalse(BookingSuppression.objects.exists())
        message = self.approved()
        response = self.client.post(url, block, follow=True)
        self.assertContains(response, 'Location blacklisted')
        self.assertContains(response, block['reason'])
        self.assertNotContains(response, 'Log outreach')
        self.assertNotContains(response, 'mailto:')
        entry = BookingSuppression.objects.get(group=self.a, kind='identity', value=str(venue.identity))
        self.assertTrue(entry.active and entry.do_not_contact)
        self.assertEqual(entry.created_by, self.editor)
        self.assertContains(self.client.get(reverse('booking:suppressions')), venue.name)
        self.assertNotContains(self.client.get(reverse('booking:locations')), venue.name)
        opportunity = reverse('booking:record_detail', args=['opportunities', event.pk])
        self.assertNotContains(self.client.get(opportunity), 'Create outreach draft')
        self.assertEqual(self.client.post(opportunity, {'action': 'log_outreach'}).status_code, 400)
        message.refresh_from_db()
        self.assertEqual(message.status, 'cancelled')
        self.assertEqual(message.job.status, 'cancelled')
        with patch('booking.services.mail_delivery.http_json') as http:
            process_batch()
            http.assert_not_called()
        with self.assertRaises(ValidationError):
            self.draft()
        self.client.post(reverse('booking:restore_suppression', args=[entry.pk]))
        self.assertContains(self.client.get(url), 'Outreach blocked')
        self.assertEqual([row.pk for row in self.client.get(reverse('booking:campaign_new')).context['locations']],
            [other.pk])

    def test_location_blacklist_stops_queued_send_and_gmail_export_and_stale_review(self):
        BookingGmailConnection.objects.filter(group=self.a).update(granted_scopes=[GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE])
        venue = BookingLocation.objects.get(group=self.a)
        other = self.campaign_location()
        stale, token = self.campaign_preview(self.campaign_data(venue))
        for action in ('send', 'draft'):
            url, approval = self.campaign_preview(self.campaign_data(venue, other, action=action))
            self.assertEqual(self.client.post(url, approval).status_code, 302)
        self.client.post(reverse('booking:location_detail', args=[venue.pk]),
            {'action': 'blacklist', 'reason': 'Closed'})
        self.assertEqual(BookingDraft.objects.filter(location=venue, status='cancelled').count(), 2)
        self.assertEqual(BookingJob.objects.filter(status='cancelled', error_code='location_blacklisted').count(), 2)
        self.assertEqual(BookingJob.objects.filter(status='pending').count(), 2)
        self.assertContains(self.client.post(stale, token), 'Outreach blocked')
        self.assertFalse(BookingOutreachMessage.objects.filter(draft__location=venue, status='approved').exists())
        self.assertEqual(BookingOutreachMessage.objects.get(draft__location=other).status, 'approved')

    def test_suppression_after_approval_prevents_provider_calls(self):
        message = self.approved()
        BookingSuppression.objects.create(group=self.a, kind='email', value=message.snapshot['to'], reason='Opted out', do_not_contact=True)
        with patch('booking.services.mail_delivery.http_json') as http: process_batch()
        http.assert_not_called(); message.refresh_from_db()
        self.assertEqual(message.status, 'failed')

    def test_suppression_during_profile_prevents_send(self):
        message = self.approved()
        def response(url, **kwargs):
            if url.endswith('/profile'):
                BookingSuppression.objects.create(group=self.a, kind='email', value=message.snapshot['to'], reason='Opted out')
            return self.http(url, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=response) as http: process_batch()
        self.assertFalse(any(c.args[0].endswith('/messages/send') for c in http.call_args_list))

    def test_role_and_key_revocation_block_queued_sends(self):
        message = self.approved()
        BookingGmailConnection.objects.filter(group=self.a).update(generation=2)
        with patch('booking.services.mail_delivery.http_json') as http: process_batch()
        http.assert_not_called(); message.refresh_from_db(); self.assertEqual(message.status, 'failed')

    def test_sender_mismatch_never_sends(self):
        self.approved()
        with patch('booking.services.mail_delivery.http_json', side_effect=[{'access_token': 'x'}, {'emailAddress': 'wrong@example.com'}]) as http:
            process_batch()
        self.assertEqual(http.call_count, 2)
        self.assertEqual(BookingOutreachMessage.objects.get().status, 'failed')

    def test_uncertain_send_is_never_replayed_after_lease_recovery(self):
        message = self.approved()
        def response(url, **kwargs):
            if url.endswith('/messages/send'): raise ProviderError('google_transport')
            return self.http(url, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=response): process_batch()
        message.refresh_from_db(); self.assertEqual(message.status, 'uncertain')
        BookingJob.objects.filter(pk=message.job_id).update(status='processing', lease_until=timezone.now()-timedelta(seconds=1))
        with patch('booking.services.mail_delivery.http_json') as http: process_batch()
        http.assert_not_called()
        self.assertEqual(BookingOutreachMessage.objects.get().status, 'uncertain')

    def test_reconciliation_requires_exact_sent_content_and_never_resends(self):
        message = self.approved()
        BookingOutreachMessage.objects.filter(pk=message.pk).update(status='uncertain')
        BookingJob.objects.filter(pk=message.job_id).update(status='failed')
        message.refresh_from_db()
        queue_read(self.a, self.manager, message, 'gmail_reconcile')
        def response(url, **kwargs):
            if '/messages?' in url: return {'messages': [{'id': 'confirmed'}]}
            if '/messages/confirmed?' in url:
                return {'raw': message.raw, 'id': 'confirmed', 'threadId': 'thread-confirmed', 'labelIds': ['SENT']}
            return self.http(url, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=response) as http: process_batch()
        message.refresh_from_db(); self.assertEqual(message.status, 'sent', message.error_code)
        self.assertFalse(any(c.kwargs.get('method') == 'POST' and '/gmail/v1/' in c.args[0] for c in http.call_args_list))

    def test_missing_reconciliation_result_stays_uncertain(self):
        message = self.approved(); BookingOutreachMessage.objects.filter(pk=message.pk).update(status='uncertain')
        BookingJob.objects.filter(pk=message.job_id).update(status='failed'); message.refresh_from_db()
        queue_read(self.a, self.manager, message, 'gmail_reconcile')
        with patch('booking.services.mail_delivery.http_json', side_effect=[{'access_token': 'x'},
            {'emailAddress': message.mailbox}, {'messages': []}]): process_batch()
        message.refresh_from_db(); self.assertEqual(message.status, 'uncertain')

    def test_send_confirmed_during_revocation_preserves_proof(self):
        message = self.approved()
        def response(url, **kwargs):
            if url.endswith('/messages/send'):
                BookingSettings.objects.filter(group=self.a).update(enabled=False)
            return self.http(url, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=response): process_batch()
        message.refresh_from_db(); self.assertEqual(message.status, 'sent')

    def test_recipient_cooldown_includes_copies_and_expires(self):
        first = self.draft()
        first.cc = ['Copy@example.com']
        first.bcc = ['Hidden@example.com']
        first.save()
        message = self.approved(first)
        for address in (first.to, 'copy@example.com', 'hidden@example.com'):
            again = self.draft()
            again.to = address
            again.save()
            with self.assertRaisesMessage(ValidationError, 'last 24 hours'):
                self.approved(again)
        BookingOutreachMessage.objects.filter(pk=message.pk).update(status='cancelled', created_at=timezone.now()-timedelta(hours=25))
        self.approved()

    def test_cross_band_staff_viewer_and_locked_edit_boundaries(self):
        message = self.approved()
        self.login(group=self.b)
        for route in ('draft', 'send'):
            self.assertEqual(self.client.get(reverse('booking:'+route, args=[message.draft_id])).status_code, 404)
        self.assertEqual(self.client.get(reverse('booking:message', args=[message.pk])).status_code, 404)
        self.login(self.staff)
        self.assertEqual(self.client.get(reverse('booking:message', args=[message.pk])).status_code, 200)
        self.login(self.staff, group=self.b)
        self.assertEqual(self.client.get(reverse('booking:message', args=[message.pk])).status_code, 404)
        self.login()
        self.assertEqual(self.client.post(reverse('booking:draft', args=[message.draft_id]), {}).status_code, 400)

    def test_send_scope_is_explicit_and_bound_to_existing_mailbox(self):
        account = BookingGmailConnection.objects.get(group=self.a)
        account.granted_scopes = [GMAIL_READ_SCOPE]; account.save()
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'enable_reviewed_send'})
        params = parse_qs(urlparse(response.url).query)
        self.assertIn(GMAIL_SEND_SCOPE, params['scope'][0])
        with patch('booking.gmail_views.exchange_gmail_code', return_value={'access_token': 'x', 'refresh_token': 'new',
            'scope': GMAIL_READ_SCOPE+' '+GMAIL_SEND_SCOPE}), patch('booking.gmail_views.gmail_profile', return_value={'emailAddress': 'different@example.com'}):
            response = self.client.get(reverse('booking:gmail_callback'), {'state': params['state'][0], 'code': 'x'})
        self.assertEqual(response.status_code, 400)
        account.refresh_from_db(); self.assertEqual(account.granted_scopes, [GMAIL_READ_SCOPE])

    def test_readonly_reconnect_does_not_inherit_send_scope(self):
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'read_profile'})
        params = parse_qs(urlparse(response.url).query)
        with patch('booking.gmail_views.exchange_gmail_code', return_value={'access_token': 'x', 'refresh_token': 'new',
            'scope': GMAIL_READ_SCOPE+' '+GMAIL_SEND_SCOPE}), patch('booking.gmail_views.gmail_profile', return_value={'emailAddress': f'band{self.a.pk}@example.com'}):
            response = self.client.get(reverse('booking:gmail_callback'), {'state': params['state'][0], 'code': 'x'})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(GMAIL_SEND_SCOPE, BookingGmailConnection.objects.get(group=self.a).granted_scopes)

    def reply_response(self, message):
        return {'id': message.gmail_thread_id, 'messages': [{'id': 'reply-1', 'threadId': message.gmail_thread_id,
            'internalDate': str(int(timezone.now().timestamp()*1000)), 'snippet': 'Please send availability.',
            'payload': {'headers': [{'name': 'From', 'value': message.snapshot['to']},
                {'name': 'To', 'value': message.mailbox}, {'name': 'Subject', 'value': 'Re: Booking inquiry'}]}}]}

    def test_replies_are_scoped_expiring_and_do_not_send_or_change_stage(self):
        message = self.sent()
        queue_read(self.a, self.manager, message, 'gmail_replies', 7)
        with patch('booking.services.mail_delivery.http_json', side_effect=[{'access_token': 'x'},
            {'emailAddress': message.mailbox}, self.reply_response(message)]) as http: process_batch()
        self.assertEqual(BookingReply.objects.count(), 1)
        self.assertEqual(BookingOpportunity.objects.get(group=self.a).stage, 'confirmed')
        self.assertIn('format=metadata', http.call_args.args[0])
        purge_messages(self.a)
        self.assertFalse(BookingConversationReference.objects.filter(purged=False).exists())
        queue_read(self.a, self.manager, message, 'gmail_replies', 7)
        with patch('booking.services.mail_delivery.http_json', side_effect=[{'access_token': 'x'},
            {'emailAddress': message.mailbox}, self.reply_response(message)]): process_batch()
        self.assertFalse(BookingConversationReference.objects.filter(purged=False).exists())
        self.assertEqual(BookingOutreachMessage.objects.get().snapshot['body'], message.snapshot['body'])

    def test_purge_during_reply_read_discards_results(self):
        message = self.sent(); queue_read(self.a, self.manager, message, 'gmail_replies')
        def response(url, **kwargs):
            if '/threads/' in url:
                self.client.post(reverse('booking:purge_mail'), {'confirm': 'delete_imported_email'})
                return self.reply_response(message)
            return self.http(url, **kwargs)
        with patch('booking.services.mail_delivery.http_json', side_effect=response): process_batch()
        self.assertFalse(BookingReply.objects.exists())

    def test_followup_uses_only_confirmed_same_band_thread(self):
        message = self.sent()
        followup = compose(self.a, self.editor, message.draft.opportunity, {'contact': message.draft.contact}, message)
        self.assertEqual(snapshot(followup, message.mailbox)['thread_id'], message.gmail_thread_id)
        other = BookingOpportunity.objects.get(group=self.b)
        with self.assertRaises(ValidationError): compose(self.b, self.editor, other, {'contact': other.contact}, message)

    def calendar(self):
        member = GroupMembership.objects.get(group=self.a, user=self.manager)
        GroupCalendarRole.objects.create(membership=member, role='calendar_editor')
        return BandmateLocalCalendar.objects.create(group=self.a, name='Gig calendar', write_enabled=True)

    def publication_data(self, calendar, **changes):
        return {'target': f'local:{calendar.pk}', 'title': 'Reviewed concert', 'timezone': 'America/Los_Angeles',
            'is_all_day': 'on', 'start_date': '2027-07-10', 'end_date': '2027-07-11', 'location': 'Stage',
            'description': 'Public description', 'operation_key': uuid.uuid4(), 'action': 'create',
            'confirm': 'reviewed_calendar_action', **changes}

    def test_publication_requires_both_roles_and_confirmed_gig(self):
        calendar = BandmateLocalCalendar.objects.create(group=self.a, name='Local', write_enabled=True)
        opportunity = BookingOpportunity.objects.get(group=self.a)
        url = reverse('booking:publication', args=[opportunity.pk])
        self.login(self.viewer)
        self.assertEqual(self.client.post(url, self.publication_data(calendar)).status_code, 404)
        member = GroupMembership.objects.get(group=self.a, user=self.viewer)
        GroupCalendarRole.objects.create(membership=member, role='calendar_editor')
        BookingOpportunity.objects.filter(pk=opportunity.pk).update(stage='offered')
        self.assertEqual(self.client.post(url, self.publication_data(calendar)).status_code, 400)
        self.assertFalse(LocalEvent.objects.exists())

    def test_publication_dedup_update_unlink_relink_remove(self):
        calendar = self.calendar(); opportunity = BookingOpportunity.objects.get(group=self.a)
        url = reverse('booking:publication', args=[opportunity.pk]); data = self.publication_data(calendar)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(LocalEvent.objects.count(), 1)
        link = BookingCalendarPublication.objects.get(); event = LocalEvent.objects.get()
        data.update(action='update', title='Updated', operation_key=uuid.uuid4(), version=event.version, publication_revision=link.revision)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        event.refresh_from_db(); self.assertEqual(event.title, 'Updated')
        for action in ('unlink', 'relink', 'delete'):
            link.refresh_from_db(); data.update(action=action, publication_revision=link.revision, operation_key=uuid.uuid4(), version=event.version)
            self.assertEqual(self.client.post(url, data).status_code, 302, action)
            event.refresh_from_db()
            self.assertEqual(event.is_deleted, action == 'delete')

    def test_publication_does_not_follow_opportunity_edits(self):
        calendar = self.calendar(); opportunity = BookingOpportunity.objects.get(group=self.a)
        url = reverse('booking:publication', args=[opportunity.pk])
        self.client.post(url, self.publication_data(calendar))
        BookingOpportunity.objects.filter(pk=opportunity.pk).update(name='Changed privately')
        self.assertEqual(LocalEvent.objects.get().title, 'Reviewed concert')
        self.login(group=self.b)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_ai_draft_requires_consent_and_only_selects_approved_paragraphs(self):
        draft = self.draft()
        run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        self.assertFalse(BookingJob.objects.exists())
        self.assertEqual(self.client.post(reverse('booking:research_confirm', args=[run.pk]), {'consent': 'scoped_read'}).status_code, 400)
        confirm_preview(self.a, self.manager, run.pk)
        response = {'status': 'completed', 'usage': {'input_tokens': 100, 'output_tokens': 20},
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps({'paragraph_ids': ['0', '2']})}]}]}
        with patch('booking.services.draft_ai.http_json', side_effect=[{'input_tokens': 100}, response]) as http: process_batch()
        draft.refresh_from_db(); run.refresh_from_db()
        self.assertEqual(run.status, 'succeeded', run.last_error_code)
        self.assertEqual(draft.ai_suggestion['body'], 'Hello Booker,\n\nThank you.')
        self.assertIn('We are', draft.body)
        self.assertEqual(http.call_args.kwargs['token'], f'ai-{self.a.pk}')
        self.assertEqual(BookingAIUsage.objects.get().task_type, 'draft_writing')
        self.assertFalse(BookingOutreachMessage.objects.exists())
        self.assertEqual(self.client.post(reverse('booking:adopt_draft_ai', args=[draft.pk]),
            {'confirm': 'reviewed_draft_suggestion', 'run_id': run.pk}).status_code, 302)
        draft.refresh_from_db(); self.assertNotIn('We are', draft.body)

    def test_ai_invented_paragraph_is_rejected_and_usage_recorded(self):
        draft = self.draft(); run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        confirm_preview(self.a, self.manager, run.pk)
        response = {'status': 'completed', 'usage': {'input_tokens': 100, 'output_tokens': 20},
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': '{"paragraph_ids":["invented"]}'}]}]}
        with patch('booking.services.draft_ai.http_json', side_effect=[{'input_tokens': 100}, response]): process_batch()
        draft.refresh_from_db(); self.assertEqual(draft.ai_suggestion, {})
        self.assertEqual(BookingBudgetReservation.objects.get().status, 'settled')
        self.assertEqual(BookingAIUsage.objects.get().result, 'invalid_draft_arrangement')

    def test_usage_report_and_export_are_tenant_scoped(self):
        BookingAIUsage.objects.create(group=self.b, task_type='private-other', key_fingerprint='secret', result='completed')
        response = self.client.get(reverse('booking:usage'))
        self.assertContains(response, 'By model'); self.assertNotContains(response, 'private-other')
        response = self.client.get(reverse('booking:usage_export'))
        self.assertEqual(response.json()['usage'], [])
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_readonly_account_cannot_approve_send(self):
        BookingGmailConnection.objects.filter(group=self.a).update(granted_scopes=[GMAIL_READ_SCOPE])
        with self.assertRaises(ValidationError): self.approved()
        self.assertFalse(BookingJob.objects.exists())

    def test_cancel_before_start_never_sends(self):
        message = self.approved()
        self.assertEqual(self.client.post(reverse('booking:cancel_send', args=[message.pk])).status_code, 302)
        with patch('booking.services.mail_delivery.http_json') as http: process_batch()
        http.assert_not_called(); message.refresh_from_db(); self.assertEqual(message.status, 'cancelled')

    def test_cc_domain_opt_out_is_checked(self):
        draft = self.draft(); draft.cc = ['second@restricted.example']; draft.save()
        BookingSuppression.objects.create(group=self.a, kind='domain', value='restricted.example', reason='No contact', active=False, do_not_contact=True)
        with self.assertRaises(ValidationError): self.approved(draft)

    def test_two_bands_send_only_from_their_own_mailboxes_and_keys(self):
        message = self.approved(self.draft(self.b))
        def response(url, **kwargs):
            if url.endswith('/token'):
                self.assertEqual(kwargs['body']['refresh_token'], f'refresh-{self.b.pk}')
                return {'access_token': 'other-band-token'}
            self.assertEqual(kwargs['token'], 'other-band-token')
            if url.endswith('/profile'): return {'emailAddress': message.mailbox}
            if url.endswith('/messages/send'):
                raw = base64.urlsafe_b64decode(kwargs['body']['raw']).decode()
                self.assertIn('From: '+message.mailbox, raw)
                return {'id': 'b-sent', 'threadId': 'b-thread'}
            raise AssertionError('Unexpected request')
        with patch('booking.services.mail_delivery.http_json', side_effect=response): process_batch()
        message.refresh_from_db(); self.assertEqual(message.status, 'sent')
        self.assertFalse(BookingOutreachMessage.objects.filter(group=self.a).exists())

    def test_ai_changed_draft_never_transmitted(self):
        draft = self.draft(); run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        confirm_preview(self.a, self.manager, run.pk)
        BookingDraft.objects.filter(pk=draft.pk).update(body='Edited after consent', revision=2)
        with patch('booking.services.draft_ai.http_json') as http: process_batch()
        http.assert_not_called(); run.refresh_from_db(); self.assertEqual(run.last_error_code, 'ai_scope_changed')

    def test_ai_unknown_result_retains_budget_and_never_replays(self):
        draft = self.draft(); run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        confirm_preview(self.a, self.manager, run.pk)
        with patch('booking.services.draft_ai.http_json', side_effect=[{'input_tokens': 100}, ProviderError('google_transport')]): process_batch()
        self.assertEqual(BookingBudgetReservation.objects.get().status, 'started')
        self.assertEqual(BookingAIUsage.objects.get().result, 'uncertain')
        BookingJob.objects.filter(pk=run.job_id).update(status='processing', lease_until=timezone.now()-timedelta(seconds=1))
        BookingResearchRun.objects.filter(pk=run.pk).update(status='running')
        with patch('booking.services.draft_ai.http_json') as http: process_batch()
        http.assert_not_called()

    def test_ai_input_limit_releases_reservation(self):
        draft = self.draft(); run = new_preview(self.a, self.manager, 'ai_draft', {'draft_id': draft.pk})
        confirm_preview(self.a, self.manager, run.pk)
        with patch('booking.services.draft_ai.http_json', return_value={'input_tokens': 99999}) as http: process_batch()
        self.assertEqual(http.call_count, 1)
        self.assertEqual(BookingBudgetReservation.objects.get().status, 'released')

    def test_header_injection_and_duplicate_recipients_are_rejected(self):
        draft = self.draft()
        url = reverse('booking:draft', args=[draft.pk])
        data = {'to': draft.to, 'subject': 'Pitch\nBcc: other@example.com', 'body': 'Test', 'revision': draft.revision}
        response = self.client.post(url, data)
        self.assertContains(response, 'single-line subject')
        data.update(subject='Pitch', cc=draft.to)
        self.assertContains(self.client.post(url, data), 'Do not repeat recipients')
        self.assertFalse(BookingJob.objects.exists())

    def test_reply_read_cannot_accept_arbitrary_thread_or_other_band_message(self):
        message = self.sent(); self.login(group=self.b)
        self.assertEqual(self.client.post(reverse('booking:mail_read', args=[message.pk, 'gmail_replies']),
            {'confirm': 'gmail_replies', 'thread_id': 'foreign'}).status_code, 404)
        self.login(); queue_read(self.a, self.manager, message, 'gmail_replies')
        result = self.reply_response(message); result['id'] = 'wrong-thread'
        with patch('booking.services.mail_delivery.http_json', side_effect=[{'access_token': 'x'}, {'emailAddress': message.mailbox}, result]): process_batch()
        self.assertFalse(BookingReply.objects.exists())

    def test_google_publication_revoked_booking_role_prevents_remote_write(self):
        from calendar_integrations.services.google_mutations import process_operation
        from unittest.mock import Mock
        self.calendar()
        account = CalendarGoogleAccount.objects.create(group=self.a, is_connected=True,
            granted_scopes=['https://www.googleapis.com/auth/calendar.events'])
        calendar = ConnectedCalendar.objects.create(account=account, external_calendar_id='public-calendar', name='Google',
            write_enabled=True, access_role='writer')
        opportunity = BookingOpportunity.objects.get(group=self.a)
        data = self.publication_data(calendar); data['target'] = f'google:{calendar.pk}'
        self.assertEqual(self.client.post(reverse('booking:publication', args=[opportunity.pk]), data).status_code, 302)
        operation = CalendarWriteOperation.objects.get()
        BookingSettings.objects.filter(group=self.a).update(enabled=False)
        client = Mock(); process_operation(operation, client=client)
        client.write.assert_not_called(); client.calendar.assert_not_called()
        operation.refresh_from_db(); self.assertEqual(operation.status, 'failed')

    def test_google_publication_rechecks_booking_before_write(self):
        from calendar_integrations.services.google_mutations import process_operation
        from unittest.mock import Mock
        self.calendar()
        account = CalendarGoogleAccount.objects.create(group=self.a, is_connected=True,
            granted_scopes=['https://www.googleapis.com/auth/calendar.events'])
        calendar = ConnectedCalendar.objects.create(account=account, external_calendar_id='public-calendar', name='Google',
            write_enabled=True, access_role='writer')
        opportunity = BookingOpportunity.objects.get(group=self.a)
        data = self.publication_data(calendar); data['target'] = f'google:{calendar.pk}'
        self.client.post(reverse('booking:publication', args=[opportunity.pk]), data)
        operation = CalendarWriteOperation.objects.get()
        client = Mock(); client.calendar.return_value = {'accessRole': 'writer'}
        def revoke(*args):
            BookingSettings.objects.filter(group=self.a).update(enabled=False)
            raise ProviderError('not_found', 404)
        client.event.side_effect = revoke
        process_operation(operation, client=client)
        client.write.assert_not_called(); operation.refresh_from_db(); self.assertEqual(operation.status, 'failed')

    def test_local_test_profile_blocks_new_and_previously_approved_sends(self):
        self.approved()
        with override_settings(BOOKING_SEND_ENABLED=False), patch('booking.services.mail_delivery.http_json') as http:
            with self.assertRaisesMessage(ValidationError, 'Sending is disabled'):
                self.approved(self.draft(self.b))
            process_batch()
        http.assert_not_called()
        self.assertEqual(BookingOutreachMessage.objects.get().error_code, 'sending_disabled')

    def test_linked_publication_suppresses_only_duplicate_event_overlay(self):
        from datetime import datetime, timezone as dt_timezone
        from .presentation import milestones
        calendar = self.calendar(); opportunity = BookingOpportunity.objects.get(group=self.a)
        url = reverse('booking:publication', args=[opportunity.pk])
        start, end = datetime(2027, 7, 1, tzinfo=dt_timezone.utc), datetime(2027, 8, 1, tzinfo=dt_timezone.utc)
        self.assertTrue(any(e['id'].startswith('booking:event:') for e in milestones(self.manager, self.a, start, end)[1]))
        self.client.post(url, self.publication_data(calendar))
        self.assertFalse(any(e['id'].startswith('booking:event:') for e in milestones(self.manager, self.a, start, end)[1]))
        BookingCalendarPublication.objects.update(linked=False)
        self.assertTrue(any(e['id'].startswith('booking:event:') for e in milestones(self.manager, self.a, start, end)[1]))

    def test_followup_subject_change_cannot_approve_wrong_thread(self):
        message = self.sent()
        followup = compose(self.a, self.editor, message.draft.opportunity, {'contact': message.draft.contact}, message)
        followup.subject = 'Different conversation'
        with self.assertRaisesMessage(ValidationError, 'retain the original subject'):
            snapshot(followup, message.mailbox)
