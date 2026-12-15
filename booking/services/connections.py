"""Per-band provider factories. Connection tests never perform model inference."""
from urllib.parse import urlsplit
from django.conf import settings
from bandmate.credential_vault import unseal
from calendar_integrations.services.google import http_json, ProviderError
from booking.models import BookingOpenAICredential, BookingGmailConnection
from booking.permissions import booking_role, can_manage_connections
from booking.models import BookingJob

GMAIL_READ_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
GMAIL_COMPOSE_SCOPE = 'https://www.googleapis.com/auth/gmail.compose'
GMAIL_SEND_SCOPE = 'https://www.googleapis.com/auth/gmail.send'


def valid_gmail_redirect(value):
    try:
        callback = urlsplit(value)
        # Google permits HTTP loopback callbacks for local development.
        loopback = settings.DEBUG and callback.hostname in ('localhost', '127.0.0.1', '::1')
        callback.port  # Reject malformed ports.
        return bool(callback.hostname and callback.path == '/booking/gmail/callback/'
            and not (callback.username is not None or callback.query or callback.fragment)
            and (callback.scheme == 'https' or (callback.scheme == 'http' and loopback)))
    except ValueError:
        return False


def gmail_configured(connection):
    return bool(connection and connection.oauth_client_id and connection.oauth_secret_ciphertext
        and valid_gmail_redirect(connection.oauth_redirect_uri))


def gmail_client_parameters(connection):
    if not gmail_configured(connection):
        raise ProviderError('gmail_oauth_not_configured')
    return {
        'client_id': connection.oauth_client_id,
        'client_secret': unseal(connection.group_id, 'gmail-oauth-client', connection.oauth_secret_ciphertext),
    }


def gmail_refresh_parameters(connection):
    return {
        **gmail_client_parameters(connection),
        'refresh_token': unseal(connection.group_id, 'gmail-refresh', connection.refresh_ciphertext),
        'grant_type': 'refresh_token',
    }


def can_send_gmail(account):
    return bool(account and account.is_connected and
        {GMAIL_SEND_SCOPE, GMAIL_COMPOSE_SCOPE}.intersection(account.granted_scopes))


def authorized(job):
    permits = can_manage_connections if job.kind in (BookingJob.Kind.OPENAI_TEST, BookingJob.Kind.GMAIL_TEST) else booking_role
    if not job.actor_id or not permits(job.actor, job.group):
        raise ProviderError('authorization_changed')


def test_openai(job):
    authorized(job)
    credential = BookingOpenAICredential.objects.filter(group_id=job.group_id,
        generation=job.credential_generation).exclude(key_ciphertext='').first()
    if not credential:
        raise ProviderError('credential_changed')
    key = unseal(job.group_id, 'booking-openai', credential.key_ciphertext)
    authorized(job)
    if not BookingOpenAICredential.objects.filter(pk=credential.pk, generation=job.credential_generation).exists():
        raise ProviderError('credential_changed')
    try:
        data = http_json('https://api.openai.com/v1/models', token=key)
    except ProviderError as exc:
        raise ProviderError('openai_http_' + str(exc.status) if exc.status else 'openai_transport', exc.status) from None
    rows = data.get('data')
    if not isinstance(rows, list):
        raise ProviderError('invalid_model_response')
    models = sorted({row['id'] for row in rows
        if isinstance(row, dict) and isinstance(row.get('id'), str) and row['id']})
    if not models:
        raise ProviderError('no_openai_models')
    return models


def exchange_gmail_code(connection, code, verifier):
    return http_json('https://oauth2.googleapis.com/token', method='POST', form=True, body={
        **gmail_client_parameters(connection),
        'redirect_uri': connection.oauth_redirect_uri, 'code': code, 'code_verifier': verifier,
        'grant_type': 'authorization_code'})


def gmail_profile(token):
    return http_json('https://gmail.googleapis.com/gmail/v1/users/me/profile', token=token)


def test_gmail(job):
    authorized(job)
    connection = BookingGmailConnection.objects.filter(group_id=job.group_id,
        generation=job.credential_generation, is_connected=True).first()
    if not connection or GMAIL_READ_SCOPE not in connection.granted_scopes:
        raise ProviderError('gmail_disconnected')
    try:
        tokens = http_json('https://oauth2.googleapis.com/token', method='POST', form=True, body=gmail_refresh_parameters(connection))
        if not isinstance(tokens.get('access_token'), str):
            raise ProviderError('invalid_token_response')
        authorized(job)
        if not BookingGmailConnection.objects.filter(pk=connection.pk,
                generation=job.credential_generation, is_connected=True).exists():
            raise ProviderError('credential_changed')
        profile = gmail_profile(tokens['access_token'])
        if profile.get('emailAddress', '').strip().lower() != connection.mailbox:
            raise ProviderError('mailbox_identity_changed', 401)
        return profile
    except ProviderError as exc:
        if exc.status in (400, 401):
            BookingGmailConnection.objects.filter(pk=connection.pk, generation=job.credential_generation).update(
                is_connected=False, last_error_code='reauthorization_required')
        raise
