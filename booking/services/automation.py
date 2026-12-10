"""Admin-approved, budgeted Booking research sequences."""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from booking.models import BookingAICycle, BookingAISchedule
from booking.permissions import can_manage_connections
from calendar_integrations.services.google import ProviderError
from .ai_research import MAX_TARGET_RESULTS, ai_policy, pending_leads
from .records import lock_band

STEPS = ('ai_peers', 'ai_locations', 'ai_opportunities')
# A separate step number preserves the order of existing cycles already in progress.
LEADS_STEP = len(STEPS)
PAUSES = {'daily_budget_paused', 'monthly_budget_paused', 'daily_research_limit', 'research_already_running'}


def lead_budget_for_cycle(group, budget):
    return budget / (len(STEPS) + 1) if pending_leads(group).exists() else Decimal(0)


def target_for_budget(group, budget, *, lead_budget=Decimal(0)):
    _, policy = ai_policy(group, STEPS[0])
    request_cost = Decimal(policy['maximum_usd'])
    if lead_budget and lead_budget < Decimal(ai_policy(group, 'ai_leads')[1]['maximum_usd']):
        raise ProviderError('budget_too_low_for_leads')
    requests = min(MAX_TARGET_RESULTS // 2, int((budget - lead_budget) // (len(STEPS) * request_cost)))
    if requests < 1:
        raise ProviderError('budget_too_low_for_leads' if lead_budget else 'budget_too_low_for_three_searches')
    return 2 * requests


@transaction.atomic
def enqueue_step(cycle, actor):
    from .research_jobs import new_preview, confirm_preview
    group = cycle.schedule.group
    is_lead_step = cycle.step == LEADS_STEP
    kind = 'ai_leads' if is_lead_step else STEPS[cycle.step]
    allowance = cycle.lead_budget_usd if is_lead_step else (cycle.budget_usd - cycle.lead_budget_usd) / len(STEPS)
    run = new_preview(group, actor, kind, {'target': cycle.target}, automation=cycle)
    if Decimal(run.scope['total_maximum_usd']) > allowance:
        raise ProviderError('pricing_exceeds_cycle_limit')
    return confirm_preview(group, actor, run.pk)


@transaction.atomic
def advance(schedule_id, group):
    lock_band(group)
    schedule = BookingAISchedule.objects.select_related('actor').get(pk=schedule_id)
    cycle = BookingAICycle.objects.filter(schedule=schedule, status='running').select_related('current_run').first()
    if not schedule.enabled or not schedule.actor or not can_manage_connections(schedule.actor, group):
        if cycle:
            cycle.status = 'cancelled'
            cycle.save(update_fields=['status'])
        if schedule.enabled:
            schedule.enabled, schedule.last_error = False, 'authorization_changed'
            schedule.save(update_fields=['enabled', 'last_error'])
        return 0
    now = timezone.now()
    try:
        if not cycle:
            if schedule.next_due > now:
                return 0
            lead_budget = lead_budget_for_cycle(group, schedule.budget_usd)
            target = target_for_budget(group, schedule.budget_usd, lead_budget=lead_budget)
            cycle = BookingAICycle.objects.create(schedule=schedule, budget_usd=schedule.budget_usd, target=target,
                lead_budget_usd=lead_budget, step=LEADS_STEP if lead_budget else 0)
            schedule.next_due = now + timedelta(days=schedule.interval_days)
            schedule.save(update_fields=['next_due'])
        elif cycle.current_run_id:
            status = cycle.current_run.status
            if status in ('queued', 'running'):
                return 0
            if status != 'succeeded':
                cycle.status = 'failed'
                cycle.save(update_fields=['status'])
                raise ProviderError(cycle.current_run.last_error_code or 'automated_search_stopped')
            cycle.step = 0 if cycle.step == LEADS_STEP else cycle.step + 1
            if cycle.step >= len(STEPS):
                cycle.status = 'succeeded'
                cycle.save(update_fields=['step', 'status'])
                return 0
            cycle.current_run = None
            cycle.save(update_fields=['step', 'current_run'])
        if cycle.step == LEADS_STEP and not pending_leads(group).exists():
            cycle.step = 0
            cycle.save(update_fields=['step'])
        run = enqueue_step(cycle, schedule.actor)
        cycle.current_run = run
        cycle.save(update_fields=['current_run'])
        schedule.last_error = ''
        schedule.save(update_fields=['last_error'])
        return 1
    except ProviderError as exc:
        schedule.last_error = exc.code
        if exc.code not in PAUSES:
            if cycle and cycle.status == 'running':
                cycle.status = 'failed'
                cycle.save(update_fields=['status'])
        if not cycle:
            schedule.next_due = now + (timedelta(minutes=15) if exc.code in PAUSES else timedelta(days=schedule.interval_days))
        schedule.save(update_fields=['last_error', 'next_due'])
        return 0


def enqueue_automation_due():
    now = timezone.now()
    schedules = BookingAISchedule.objects.filter(
        Q(enabled=True, next_due__lte=now) | Q(bookingaicycle__status='running')
    ).select_related('group').distinct().order_by('next_due')[:25]
    return sum(advance(schedule.pk, schedule.group) for schedule in schedules)
