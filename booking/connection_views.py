import hashlib
import uuid
from datetime import timedelta
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Sum, Count, Case, When, DecimalField
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_POST, require_safe
from bandmate.credential_vault import seal, VaultUnavailable
from player.group_permissions import audit
from .forms import (BandWebsiteForm, HomeBaseForm, OpenAIKeyForm, AIPolicyForm, GmailOAuthClientForm,
    GmailSendingForm, ModelPricingForm, ProviderCredentialForm)
from .models import (BookingSettings, BookingOpenAICredential, BookingGmailConnection, BookingProviderCredential,
    GmailOAuthState, BookingJob, BookingAIUsage, BookingBudgetReservation, BookingProviderRequest)
from .permissions import require_booking, can_manage_connections
from .services.jobs import enqueue, openai_active_checks
from .services.records import lock_band
from .services import openai_pricing


def manager(request):
    if not can_manage_connections(request.user, request.active_group):
        raise Http404


BAND_FORMS = {
    'band_website': (BandWebsiteForm, '#band-website'),
    'home_base': (HomeBaseForm, '#booking-home-base'),
    'gmail_sending': (GmailSendingForm, '#gmail-settings'),
}
CONNECTION_SETTINGS_ACTIONS = {*BAND_FORMS, 'key', 'policy', 'model_pricing', 'gmail_oauth', *BookingProviderCredential.Provider.values}


@login_required
@require_safe
def connections(request):
    manager(request)
    return redirect(reverse('admin_home') + '#booking-connections')


@sensitive_variables()
def save_connection_settings(request, action):
    manager(request)
    group = request.active_group
    config = BookingSettings.objects.get(group=group)
    key_form, policy_form, gmail_form, pricing_form = None, None, None, None
    provider_forms = {}
    error = None
    if action in BAND_FORMS:
        with transaction.atomic():
            lock_band(group)
            manager(request)
            config.refresh_from_db()
            form_class, section = BAND_FORMS[action]
            form = form_class(request.POST, instance=config)
            if form.is_valid():
                config.save(update_fields=form.Meta.fields)
                if action == 'gmail_sending':
                    # Let previously delayed messages use a newly available slot immediately.
                    BookingJob.objects.filter(group=group, kind='gmail_send', status='pending',
                        error_code='daily_send_limit').update(run_after=timezone.now())
                audit(group, request.user, f'booking.{action}.updated')
                return section, None
            return None, {**connection_context(group), f'{action}_form': form}
    if action == 'key':
        key_form = OpenAIKeyForm(request.POST)
        if key_form.is_valid():
            try:
                key = key_form.cleaned_data['api_key']
                ciphertext = seal(group.pk, 'booking-openai', key)
                with transaction.atomic():
                    BookingSettings.objects.filter(group=group).update(updated_at=F('updated_at'))
                    manager(request)
                    credential, _ = BookingOpenAICredential.objects.get_or_create(group=group)
                    credential.key_ciphertext = ciphertext
                    credential.fingerprint = hashlib.sha256(key.encode()).hexdigest()
                    credential.project_label = key_form.cleaned_data['project_label']
                    credential.project_id = key_form.cleaned_data['project_id']
                    credential.generation += 1
                    credential.tested_at = None
                    credential.test_status = 'untested'
                    credential.available_models = []
                    credential.save()
                    BookingSettings.objects.filter(group=group).update(ai_enabled=False)
                    cancel_openai_checks(group)
                    audit(group, request.user, 'booking.openai.key_updated', credential.pk)
                return '#booking-connections', None
            except VaultUnavailable:
                error = 'The credential vault must be configured before storing a key.'
    elif action == 'policy':
        policy_form = save_ai_policy(request)
        if policy_form is None:
            return '#booking-ai-policy', None
    elif action == 'model_pricing':
        with transaction.atomic():
            lock_band(group)
            manager(request)
            config.refresh_from_db()
            pricing_form = ModelPricingForm(request.POST, config=config)
            if pricing_form.is_valid():
                config.ai_model_pricing = pricing_form.cleaned_data['models']
                from .services.budgets import allowed_models
                if config.ai_model not in allowed_models(config):
                    config.ai_enabled = False
                config.save(update_fields=['ai_model_pricing', 'ai_enabled'])
                audit(group, request.user, 'booking.model_pricing.updated')
                return '#booking-model-pricing', None
    elif action in BookingProviderCredential.Provider.values:
        with transaction.atomic():
            lock_band(group)
            manager(request)
            credential = BookingProviderCredential.objects.filter(group=group, provider=action).first()
            form = ProviderCredentialForm(request.POST, credential=credential, auto_id=f'id_{action}_%s')
            provider_forms[action] = form
            if form.is_valid() and save_provider_credentials(group, request.user, action, credential, form):
                return '#booking-public-providers', None
    elif action == 'gmail_oauth':
        with transaction.atomic():
            BookingSettings.objects.filter(group=group).update(updated_at=F('updated_at'))
            manager(request)
            connection = BookingGmailConnection.objects.filter(group=group).first()
            gmail_form = GmailOAuthClientForm(request.POST, connection=connection)
            if gmail_form.is_valid():
                data = gmail_form.cleaned_data
                generation = connection.generation if connection else 0
                if data['generation'] != generation:
                    gmail_form.add_error(None, 'Gmail settings changed. Reload the page and try again.')
                else:
                    connection = connection or BookingGmailConnection(group=group)
                    if (data['client_secret'] or data['client_id'] != connection.oauth_client_id
                            or data['redirect_uri'] != connection.oauth_redirect_uri):
                        try:
                            if data['client_secret']:
                                connection.oauth_secret_ciphertext = seal(group.pk, 'gmail-oauth-client', data['client_secret'])
                        except VaultUnavailable:
                            gmail_form.add_error(None, 'The credential vault is unavailable. Gmail settings were not changed.')
                        else:
                            connection.oauth_client_id = data['client_id']
                            connection.oauth_redirect_uri = data['redirect_uri']
                            connection.generation += 1
                            connection.mailbox = None
                            connection.refresh_ciphertext = ''
                            connection.is_connected = False
                            connection.granted_scopes = []
                            connection.connected_by = None
                            connection.connected_at = None
                            connection.tested_at = None
                            connection.last_error_code = ''
                            connection.history_id = ''
                            connection.history_scope_hash = ''
                            connection.save()
                            from .services.contact_activity import clear_contact_sync
                            clear_contact_sync(group)
                            GmailOAuthState.objects.filter(group=group, consumed=False).update(consumed=True, verifier_ciphertext='')
                            audit(group, request.user, 'booking.gmail.oauth_client_updated', connection.pk)
                    if not gmail_form.errors:
                        return '#gmail-settings', None
    return None, connection_context(group, key_form, policy_form, error, gmail_form,
        pricing_form, provider_forms)


@transaction.atomic
def save_ai_policy(request):
    group = request.active_group
    lock_band(group)
    manager(request)
    config = BookingSettings.objects.get(group=group)
    credential = BookingOpenAICredential.objects.filter(group=group).first()
    form = AIPolicyForm(request.POST, instance=config, credential=credential)
    if not form.is_valid():
        return form
    fields = form.Meta.fields if form.cleaned_data['ai_enabled'] else ('ai_enabled',)
    changes = {field: form.cleaned_data[field] for field in fields}
    if form.imported_pricing is not None:
        prices = config.ai_model_pricing
        if prices is None:
            prices = {model: settings.BOOKING_AI_PRICING[model] for model in settings.BOOKING_OPENAI_MODELS
                if model in settings.BOOKING_AI_PRICING}
        changes['ai_model_pricing'] = {**prices, changes['ai_model']: form.imported_pricing}
    BookingSettings.objects.filter(pk=config.pk).update(**changes)
    audit(group, request.user, 'booking.ai_policy.updated')
    message = 'AI settings saved.'
    if changes['ai_enabled']:
        message += f" This band’s output limit is {changes['max_output_tokens']:,} tokens."
    messages.success(request, message, extra_tags='booking-ai')
    return None


@login_required
@require_GET
def model_pricing(request):
    manager(request)
    group = request.active_group
    model = request.GET.get('model', '')
    credential = get_object_or_404(BookingOpenAICredential, group=group, test_status='succeeded')
    if not credential.key_ciphertext or model not in credential.available_models:
        raise Http404
    config = BookingSettings.objects.get(group=group)
    rates = openai_pricing.saved_pricing(config, model)
    quote = ''
    if rates is None:
        rates = openai_pricing.catalog().get(model)
        if rates:
            quote = openai_pricing.signed_quote(group.pk, model, rates)
    response = JsonResponse({'rates': rates, 'quote': quote})
    response['Cache-Control'] = 'no-store'
    return response


def save_provider_credentials(group, actor, provider, credential, form):
    data = form.cleaned_data
    if data['generation'] != (credential.generation if credential else 0):
        form.add_error(None, 'Provider settings changed. Reload the page and try again.')
        return False
    credential = credential or BookingProviderCredential(group=group, provider=provider, generation=0)
    if data['remove_key']:
        credential.key_ciphertext = ''
        credential.daily_limit = 0
    else:
        if data['api_key']:
            try:
                credential.key_ciphertext = seal(group.pk, 'booking-provider-' + provider, data['api_key'])
            except VaultUnavailable:
                form.add_error(None, 'Configure the credential vault before saving an API key.')
                return False
        credential.daily_limit = data['daily_limit']
    credential.generation += 1
    credential.save()
    audit(group, actor, 'booking.public_provider.updated', new=provider)
    return True


def connection_context(group, key_form=None, policy_form=None, error=None, gmail_form=None,
                       pricing_form=None, provider_forms=None):
    config = BookingSettings.objects.get(group=group)
    credential = BookingOpenAICredential.objects.filter(group=group).first()
    from .services.connections import gmail_configured, can_send_gmail, GMAIL_COMPOSE_SCOPE
    gmail = BookingGmailConnection.objects.filter(group=group).first()
    providers = {row.provider: row for row in BookingProviderCredential.objects.filter(group=group)}
    provider_forms = provider_forms or {}
    from .services.providers import configured
    from calendar_integrations.services.google import ProviderError
    public_providers = []
    for name, label in BookingProviderCredential.Provider.choices:
        saved = providers.get(name)
        try:
            configured(name, group)
            active = True
        except ProviderError:
            active = False
        form = provider_forms.get(name) or ProviderCredentialForm(credential=saved, auto_id=f'id_{name}_%s')
        has_key = bool(saved and saved.key_ciphertext)
        last_result = (BookingProviderRequest.objects.filter(group=group, provider=name,
            job__bookingresearchrun__scope__provider_generation=saved.generation).exclude(result='started')
            .order_by('-pk').values_list('result', flat=True).first() if has_key else None)
        public_providers.append((name, label, form, has_key, active, last_result == 'succeeded'))
    return {
        'band_website_form': BandWebsiteForm(instance=config),
        'home_base_form': HomeBaseForm(instance=config),
        'key_form': key_form if key_form is not None else OpenAIKeyForm(),
        'policy_form': policy_form if policy_form is not None else AIPolicyForm(instance=config, credential=credential),
        'pricing_form': pricing_form if pricing_form is not None else ModelPricingForm(config=config),
        'public_providers': public_providers,
        'error': error, 'credential': credential,
        'fingerprint': credential.fingerprint[:12] if credential else '',
        'gmail': gmail, 'gmail_configured': gmail_configured(gmail),
        'gmail_verified': bool(gmail_configured(gmail) and gmail.is_connected and gmail.refresh_ciphertext
            and gmail.tested_at and not gmail.last_error_code),
        'gmail_form': gmail_form if gmail_form is not None else GmailOAuthClientForm(connection=gmail),
        'gmail_sending_form': GmailSendingForm(instance=config),
        'gmail_send_enabled': can_send_gmail(gmail),
        'gmail_compose_enabled': bool(gmail and gmail.is_connected and GMAIL_COMPOSE_SCOPE in gmail.granted_scopes),
        'jobs': BookingJob.objects.filter(group=group, kind__in=[
            BookingJob.Kind.OPENAI_TEST, BookingJob.Kind.GMAIL_TEST]).order_by('-created_at')[:10],
        'active_openai_check': openai_active_checks(group).first(),
        'openai_test_key': uuid.uuid4(), 'gmail_test_key': uuid.uuid4(),
    }


@login_required
@require_POST
def remove_key(request):
    manager(request)
    with transaction.atomic():
        BookingSettings.objects.filter(group=request.active_group).update(ai_enabled=False)
        manager(request)
        BookingOpenAICredential.objects.filter(group=request.active_group).update(key_ciphertext='',
            fingerprint='', project_label='', project_id='', generation=F('generation') + 1,
            test_status='removed', tested_at=None, available_models=[])
        cancel_openai_checks(request.active_group)
        audit(request.active_group, request.user, 'booking.openai.key_removed')
    return redirect(reverse('admin_home') + '#booking-connections')


def cancel_openai_checks(group):
    openai_active_checks(group).update(status='cancelled', error_code='credential_changed',
        lease_until=None, finished_at=timezone.now())


@login_required
@require_POST
@transaction.atomic
def test_connection(request, provider):
    manager(request)
    try:
        key = uuid.UUID(request.POST.get('operation_key', ''))
    except (ValueError, AttributeError):
        return HttpResponseBadRequest('A valid request identifier is required.')
    if provider == 'openai':
        from .services.records import lock_band
        lock_band(request.active_group)
        manager(request)
        credential = get_object_or_404(BookingOpenAICredential.objects.exclude(key_ciphertext=''), group=request.active_group)
        kind = BookingJob.Kind.OPENAI_TEST
    elif provider == 'gmail':
        credential = get_object_or_404(BookingGmailConnection, group=request.active_group, is_connected=True)
        kind = BookingJob.Kind.GMAIL_TEST
    else:
        return HttpResponseBadRequest('Unknown provider.')
    try:
        job = enqueue(request.active_group, request.user, kind, key, credential.generation)
    except ValueError:
        return HttpResponseBadRequest('This request identifier has already been used.')
    if provider == 'openai':
        if request.headers.get('Accept') == 'application/json':
            return openai_check_response(job)
        return redirect(reverse('admin_home') + '#booking-connections')
    return redirect(reverse('admin_home') + '#gmail-settings')


@login_required
@require_GET
def openai_check_status(request, job_id):
    manager(request)
    job = get_object_or_404(BookingJob, pk=job_id, group=request.active_group, kind=BookingJob.Kind.OPENAI_TEST)
    return openai_check_response(job)


def openai_check_response(job):
    credential = BookingOpenAICredential.objects.filter(group_id=job.group_id).first()
    current = bool(credential and credential.generation == job.credential_generation and credential.key_ciphertext)
    valid = bool(current and credential.test_status == 'succeeded')
    response = JsonResponse({
        'status': job.status if current else 'cancelled',
        'error': job.error_code if current else 'credential_changed',
        'attempts': job.attempts,
        'url': reverse('booking:openai_check_status', args=[job.pk]),
        'next_operation_key': str(uuid.uuid4()),
        'key_validated': valid,
        'models': credential.available_models if valid else [],
    })
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_GET
def usage(request):
    require_booking(request.user, request.active_group)
    now = timezone.now()
    rows = BookingAIUsage.objects.filter(group=request.active_group)
    windows = []
    for label, start in [('Last 24 hours', now - timedelta(days=1)), ('Last 7 days', now - timedelta(days=7)),
                         ('Last 30 days', now - timedelta(days=30)),
                         ('This month (UTC)', now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))]:
        totals = rows.filter(created_at__gte=start).aggregate(requests=Count('id'), cost=Sum('estimated_usd'),
            input_tokens=Sum('input_tokens'), output_tokens=Sum('output_tokens'))
        windows.append({'label': label, **totals})
    month = now.date().replace(day=1)
    committed = BookingBudgetReservation.objects.filter(group=request.active_group, period=month).exclude(status='released').aggregate(
        total=Sum(Case(When(status='settled', then=F('charged_usd')), default=F('authorized_usd'),
            output_field=DecimalField(max_digits=12, decimal_places=6))))['total'] or 0
    config = BookingSettings.objects.get(group=request.active_group)
    daily = list(rows.filter(created_at__gte=now-timedelta(days=30)).annotate(day=TruncDate('created_at')).values('day').annotate(cost=Sum('estimated_usd')).order_by('day'))
    peak = max([float(row['cost']) for row in daily] or [0]) or 1
    for row in daily:
        row['percent'] = float(row['cost']) / peak * 100
    return render(request, 'booking/usage.html', {'nav_active': 'booking', 'windows': windows,
        'models': rows.values('model').annotate(requests=Count('pk'), cost=Sum('estimated_usd')).order_by('model'),
        'categories': rows.values('task_type').annotate(requests=Count('pk'), cost=Sum('estimated_usd')).order_by('task_type'),
        'daily': daily, 'remaining': max(0, config.monthly_budget_usd-committed),
        'jobs': BookingJob.objects.filter(group=request.active_group).order_by('-created_at', '-pk'),
        'entries': rows.order_by('-created_at', '-pk'),
        'reserved': BookingBudgetReservation.objects.filter(group=request.active_group,
            status__in=['reserved', 'started']).aggregate(total=Sum('authorized_usd'))['total'] or 0})


@login_required
@require_GET
def usage_export(request):
    require_booking(request.user, request.active_group)
    response = JsonResponse({'usage': list(BookingAIUsage.objects.filter(group=request.active_group).values(
        'created_at', 'task_type', 'model', 'input_tokens', 'output_tokens', 'estimated_usd', 'pricing_version', 'result')),
        'jobs': list(BookingJob.objects.filter(group=request.active_group).values(
            'id', 'kind', 'status', 'attempts', 'error_code', 'created_at', 'finished_at'))})
    response['Content-Disposition'] = 'attachment; filename="booking-usage.json"'
    response['Cache-Control'] = 'no-store'
    return response
