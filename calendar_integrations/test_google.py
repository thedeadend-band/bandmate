import copy
import logging
import tempfile
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlparse, parse_qs
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from bandmate.credential_vault import seal, unseal, rotate, VaultUnavailable
from bandmate.log_filters import OAuthQueryRedactor
from player.models import Group, GroupMembership
from .models import CalendarOAuthClient, CalendarGoogleAccount, ConnectedCalendar, GoogleEvent, GroupCalendarRole, GoogleOAuthState, CalendarWriteOperation
from .permissions import GOOGLE_READ_SCOPES, GOOGLE_EVENT_WRITE_SCOPE
from .services.google import ProviderError, GoogleCalendarClient
from .services.sync import sync_calendar, event_values, cache_event
from .services.mutations import submit
from .services.google_mutations import process_operation


class GoogleCalendarTests(TestCase):
    def test_acl_downgrade_redacts_old_cache_even_when_sync_fails(self):
        cache_event(self.calendar, self.event())
        self.provider.calendar.return_value = {'accessRole': 'freeBusyReader'}
        self.provider.events.side_effect = ProviderError('down', 503)
        with self.assertRaises(ProviderError):
            sync_calendar(self.calendar, self.provider)
        event = GoogleEvent.objects.get(calendar=self.calendar)
        self.assertEqual((event.title, event.description, event.location), ('Busy', '', ''))
        self.assertFalse(event.mutable)
        self.assertEqual(self.provider.events.call_args.kwargs['sync_token'], '')

    def test_pending_oauth_cannot_undo_disconnect(self):
        params = self.start_oauth()
        self.client.post(reverse('calendar_integrations:google_disconnect', args=[self.account.pk]))
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={'access_token': 'access',
                'refresh_token': 'refresh', 'scope': ' '.join(GOOGLE_READ_SCOPES)}), patch(
                'calendar_integrations.oauth_views.identity', return_value={'email': self.account.email, 'email_verified': True}):
            response = self.client.get(reverse('calendar_integrations:google_callback'), {'state': params['state'][0], 'code': 'code'})
        self.assertEqual(response.status_code, 400)
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_connected)

    def test_malformed_event_preserves_cache_and_cursor(self):
        cache_event(self.calendar, self.event())
        self.provider.events.return_value = {'items': [None], 'nextSyncToken': 'bad'}
        with self.assertRaises(ProviderError):
            sync_calendar(self.calendar, self.provider)
        self.calendar.refresh_from_db()
        self.assertEqual(self.calendar.sync_token, 'previous')
        self.assertEqual(GoogleEvent.objects.filter(is_deleted=False).count(), 1)

    @classmethod
    def setUpTestData(cls):
        cls.group = Group.objects.create(name='Google band')
        cls.other = Group.objects.create(name='Other Google band')
        cls.user = User.objects.create_user('google-manager')
        membership = GroupMembership.objects.create(user=cls.user, group=cls.group)
        GroupCalendarRole.objects.create(membership=membership, role='calendar_manager')
        cls.other_membership = GroupMembership.objects.create(user=cls.user, group=cls.other)
        GroupCalendarRole.objects.create(membership=cls.other_membership, role='calendar_manager')
        cls.account = CalendarGoogleAccount.objects.create(group=cls.group, email='band@example.com',
            is_connected=True, granted_scopes=[*GOOGLE_READ_SCOPES, GOOGLE_EVENT_WRITE_SCOPE])
        cls.calendar = ConnectedCalendar.objects.create(account=cls.account, name='Google', external_calendar_id='shared@example.com',
            access_role='writer', write_enabled=True, sync_token='previous', last_full_sync_at=timezone.now())
        cls.other_account = CalendarGoogleAccount.objects.create(group=cls.other, email='other@example.com', is_connected=True)
        cls.other_calendar = ConnectedCalendar.objects.create(account=cls.other_account, name='Other', external_calendar_id='other')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key_file = Path(self.temp.name) / 'keys'
        self.key_file.write_bytes(Fernet.generate_key() + b'\n')
        self.key_file.chmod(0o600)
        self.config = override_settings(BANDMATE_SECRET_KEY_FILE=str(self.key_file))
        self.config.enable()
        self.addCleanup(self.config.disable)
        for group, client_id in ((self.group, 'client'), (self.other, 'other-client')):
            CalendarOAuthClient.objects.create(group=group, client_id=client_id,
                secret_ciphertext=seal(group.pk, 'calendar-oauth-client', f'{client_id}-secret'),
                redirect_uri='https://bandmate.example/calendar/manage/google/callback/')
        self.account.refresh_ciphertext = seal(self.group.pk, 'google-calendar-refresh', 'refresh-a')
        self.account.save()
        self.client.force_login(self.user)
        session = self.client.session
        session['active_group_id'] = self.group.pk
        session.save()
        self.provider = Mock()
        self.provider.calendar.return_value = {'id': self.calendar.external_calendar_id, 'accessRole': 'writer'}

    def event(self, **changes):
        return {**{'id': 'existing', 'etag': 'version-1', 'summary': 'External rehearsal',
            'start': {'dateTime': '2027-01-05T18:00:00-08:00', 'timeZone': 'America/Los_Angeles'},
            'end': {'dateTime': '2027-01-05T20:00:00-08:00', 'timeZone': 'America/Los_Angeles'},
            'description': 'Notes', 'location': 'Studio'}, **changes}

    def payload(self):
        return {'title': 'Reviewed rehearsal', 'starts_at': '2027-01-06T02:00:00+00:00', 'ends_at': '2027-01-06T04:00:00+00:00',
            'is_all_day': False, 'timezone': 'America/Los_Angeles', 'location': 'Studio', 'description': 'Approved notes'}

    def operation(self, action='create'):
        event = None
        if action != 'create':
            cache_event(self.calendar, self.event())
            event = GoogleEvent.objects.get(calendar=self.calendar)
        return submit(self.user, self.group, self.calendar, action, uuid.uuid4(),
                      self.payload() if action != 'delete' else {}, event, 'version-1' if event else '')

    def test_site_admin_configures_encrypted_band_calendar_oauth_client(self):
        settings_url = reverse('admin_home')
        redirect_uri = 'https://calendar.example' + reverse('calendar_integrations:google_callback')
        secret = 'example-secret-never-in-html'
        data = {'action': 'calendar_oauth', 'client_id': 'client', 'client_secret': secret, 'redirect_uri': redirect_uri, 'group_id': self.group.pk}
        self.assertEqual(self.client.post(settings_url, data).status_code, 404)
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.assertEqual(self.client.post(settings_url, data).status_code, 302)
        client = CalendarOAuthClient.objects.get(group=self.group)
        self.assertEqual(unseal(self.group.pk, 'calendar-oauth-client', client.secret_ciphertext), secret)
        with self.assertRaises(VaultUnavailable):
            unseal(self.other.pk, 'calendar-oauth-client', client.secret_ciphertext)
        page = self.client.get(settings_url)
        self.assertContains(page, redirect_uri)
        self.assertNotContains(page, secret)
        response = self.client.post(reverse('calendar_integrations:google_connect'))
        self.assertEqual(parse_qs(urlparse(response.url).query)['redirect_uri'], [redirect_uri])
        from .services.google import exchange_code
        with patch('calendar_integrations.services.google.http_json') as http:
            exchange_code(client, 'example-code', 'example-verifier')
        self.assertEqual(http.call_args.kwargs['body']['client_secret'], secret)
        rejected = self.client.post(settings_url, {**data, 'client_id': 'different-client'})
        self.assertContains(rejected, 'Disconnect existing Google Calendar accounts')
        self.assertEqual(CalendarOAuthClient.objects.get(group=self.group).client_id, 'client')
        session = self.client.session
        session['active_group_id'] = self.other.pk
        session.save()
        self.assertContains(self.client.post(settings_url, data), 'The active band changed.')
        self.other_account.is_connected = False
        self.other_account.save(update_fields=['is_connected'])
        self.assertEqual(self.client.post(settings_url, {**data, 'client_id': 'new-other-client',
            'group_id': self.other.pk}).status_code, 302)
        self.assertEqual(CalendarOAuthClient.objects.get(group=self.other).client_id, 'new-other-client')
        self.assertEqual(CalendarOAuthClient.objects.get(group=self.group).client_id, 'client')
        self.assertFalse(GoogleOAuthState.objects.get(group=self.group).consumed)

    def test_vault_tenant_purpose_rotation_and_permissions(self):
        ciphertext = seal(self.group.pk, 'google-calendar-refresh', 'private-token')
        self.assertNotIn('private-token', ciphertext)
        self.assertEqual(unseal(self.group.pk, 'google-calendar-refresh', ciphertext), 'private-token')
        for group, purpose in [(self.other.pk, 'google-calendar-refresh'), (self.group.pk, 'gmail')]:
            with self.assertRaises(VaultUnavailable):
                unseal(group, purpose, ciphertext)
        old = self.key_file.read_bytes()
        self.key_file.write_bytes(Fernet.generate_key() + b'\n' + old)
        rotated = rotate(ciphertext)
        self.key_file.write_bytes(self.key_file.read_bytes().splitlines()[0] + b'\n')
        self.assertEqual(unseal(self.group.pk, 'google-calendar-refresh', rotated), 'private-token')
        self.key_file.chmod(0o644)
        with self.assertRaises(VaultUnavailable):
            seal(self.group.pk, 'test', 'secret')

    def test_incremental_pagination_and_tombstones(self):
        cache_event(self.calendar, self.event())
        self.provider.events.side_effect = [{'items': [self.event(id='new')], 'nextPageToken': 'page-2'},
            {'items': [{'id': 'existing', 'status': 'cancelled'}], 'nextSyncToken': 'next'}]
        sync_calendar(self.calendar, self.provider)
        self.assertTrue(GoogleEvent.objects.get(external_id='existing').is_deleted)
        self.assertEqual(GoogleEvent.objects.filter(is_deleted=False).count(), 1)
        self.calendar.refresh_from_db()
        self.assertEqual(self.calendar.sync_token, 'next')
        self.assertEqual(self.provider.events.call_args_list[1].kwargs['page_token'], 'page-2')
        self.assertEqual(self.provider.events.call_args_list[0].kwargs['sync_token'], 'previous')

    def test_410_resets_only_selected_calendar(self):
        cache_event(self.calendar, self.event())
        cache_event(self.other_calendar, self.event(id='other-event'))
        self.provider.events.side_effect = [ProviderError('expired', 410), {'items': [self.event(id='replacement')], 'nextSyncToken': 'reset'}]
        sync_calendar(self.calendar, self.provider)
        self.assertTrue(GoogleEvent.objects.get(calendar=self.calendar, external_id='existing').is_deleted)
        self.assertFalse(GoogleEvent.objects.get(calendar=self.other_calendar).is_deleted)
        self.assertEqual(self.provider.events.call_args_list[1].kwargs['sync_token'], '')

    def test_partial_sync_and_page_limit_preserve_cache_and_cursor(self):
        cache_event(self.calendar, self.event())
        self.provider.events.side_effect = [{'items': [self.event(id='new')], 'nextPageToken': 'p'}, ProviderError('down', 503)]
        with self.assertRaises(ProviderError):
            sync_calendar(self.calendar, self.provider)
        self.assertEqual(GoogleEvent.objects.count(), 1)
        self.calendar.refresh_from_db()
        self.assertEqual(self.calendar.sync_token, 'previous')

    def test_private_and_freebusy_details_never_cached(self):
        private = self.event(visibility='private', summary='PRIVATE', description='SENSITIVE')
        cache_event(self.calendar, private)
        event = GoogleEvent.objects.get(calendar=self.calendar)
        self.assertEqual(event.title, 'Busy')
        self.assertEqual(event.description, '')
        self.assertFalse(event.mutable)
        self.calendar.access_role = 'freeBusyReader'
        self.assertEqual(event_values(self.event(), self.calendar)['title'], 'Busy')

    def test_recurring_attendee_and_special_events_read_only(self):
        for changes in [{'recurringEventId': 'series'}, {'recurrence': ['RRULE:FREQ=WEEKLY']},
                        {'attendees': [{'email': 'person@example.com'}]}, {'eventType': 'outOfOffice'}]:
            self.assertFalse(event_values(self.event(**changes), self.calendar)['mutable'])

    def test_create_is_queued_and_provider_confirmation_required(self):
        op = self.operation()
        self.assertEqual(op.status, 'pending')
        self.assertFalse(GoogleEvent.objects.exists())
        self.provider.event.side_effect = ProviderError('not_found', 404)
        self.provider.write.return_value = self.event(id=op.event_id)
        process_operation(op, self.provider)
        op.refresh_from_db()
        self.assertEqual(op.status, 'succeeded')
        args = self.provider.write.call_args
        self.assertEqual(args.args[3]['id'], op.event_id)
        self.assertIn('bandmateOperation', args.args[3]['extendedProperties']['private'])

    def test_existing_event_patch_uses_etag_and_preserves_provider_properties(self):
        op = self.operation('update')
        self.provider.event.return_value = self.event(extendedProperties={'private': {'otherApp': 'keep'}})
        self.provider.write.return_value = self.event(etag='version-2')
        process_operation(op, self.provider)
        self.assertEqual(self.provider.write.call_args.kwargs['etag'], 'version-1')
        self.assertEqual(self.provider.write.call_args.args[3]['extendedProperties']['private']['otherApp'], 'keep')
        op.refresh_from_db()
        self.assertEqual(op.status, 'succeeded')

    def test_stale_etag_and_provider_412_conflict_without_overwrite(self):
        for etag, error in [('changed', None), ('version-1', ProviderError('conflict', 412))]:
            op = self.operation('update')
            self.provider.reset_mock()
            self.provider.event.side_effect = None
            self.provider.event.return_value = self.event(etag=etag)
            self.provider.write.side_effect = error
            process_operation(op, self.provider)
            op.refresh_from_db()
            self.assertEqual(op.status, 'conflict')
            if etag == 'changed':
                self.provider.write.assert_not_called()

    def test_stale_toggle_role_and_live_provider_acl_block_queued_write(self):
        op = self.operation()
        ConnectedCalendar.objects.filter(pk=self.calendar.pk).update(write_enabled=False)
        process_operation(op, self.provider)
        self.provider.write.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, 'failed')
        ConnectedCalendar.objects.filter(pk=self.calendar.pk).update(write_enabled=True)
        op = self.operation()
        self.provider.calendar.return_value = {'accessRole': 'reader'}
        process_operation(op, self.provider)
        self.provider.write.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, 'failed')

    def test_permission_revoked_during_remote_preflight_is_rechecked(self):
        op = self.operation()
        def revoke(*args):
            GroupCalendarRole.objects.filter(membership__user=self.user, membership__group=self.group).delete()
            raise ProviderError('absent', 404)
        self.provider.event.side_effect = revoke
        process_operation(op, self.provider)
        self.provider.write.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, 'failed')

    def test_uncertain_create_reconciles_without_duplicate(self):
        op = self.operation()
        self.provider.event.side_effect = ProviderError('absent', 404)
        self.provider.write.side_effect = ProviderError('timeout')
        process_operation(op, self.provider)
        op.refresh_from_db()
        self.assertEqual(op.status, 'processing')
        self.provider.event.side_effect = None
        self.provider.event.return_value = self.event(id=op.event_id, extendedProperties={'private': {'bandmateOperation': str(op.key)}})
        process_operation(op, self.provider)
        op.refresh_from_db()
        self.assertEqual(op.status, 'succeeded')
        self.assertEqual(self.provider.write.call_count, 1)

    def test_uncertain_patch_not_automatically_replayed(self):
        op = self.operation('update')
        self.provider.event.return_value = self.event()
        self.provider.write.side_effect = ProviderError('timeout')
        process_operation(op, self.provider)
        op.refresh_from_db()
        process_operation(op, self.provider)
        op.refresh_from_db()
        self.assertEqual(op.status, 'ambiguous')
        self.assertEqual(self.provider.write.call_count, 1)

    def test_delete_and_retry_of_remote_absence(self):
        op = self.operation('delete')
        self.provider.event.return_value = self.event()
        self.provider.write.return_value = {}
        process_operation(op, self.provider)
        op.refresh_from_db()
        self.assertEqual(op.status, 'succeeded')
        self.assertTrue(GoogleEvent.objects.get(external_id='existing').is_deleted)

    def test_429_bounded_backoff(self):
        op = self.operation()
        self.provider.calendar.side_effect = ProviderError('limited', 429)
        for attempt in range(5):
            process_operation(op, self.provider)
            op.refresh_from_db()
        self.assertEqual(op.status, 'failed')
        self.provider.write.assert_not_called()

    def test_gig_calendar_requires_consent_and_per_calendar_verification(self):
        self.calendar.write_enabled = False
        self.calendar.last_synced_at = timezone.now()
        self.calendar.save()
        self.account.granted_scopes = list(GOOGLE_READ_SCOPES)
        self.account.save()
        second = ConnectedCalendar.objects.create(account=self.account, name='Rehearsals',
            external_calendar_id='other-room', access_role='reader')
        sources = reverse('calendar_integrations:sources')
        add_gig = reverse('gig_create')
        option = f'value="google:{self.calendar.pk}"'
        page = self.client.get(add_gig)
        self.assertContains(page, 'No calendar is ready for gigs')
        self.assertNotContains(page, option)
        page = self.client.get(sources)
        self.assertContains(page, 'Authorize Google event editing')
        self.assertNotContains(page, 'Verify permissions and enable editing')
        self.assertContains(page, 'read-only access')

        params = self.start_oauth(self.calendar)
        self.assertIn(GOOGLE_EVENT_WRITE_SCOPE, params['scope'][0].split())
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={
                'access_token': 'access', 'refresh_token': 'refresh',
                'scope': ' '.join([*GOOGLE_READ_SCOPES, GOOGLE_EVENT_WRITE_SCOPE]),
        }), patch('calendar_integrations.oauth_views.identity', return_value={
                'email': self.account.email, 'email_verified': True,
        }), patch('calendar_integrations.oauth_views.calendar_list_from_token', return_value=[]):
            callback = self.client.get(reverse('calendar_integrations:google_callback'),
                {'state': params['state'][0], 'code': 'code'})
        self.assertRedirects(callback, sources)
        self.assertContains(self.client.get(sources), 'Verify permissions and enable editing')
        response = self.client.post(reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk]),
            {'write_enabled': 'true'})
        self.assertContains(self.client.get(response.url), 'next calendar sync')
        self.assertContains(self.client.get(sources), 'Verification pending')
        self.assertNotContains(self.client.get(add_gig), option)
        process_operation(CalendarWriteOperation.objects.get(), self.provider)
        page = self.client.get(add_gig)
        self.assertContains(page, option)
        self.assertNotContains(page, f'value="google:{second.pk}"')
        modes = {item['name']: item['mode'] for item in self.client.get(reverse('calendar')).context['calendar_sources']}
        self.assertEqual(modes['Google'], 'Can add gigs')
        self.assertEqual(modes['Rehearsals'], 'View only')
        self.assertContains(self.client.get(response.url), 'Editing was verified')
        self.provider.write.assert_not_called()

    def test_verify_now_completes_one_pending_check_without_sync_or_event_writes(self):
        self.calendar.write_enabled = False
        self.calendar.save()
        url = reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk])
        sources = reverse('calendar_integrations:sources')
        other = ConnectedCalendar.objects.create(account=self.account, name='Second', external_calendar_id='two')
        self.client.post(reverse('calendar_integrations:write_mode', args=['google', other.pk]), {'write_enabled': 'true'})
        first = self.client.post(url, {'write_enabled': 'true'})
        self.assertEqual(self.client.post(url, {'write_enabled': 'true'}).url, first.url)
        check = CalendarWriteOperation.objects.get(google_calendar=self.calendar)
        self.assertContains(self.client.get(sources), 'Verify now', count=2)
        data = {'write_enabled': 'true', 'verify_now': 'yes', 'verification_id': check.pk}
        with patch('calendar_integrations.views.GoogleCalendarClient', return_value=self.provider):
            response = self.client.post(url, data, follow=True)
            self.assertContains(response, 'Editing enabled')
            self.assertContains(response, 'Verify now', count=1)
            self.client.post(url, data)
            process_operation(check, self.provider)  # Timer already had a copy.
        self.provider.calendar.assert_called_once_with(self.calendar.external_calendar_id)
        self.provider.events.assert_not_called()
        self.provider.write.assert_not_called()
        self.assertEqual(CalendarWriteOperation.objects.get(google_calendar=other).status, 'pending')
        self.assertContains(self.client.get(reverse('gig_create')), f'value="google:{self.calendar.pk}"')

    def test_immediate_verification_obeys_retry_delay_and_reports_provider_denial(self):
        self.calendar.write_enabled = False
        self.calendar.save()
        url = reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk])
        self.provider.calendar.side_effect = ProviderError('limited', 429)
        with patch('calendar_integrations.views.GoogleCalendarClient', return_value=self.provider):
            data = {'write_enabled': 'true', 'verify_now': 'yes'}
            page = self.client.post(url, data, follow=True)
            self.assertContains(page, 'temporarily limited requests')
            self.assertNotContains(page, 'Verify now')
            self.client.post(url, data)
            self.provider.calendar.assert_called_once()
            op = CalendarWriteOperation.objects.get()
            self.assertEqual(op.attempts, 1)
            self.assertEqual(op.status, 'pending')
            CalendarWriteOperation.objects.update(retry_at=timezone.now() - timedelta(seconds=1))
            self.provider.calendar.side_effect = None
            self.provider.calendar.return_value = {'accessRole': 'reader'}
            page = self.client.post(url, {**data, 'verification_id': op.pk}, follow=True)
            self.assertContains(page, 'Verification failed')
            self.assertContains(page, 'calendar_write_denied')
        self.calendar.refresh_from_db()
        self.assertFalse(self.calendar.write_enabled)
        self.provider.write.assert_not_called()

    def test_cancelled_and_foreign_verifications_cannot_be_replayed(self):
        self.calendar.write_enabled = False
        self.calendar.save()
        url = reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk])
        self.client.post(url, {'write_enabled': 'true'})
        op = CalendarWriteOperation.objects.get()
        data = {'write_enabled': 'true', 'verify_now': 'yes', 'verification_id': op.pk}
        with patch('calendar_integrations.views.GoogleCalendarClient') as client:
            self.assertEqual(self.client.post(reverse('calendar_integrations:write_mode',
                args=['google', self.other_calendar.pk]), data).status_code, 404)
            self.client.post(url, {'write_enabled': 'false'})
            self.client.post(url, data)
            self.client.post(url, {'write_enabled': 'true', 'verify_now': 'yes', 'policy_version': '1'})
            client.assert_not_called()
        self.assertEqual(CalendarWriteOperation.objects.count(), 1)
        self.calendar.refresh_from_db()
        self.assertFalse(self.calendar.write_enabled)

    def test_timer_and_manager_cannot_run_the_same_check_concurrently(self):
        self.calendar.write_enabled = False
        self.calendar.save()
        url = reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk])
        self.client.post(url, {'write_enabled': 'true'})
        op = CalendarWriteOperation.objects.get()
        timer = Mock()

        def during_lookup(calendar_id):
            process_operation(op, timer)
            self.client.post(url, {'write_enabled': 'false'})
            return {'accessRole': 'owner'}

        self.provider.calendar.side_effect = during_lookup
        with patch('calendar_integrations.views.GoogleCalendarClient', return_value=self.provider):
            self.client.post(url, {'write_enabled': 'true', 'verification_id': op.pk, 'verify_now': 'yes'})
        timer.calendar.assert_not_called()
        self.provider.calendar.assert_called_once()
        self.calendar.refresh_from_db()
        op.refresh_from_db()
        self.assertFalse(self.calendar.write_enabled)
        self.assertEqual((op.status, op.error_code), ('failed', 'policy_changed'))

    def test_write_policy_enable_checks_live_acl_and_stale_disable(self):
        self.calendar.write_enabled = False
        self.calendar.save()
        url = reverse('calendar_integrations:write_mode', args=['google', self.calendar.pk])
        self.assertEqual(self.client.post(url, {'write_enabled': 'true'}).status_code, 302)
        op = CalendarWriteOperation.objects.get()
        self.client.post(url, {'write_enabled': 'false'})
        process_operation(op, self.provider)
        self.calendar.refresh_from_db()
        self.assertFalse(self.calendar.write_enabled)
        op.refresh_from_db()
        self.assertEqual(op.status, 'failed')
        self.client.post(url, {'write_enabled': 'true'})
        op = CalendarWriteOperation.objects.latest('pk')
        process_operation(op, self.provider)
        self.calendar.refresh_from_db()
        self.assertTrue(self.calendar.write_enabled)

    def start_oauth(self, target=None):
        response = self.client.post(reverse('calendar_integrations:google_connect'), {'calendar': target.pk} if target else {})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlparse(response.url).query)

    def complete_oauth(self, params, *, account=None, editing=False):
        scopes = list(GOOGLE_READ_SCOPES)
        if editing:
            scopes.append(GOOGLE_EVENT_WRITE_SCOPE)
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={
                'access_token': 'access', 'refresh_token': 'replacement-refresh', 'scope': ' '.join(scopes),
        }), patch('calendar_integrations.oauth_views.identity', return_value={
                'email': (account or self.account).email, 'email_verified': True,
        }), patch('calendar_integrations.oauth_views.calendar_list_from_token', return_value=[]):
            return self.client.get(reverse('calendar_integrations:google_callback'),
                {'state': params['state'][0], 'code': 'code'})

    def test_reconnecting_read_only_preserves_editing_and_warns(self):
        second = ConnectedCalendar.objects.create(account=self.account, name='Private',
            external_calendar_id='private', access_role='owner', write_enabled=True)
        original = self.account.refresh_ciphertext
        generation = self.account.generation
        url = reverse('calendar_integrations:google_accounts')
        page = self.client.get(url)
        self.assertContains(page, 'Reconnect with editing')
        self.assertContains(page, 'Switch account to view only')
        params = self.start_oauth()
        response = self.complete_oauth(params)
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertContains(self.client.get(url), 'kept the existing editing connection')
        self.assertEqual(self.complete_oauth(params).status_code, 400)
        self.account.refresh_from_db()
        self.assertEqual(self.account.generation, generation)
        self.assertEqual(self.account.refresh_ciphertext, original)
        self.assertIn(GOOGLE_EVENT_WRITE_SCOPE, self.account.granted_scopes)
        self.assertCountEqual(self.account.calendars.filter(write_enabled=True), [self.calendar, second])
        self.assertEqual(GoogleOAuthState.objects.get().verifier_ciphertext, '')
        self.assertContains(self.client.get(reverse('gig_create')), f'value="google:{second.pk}"')

    def test_editing_reconnect_requires_write_consent_and_keeps_calendar_choices(self):
        second = ConnectedCalendar.objects.create(account=self.account, name='Shows',
            external_calendar_id='shows', access_role='owner', write_enabled=False)
        original = self.account.refresh_ciphertext
        response = self.complete_oauth(self.start_oauth(self.calendar))
        self.assertContains(self.client.get(response.url), 'Google did not grant event editing')
        self.account.refresh_from_db()
        self.assertEqual(self.account.refresh_ciphertext, original)
        response = self.complete_oauth(self.start_oauth(self.calendar), editing=True)
        self.assertRedirects(response, reverse('calendar_integrations:sources'))
        self.account.refresh_from_db()
        self.assertNotEqual(self.account.refresh_ciphertext, original)
        self.assertTrue(self.account.calendars.get(pk=self.calendar.pk).write_enabled)
        self.assertFalse(self.account.calendars.get(pk=second.pk).write_enabled)

    def test_refresh_calendar_list_preserves_editing_without_new_consent(self):
        original = self.account.refresh_ciphertext
        url = reverse('calendar_integrations:google_refresh', args=[self.account.pk])
        self.assertRedirects(self.client.post(url), reverse('calendar_integrations:google_accounts'))
        self.account.refresh_from_db()
        self.assertTrue(self.account.calendar_list_requested)
        self.assertEqual(self.account.refresh_ciphertext, original)
        self.assertIn(GOOGLE_EVENT_WRITE_SCOPE, self.account.granted_scopes)
        self.assertTrue(self.account.calendars.get().write_enabled)
        self.assertFalse(GoogleOAuthState.objects.exists())

    def test_read_only_switch_requires_explicit_confirmation_for_same_band_and_account(self):
        url = reverse('calendar_integrations:google_connect')
        data = {'replace_editing_for': self.account.pk}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        data['confirm_read_only'] = 'yes'
        self.assertEqual(self.client.post(url, {**data, 'calendar': self.calendar.pk}).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, 'replace_editing_for': self.other_account.pk}).status_code, 404)
        second = CalendarGoogleAccount.objects.create(group=self.group, email='second@example.com',
            is_connected=True, granted_scopes=[*GOOGLE_READ_SCOPES, GOOGLE_EVENT_WRITE_SCOPE])
        def start_switch():
            response = self.client.post(url, data)
            params = parse_qs(urlparse(response.url).query)
            self.assertEqual(params['login_hint'], [self.account.email])
            self.assertNotIn(GOOGLE_EVENT_WRITE_SCOPE, params['scope'][0].split())
            return params
        self.assertEqual(self.complete_oauth(start_switch(), account=second).status_code, 400)
        self.complete_oauth(start_switch(), editing=True)
        self.assertTrue(self.account.calendars.get().write_enabled)
        stale = start_switch()
        self.complete_oauth(self.start_oauth(self.calendar), editing=True)
        self.assertEqual(self.complete_oauth(stale).status_code, 400)
        self.assertTrue(self.account.calendars.get().write_enabled)
        self.assertRedirects(self.complete_oauth(start_switch()), reverse('calendar_integrations:google_accounts'))
        self.account.refresh_from_db()
        self.calendar.refresh_from_db()
        second.refresh_from_db()
        self.assertIn(GOOGLE_EVENT_WRITE_SCOPE, second.granted_scopes)
        self.assertNotIn(GOOGLE_EVENT_WRITE_SCOPE, self.account.granted_scopes)
        self.assertFalse(self.calendar.write_enabled)
        self.assertEqual(self.calendar.policy_version, 2)
        self.assertTrue(self.account.is_connected)

    def test_oauth_readonly_pkce_single_use_and_encrypted_tokens(self):
        params = self.start_oauth()
        self.assertNotIn(GOOGLE_EVENT_WRITE_SCOPE, params['scope'][0].split())
        self.assertEqual(params['code_challenge_method'], ['S256'])
        rows = [{'id': 'rehearsals', 'summary': 'Rehearsals', 'accessRole': 'writer'},
                {'id': 'shows', 'summary': 'Shows', 'accessRole': 'reader'}]
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={
                'access_token': 'access', 'refresh_token': 'brand-new-refresh', 'scope': ' '.join(GOOGLE_READ_SCOPES),
        }), patch('calendar_integrations.oauth_views.identity', return_value={
                'email': 'new-account@example.com', 'email_verified': True,
        }), patch('calendar_integrations.services.google.http_json', side_effect=[
                {'items': rows[:1], 'nextPageToken': 'next'}, {'items': rows[1:]},
        ]) as calendar_api:
            url = reverse('calendar_integrations:google_callback')
            self.assertRedirects(self.client.get(url, {'state': params['state'][0], 'code': 'code'}),
                reverse('calendar_integrations:google_accounts'))
            self.assertEqual(self.client.get(url, {'state': params['state'][0], 'code': 'code'}).status_code, 400)
        self.assertIn('pageToken=next', calendar_api.call_args.args[0])
        new_account = CalendarGoogleAccount.objects.get(group=self.group, email='new-account@example.com')
        self.assertFalse(new_account.calendars.exists())
        page = self.client.get(reverse('calendar_integrations:google_accounts'))
        self.assertContains(page, 'value="rehearsals"')
        self.assertContains(page, 'value="shows"')
        self.assertNotIn('brand-new-refresh', new_account.refresh_ciphertext)
        self.assertEqual(unseal(self.group.pk, 'google-calendar-refresh', new_account.refresh_ciphertext), 'brand-new-refresh')
        self.assertFalse(new_account.calendar_list_requested)
        self.assertTrue(self.account.calendars.get().write_enabled)
        self.assertEqual(GoogleOAuthState.objects.get().verifier_ciphertext, '')

    def test_oauth_queues_calendar_list_refresh_when_google_is_unavailable(self):
        self.account.granted_scopes = list(GOOGLE_READ_SCOPES)
        self.account.save()
        self.account.calendars.update(write_enabled=False)
        params = self.start_oauth()
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={
                'access_token': 'access', 'refresh_token': 'fresh', 'scope': ' '.join(GOOGLE_READ_SCOPES),
        }), patch('calendar_integrations.oauth_views.identity', return_value={
                'email': self.account.email, 'email_verified': True,
        }), patch('calendar_integrations.oauth_views.calendar_list_from_token', side_effect=ProviderError('down', 503)):
            url = reverse('calendar_integrations:google_callback')
            self.assertRedirects(self.client.get(url, {'state': params['state'][0], 'code': 'code'}),
                reverse('calendar_integrations:google_accounts'))
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_connected)
        self.assertTrue(self.account.calendar_list_requested)
        self.assertContains(self.client.get(reverse('calendar_integrations:google_accounts')), 'Calendar list refresh pending')

    def test_oauth_group_switch_expiry_and_wrong_account(self):
        params = self.start_oauth(self.calendar)
        self.assertIn(GOOGLE_EVENT_WRITE_SCOPE, params['scope'][0].split())
        session = self.client.session
        session['active_group_id'] = self.other.pk
        session.save()
        with patch('calendar_integrations.oauth_views.exchange_code') as exchange:
            response = self.client.get(reverse('calendar_integrations:google_callback'), {'state': params['state'][0], 'code': 'code'})
            self.assertEqual(response.status_code, 400)
            exchange.assert_not_called()
        session['active_group_id'] = self.group.pk
        session.save()
        GoogleOAuthState.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.client.get(reverse('calendar_integrations:google_callback'), {'state': params['state'][0], 'code': 'code'}).status_code, 400)

    def test_disconnect_stops_client_and_clears_credential(self):
        client = GoogleCalendarClient(self.account)
        self.client.post(reverse('calendar_integrations:google_disconnect', args=[self.account.pk]))
        with patch('calendar_integrations.services.google.http_json') as http:
            with self.assertRaises(ProviderError):
                client.calendar('any')
            http.assert_not_called()
        self.account.refresh_from_db()
        self.assertEqual(self.account.refresh_ciphertext, '')
        self.assertFalse(self.account.is_connected)

    def test_account_tampering_and_shared_acknowledgement(self):
        self.assertEqual(self.client.post(reverse('calendar_integrations:google_disconnect', args=[self.other_account.pk])).status_code, 404)
        self.account.calendar_list = [
            {'id': 'new', 'summary': 'New', 'timeZone': 'UTC', 'accessRole': 'writer'},
            {'id': 'second', 'summary': 'Second', 'timeZone': 'UTC', 'accessRole': 'reader'},
            {'id': 'unselected', 'summary': 'Unselected', 'timeZone': 'UTC', 'accessRole': 'reader'},
        ]
        self.account.save()
        url = reverse('calendar_integrations:google_select', args=[self.account.pk])
        self.assertEqual(self.client.post(url, {'external_id': 'new'}).status_code, 400)
        data = {'external_id': ['new', 'forged'], 'acknowledge_shared': 'yes'}
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(self.account.calendars.filter(external_calendar_id='new').exists())
        data['external_id'] = ['new', 'second']
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertCountEqual(
            self.account.calendars.exclude(pk=self.calendar.pk).values_list('external_calendar_id', 'write_enabled'),
            [('new', False), ('second', False)],
        )

    def test_callback_log_redaction(self):
        record = logging.LogRecord('django.server', logging.INFO, '', 1, 'GET %s HTTP/1.1',
            ('/calendar/manage/google/callback/?state=secret&code=private-code',), None)
        OAuthQueryRedactor().filter(record)
        self.assertNotIn('private-code', record.getMessage())
        self.assertIn('[redacted]', record.getMessage())

    def test_each_account_refreshes_only_its_own_bound_token(self):
        self.other_account.granted_scopes = list(GOOGLE_READ_SCOPES)
        self.other_account.refresh_ciphertext = seal(self.other.pk, 'google-calendar-refresh', 'refresh-b')
        self.other_account.save()
        with patch('calendar_integrations.services.google.http_json', side_effect=[
            {'access_token': 'access-a'}, {'accessRole': 'writer'}, {'access_token': 'access-b'}, {'accessRole': 'reader'}]) as http:
            GoogleCalendarClient(self.account).calendar('a')
            GoogleCalendarClient(self.other_account).calendar('b')
        self.assertEqual(http.call_args_list[0].kwargs['body']['refresh_token'], 'refresh-a')
        self.assertEqual(http.call_args_list[2].kwargs['body']['refresh_token'], 'refresh-b')
        self.assertEqual(http.call_args_list[0].kwargs['body']['client_id'], 'client')
        self.assertEqual(http.call_args_list[2].kwargs['body']['client_id'], 'other-client')
        self.assertEqual(http.call_args_list[3].kwargs['token'], 'access-b')

    def test_invalid_grant_disables_only_its_account(self):
        with patch('calendar_integrations.services.google.http_json', side_effect=ProviderError('invalid_grant', 400)):
            with self.assertRaises(ProviderError):
                GoogleCalendarClient(self.account).calendar('a')
        self.account.refresh_from_db()
        self.other_account.refresh_from_db()
        self.assertFalse(self.account.is_connected)
        self.assertTrue(self.other_account.is_connected)

    def test_provider_write_uses_fixed_endpoint_conditional_header_and_no_notifications(self):
        client = GoogleCalendarClient(self.account)
        client.token = 'access'
        with patch('calendar_integrations.services.google.http_json', return_value={}) as http:
            client.write('calendar/with/slash', 'event/id', 'update', {'summary': 'Reviewed'}, etag='etag')
        args = http.call_args
        self.assertIn('calendar%2Fwith%2Fslash/events/event%2Fid?sendUpdates=none', args.args[0])
        self.assertEqual(args.kwargs['etag'], 'etag')
        self.assertEqual(args.kwargs['method'], 'PATCH')

    def test_wrong_identity_and_missing_write_scope_do_not_enable(self):
        params = self.start_oauth(self.calendar)
        original = self.account.refresh_ciphertext
        with patch('calendar_integrations.oauth_views.exchange_code', return_value={'access_token': 'access',
                'refresh_token': 'wrong', 'scope': ' '.join(GOOGLE_READ_SCOPES)}), patch('calendar_integrations.oauth_views.identity',
                return_value={'email': 'different@example.com', 'email_verified': True}):
            response = self.client.get(reverse('calendar_integrations:google_callback'), {'state': params['state'][0], 'code': 'code'})
        self.assertEqual(response.status_code, 400)
        self.account.refresh_from_db()
        self.assertEqual(self.account.refresh_ciphertext, original)

    def test_rotation_command_preserves_binding(self):
        old = self.key_file.read_bytes()
        self.key_file.write_bytes(Fernet.generate_key() + b'\n' + old)
        call_command('rotate_calendar_credentials', stdout=StringIO())
        self.key_file.write_bytes(self.key_file.read_bytes().splitlines()[0] + b'\n')
        self.account.refresh_from_db()
        self.assertEqual(unseal(self.group.pk, 'google-calendar-refresh', self.account.refresh_ciphertext), 'refresh-a')

    def test_sync_command_isolates_failures_and_runs_no_unrequested_writes(self):
        with patch('calendar_integrations.management.commands.sync_google_calendars.sync_calendar',
                   side_effect=[ProviderError('gone', 403), None]) as sync, patch('calendar_integrations.management.commands.sync_google_calendars.process_operation') as write:
            call_command('sync_google_calendars', lock_file=str(Path(self.temp.name) / 'sync.lock'), stdout=StringIO())
        self.assertEqual(sync.call_count, 2)
        write.assert_not_called()
        self.calendar.refresh_from_db()
        self.assertFalse(self.calendar.write_enabled)
        self.assertEqual(self.calendar.last_error_code, 'gone')

    def test_google_pages_render_without_remote_requests(self):
        with patch('socket.socket.connect', side_effect=AssertionError('No network on render')):
            self.assertContains(self.client.get(reverse('calendar_integrations:google_accounts')), 'band@example.com')
            self.assertContains(self.client.get(reverse('calendar_integrations:sources')), 'Verify permissions and enable editing' if not self.calendar.write_enabled else 'Disable editing')

    def test_provider_access_downgrade_never_exposes_private_events(self):
        cache_event(self.calendar, self.event())
        self.provider.calendar.return_value = {'accessRole': 'writerWithoutPrivateAccess'}
        self.provider.events.return_value = {'items': [self.event(visibility='private')], 'nextSyncToken': 'private'}
        sync_calendar(self.calendar, self.provider)
        self.assertEqual(GoogleEvent.objects.get(external_id='existing').title, 'Busy')
