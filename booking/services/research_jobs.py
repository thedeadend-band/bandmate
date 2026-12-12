import json
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.http import Http404
from bandmate.credential_vault import VaultUnavailable
from calendar_integrations.services.google import ProviderError
from player.group_permissions import audit
from booking.models import BookingJob, BookingResearchRun, BookingMembershipRole, BookingGmailConnection
from booking.permissions import require_booking
from .records import lock_band, digest
from .connections import authorized
from .imports import import_page, purge_messages
from .discovery import discover
from . import ai_research

RESEARCH_KINDS = ('gmail_import', 'web_discovery', 'geocode', 'ai_extract', 'ai_draft', *ai_research.AI_RESEARCH_KINDS)


def new_preview(group, actor, kind, scope, *, automation=None):
    require_booking(actor, group, [BookingMembershipRole.Role.MANAGER])
    if kind not in RESEARCH_KINDS:
        raise ProviderError('unsupported_research')
    generation, mailbox_hash = 0, ''
    if kind in ai_research.AI_RESEARCH_KINDS:
        scope = ai_research.search_scope(group, kind, url=scope.get('url', ''), city_search=scope.get('city_search', False),
            target=scope.get('target'), lead_budget=automation.lead_budget_usd if automation and kind == 'ai_leads' else None)
        generation = scope['credential_generation']
        if automation:
            scope['automation_cycle'] = automation.pk
            if kind in ai_research.RESEARCH_SOURCES:
                scope.update(ai_research.scheduled_search_plan(group, kind, scope, automation.schedule.research_brief))
        if kind == 'ai_gmail':
            mailbox_hash = digest(scope['mailbox'])
    if kind == 'ai_draft':
        from .draft_ai import draft_scope
        scope, _ = draft_scope(group, scope['draft_id'])
        generation = scope['credential_generation']
    if kind == 'geocode':
        from .providers import configured
        credential = configured('opencage', group)
        scope = {**scope, 'provider_generation': credential.generation if credential else 0}
    if kind == 'ai_extract':
        from .extraction import extraction_scope
        # Build scope from server-side evidence and policy, never posted prices.
        scope = extraction_scope(group, scope['candidate_id'])
        generation = scope['credential_generation']
    if kind == 'gmail_import':
        connection = BookingGmailConnection.objects.filter(group=group, is_connected=True).first()
        if not connection:
            raise ProviderError('gmail_disconnected')
        generation, mailbox_hash = connection.generation, digest(connection.mailbox)
    return BookingResearchRun.objects.create(group=group, actor=actor, kind=kind, scope=scope,
        scope_hash=digest(json.dumps(scope, sort_keys=True)), credential_generation=generation,
        mailbox_hash=mailbox_hash, expires_at=timezone.now() + timedelta(minutes=15))


@transaction.atomic
def confirm_preview(group, actor, run_id):
    lock_band(group)
    require_booking(actor, group, [BookingMembershipRole.Role.MANAGER])
    run = BookingResearchRun.objects.get(group=group, actor=actor, pk=run_id)
    if run.kind not in RESEARCH_KINDS:
        raise ProviderError('unsupported_research')
    if run.job_id:
        return run
    if run.status != 'preview' or run.expires_at <= timezone.now():
        raise ProviderError('preview_expired')
    if run.kind == 'geocode':
        from .providers import configured
        credential = configured('opencage', group)
        if (credential.generation if credential else 0) != run.scope.get('provider_generation', 0):
            raise ProviderError('provider_settings_changed')
    if run.kind in ai_research.AI_RESEARCH_KINDS:
        ai_research.validate_scope(group, run.kind, run.scope, approved=False)
        if BookingResearchRun.objects.filter(group=group, kind=run.kind, status__in=['queued', 'running']).exists():
            raise ProviderError('research_already_running')
    if run.kind == 'ai_draft':
        from .draft_ai import draft_scope
        if draft_scope(group, run.scope['draft_id'])[0] != run.scope:
            raise ProviderError('ai_scope_changed')
    if run.kind == 'ai_extract':
        from .extraction import extraction_scope
        if extraction_scope(group, run.scope['candidate_id']) != run.scope:
            raise ProviderError('ai_scope_changed')
    if run.kind == 'gmail_import' and not BookingGmailConnection.objects.filter(group=group,
            is_connected=True, generation=run.credential_generation).exists():
        raise ProviderError('credential_changed')
    today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if BookingJob.objects.filter(group=group, kind__in=RESEARCH_KINDS, created_at__gte=today).count() >= 10:
        raise ProviderError('daily_research_limit')
    job = BookingJob.objects.create(group=group, actor=actor, kind=run.kind,
        idempotency_key=run.request_key, credential_generation=run.credential_generation, run_after=timezone.now())
    extended_search = run.kind == 'ai_leads' or run.scope.get('cities') or run.scope.get('request_limit', 1) > 1
    run_days = 90 if extended_search else 30 if run.kind == 'ai_gmail' else 2
    run.job, run.status, run.expires_at = job, 'queued', timezone.now() + timedelta(days=run_days)
    run.save(update_fields=['job', 'status', 'expires_at'])
    audit(group, actor, 'booking.research.approved', run.pk, new=run.kind)
    return run


def process_research_job(job):
    run = BookingResearchRun.objects.filter(job=job, group_id=job.group_id).first()
    if not run:
        BookingJob.objects.filter(pk=job.pk, attempts=job.attempts).update(status='failed', error_code='missing_research_scope')
        return
    extended_search = run.kind == 'ai_leads' or run.scope.get('cities') or run.scope.get('request_limit', 1) > 1
    result, error, retry = None, '', False
    try:
        authorized(job)
        with transaction.atomic():
            lock_band(job.group)
            if not BookingResearchRun.objects.filter(pk=run.pk, status__in=['queued', 'running'], expires_at__gt=timezone.now()).update(status='running'):
                raise ProviderError('research_cancelled_or_expired')
        if job.kind == 'gmail_import':
            result = import_page(job)
        elif job.kind == 'web_discovery':
            result = discover(job)
        elif job.kind == 'geocode':
            from .providers import geocode
            result = geocode(job)
        elif job.kind == 'ai_extract':
            from .extraction import extract
            result = extract(job)
        elif job.kind == 'ai_draft':
            from .draft_ai import arrange
            result = arrange(job)
        elif job.kind == 'ai_gmail':
            result = ai_research.gmail_search(job)
        elif job.kind == 'ai_url':
            result = ai_research.url_search(job)
        elif job.kind == 'ai_leads':
            result = ai_research.lead_search(job)
        elif job.kind in ai_research.AI_RESEARCH_KINDS:
            result = ai_research.web_search(job)
        authorized(job)
    except ProviderError as exc:
        error = exc.code
        retry = job.kind not in ('ai_extract', 'ai_draft', *ai_research.AI_RESEARCH_KINDS) and (
            exc.status in (429, 500, 502, 503, 504) or exc.code.endswith('_transport')) and run.failures < 3
        if (job.kind == 'ai_gmail' or extended_search) and error == 'daily_budget_paused':
            retry = True
        if extended_search and error == 'monthly_budget_paused':
            retry = True
    except VaultUnavailable:
        error = 'vault_unavailable'
    except Exception:
        error = 'research_failed'
    with transaction.atomic():
        lock_band(job.group)
        if not BookingJob.objects.filter(pk=job.pk, status='processing', attempts=job.attempts).update(lease_until=None):
            return
        run.refresh_from_db()
        if run.status == 'cancelled':
            status = 'cancelled'
        elif error:
            run.failures += 1
            status = 'queued' if retry else 'failed'
        else:
            run.failures = 0
            status = 'limited' if result == 'limited' else 'succeeded' if result is True else 'queued'
        run.status, run.last_error_code = status, error
        run.completed_at = None if status == 'queued' else timezone.now()
        run.save(update_fields=['status', 'failures', 'last_error_code', 'completed_at'])
        now = timezone.now()
        if retry and error == 'daily_budget_paused':
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            run_after = midnight + timedelta(days=1)
        elif retry and error == 'monthly_budget_paused':
            month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            run_after = (month_start + timedelta(days=32)).replace(day=1)
        elif retry and run.scope.get('auto_apply') and error == 'provider_rate_limited':
            run_after = now + timedelta(seconds=settings.BOOKING_PROVIDER_MIN_INTERVAL)
        else:
            run_after = now + timedelta(minutes=2 ** run.failures if retry else 0)
        BookingJob.objects.filter(pk=job.pk).update(status='pending' if status == 'queued' else status,
            error_code=error, run_after=min(run_after, run.expires_at) if retry and extended_search else run_after,
            lease_until=None, finished_at=run.completed_at)
        if status != 'queued':
            audit(job.group, job.actor, 'booking.research.' + status, run.pk, new=job.kind)


def enqueue_due():
    from .automation import enqueue_automation_due
    count = enqueue_automation_due()
    # Retention applies even while Booking is OFF. It is local cleanup, never a
    # remote read or a reason to re-enable a band or schedule.
    from booking.models import BookingConversationReference
    from player.models import Group
    for group in Group.objects.filter(pk__in=BookingConversationReference.objects.filter(
            purged=False, expires_at__lte=timezone.now()).values('group_id')).distinct():
        purge_messages(group, expired_only=True)
    return count
