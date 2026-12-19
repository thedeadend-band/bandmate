import base64
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlparse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.debug import sensitive_variables
from bandmate.credential_vault import seal, unseal, VaultUnavailable
from booking.models import BookingGmailConnection
from booking.permissions import can_manage_connections
from player.group_permissions import audit
from .permissions import require_calendar_manager, GOOGLE_READ_SCOPES, GOOGLE_EVENT_WRITE_SCOPE
from .models import GoogleOAuthState, CalendarGoogleAccount, ConnectedCalendar, validate_timezone
from .services.google import calendar_list_from_token, exchange_code, identity, lock_calendar_oauth, oauth_client, ProviderError


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def configured(client):
    return bool(client.client_id and client.secret_ciphertext and urlparse(client.redirect_uri).scheme == 'https')


@login_required
@require_POST
@sensitive_variables()
@transaction.atomic
def connect(request):
    require_calendar_manager(request.user, request.active_group)
    lock_calendar_oauth(request.active_group.pk)
    client = oauth_client(request.active_group.pk)
    if not configured(client):
        return HttpResponseBadRequest('Add the Google Calendar OAuth client and HTTPS callback in Settings.')
    target = None
    replacement = None
    if request.POST.get('calendar'):
        if not request.POST['calendar'].isdigit():
            raise Http404
        target = get_object_or_404(ConnectedCalendar, pk=request.POST['calendar'], account__group=request.active_group)
    if request.POST.get('replace_editing_for'):
        account_id = request.POST['replace_editing_for']
        if target or not account_id.isdigit() or request.POST.get('confirm_read_only') != 'yes':
            return HttpResponseBadRequest('Confirm that all calendars on this account should become view only.')
        replacement = get_object_or_404(CalendarGoogleAccount, pk=account_id,
            group=request.active_group, is_connected=True)
        if GOOGLE_EVENT_WRITE_SCOPE not in replacement.granted_scopes:
            return HttpResponseBadRequest('Calendar editing is already off for this account.')
    nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    try:
        encrypted = seal(request.active_group.pk, 'calendar-pkce', verifier)
    except VaultUnavailable:
        return HttpResponseBadRequest('The credential vault must be configured before connecting Google.')
    GoogleOAuthState.objects.filter(expires_at__lt=timezone.now()).delete()
    GoogleOAuthState.objects.create(digest=digest(nonce), group=request.active_group, user=request.user,
        session_digest=digest(request.session.session_key or ''), verifier_ciphertext=encrypted,
        account_generations={str(pk): generation for pk, generation in CalendarGoogleAccount.objects.filter(
            group=request.active_group).values_list('pk', 'generation')},
        target_calendar=target, replace_editing_for=replacement, expires_at=timezone.now() + timedelta(minutes=10))
    scopes = list(GOOGLE_READ_SCOPES) + ['openid', 'email']
    if target:
        scopes.append(GOOGLE_EVENT_WRITE_SCOPE)
    params = {'client_id': client.client_id,
        'redirect_uri': client.redirect_uri, 'response_type': 'code',
        'scope': ' '.join(scopes), 'state': nonce, 'access_type': 'offline',
        'prompt': 'consent', 'code_challenge_method': 'S256',
        'code_challenge': base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()}
    if target:
        params['login_hint'] = target.account.email
    elif replacement:
        params['login_hint'] = replacement.email
    elif can_manage_connections(request.user, request.active_group):
        mailbox = BookingGmailConnection.objects.filter(group=request.active_group, is_connected=True).values_list('mailbox', flat=True).first()
        if mailbox:
            params['login_hint'] = mailbox
    if replacement:
        audit(request.active_group, request.user, 'calendar.oauth.read_only_confirmed', replacement.pk)
    else:
        audit(request.active_group, request.user, 'calendar.oauth.requested', target.pk if target else '', new='write' if target else 'read')
    return redirect('https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(params))


@login_required
@require_GET
@sensitive_variables()
def callback(request):
    # Deliberately reject a switched group/session rather than guessing OAuth intent.
    state = GoogleOAuthState.objects.filter(digest=digest(request.GET.get('state', '')),
        user=request.user, session_digest=digest(request.session.session_key or ''),
        consumed=False, expires_at__gt=timezone.now()).select_related('target_calendar__account').first()
    if not state or not GoogleOAuthState.objects.filter(pk=state.pk, consumed=False).update(consumed=True):
        return HttpResponseBadRequest('Invalid, expired or already used Calendar authorization.')
    try:
        require_calendar_manager(request.user, request.active_group)
        if not request.active_group or request.active_group.pk != state.group_id:
            raise ProviderError('band_changed')
        if request.GET.get('error') or not request.GET.get('code'):
            raise ProviderError('consent_not_completed')
        tokens = exchange_code(oauth_client(state.group_id), request.GET['code'], unseal(state.group_id, 'calendar-pkce', state.verifier_ciphertext))
        scopes = tokens.get('scope', '').split()
        if not set(GOOGLE_READ_SCOPES).issubset(scopes):
            raise ProviderError('read_scopes_not_granted')
        require_calendar_manager(request.user, request.active_group)
        if not GoogleOAuthState.objects.filter(pk=state.pk).exclude(verifier_ciphertext='').exists():
            raise ProviderError('connection_changed')
        who = identity(tokens['access_token'])
        if not who.get('email_verified') or not who.get('email'):
            raise ProviderError('unverified_account')
        email = who['email'].strip().lower()
        if state.target_calendar and email != state.target_calendar.account.email.lower():
            raise ProviderError('wrong_google_account')
        if state.replace_editing_for_id and email != state.replace_editing_for.email.lower():
            raise ProviderError('wrong_google_account')
        has_editing = GOOGLE_EVENT_WRITE_SCOPE in scopes
        if state.target_calendar_id and not has_editing:
            audit(state.group, request.user, 'calendar.oauth.editing_declined', state.target_calendar_id)
            messages.warning(request, 'Google did not grant event editing. BandMate kept the previous connection. '
                             'To add gigs, authorize event editing in Calendar Settings and allow changes to events.')
            return redirect('calendar_integrations:google_accounts')
        if state.replace_editing_for_id and has_editing:
            messages.warning(request, 'Google still granted editing access. BandMate kept the previous connection. '
                             'You can disable editing for individual calendars in Calendar Settings.')
            return redirect('calendar_integrations:google_accounts')
        if not tokens.get('refresh_token'):
            raise ProviderError('offline_consent_required')
        encrypted = seal(state.group_id, 'google-calendar-refresh', tokens['refresh_token'])
        try:
            calendars = calendar_list_from_token(tokens['access_token'])
        except ProviderError:
            calendars = None
        with transaction.atomic():
            lock_calendar_oauth(state.group_id)
            require_calendar_manager(request.user, request.active_group)
            if not GoogleOAuthState.objects.filter(pk=state.pk).exclude(verifier_ciphertext='').exists():
                raise ProviderError('connection_changed')
            account, created = CalendarGoogleAccount.objects.get_or_create(group=state.group, email=email)
            if not created and state.account_generations.get(str(account.pk)) != account.generation:
                raise ProviderError('connection_changed')
            if state.replace_editing_for_id and state.replace_editing_for_id != account.pk:
                raise ProviderError('wrong_google_account')
            # The Google account is only known after sign-in. Check the current grant
            # under the same lock as the credential replacement, before any changes.
            if (account.is_connected and GOOGLE_EVENT_WRITE_SCOPE in account.granted_scopes
                    and not has_editing and not state.replace_editing_for_id):
                audit(state.group, request.user, 'calendar.oauth.downgrade_blocked', account.pk)
                messages.warning(request, 'This sign-in only granted read access. BandMate kept the existing '
                                 'editing connection. Use Refresh calendar list to find calendars or '
                                 'Reconnect with editing to renew access.')
                return redirect('calendar_integrations:google_accounts')
            account.refresh_ciphertext = encrypted
            account.granted_scopes = scopes
            account.is_connected = True
            account.connected_by = request.user
            account.last_error_code = ''
            account.calendar_list = calendars if calendars is not None else []
            account.calendar_list_requested = calendars is None
            account.generation += 1
            account.save()
            # Reauthorization does not silently enable selected sources. A separate
            # explicit switch uses the refreshed CalendarList after the next sync.
            if state.replace_editing_for_id:
                # Invalidate queued enable checks too, even if editing is authorized again.
                account.calendars.update(write_enabled=False, policy_version=F('policy_version') + 1)
                messages.success(request, 'This Google account is now view only for the band.')
            elif not has_editing:
                account.calendars.update(write_enabled=False)
            audit(state.group, request.user, 'calendar.oauth.connected', account.pk)
        # Editing consent is account-wide. The manager still chooses which calendars to enable.
        if state.target_calendar_id:
            return redirect('calendar_integrations:sources')
        return redirect('calendar_integrations:google_accounts')
    except Exception:
        # OAuth callback query contains an authorization code: no raw error/trace logging.
        audit(state.group, request.user, 'calendar.oauth.failed')
        return HttpResponseBadRequest('Calendar authorization did not complete. Check consent, the chosen Google account and vault configuration, then reconnect.')
    finally:
        GoogleOAuthState.objects.filter(pk=state.pk).update(verifier_ciphertext='')


@login_required
@require_GET
def accounts(request):
    require_calendar_manager(request.user, request.active_group)
    accounts = CalendarGoogleAccount.objects.filter(group=request.active_group).prefetch_related('calendars').order_by('email')
    for account in accounts:
        selected = {calendar.external_calendar_id for calendar in account.calendars.all()}
        account.has_editing = account.is_connected and GOOGLE_EVENT_WRITE_SCOPE in account.granted_scopes
        account.editing_target = next(iter(account.calendars.all()), None) if account.has_editing else None
        account.available_calendars = [
            calendar for calendar in account.calendar_list if calendar['id'] not in selected
        ]
    return render(request, 'calendar_integrations/google_accounts.html', {
        'accounts': accounts,
        'oauth_configured': configured(oauth_client(request.active_group.pk)), 'nav_active': 'calendar'})


@login_required
@require_POST
def refresh_list(request, account_id):
    require_calendar_manager(request.user, request.active_group)
    account = get_object_or_404(CalendarGoogleAccount, pk=account_id, group=request.active_group, is_connected=True)
    account.calendar_list_requested = True
    account.save(update_fields=['calendar_list_requested'])
    return redirect('calendar_integrations:google_accounts')


@login_required
@require_POST
def select_calendar(request, account_id):
    group = request.active_group
    with transaction.atomic():
        require_calendar_manager(request.user, group)
        account = get_object_or_404(CalendarGoogleAccount.objects.select_for_update(),
            pk=account_id, group=group, is_connected=True)
        available = {calendar['id']: calendar for calendar in account.calendar_list}
        selected = list(dict.fromkeys(request.POST.getlist('external_id')))
        if not selected:
            return HttpResponseBadRequest('Select at least one calendar.')
        if any(external_id not in available for external_id in selected):
            raise Http404
        if request.POST.get('acknowledge_shared') != 'yes':
            return HttpResponseBadRequest('Confirm that the selected calendars will be shared with your band.')
        for external_id in selected:
            chosen = available[external_id]
            zone = chosen.get('timeZone') or 'UTC'
            try:
                validate_timezone(zone)
            except ValidationError:
                zone = 'UTC'
            calendar, created = ConnectedCalendar.objects.get_or_create(account=account,
                external_calendar_id=external_id, defaults={'name': (chosen.get('summary') or external_id)[:120],
                    'timezone': zone, 'access_role': chosen.get('accessRole', '')})
            if created:
                audit(group, request.user, 'calendar.google.selected', calendar.pk)
    return redirect('calendar_integrations:sources')


@login_required
@require_POST
def disconnect(request, account_id):
    require_calendar_manager(request.user, request.active_group)
    with transaction.atomic():
        account = get_object_or_404(CalendarGoogleAccount, pk=account_id, group=request.active_group)
        account.is_connected = False
        account.refresh_ciphertext = ''
        account.granted_scopes = []
        account.calendar_list = []
        account.calendar_list_requested = False
        account.generation += 1
        account.save()
        account.calendars.update(write_enabled=False)
        GoogleOAuthState.objects.filter(group=request.active_group).update(consumed=True, verifier_ciphertext='')
        audit(request.active_group, request.user, 'calendar.oauth.disconnected', account.pk)
    return redirect('calendar_integrations:google_accounts')
