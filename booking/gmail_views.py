import base64
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode
from django.contrib.auth.decorators import login_required
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_GET, require_http_methods
from bandmate.credential_vault import seal, unseal, VaultUnavailable
from calendar_integrations.models import CalendarGoogleAccount, GroupCalendarRole
from calendar_integrations.services.google import ProviderError
from player.group_permissions import audit, role_for
from .connection_views import manager
from .permissions import require_booking
from .models import GmailOAuthState, BookingGmailConnection, BookingSettings, BookingContactSync
from .services.contact_activity import clear_contact_sync
from .services.contact_sync import sync_status
from .services.records import lock_band
from .services.connections import exchange_gmail_code, gmail_profile, gmail_configured, GMAIL_READ_SCOPE, GMAIL_SEND_SCOPE, GMAIL_COMPOSE_SCOPE


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@login_required
@require_POST
@sensitive_variables()
def connect(request):
    manager(request)
    consent = request.POST.get('consent')
    compose = consent == 'enable_campaign_drafts'
    sending = compose or consent == 'enable_reviewed_send'
    if consent not in ('read_profile', 'enable_reviewed_send', 'enable_campaign_drafts'):
        return HttpResponseBadRequest('Acknowledge the Gmail read-only connection before continuing.')
    connection = BookingGmailConnection.objects.filter(group=request.active_group).first()
    if not gmail_configured(connection):
        return redirect(reverse('admin_home') + '#gmail-settings')
    nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    try:
        encrypted = seal(request.active_group.pk, 'gmail-pkce', verifier)
    except VaultUnavailable:
        return HttpResponseBadRequest('The credential vault must be configured before connecting Gmail.')
    if sending and not connection.is_connected:
        return HttpResponseBadRequest('Connect and verify the read-only mailbox before enabling reviewed sending.')
    GmailOAuthState.objects.filter(expires_at__lt=timezone.now()).delete()
    GmailOAuthState.objects.create(digest=digest(nonce), group=request.active_group, user=request.user,
        session_digest=digest(request.session.session_key or ''), verifier_ciphertext=encrypted,
        connection_generation=connection.generation, request_send=sending, request_compose=compose,
        expected_mailbox=connection.mailbox if sending else '', expires_at=timezone.now() + timedelta(minutes=10))
    audit(request.active_group, request.user, 'booking.gmail.consent_requested')
    extra_scope = GMAIL_COMPOSE_SCOPE if compose else GMAIL_SEND_SCOPE
    params = {
        'client_id': connection.oauth_client_id, 'redirect_uri': connection.oauth_redirect_uri,
        'response_type': 'code', 'scope': GMAIL_READ_SCOPE + (' ' + extra_scope if sending else ''), 'state': nonce, 'access_type': 'offline',
        'prompt': 'consent', 'code_challenge_method': 'S256',
        'code_challenge': base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()}
    if connection.is_connected and connection.mailbox:
        params['login_hint'] = connection.mailbox
    elif role_for(GroupCalendarRole, request.user, request.active_group) == GroupCalendarRole.Role.MANAGER:
        accounts = list(CalendarGoogleAccount.objects.filter(
            group=request.active_group, is_connected=True).values_list('email', flat=True)[:2])
        if len(accounts) == 1:
            params['login_hint'] = accounts[0]
    return redirect('https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(params))


@login_required
@require_GET
@sensitive_variables()
def callback(request):
    # Consume the nonce even if the active band/role changed during consent.
    state = GmailOAuthState.objects.filter(digest=digest(request.GET.get('state', '')),
        user=request.user, session_digest=digest(request.session.session_key or ''), consumed=False,
        expires_at__gt=timezone.now()).first()
    if not state or not GmailOAuthState.objects.filter(pk=state.pk, consumed=False).update(consumed=True):
        return HttpResponseBadRequest('Invalid, expired or already used Gmail authorization.')
    try:
        manager(request)
        if not request.active_group or state.group_id != request.active_group.pk:
            raise ProviderError('band_changed')
        if request.GET.get('error') or not request.GET.get('code'):
            raise ProviderError('consent_not_completed')
        connection = BookingGmailConnection.objects.filter(group_id=state.group_id, generation=state.connection_generation).first()
        if not gmail_configured(connection):
            raise ProviderError('connection_changed')
        tokens = exchange_gmail_code(connection, request.GET['code'], unseal(state.group_id, 'gmail-pkce', state.verifier_ciphertext))
        scopes = tokens.get('scope', '').split()
        if GMAIL_READ_SCOPE not in scopes or not tokens.get('refresh_token'):
            raise ProviderError('offline_read_consent_required')
        extra_scope = GMAIL_COMPOSE_SCOPE if state.request_compose else GMAIL_SEND_SCOPE
        if state.request_send and extra_scope not in scopes:
            raise ProviderError('compose_consent_required' if state.request_compose else 'send_consent_required')
        # An old broader grant cannot silently elevate a reconnect.
        scopes = [GMAIL_READ_SCOPE] + ([extra_scope] if state.request_send else [])
        manager(request)
        if not BookingGmailConnection.objects.filter(group_id=state.group_id, generation=state.connection_generation).exists():
            raise ProviderError('connection_changed')
        profile = gmail_profile(tokens['access_token'])
        mailbox = profile.get('emailAddress', '').strip().lower()
        validate_email(mailbox)
        if state.expected_mailbox and mailbox != state.expected_mailbox:
            raise ProviderError('mailbox_identity_changed')
        encrypted = seal(state.group_id, 'gmail-refresh', tokens['refresh_token'])
        with transaction.atomic():
            BookingSettings.objects.filter(group_id=state.group_id).update(updated_at=F('updated_at'))
            manager(request)
            connection = BookingGmailConnection.objects.get(group_id=state.group_id)
            if connection.generation != state.connection_generation:
                raise ProviderError('connection_changed')
            if connection.mailbox != mailbox:
                clear_contact_sync(state.group)
            # Database unique mailbox constraint handles simultaneous callbacks.
            # Never expose which other band has a conflicting mailbox.
            connection.mailbox, connection.refresh_ciphertext = mailbox, encrypted
            connection.granted_scopes, connection.is_connected = scopes, True
            connection.connected_by, connection.connected_at = request.user, timezone.now()
            connection.tested_at, connection.last_error_code = timezone.now(), ''
            connection.history_id = ''  # Phase 3 establishes its own import checkpoint.
            connection.history_scope_hash = ''
            connection.generation += 1
            connection.save()
            BookingContactSync.objects.filter(connection=connection).update(
                generation=connection.generation, checkpoint={}, next_run_at=timezone.now())
            audit(state.group, request.user, 'booking.gmail.connected', connection.pk)
        return redirect(reverse('admin_home') + '#gmail-settings')
    except Exception:
        audit(state.group, request.user, 'booking.gmail.authorization_failed')
        return HttpResponseBadRequest('Gmail authorization did not complete. Check the active band, read-only consent, mailbox availability and vault configuration, then reconnect.')
    finally:
        GmailOAuthState.objects.filter(pk=state.pk).update(verifier_ciphertext='')


@login_required
@require_POST
@transaction.atomic
def contact_sync(request):
    manager(request)
    group = request.active_group
    lock_band(group)
    manager(request)
    connection = BookingGmailConnection.objects.filter(group=group, is_connected=True).first()
    if (not connection or GMAIL_READ_SCOPE not in connection.granted_scopes
            or request.POST.get('generation') != str(connection.generation)):
        return HttpResponseBadRequest('Gmail authorization changed. Refresh Settings and try again.')
    action = request.POST.get('sync')
    if action == 'disable':
        clear_contact_sync(group)
    elif action == 'enable':
        BookingContactSync.objects.update_or_create(connection=connection, defaults={
            'generation': connection.generation, 'approved_by': request.user,
            'checkpoint': {}, 'next_run_at': timezone.now(), 'error_code': ''})
    else:
        return HttpResponseBadRequest('Choose whether to sync Gmail contact activity.')
    audit(group, request.user, 'booking.gmail.contact_sync_' + action, connection.pk)
    return redirect(reverse('admin_home') + '#gmail-settings')


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
@transaction.atomic
def contact_sync_progress(request, sync_id, generation):
    """Members can refresh an existing admin-approved sync, never grant access."""
    group = request.active_group
    if request.method == 'POST' and group:
        lock_band(group)
    require_booking(request.user, group)
    sync = get_object_or_404(BookingContactSync.objects.select_related('connection'),
        pk=sync_id, generation=generation, connection__group=group,
        connection__generation=generation, connection__is_connected=True)
    if GMAIL_READ_SCOPE not in sync.connection.granted_scopes:
        return HttpResponseBadRequest('Gmail read access is required.')
    if request.method == 'POST':
        now = timezone.now()
        if sync.next_run_at > now:
            # Force an incremental check even if Gmail reports the same history ID.
            # Keep any partially processed page when retrying after an error.
            if 'started' not in sync.checkpoint:
                sync.checkpoint = {}
            sync.next_run_at, sync.error_code = now, ''
            sync.save(update_fields=['checkpoint', 'next_run_at', 'error_code'])
            audit(group, request.user, 'booking.gmail.contact_sync_requested', sync.connection_id)
        if request.headers.get('Accept') != 'application/json':
            if request.POST.get('source') == 'settings':
                return redirect(reverse('admin_home') + '#gmail-settings')
            return redirect(reverse('booking:drafts') + '#campaigns')
    return JsonResponse(sync_status(sync))


@login_required
@require_POST
def disconnect(request):
    manager(request)
    with transaction.atomic():
        BookingSettings.objects.filter(group=request.active_group).update(updated_at=F('updated_at'))
        manager(request)
        clear_contact_sync(request.active_group)
        BookingGmailConnection.objects.filter(group=request.active_group).update(mailbox=None,
            refresh_ciphertext='', granted_scopes=[], is_connected=False, history_id='', history_scope_hash='',
            generation=F('generation') + 1, tested_at=None, last_error_code='')
        GmailOAuthState.objects.filter(group=request.active_group, consumed=False).update(consumed=True, verifier_ciphertext='')
        audit(request.active_group, request.user, 'booking.gmail.disconnected')
    return redirect(reverse('admin_home') + '#gmail-settings')
