import logging
import tempfile
import uuid
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.db import connections, OperationalError
from django.urls import reverse
from django.utils import timezone
from bandmate.credential_vault import seal, unseal, VaultUnavailable
from bandmate.log_filters import OAuthQueryRedactor
from calendar_integrations.models import CalendarGoogleAccount
from calendar_integrations.services.google import ProviderError
from player.models import Group, GroupMembership
from .models import (BookingSettings, BookingMembershipRole, BookingOpenAICredential,
                     BookingGmailConnection, BookingProviderCredential, GmailOAuthState, BookingJob,
                     BookingAIUsage, BookingBudgetReservation)
from .services.jobs import enqueue, process_batch
from .services.connections import GMAIL_READ_SCOPE, test_openai, test_gmail
from .services.budgets import reserve, begin, release, settle, BudgetPaused


class BookingConnectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = Group.objects.create(name='Band A')
        cls.b = Group.objects.create(name='Band B')
        cls.manager = User.objects.create_user('connection-manager', is_staff=True)
        cls.viewer = User.objects.create_user('connection-viewer')
        cls.staff = User.objects.create_user('connection-staff', is_staff=True)
        for group in [cls.a, cls.b]:
            member = GroupMembership.objects.create(group=group, user=cls.manager)
            BookingMembershipRole.objects.create(membership=member, role='booking_manager')
            BookingSettings.objects.create(group=group, enabled=True, ai_enabled=True,
                ai_model='test-model', monthly_budget_usd=1, daily_request_limit=2)
        member = GroupMembership.objects.create(group=cls.a, user=cls.viewer)
        BookingMembershipRole.objects.create(membership=member, role='booking_viewer')

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.key_file = Path(self.directory.name) / 'vault'
        self.key_file.write_bytes(Fernet.generate_key() + b'\n')
        self.key_file.chmod(0o600)
        config = override_settings(BANDMATE_SECRET_KEY_FILE=str(self.key_file), BOOKING_OPENAI_MODELS=('test-model',),
            BOOKING_AI_PRICING={'test-model': {'input': '1', 'output': '2', 'version': 'test'}})
        config.enable()
        self.addCleanup(config.disable)
        self.login()

    def login(self, user=None, group=None):
        self.client.force_login(user or self.manager)
        session = self.client.session
        session['active_group_id'] = (group or self.a).pk
        session.save()

    def credential(self, group=None, secret='sk-private-example-1234567890'):
        group = group or self.a
        return BookingOpenAICredential.objects.create(group=group, key_ciphertext=seal(group.pk, 'booking-openai', secret),
            fingerprint='fingerprint-' + str(group.pk), test_status='succeeded', available_models=['test-model'])

    def oauth_client(self, group, **overrides):
        return {
            'oauth_client_id': 'gmail-client' if group == self.a else 'gmail-client-b',
            'oauth_secret_ciphertext': seal(group.pk, 'gmail-oauth-client', f'client-secret-{group.pk}'),
            'oauth_redirect_uri': 'https://bandmate.example/booking/gmail/callback/',
            **overrides,
        }

    def gmail(self, group=None, mailbox='band@example.com'):
        group = group or self.a
        return BookingGmailConnection.objects.create(group=group, mailbox=mailbox, is_connected=True,
            refresh_ciphertext=seal(group.pk, 'gmail-refresh', 'refresh-' + str(group.pk)),
            granted_scopes=[GMAIL_READ_SCOPE], **self.oauth_client(group))

    def job(self, credential, kind='openai_test', key=None):
        return enqueue(credential.group, self.manager, kind, key or uuid.uuid4(), credential.generation)

    def oauth(self):
        group = Group.objects.get(pk=self.client.session['active_group_id'])
        BookingGmailConnection.objects.get_or_create(group=group, defaults=self.oauth_client(group))
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'read_profile'})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlparse(response.url).query)

    def callback(self, params, mailbox='band@example.com', **token_changes):
        tokens = {'access_token': 'access-private', 'refresh_token': 'refresh-private', 'scope': GMAIL_READ_SCOPE, **token_changes}
        with patch('booking.gmail_views.exchange_gmail_code', return_value=tokens), patch(
                'booking.gmail_views.gmail_profile', return_value={'emailAddress': mailbox}):
            return self.client.get(reverse('booking:gmail_callback'), {'state': params['state'][0], 'code': 'private-auth-code'})

    def test_key_encrypted_masked_rotate_remove_and_no_page_network(self):
        key = 'sk-never-display-this-key-12345678'
        with patch('booking.services.connections.http_json') as http:
            response = self.client.post(reverse('admin_home'), {'action': 'key', 'api_key': key, 'project_label': 'Our project'})
            self.assertEqual(response.status_code, 302)
            credential = BookingOpenAICredential.objects.get(group=self.a)
            self.assertNotIn(key, credential.key_ciphertext)
            self.assertEqual(unseal(self.a.pk, 'booking-openai', credential.key_ciphertext), key)
            page = self.client.get(reverse('admin_home'))
            self.assertNotContains(page, key)
            self.assertNotContains(page, credential.key_ciphertext)
            self.assertContains(page, 'Our project')
            invalid = self.client.post(reverse('admin_home'), {'action': 'key', 'api_key': key, 'project_label': 'x' * 121})
            self.assertNotContains(invalid, key)
            self.client.get(reverse('booking:usage'))
            http.assert_not_called()
        original_generation = credential.generation
        self.client.post(reverse('admin_home'), {'action': 'key', 'api_key': 'sk-replacement-example-12345678'})
        credential.refresh_from_db()
        self.assertEqual(credential.generation, original_generation + 1)
        self.assertEqual(credential.test_status, 'untested')
        self.client.post(reverse('booking:remove_key'))
        credential.refresh_from_db()
        self.assertEqual(credential.key_ciphertext, '')
        self.assertFalse(BookingSettings.objects.get(group=self.a).ai_enabled)

    def test_vault_unavailable_never_saves_key(self):
        with override_settings(BANDMATE_SECRET_KEY_FILE=''):
            response = self.client.post(reverse('admin_home'), {'action': 'key', 'api_key': 'sk-example-secret-1234567890'})
        self.assertContains(response, 'vault must be configured')
        self.assertFalse(BookingOpenAICredential.objects.exists())

    def test_connections_role_gate_toggle_and_csrf(self):
        routes = ['booking:remove_key', 'booking:gmail_connect', 'booking:gmail_disconnect']
        self.login(self.viewer)
        for route in routes:
            self.assertEqual(self.client.post(reverse(route)).status_code, 404)
        self.assertEqual(self.client.get(reverse('booking:connections')).status_code, 404)
        self.assertEqual(self.client.post(reverse('admin_home'), {'action': 'policy'}).status_code, 404)
        self.login()
        BookingSettings.objects.filter(group=self.a).update(enabled=False)
        for route in routes + ['booking:usage']:
            self.assertEqual(self.client.get(reverse(route)).status_code in (404, 405), True)
            self.assertEqual(self.client.post(reverse(route)).status_code in (404, 405), True)
        BookingSettings.objects.filter(group=self.a).update(enabled=True)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        session = client.session
        session['active_group_id'] = self.a.pk
        session.save()
        self.assertEqual(client.post(reverse('booking:remove_key')).status_code, 403)
        self.assertEqual(client.post(reverse('admin_home'), {'action': 'policy'}).status_code, 403)

    def test_site_admin_can_enable_openai_without_band_membership(self):
        self.login(self.staff)
        self.assertFalse(GroupMembership.objects.filter(user=self.staff).exists())
        self.assertContains(self.client.get(reverse('admin_home')), 'Add OpenAI API key')
        self.assertEqual(self.client.get(reverse('booking:overview')).status_code, 200)

        settings = reverse('admin_home')
        secret = 'sk-example-admin-key-1234567890'
        self.assertEqual(self.client.post(settings, {'action': 'key', 'api_key': secret}).status_code, 302)
        check = self.client.post(reverse('booking:test_connection', args=['openai']),
            {'operation_key': uuid.uuid4()}, HTTP_ACCEPT='application/json').json()
        with patch('booking.services.connections.http_json', return_value={'data': [{'id': 'test-model'}]}) as http:
            process_batch(openai_only=True)
        http.assert_called_once()
        self.assertTrue(self.client.get(check['url']).json()['key_validated'])
        self.assertContains(self.client.get(settings), 'data-integration-verified="openai"')
        saved = self.client.post(settings, {'action': 'policy', 'ai_enabled': 'on',
            'ai_model': 'test-model', 'monthly_budget_usd': 1, 'daily_request_limit': 2,
            'max_output_tokens': 1000}, follow=True)
        self.assertRedirects(saved, settings + '#booking-ai-policy')
        self.assertContains(saved, 'AI settings saved.')
        self.assertTrue(BookingSettings.objects.get(group=self.a).ai_enabled)
        self.assertFalse(BookingOpenAICredential.objects.filter(group=self.b).exists())

        BookingSettings.objects.filter(group=self.a).update(enabled=False)
        self.assertNotContains(self.client.get(reverse('admin_home')), 'Add OpenAI API key')
        self.assertEqual(self.client.post(settings, {'action': 'policy'}).status_code, 404)

    def test_old_connections_page_only_redirects_to_settings(self):
        old_url = reverse('booking:connections')
        self.assertRedirects(self.client.get(old_url), reverse('admin_home') + '#booking-connections')
        self.assertEqual(self.client.post(old_url, {'action': 'policy'}).status_code, 405)

    def test_policy_allowlist_positive_limits_and_tenant_fields(self):
        unvalidated = self.client.post(reverse('admin_home'), {'action': 'policy', 'ai_enabled': 'on'})
        self.assertContains(unvalidated, 'Validate the saved API key')
        key = self.credential()
        BookingOpenAICredential.objects.filter(pk=key.pk).update(test_status='succeeded', available_models=['test-model'])
        response = self.client.post(reverse('admin_home'), {'action': 'policy', 'ai_enabled': 'on',
            'ai_model': 'unapproved', 'monthly_budget_usd': 1, 'daily_request_limit': 2, 'max_output_tokens': 1000})
        self.assertContains(response, 'Select a valid choice')
        response = self.client.post(reverse('admin_home'), {'action': 'policy', 'ai_enabled': 'on',
            'ai_model': 'test-model', 'monthly_budget_usd': 0, 'daily_request_limit': 2, 'max_output_tokens': 1000})
        self.assertContains(response, 'Enter a monthly budget greater than $0.')
        response = self.client.post(reverse('admin_home'), {'action': 'policy', 'ai_enabled': 'on',
            'ai_model': 'test-model', 'monthly_budget_usd': 1, 'daily_request_limit': 0, 'max_output_tokens': 1000})
        self.assertContains(response, 'Enter a daily request limit of at least 1.')
        self.assertContains(response, '<a href="#id_daily_request_limit">Daily request limit (UTC)</a>', html=True)
        self.client.post(reverse('admin_home'), {'action': 'policy', 'group': self.b.pk, 'enabled': '', 'ai_enabled': 'on',
            'ai_model': 'test-model', 'monthly_budget_usd': '2.5', 'daily_request_limit': 5, 'max_output_tokens': 1000})
        self.assertTrue(BookingSettings.objects.get(group=self.a).enabled)
        self.assertEqual(BookingSettings.objects.get(group=self.a).monthly_budget_usd, Decimal('2.5'))
        self.assertEqual(BookingSettings.objects.get(group=self.b).monthly_budget_usd, 1)

    def test_two_keys_and_no_global_fallback(self):
        a, b = self.credential(), self.credential(self.b, 'sk-other-band-private-key')
        with patch('booking.services.connections.http_json', return_value={'data': [{'id': 'test-model'}]}) as http:
            for credential in [a, b]:
                job = self.job(credential)
                self.assertEqual(test_openai(job), ['test-model'])
            self.assertEqual([c.kwargs['token'] for c in http.call_args_list], ['sk-private-example-1234567890', 'sk-other-band-private-key'])
            self.assertTrue(all(c.args[0] == 'https://api.openai.com/v1/models' for c in http.call_args_list))
        a.key_ciphertext = b.key_ciphertext
        a.save()
        with patch('booking.services.connections.http_json') as http, self.assertRaises(VaultUnavailable):
            test_openai(self.job(a))
        http.assert_not_called()

    def test_worker_explicit_queue_idempotency_and_usage(self):
        credential = self.credential()
        key = uuid.uuid4()
        with patch('booking.services.connections.http_json', return_value={'data': [{'id': 'test-model'}]}) as http:
            for _ in range(2):
                self.client.post(reverse('booking:test_connection', args=['openai']), {'operation_key': key})
            http.assert_not_called()
            self.assertEqual(BookingJob.objects.count(), 1)
            call_command('booking_worker', once=True, lock_file=self.directory.name + '/worker.lock', stdout=StringIO())
            process_batch()
            http.assert_called_once()
        credential.refresh_from_db()
        self.assertEqual(credential.available_models, ['test-model'])
        self.assertEqual(BookingAIUsage.objects.get().estimated_usd, 0)
        self.assertEqual(BookingJob.objects.get().status, 'succeeded')
        self.assertEqual(self.client.post(reverse('booking:test_connection', args=['openai']), {'operation_key': 'bad'}).status_code, 400)

    def test_inline_openai_check_reuses_active_job_across_distinct_clicks(self):
        self.credential()
        self.gmail()
        url = reverse('booking:test_connection', args=['openai'])
        with patch('booking.services.connections.http_json', return_value={'data': [{'id': 'test-model'}]}) as http:
            first, second = [
                self.client.post(url, {'operation_key': uuid.uuid4()}, HTTP_ACCEPT='application/json').json()
                for _ in range(2)
            ]
            self.assertEqual(first['url'], second['url'])
            self.assertEqual(first['status'], 'pending')
            self.assertEqual(BookingJob.objects.count(), 1)
            page = self.client.get(reverse('admin_home'))
            self.assertContains(page, 'data-status-url="' + first['url'] + '"')
            html = page.content.decode()
            self.assertLess(html.index('Spotify Integration'), html.index('>OpenAI '))
            self.assertLess(html.index('Save encrypted key'), html.index('Test key connection'))
            self.assertLess(html.index('Test key connection'), html.index('Remove key and disable AI'))
            self.job(BookingGmailConnection.objects.get(group=self.a), kind='gmail_test')
            process_batch(openai_only=True)
            http.assert_called_once()
        status = self.client.get(first['url'])
        self.assertEqual(status['Cache-Control'], 'no-store')
        self.assertEqual(status.json()['status'], 'succeeded')
        self.assertEqual(status.json()['models'], ['test-model'])
        self.assertEqual(BookingJob.objects.get(kind='gmail_test').status, 'pending')
        self.login(group=self.b)
        self.assertEqual(self.client.get(first['url']).status_code, 404)

    def test_disabled_or_revoked_manager_or_rotated_key_blocks_queued_checks(self):
        credential = self.credential()
        for reason in ['disabled', 'role', 'inactive', 'rotated']:
            job = self.job(credential)
            if reason == 'disabled':
                BookingSettings.objects.filter(group=self.a).update(enabled=False)
            elif reason == 'role':
                User.objects.filter(pk=self.manager.pk).update(is_staff=False)
            elif reason == 'inactive':
                User.objects.filter(pk=self.manager.pk).update(is_active=False)
            else:
                BookingOpenAICredential.objects.filter(pk=credential.pk).update(generation=2)
            with patch('booking.services.connections.http_json') as http:
                process_batch()
                http.assert_not_called()
            job.refresh_from_db()
            self.assertEqual(job.status, 'failed')
            BookingSettings.objects.filter(group=self.a).update(enabled=True)
            User.objects.filter(pk=self.manager.pk).update(is_staff=True)
            User.objects.filter(pk=self.manager.pk).update(is_active=True)

    def test_retry_backoff_and_failure_isolation(self):
        a, b = self.credential(), self.credential(self.b)
        ja, jb = self.job(a), self.job(b)
        with patch('booking.services.connections.http_json', side_effect=[
                ProviderError('private-secret-body', 429), {'data': [{'id': 'test-model'}]}]):
            process_batch()
        ja.refresh_from_db(); jb.refresh_from_db()
        self.assertEqual((ja.status, jb.status), ('pending', 'succeeded'))
        self.assertGreater(ja.run_after, timezone.now())
        self.assertNotIn('private', ja.error_code)
        BookingJob.objects.filter(pk=ja.pk).update(run_after=timezone.now(), attempts=3)
        with patch('booking.services.connections.http_json', side_effect=ProviderError('down', 503)):
            process_batch()
        ja.refresh_from_db()
        self.assertEqual((ja.status, ja.attempts), ('failed', 4))

    def test_expired_read_lease_recovers_once(self):
        job = self.job(self.credential())
        BookingJob.objects.filter(pk=job.pk).update(status='processing', attempts=1, lease_until=timezone.now() - timedelta(minutes=1))
        with patch('booking.services.connections.http_json', return_value={'data': [{'id': 'test-model'}]}) as http:
            process_batch(); process_batch()
            http.assert_called_once()
        self.assertEqual(BookingAIUsage.objects.count(), 1)

    def test_gmail_suggests_only_the_active_bands_google_calendar_account(self):
        CalendarGoogleAccount.objects.create(group=self.a, email='calendar@example.com', is_connected=True)
        CalendarGoogleAccount.objects.create(group=self.b, email='other@example.com', is_connected=True)
        self.login(self.staff)
        params = self.oauth()
        self.assertEqual(params['login_hint'], ['calendar@example.com'])
        self.assertEqual(params['scope'], [GMAIL_READ_SCOPE])

    def test_gmail_separate_pkce_single_use_encryption_and_identity(self):
        params = self.oauth()
        self.assertEqual(params['client_id'], ['gmail-client'])
        self.assertEqual(params['scope'], [GMAIL_READ_SCOPE])
        self.assertEqual(params['code_challenge_method'], ['S256'])
        self.assertNotIn('code_verifier', params)
        response = self.callback(params, mailbox='Band@Example.COM')
        self.assertEqual(response.status_code, 302)
        connection = BookingGmailConnection.objects.get(group=self.a)
        self.assertEqual(connection.mailbox, 'band@example.com')
        self.assertEqual(unseal(self.a.pk, 'gmail-refresh', connection.refresh_ciphertext), 'refresh-private')
        self.assertContains(self.client.get(reverse('admin_home')), 'data-integration-verified="gmail"')
        self.assertFalse(CalendarGoogleAccount.objects.exists())
        self.assertEqual(self.callback(params).status_code, 400)
        state = GmailOAuthState.objects.get()
        self.assertTrue(state.consumed)
        self.assertEqual(state.verifier_ciphertext, '')

    def test_switched_band_consumes_gmail_state_without_exchange(self):
        params = self.oauth()
        session = self.client.session
        session['active_group_id'] = self.b.pk
        session.save()
        with patch('booking.gmail_views.exchange_gmail_code') as exchange:
            response = self.client.get(reverse('booking:gmail_callback'), {'state': params['state'][0], 'code': 'code'})
        self.assertEqual(response.status_code, 400)
        exchange.assert_not_called()
        self.assertTrue(GmailOAuthState.objects.get().consumed)

    def test_gmail_expired_wrong_session_scope_and_duplicate_mailbox(self):
        params = self.oauth()
        GmailOAuthState.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.callback(params).status_code, 400)
        params = self.oauth()
        GmailOAuthState.objects.filter(consumed=False).update(session_digest='another-session')
        self.assertEqual(self.callback(params).status_code, 400)
        params = self.oauth()
        self.assertEqual(self.callback(params, scope='https://www.googleapis.com/auth/calendar.events').status_code, 400)
        self.gmail(self.b)
        params = self.oauth()
        response = self.callback(params)
        self.assertEqual(response.status_code, 400)
        self.assertNotContains(response, 'Band B', status_code=400)
        self.assertFalse(BookingGmailConnection.objects.get(group=self.a).is_connected)

    @override_settings(GMAIL_OAUTH_CLIENT_ID='legacy-global-id', GMAIL_OAUTH_CLIENT_SECRET='legacy-global-secret')
    def test_gmail_setup_explains_missing_client_without_starting_oauth(self):
        page = self.client.get(reverse('admin_home'))
        self.assertContains(page, 'Gmail setup is required')
        self.assertNotContains(page, 'type="submit">Connect Gmail')
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'read_profile'})
        self.assertRedirects(response, reverse('admin_home') + '#gmail-settings')
        self.assertFalse(GmailOAuthState.objects.exists())

    @override_settings(DEBUG=True)
    def test_gmail_local_development_redirect(self):
        BookingGmailConnection.objects.create(group=self.a, **self.oauth_client(
            self.a, oauth_redirect_uri='http://127.0.0.1:8000/booking/gmail/callback/'))
        response = self.client.post(reverse('booking:gmail_connect'), {'consent': 'read_profile'})
        self.assertEqual(parse_qs(urlparse(response.url).query)['redirect_uri'],
            ['http://127.0.0.1:8000/booking/gmail/callback/'])

    def test_gmail_client_settings_are_admin_only_encrypted_and_per_band(self):
        action = reverse('admin_home')
        settings_page = reverse('admin_home')
        first_client = {
            'action': 'gmail_oauth', 'generation': 0, 'client_id': 'oauth-client-a',
            'client_secret': 'never-render-client-secret-a',
            'redirect_uri': 'https://a.example/booking/gmail/callback/',
        }
        self.login(self.viewer)
        self.assertEqual(self.client.post(action, first_client).status_code, 404)
        self.assertFalse(BookingGmailConnection.objects.exists())

        other = self.gmail(self.b, mailbox='other@example.com')
        self.login()
        self.assertRedirects(self.client.post(action, first_client), settings_page + '#gmail-settings')
        connection = BookingGmailConnection.objects.get(group=self.a)
        page = self.client.get(settings_page)
        self.assertContains(page, first_client['client_id'])
        self.assertContains(page, first_client['redirect_uri'])
        self.assertNotContains(page, first_client['client_secret'])
        self.assertNotContains(page, other.oauth_client_id)
        self.assertEqual(unseal(self.a.pk, 'gmail-oauth-client', connection.oauth_secret_ciphertext),
            first_client['client_secret'])
        self.assertNotEqual(connection.oauth_secret_ciphertext, first_client['client_secret'])

        for group, expected_id, expected_uri in [
            (self.a, first_client['client_id'], first_client['redirect_uri']),
            (self.b, other.oauth_client_id, other.oauth_redirect_uri),
        ]:
            self.login(group=group)
            params = self.oauth()
            self.assertEqual(params['client_id'], [expected_id])
            self.assertEqual(params['redirect_uri'], [expected_uri])
            self.assertNotIn('client_secret', params)

    @override_settings(BOOKING_GEOCODER='', BOOKING_OPENCAGE_KEY='', BOOKING_PROVIDER_DAILY_LIMIT=0,
        BOOKING_PROVIDER_BAND_DAILY_LIMIT=0)
    def test_admin_saved_opencage_key_is_used_by_worker_and_kept_per_band(self):
        from .services.research_jobs import new_preview, confirm_preview
        key = 'test-opencage-never-render'
        settings_url = reverse('admin_home')
        data = {'action': 'opencage', 'api_key': key, 'daily_limit': 5, 'generation': 0}
        self.login(self.viewer)
        self.assertEqual(self.client.post(settings_url, data).status_code, 404)
        self.login()
        self.assertEqual(self.client.post(settings_url, data).status_code, 302)
        credential = BookingProviderCredential.objects.get(group=self.a, provider='opencage')
        self.assertEqual(unseal(self.a.pk, 'booking-provider-opencage', credential.key_ciphertext), key)
        page = self.client.get(reverse('admin_home'))
        self.assertContains(page, 'Save OpenCage settings')
        self.assertNotContains(page, 'Brave Search')
        self.assertEqual(self.client.post(reverse('admin_home'), {'action': 'brave'}).status_code, 400)
        self.assertNotContains(page, key)
        with self.assertRaisesMessage(ProviderError, 'provider_not_configured'):
            new_preview(self.b, self.manager, 'geocode', {'query': 'Portland'})
        run = new_preview(self.a, self.manager, 'geocode', {'query': 'Portland'})
        confirm_preview(self.a, self.manager, run.pk)
        with patch('booking.services.providers.provider_json', return_value={'status': {'code': 200}, 'results': []}) as lookup:
            process_batch(review_ai=True)
        self.assertEqual(parse_qs(urlparse(lookup.call_args.args[0]).query)['key'], [key])
        run.refresh_from_db()
        self.assertEqual(run.status, 'succeeded')
        self.assertContains(self.client.get(settings_url), 'data-integration-verified="opencage"')
        self.client.post(settings_url, dict(data, api_key='new-opencage-key', generation=credential.generation))
        self.assertNotContains(self.client.get(settings_url), 'data-integration-verified="opencage"')

    def test_admin_model_pricing_overrides_environment_for_one_band(self):
        from .services.extraction import pricing
        self.assertEqual(self.client.post(reverse('admin_home'), {
            'action': 'model_pricing', 'models': 'new-model, 1.25, 2, current-prices'}).status_code, 302)
        config = BookingSettings.objects.get(group=self.a)
        self.assertFalse(config.ai_enabled)
        self.assertIsNone(BookingSettings.objects.get(group=self.b).ai_model_pricing)
        config.ai_model = 'new-model'
        self.assertEqual(pricing(config)['input'], '1.25')

    @override_settings(BOOKING_OPENAI_MODELS=(), BOOKING_AI_PRICING={})
    def test_openai_picker_loads_models_before_pricing_is_configured(self):
        self.credential()
        BookingSettings.objects.filter(group=self.a).update(ai_enabled=False)
        settings_url = reverse('admin_home')
        check = self.client.post(reverse('booking:test_connection', args=['openai']),
            {'operation_key': uuid.uuid4()}, HTTP_ACCEPT='application/json').json()
        with patch('booking.services.connections.http_json', return_value={
                'data': [{'id': 'test-model'}, {'id': 'new-model'}, {}, {'id': 'new-model'}]}):
            process_batch(openai_only=True)

        status = self.client.get(check['url']).json()
        self.assertTrue(status['key_validated'])
        self.assertEqual(status['models'], ['new-model', 'test-model'])
        page = self.client.get(reverse('admin_home'))
        for model in status['models']:
            self.assertContains(page, f'<option value="{model}"')

        policy = {'action': 'policy', 'ai_enabled': 'on', 'ai_model': 'new-model',
            'monthly_budget_usd': 1, 'daily_request_limit': 2, 'max_output_tokens': 1000}
        invalid = self.client.post(settings_url, policy)
        self.assertTemplateUsed(invalid, 'player/admin_home.html')
        self.assertContains(invalid, 'AI settings were not saved.')
        self.assertContains(invalid, 'add pricing for this model manually')
        self.assertFalse(BookingSettings.objects.get(group=self.a).ai_enabled)
        self.assertEqual(self.client.post(settings_url, {'action': 'model_pricing',
            'models': 'new-model, 1.25, 2, current-prices'}).status_code, 302)
        self.assertEqual(self.client.post(settings_url, policy).status_code, 302)
        self.assertTrue(BookingSettings.objects.get(group=self.a).ai_enabled)

    @override_settings(BOOKING_OPENAI_MODELS=(), BOOKING_AI_PRICING={})
    def test_model_pricing_preview_can_enable_ai_without_manual_rates(self):
        from .services.openai_pricing import parse_catalog

        credential = self.credential()
        credential.available_models = ['gpt-5.4-nano', 'gpt-6-luna']
        credential.save(update_fields=['available_models'])
        rates = parse_catalog('''### Standard pricing data
| Model | Short context input | Short context output | Long context input | Long context output |
| gpt-6-luna | $0.10 | $0.50 | $0.20 | $0.75 |
| Model | Input | Output | Cached input |
| gpt-5.4-nano | $0.20 | $1.25 | $0.02 |
### Batch pricing data
| Model | Input | Output | Cached input |
| gpt-5.4-nano | $0.10 | $0.625 | $0.01 |
''', 'openai-standard-test')
        url = reverse('booking:model_pricing')
        settings_url = reverse('admin_home')
        with patch('booking.services.openai_pricing.catalog', return_value=rates) as catalog:
            self.assertEqual(self.client.get(url, {'model': 'test-model'}).status_code, 404)
            catalog.assert_not_called()
            response = self.client.get(url, {'model': 'gpt-5.4-nano'})
            self.assertEqual(response['Cache-Control'], 'no-store')
            quote = response.json()
            self.assertEqual(quote['rates'], {'input': '0.20', 'output': '1.25', 'version': 'openai-standard-test'})
            self.assertEqual(rates['gpt-6-luna']['output'], '0.50')

        self.assertIsNone(BookingSettings.objects.get(group=self.a).ai_model_pricing)
        policy = {'action': 'policy', 'ai_enabled': 'on', 'monthly_budget_usd': 1,
            'daily_request_limit': 2, 'max_output_tokens': 1000, 'pricing_quote': quote['quote']}
        invalid = self.client.post(settings_url, dict(policy, ai_model='gpt-6-luna'))
        self.assertContains(invalid, 'add pricing for this model manually')
        self.assertEqual(self.client.post(settings_url, dict(policy, ai_model='gpt-5.4-nano')).status_code, 302)
        config = BookingSettings.objects.get(group=self.a)
        self.assertTrue(config.ai_enabled)
        self.assertEqual(config.ai_model_pricing, {'gpt-5.4-nano': quote['rates']})
        with patch('booking.services.openai_pricing.catalog') as catalog:
            self.assertEqual(self.client.get(url, {'model': 'gpt-5.4-nano'}).json(),
                {'rates': quote['rates'], 'quote': ''})
            catalog.assert_not_called()

    def test_openai_check_reports_empty_model_list(self):
        job = self.job(self.credential())
        with patch('booking.services.connections.http_json', return_value={'data': []}):
            process_batch(openai_only=True)
        status = self.client.get(reverse('booking:openai_check_status', args=[job.pk])).json()
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['error'], 'no_openai_models')
        self.assertFalse(status['key_validated'])

    def test_changing_gmail_client_settings_requires_reconnecting(self):
        connection = self.gmail()
        params = self.oauth()
        action = reverse('admin_home')
        changed = {
            'action': 'gmail_oauth', 'generation': connection.generation,
            'client_id': connection.oauth_client_id, 'client_secret': '',
            'redirect_uri': 'https://replacement.example/booking/gmail/callback/',
        }
        self.assertEqual(self.client.post(action, changed).status_code, 302)
        connection.refresh_from_db()
        self.assertFalse(connection.is_connected)
        self.assertFalse(connection.refresh_ciphertext)
        self.assertIsNone(connection.mailbox)
        self.assertTrue(connection.oauth_secret_ciphertext)
        self.assertEqual(self.callback(params).status_code, 400)
        self.assertContains(self.client.post(action, changed), 'Gmail settings changed')
        changed.update(generation=connection.generation, client_id='different-client')
        self.assertContains(self.client.post(action, changed), 'Enter the secret for this OAuth client ID.')

    def test_gmail_disconnect_clears_authorization_and_invalidates_queued_work(self):
        connection = self.gmail()
        job = self.job(connection, 'gmail_test')
        params = self.oauth()
        self.client.post(reverse('booking:gmail_disconnect'))
        with patch('booking.services.connections.http_json') as http:
            process_batch()
            http.assert_not_called()
        connection.refresh_from_db()
        self.assertIsNone(connection.mailbox)
        self.assertEqual(connection.refresh_ciphertext, '')
        self.assertEqual(self.callback(params).status_code, 400)
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')

    def test_gmail_invalid_grant_only_disconnects_own_band(self):
        a, b = self.gmail(), self.gmail(self.b, 'other@example.com')
        with patch('booking.services.connections.http_json', side_effect=ProviderError('invalid_grant', 400)):
            with self.assertRaises(ProviderError):
                test_gmail(self.job(a, 'gmail_test'))
        a.refresh_from_db(); b.refresh_from_db()
        self.assertFalse(a.is_connected)
        self.assertTrue(b.is_connected)

    def test_gmail_profile_refresh_uses_own_credential_and_checks_identity(self):
        connection = self.gmail()
        with patch('booking.services.connections.http_json', side_effect=[{'access_token': 'access'}, {'emailAddress': 'band@example.com'}]) as http:
            test_gmail(self.job(connection, 'gmail_test'))
            self.assertEqual(http.call_args_list[0].kwargs['body']['client_id'], 'gmail-client')
            self.assertEqual(http.call_args_list[0].kwargs['body']['refresh_token'], 'refresh-' + str(self.a.pk))
            self.assertEqual(http.call_args_list[1].args[0], 'https://gmail.googleapis.com/gmail/v1/users/me/profile')
        with patch('booking.services.connections.http_json', side_effect=[{'access_token': 'access'}, {'emailAddress': 'wrong@example.com'}]):
            with self.assertRaises(ProviderError):
                test_gmail(self.job(connection, 'gmail_test'))

    def test_usage_is_group_scoped(self):
        BookingAIUsage.objects.create(group=self.b, task_type='private-band-b', key_fingerprint='secret', result='succeeded')
        self.login(self.viewer)
        page = self.client.get(reverse('booking:usage'))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'private-band-b')
        self.assertNotContains(page, 'secret')

    def test_rotation_and_callback_log_redaction(self):
        credential, gmail = self.credential(), self.gmail()
        self.oauth()
        old = self.key_file.read_bytes()
        self.key_file.write_bytes(Fernet.generate_key() + b'\n' + old)
        output = StringIO()
        call_command('rotate_booking_credentials', stdout=output)
        self.key_file.write_bytes(self.key_file.read_bytes().splitlines()[0] + b'\n')
        credential.refresh_from_db(); gmail.refresh_from_db()
        self.assertTrue(unseal(self.a.pk, 'booking-openai', credential.key_ciphertext).startswith('sk-'))
        self.assertTrue(unseal(self.a.pk, 'gmail-refresh', gmail.refresh_ciphertext).startswith('refresh-'))
        self.assertEqual(unseal(self.a.pk, 'gmail-oauth-client', gmail.oauth_secret_ciphertext), f'client-secret-{self.a.pk}')
        state = GmailOAuthState.objects.get()
        self.assertTrue(unseal(self.a.pk, 'gmail-pkce', state.verifier_ciphertext))
        record = logging.LogRecord('django.server', 20, '', 0, 'GET /booking/gmail/callback/?code=SECRET&state=NONCE HTTP/1.1', (), None)
        OAuthQueryRedactor().filter(record)
        self.assertNotIn('SECRET', record.getMessage())
        self.assertNotIn('NONCE', record.getMessage())

    def test_budget_idempotency_cap_and_two_band_isolation(self):
        self.credential(); self.credential(self.b)
        key = uuid.uuid4()
        first = reserve(self.a, key, 'test-model', '.6')
        self.assertEqual(reserve(self.a, key, 'test-model', '.6').pk, first.pk)
        with self.assertRaises(BudgetPaused):
            reserve(self.a, key, 'test-model', '.5')
        with self.assertRaises(BudgetPaused):
            reserve(self.a, uuid.uuid4(), 'test-model', '.5')
        reserve(self.b, uuid.uuid4(), 'test-model', '1')
        self.assertEqual(BookingBudgetReservation.objects.count(), 2)

    def test_budget_daily_limit_and_invalid_cost_model(self):
        self.credential()
        for invalid in ['-1', 'NaN', 'Infinity', '.0000001', '1000000']:
            with self.assertRaises(BudgetPaused):
                reserve(self.a, uuid.uuid4(), 'test-model', invalid)
        with self.assertRaises(BudgetPaused):
            reserve(self.a, uuid.uuid4(), 'not-allowed', 0)
        for _ in range(2):
            reserve(self.a, uuid.uuid4(), 'test-model', '.01')
        with self.assertRaises(BudgetPaused):
            reserve(self.a, uuid.uuid4(), 'test-model', '.01')

    def test_budget_preflight_rechecks_disable_rotation_model_and_limit(self):
        credential = self.credential()
        key = uuid.uuid4()
        reserve(self.a, key, 'test-model', '.6')
        for changes in [{'ai_enabled': False}, {'monthly_budget_usd': '.5'}, {'ai_model': ''}, {'enabled': False}]:
            BookingSettings.objects.filter(group=self.a).update(**changes)
            with self.assertRaises(BudgetPaused):
                begin(self.a, key)
            BookingSettings.objects.filter(group=self.a).update(ai_enabled=True, enabled=True, monthly_budget_usd=1, ai_model='test-model')
        BookingOpenAICredential.objects.filter(pk=credential.pk).update(generation=2)
        with self.assertRaises(BudgetPaused):
            begin(self.a, key)

    def test_budget_settlement_exactly_once_and_uncertain_attempt_keeps_charge(self):
        self.credential()
        key = uuid.uuid4()
        reserve(self.a, key, 'test-model', '.8')
        begin(self.a, key)
        self.assertEqual(release(self.a, key), 0)
        with self.assertRaises(BudgetPaused):
            begin(self.a, key)
        with self.assertRaises(BudgetPaused):
            reserve(self.a, uuid.uuid4(), 'test-model', '.3')
        args = dict(input_tokens=10, output_tokens=20, pricing_version='test-only', result='succeeded')
        usage = settle(self.a, key, '.2', **args)
        self.assertEqual(settle(self.a, key, '.2', **args).pk, usage.pk)
        with self.assertRaises(BudgetPaused):
            settle(self.a, key, '.3', **args)
        reserve(self.a, uuid.uuid4(), 'test-model', '.8')

    def test_budget_release_and_utc_rollover(self):
        self.credential()
        key = uuid.uuid4()
        reserve(self.a, key, 'test-model', '.8')
        BookingBudgetReservation.objects.filter(job_key=key).update(day=timezone.now().date() - timedelta(days=1))
        with self.assertRaises(BudgetPaused):
            begin(self.a, key)
        self.assertEqual(release(self.a, key), 1)
        self.assertEqual(release(self.a, key), 0)
        with self.assertRaises(BudgetPaused):
            begin(self.a, key)
        reserve(self.a, uuid.uuid4(), 'test-model', '1')


@override_settings(BOOKING_OPENAI_MODELS=('test-model',))
class ConcurrentBudgetTests(TransactionTestCase):
    def test_simultaneous_reservations_cannot_exceed_band_cap(self):
        group = Group.objects.create(name='Concurrent budget band')
        BookingSettings.objects.create(group=group, enabled=True, ai_enabled=True, ai_model='test-model',
            monthly_budget_usd=1, daily_request_limit=10)
        BookingOpenAICredential.objects.create(group=group, key_ciphertext='not-decrypted-by-budget-service',
            fingerprint='test', test_status='succeeded', available_models=['test-model'])
        barrier = Barrier(2)

        def attempt():
            key = uuid.uuid4()
            barrier.wait(timeout=5)
            try:
                # Shared-memory SQLite returns SQLITE_LOCKED immediately. Retry
                # the entire short transaction, never a partial allowance check.
                for _ in range(50):
                    try:
                        reserve(group, key, 'test-model', '.6')
                        return 'reserved'
                    except BudgetPaused:
                        return 'paused'
                    except OperationalError as exc:
                        if 'locked' not in str(exc).lower():
                            raise
                        time.sleep(.01)
                raise AssertionError('Concurrent reservation did not finish')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertCountEqual(results, ['reserved', 'paused'])
        self.assertEqual(BookingBudgetReservation.objects.get().authorized_usd, Decimal('.6'))
