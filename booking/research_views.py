import json
from datetime import timedelta
from urllib.parse import urlencode
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import Sum
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.core.serializers.json import DjangoJSONEncoder
from calendar_integrations.services.google import ProviderError
from player.group_permissions import audit
from .models import (BookingMembershipRole, BookingResearchRun, BookingAISchedule, BookingAICycle, BookingCandidate,
    BookingOpportunity, BookingContact, BookingConversationReference, BookingJob, BookingAIUsage, BookingSettings)
from .permissions import require_booking, can_manage_connections
from .research_forms import GmailImportForm, DiscoveryForm, GeocodeForm, URLSearchForm, ResultTargetForm, AutomationForm
from .record_forms import OpportunityForm
from .services.records import EDIT_ROLES, lock_band, SuppressionIndex, save_record, remember_aliases
from .services.research_jobs import new_preview, confirm_preview
from .services.providers import configured
from .services.ai_research import AI_RESEARCH_KINDS, AI_SEARCH_JOBS, MAX_TARGET_RESULTS, RESULT_TYPES, average_cost, pending_leads
from .services.ai_review import promote, promote_contact_only, proposal_is_blocked, suggested_contacts
from .services.imports import purge_messages
from .services.geography import distance_filter


def manager(request):
    return require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])


@login_required
@require_GET
def research(request):
    role = require_booking(request.user, request.active_group)
    purge_messages(request.active_group, expired_only=True)
    index = SuppressionIndex(request.active_group)
    candidates = [c for c in BookingCandidate.objects.filter(group=request.active_group, status='pending').select_related('run').order_by('-created_at')
        if not index.blocks_proposal(c.proposed, title=c.title)
        and (not c.proposed.get('kind') or not proposal_is_blocked(index, c.proposed,
            c.source_ref if c.source_type in ('ai_search', 'lead_import') else ''))]
    from django.core.paginator import Paginator
    config = BookingSettings.objects.get(group=request.active_group)
    candidates, error = distance_filter(candidates, config, request.GET.get('miles', '').strip())
    page = Paginator(candidates, 30).get_page(request.GET.get('page'))
    review_sections = [(label, [candidate for candidate in page if candidate.proposed.get('kind', '') == kind],
        bool(kind) and role in EDIT_ROLES)
        for kind, label in [('peer', 'Peers'), ('location', 'Locations'), ('contact', 'Contacts'),
                            ('opportunity', 'Opportunities'), ('', 'Other sources')]]
    return render(request, 'booking/research.html', {'nav_active': 'booking',
        'home_configured': config.home_latitude is not None, 'distance_error': error,
        'page_query': urlencode({'miles': request.GET['miles']}) if request.GET.get('miles') else '',
        'page': page, 'review_sections': review_sections, 'structured_review_kinds': (*AI_RESEARCH_KINDS, 'lead_import')})


@login_required
@require_http_methods(['GET', 'POST'])
def jobs(request):
    manager(request)
    group = request.active_group
    can_schedule = can_manage_connections(request.user, group)
    schedule = BookingAISchedule.objects.filter(group=group).first()
    form = None
    if can_schedule:
        initial = {field: getattr(schedule, field) for field in (
            'enabled', 'interval_days', 'next_due', 'budget_usd', 'research_brief',
        )} if schedule else {}
        form = AutomationForm(request.POST if request.method == 'POST' else None, initial=initial)
    if request.method == 'POST':
        if not can_schedule:
            raise Http404
        if form.is_valid():
            data = form.cleaned_data
            from .services.automation import lead_budget_for_cycle, target_for_budget
            with transaction.atomic():
                lock_band(group)
                if not can_manage_connections(request.user, group):
                    raise Http404
                if data['enabled']:
                    try:
                        target_for_budget(group, data['budget_usd'], lead_budget=lead_budget_for_cycle(group, data['budget_usd']))
                    except ProviderError as exc:
                        form.add_error('budget_usd', 'The current AI configuration cannot fund the schedule. ' +
                            ('Allow enough for one request in each search, including Lead Search when leads are queued.'
                                if exc.code in ('budget_too_low_for_three_searches', 'budget_too_low_for_leads') else exc.code.replace('_', ' ')))
                if not form.errors:
                    values = {'enabled': data['enabled'], 'actor': request.user, 'last_error': ''}
                    if data['enabled']:
                        values.update(interval_days=data['interval_days'], budget_usd=data['budget_usd'], research_brief=data['research_brief'],
                            next_due=data['next_due'] or timezone.now())
                    saved, _ = BookingAISchedule.objects.update_or_create(group=group, defaults=values)
                    if not saved.enabled:
                        cycles = BookingAICycle.objects.filter(schedule=saved, status='running')
                        runs = BookingResearchRun.objects.filter(pk__in=cycles.values('current_run_id'),
                            status__in=['queued', 'running'])
                        BookingJob.objects.filter(pk__in=runs.values('job_id')).update(status='cancelled',
                            lease_until=None, finished_at=timezone.now())
                        runs.update(status='cancelled')
                        cycles.update(status='cancelled')
                    audit(group, request.user, 'booking.ai_schedule.updated', saved.pk)
                    return redirect('booking:jobs')
    active_kinds = set(BookingResearchRun.objects.filter(group=request.active_group, status__in=['queued', 'running'],
        kind__in=AI_SEARCH_JOBS).values_list('kind', flat=True))
    return render(request, 'booking/jobs.html', {'nav_active': 'booking',
        'has_queued_leads': pending_leads(group).exists(),
        'ai_jobs': [(kind, description, kind in active_kinds, RESULT_TYPES.get(kind, ('', ''))[1])
            for kind, description in AI_SEARCH_JOBS.items()],
        'runs': BookingResearchRun.objects.filter(group=request.active_group).order_by('-created_at')[:20],
        'automation_form': form, 'automation': schedule,
        'latest_cycle': BookingAICycle.objects.filter(schedule=schedule).order_by('-pk').first() if schedule else None,
        'max_target_results': MAX_TARGET_RESULTS})


@login_required
@require_http_methods(['GET', 'POST'])
def preview(request, kind):
    manager(request)
    if kind in AI_SEARCH_JOBS:
        scope = {}
        if kind == 'ai_url':
            form = URLSearchForm(request.POST if request.method == 'POST' else None,
                initial={'url': request.GET.get('url', '')[:1000]})
            if not form.is_valid():
                return render(request, 'booking/research_form.html', {'nav_active': 'booking', 'kind': kind, 'form': form})
            scope = {'url': form.cleaned_data['url']}
        elif request.method != 'POST':
            return redirect('booking:jobs')
        elif kind in RESULT_TYPES:
            form = ResultTargetForm(request.POST)
            if not form.is_valid():
                message = f'Enter a result target from 1 to {MAX_TARGET_RESULTS}, or leave it blank.'
                return render(request, 'booking/ai_search_error.html', {'nav_active': 'booking', 'message': message}, status=400)
            scope = {'city_search': request.POST.get('city_search') == 'yes', 'target': form.cleaned_data['target']}
        try:
            run = new_preview(request.active_group, request.user, kind, scope)
        except ProviderError as exc:
            message = {
                'ai_disabled': 'Enable AI for this band in Settings.',
                'lead_queue_empty': 'Add leads in Booking → Leads before starting Lead Search.',
                'model_or_credential_unavailable': 'Validate the band’s OpenAI key and select a model in Settings.',
                'gmail_disconnected': 'Connect Gmail for this band in Settings.',
                'search_center_required': 'Set the booking search center in Preferences.',
                'center_coordinates_required': 'Enter a city and state such as Tacoma, WA, or save the center’s latitude and longitude in Booking Preferences.',
                'no_cities_in_radius': 'No U.S. Census places match the band’s coordinates, radius, and city exclusions.',
                'search_budget_too_low': 'The monthly AI budget is below the estimated maximum for one search request.',
                'source_suppressed': 'That source is on this band’s blacklist.',
                'credential_url_rejected': 'Use a public URL without access tokens or credentials.',
                'https_public_urls_only': 'Use a public HTTPS URL on the standard port.',
                'monthly_budget_paused': 'The band’s monthly AI budget is unavailable or exhausted.',
                'daily_budget_paused': 'The band’s daily AI request limit is unavailable or exhausted.',
            }.get(exc.code, exc.code)
            return render(request, 'booking/ai_search_error.html', {'nav_active': 'booking', 'message': message}, status=400)
        return redirect('booking:research_run', run_id=run.pk)
    if kind not in ('gmail_import', 'web_discovery', 'geocode'):
        raise Http404
    if kind == 'geocode':
        try:
            configured('opencage', request.active_group)
        except ProviderError:
            return render(request, 'booking/research_form.html', {
                'nav_active': 'booking', 'kind': kind, 'geocode_unavailable': True,
            })
    form_class = {'gmail_import': GmailImportForm, 'web_discovery': DiscoveryForm,
        'geocode': GeocodeForm}[kind]
    from .models import BookingSettings
    config = BookingSettings.objects.get(group=request.active_group)
    initial = {'end_date': timezone.now().date()} if kind == 'gmail_import' else {}
    if kind == 'geocode':
        initial['query'] = config.search_center
    form = form_class(request.POST if request.method == 'POST' else None,
        initial=initial, **({'group': request.active_group} if kind == 'geocode' else {}))
    if request.method == 'POST' and form.is_valid():
        try:
            if kind == 'gmail_import':
                scope = form.scope()
            elif kind == 'web_discovery':
                scope = {'url': form.cleaned_data['url'], 'ai_processing': False}
            else:
                venue = form.cleaned_data.get('venue')
                if venue and SuppressionIndex(request.active_group).blocked(venue, sending=True):
                    raise ProviderError('location_suppressed')
                scope = {'query': form.cleaned_data['query'], 'venue_id': venue.pk if venue else None,
                    'venue_label': venue.name if venue else '',
                    'venue_revision': venue.revision if venue else None, 'center_revision': config.updated_at.isoformat(), 'ai_processing': False}
            run = new_preview(request.active_group, request.user, kind, scope)
            return redirect('booking:research_run', run_id=run.pk)
        except ProviderError as exc:
            form.add_error(None, 'Research is unavailable: ' + exc.code)
    return render(request, 'booking/research_form.html', {'nav_active': 'booking', 'form': form, 'kind': kind})


@login_required
@require_GET
def run_detail(request, run_id):
    role = require_booking(request.user, request.active_group)
    run = get_object_or_404(BookingResearchRun, pk=run_id, group=request.active_group)
    result_count, total_cost, average = None, None, None
    result_type = RESULT_TYPES.get(run.kind, ('', ''))[0]
    approved_leads = None
    if run.kind == 'ai_leads' and run.status == 'preview':
        approved_leads = pending_leads(request.active_group).filter(pk__in=run.scope['lead_ids']).order_by('pk')
    if run.kind == 'ai_leads':
        result_type = 'suggestion'
    gmail_limit_recovery = None
    if run.kind == 'ai_gmail' and run.last_error_code == 'ai_output_token_limit':
        current_limit = BookingSettings.objects.values_list('max_output_tokens', flat=True).get(group=request.active_group)
        gmail_limit_recovery = {
            'current_limit': current_limit,
            'can_retry_with_higher_limit': current_limit > run.scope['max_output_tokens'],
            'can_edit_settings': can_manage_connections(request.user, request.active_group),
        }
    failed_output_tokens = None
    failed_cost_usage = None
    if run.job_id and run.last_error_code == 'ai_incomplete_or_over_limit':
        failed_output_tokens = BookingAIUsage.objects.filter(group=request.active_group, job_id=run.job_id,
            result=run.last_error_code).order_by('-attempt').values_list('output_tokens', flat=True).first()
    if run.job_id and run.last_error_code == 'ai_cost_exceeded':
        failed_cost_usage = BookingAIUsage.objects.filter(group=request.active_group, job_id=run.job_id,
            result=run.last_error_code).select_related('reservation').order_by('-attempt').first()
    if result_type and run.job_id:
        result_count = run.bookingcandidate_set.count()
        total_cost = BookingAIUsage.objects.filter(group=request.active_group, job_id=run.job_id).aggregate(
            total=Sum('estimated_usd'))['total']
        if result_count and total_cost is not None:
            average = average_cost(total_cost, result_count)
    evidence = None
    if run.kind == 'ai_draft' and run.status == 'preview':
        from .services.draft_ai import draft_scope
        from types import SimpleNamespace
        try:
            _, value = draft_scope(request.active_group, run.scope['draft_id'])
            evidence = SimpleNamespace(excerpt=json.dumps(value))
        except (ProviderError, ValidationError):
            pass
    if run.kind == 'ai_extract' and run.status == 'preview':
        from .services.extraction import candidate_for_ai
        try:
            evidence = candidate_for_ai(request.active_group, run.scope['candidate_id'])
        except ProviderError:
            pass
    return render(request, 'booking/research_run.html', {'nav_active': 'booking', 'run': run,
        'result_count': result_count, 'total_cost': total_cost, 'cost_per_result': average, 'result_type': result_type,
        'gmail_limit_recovery': gmail_limit_recovery,
        'approved_leads': approved_leads,
        'failed_output_tokens': failed_output_tokens,
        'failed_cost_usage': failed_cost_usage,
        'is_manager': role == BookingMembershipRole.Role.MANAGER,
        'can_confirm': role == BookingMembershipRole.Role.MANAGER and run.actor_id == request.user.pk and run.status == 'preview',
        'ai_evidence': evidence, 'ai_search': run.kind in AI_RESEARCH_KINDS,
        'automated': bool(run.scope.get('automation_cycle'))})


@login_required
@require_POST
def confirm(request, run_id):
    manager(request)
    run = get_object_or_404(BookingResearchRun, pk=run_id, group=request.active_group, actor=request.user)
    consent = 'analyze_evidence' if run.kind in ('ai_extract', 'ai_draft', *AI_RESEARCH_KINDS) else 'scoped_read'
    if request.POST.get('consent') != consent:
        return HttpResponseBadRequest('Confirm this exact read scope and retention policy.')
    try:
        confirm_preview(request.active_group, request.user, run_id)
    except ProviderError as exc:
        if exc.code == 'lead_queue_changed':
            return render(request, 'booking/ai_search_error.html', {'nav_active': 'booking',
                'message': 'A lead in this preview has already been researched. Start a fresh preview from Jobs.'}, status=400)
        if run.kind == 'ai_gmail' and exc.code == 'ai_scope_changed':
            return render(request, 'booking/ai_search_error.html', {'nav_active': 'booking',
                'message': 'AI settings changed after this Gmail Search preview was created. Start a fresh preview from Jobs.'}, status=400)
        if run.scope.get('search_calls') and exc.code == 'ai_scope_changed':
            return render(request, 'booking/ai_search_error.html', {'nav_active': 'booking',
                'message': 'The AI search settings or cost estimate changed. Start a fresh preview from Jobs.'}, status=400)
        return HttpResponseBadRequest('Research could not be queued: ' + exc.code)
    return redirect('booking:research_run', run_id=run_id)


@login_required
@require_POST
def cancel(request, run_id):
    manager(request)
    with transaction.atomic():
        lock_band(request.active_group)
        manager(request)
        run = get_object_or_404(BookingResearchRun, pk=run_id, group=request.active_group)
        if run.status in ('preview', 'queued', 'running'):
            run.status = 'cancelled'
            run.save(update_fields=['status'])
            if run.job_id:
                BookingJob.objects.filter(pk=run.job_id, group=request.active_group).update(status='cancelled', lease_until=None)
            audit(request.active_group, request.user, 'booking.research.cancelled', run.pk)
    return redirect('booking:research_run', run_id=run_id)


@login_required
@require_http_methods(['GET', 'POST'])
def review(request, candidate_id):
    role = require_booking(request.user, request.active_group)
    purge_messages(request.active_group, expired_only=True)
    candidate = get_object_or_404(BookingCandidate, pk=candidate_id, group=request.active_group)
    if candidate.status == 'purged':
        raise Http404
    if candidate.run.kind in (*AI_RESEARCH_KINDS, 'lead_import'):
        return review_ai_candidate(request, candidate)
    if candidate.source_type == 'geocode':
        from .models import BookingLocation
        target = BookingLocation.objects.filter(group=request.active_group, pk=candidate.run.scope.get('venue_id')).first()
        return render(request, 'booking/geocode_candidate.html', {'nav_active': 'booking', 'candidate': candidate,
            'target_venue': target,
            'can_apply': role == BookingMembershipRole.Role.MANAGER and candidate.status == 'pending'})
    proposed = candidate.proposed
    initial = {key: proposed[key] for key in ('name', 'city', 'website', 'event_year', 'event_date') if key in proposed}
    initial['event_year'] = initial.get('event_year') or timezone.now().year + 1
    form = OpportunityForm(request.POST if request.method == 'POST' and request.POST.get('action') == 'accept' else None,
        instance=BookingOpportunity(group=request.active_group), group=request.active_group, initial=initial)
    if request.method == 'POST':
        require_booking(request.user, request.active_group, EDIT_ROLES)
        action = request.POST.get('action')
        if action not in ('accept', 'reject'):
            return HttpResponseBadRequest('Choose accept or reject.')
        if action == 'reject' or form.is_valid():
            try:
                with transaction.atomic():
                    lock_band(request.active_group)
                    require_booking(request.user, request.active_group, EDIT_ROLES)
                    candidate.refresh_from_db()
                    if candidate.status != 'pending':
                        return HttpResponseBadRequest('This candidate has already been reviewed or removed.')
                    index = SuppressionIndex(request.active_group)
                    if index.blocks_proposal(proposed, title=candidate.title):
                        return HttpResponseBadRequest('This source or identity is suppressed. A manager must review the blacklist first.')
                    if action == 'accept':
                        if index.blocked(form.instance, sending=True):
                            raise ValidationError('A linked record is suppressed.')
                        record = save_record(form, request.user, request.active_group, source=candidate)
                        candidate.opportunity, candidate.status = record, 'accepted'
                    else:
                        candidate.status = 'rejected'
                    candidate.save(update_fields=['opportunity', 'status'])
                    audit(request.active_group, request.user, 'booking.candidate.' + candidate.status, candidate.pk)
                return redirect('booking:research')
            except (ValidationError, IntegrityError):
                form.add_error(None, 'The proposed record conflicts with an existing or suppressed record. Review its identities and annual edition.')
    return render(request, 'booking/candidate.html', {'nav_active': 'booking', 'candidate': candidate,
        'form': form, 'can_edit': role in EDIT_ROLES and candidate.status == 'pending',
        'is_manager': role == BookingMembershipRole.Role.MANAGER})


def review_ai_candidate(request, candidate):
    error = ''
    if request.method == 'POST':
        quick_review = request.headers.get('Accept') == 'application/json'
        action = request.POST.get('action')
        if action not in ('accept', 'accept_contact', 'reject'):
            return HttpResponseBadRequest('Choose a review action.')
        try:
            with transaction.atomic():
                lock_band(request.active_group)
                require_booking(request.user, request.active_group, EDIT_ROLES)
                candidate.refresh_from_db()
                if candidate.status != 'pending':
                    message = 'This candidate has already been reviewed or removed.'
                    if quick_review:
                        return JsonResponse({'error': message}, status=409)
                    return HttpResponseBadRequest(message)
                if action == 'accept':
                    candidate.opportunity = promote(candidate, request.user,
                        contact_id=request.POST.get('contact_id', ''), contact_name=request.POST.get('contact_name', '').strip(),
                            contact_email=request.POST.get('contact_email', '').strip(), event_date=request.POST.get('event_date', ''))
                elif action == 'accept_contact':
                    promote_contact_only(candidate, request.user)
                candidate.status = 'rejected' if action == 'reject' else 'accepted'
                candidate.save(update_fields=['opportunity', 'status'])
                audit(request.active_group, request.user, 'booking.candidate.' + candidate.status, candidate.pk,
                    new='contact_only' if action == 'accept_contact' else '')
            if quick_review:
                return JsonResponse({'status': candidate.status})
            return redirect('booking:research')
        except ValidationError as exc:
            error = ' '.join(exc.messages)
            candidate.refresh_from_db()
        except IntegrityError:
            error = 'The proposal conflicts with an existing record.'
            candidate.refresh_from_db()
        if quick_review:
            return JsonResponse({'error': error}, status=422)
    return render(request, 'booking/ai_candidate.html', {'nav_active': 'booking', 'candidate': candidate,
        'proposal': candidate.proposed, 'error': error, 'suggested_contacts': suggested_contacts(candidate.proposed),
        'contacts': BookingContact.objects.filter(group=request.active_group, is_archived=False).order_by('name')
            if candidate.proposed.get('kind') == 'opportunity' and candidate.status == 'pending' else ()})


@login_required
@require_POST
def extraction_preview(request, candidate_id):
    manager(request)
    get_object_or_404(BookingCandidate, group=request.active_group, pk=candidate_id, status='pending')
    try:
        run = new_preview(request.active_group, request.user, 'ai_extract', {'candidate_id': candidate_id})
    except ProviderError as exc:
        return HttpResponseBadRequest('AI extraction is unavailable: ' + exc.code)
    return redirect('booking:research_run', run_id=run.pk)


@login_required
@require_POST
def source_preview(request, candidate_id):
    manager(request)
    candidate = get_object_or_404(BookingCandidate, group=request.active_group, pk=candidate_id, source_type__in=['url', 'search'])
    form = DiscoveryForm({'url': candidate.source_ref})
    if not form.is_valid() or SuppressionIndex(request.active_group).blocks_source(url=candidate.source_ref, name=candidate.title):
        return HttpResponseBadRequest('This source is unavailable or suppressed.')
    run = new_preview(request.active_group, request.user, 'web_discovery', {'url': form.cleaned_data['url'], 'ai_processing': False})
    return redirect('booking:research_run', run_id=run.pk)


@login_required
@require_POST
def save_artist_gig(request, candidate_id):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    if request.POST.get('confirm') != 'public_gig_reviewed':
        return HttpResponseBadRequest('Review the public artist, venue, date and source before saving.')
    from .models import BookingArtistReference, BookingArtistGig, BookingLocation, BookingEvidence
    from .services.records import digest
    from datetime import date
    try:
        with transaction.atomic():
            lock_band(request.active_group)
            require_booking(request.user, request.active_group, EDIT_ROLES)
            candidate = get_object_or_404(BookingCandidate, group=request.active_group, pk=candidate_id, status='pending', source_type='url')
            data = candidate.proposed
            if not data.get('artist_name') or not data.get('event_date'):
                return HttpResponseBadRequest('This source has no structured public artist and event date.')
            index = SuppressionIndex(request.active_group)
            if index.blocks_source(url=candidate.source_ref, name=data['artist_name'], city=data.get('city', '')):
                return HttpResponseBadRequest('This artist or source is suppressed.')
            # Ambiguous existing names require explicit manual resolution.
            def entity(model, name):
                rows = model.objects.filter(group=request.active_group, name__iexact=name, city=data.get('city', ''))
                if rows.count() > 1:
                    raise ValidationError('Ambiguous identity')
                record = rows.first() or model.objects.create(group=request.active_group, name=name,
                    city=data.get('city', ''))
                if record.is_archived or index.blocked(record, sending=True):
                    raise ValidationError('Suppressed identity')
                remember_aliases(record)
                return record
            artist = entity(BookingArtistReference, data['artist_name'])
            venue = entity(BookingLocation, data['venue_name']) if data.get('venue_name') else None
            if venue:
                from .services.coordinates import queue_if_available
                queue_if_available(venue, request.user)
            gig, _ = BookingArtistGig.objects.get_or_create(group=request.active_group, artist=artist,
                name=data['name'], event_date=date.fromisoformat(data['event_date']), defaults={
                    'venue': venue, 'city': data.get('city', ''), 'website': candidate.source_ref,
                    'source_excerpt': candidate.excerpt})
            if gig.is_archived or index.blocked(gig, sending=True):
                raise ValidationError('Suppressed gig')
            remember_aliases(gig)
            BookingEvidence.objects.create(group=request.active_group, record_identity=gig.identity,
                field_name='public_artist_gig', source_type='url', source_ref=candidate.source_ref,
                excerpt=candidate.excerpt, content_hash=digest(candidate.excerpt), event_year=gig.event_date.year)
            candidate.status = 'accepted'
            candidate.save(update_fields=['status'])
            audit(request.active_group, request.user, 'booking.artist_gig.reviewed', gig.identity)
    except (ValidationError, IntegrityError, ValueError):
        return HttpResponseBadRequest('This public gig conflicts with an existing or suppressed identity. Review the records first.')
    return redirect('booking:record_detail', kind='artist_gigs', record_id=gig.pk)


@login_required
@require_POST
def apply_location(request, candidate_id):
    manager(request)
    if request.POST.get('confirm') != 'reviewed_location':
        return HttpResponseBadRequest('Review and confirm the selected place before saving its coordinates.')
    from .models import BookingSettings, BookingLocation, BookingEvidence
    from .services.records import digest
    with transaction.atomic():
        lock_band(request.active_group)
        manager(request)
        candidate = get_object_or_404(BookingCandidate, group=request.active_group, pk=candidate_id, source_type='geocode', status='pending')
        proposed, scope = candidate.proposed, candidate.run.scope
        note = 'OpenCage: ' + proposed['name'] + '; precision ' + str(proposed['precision']) + '/10; reviewed ' + timezone.now().date().isoformat()
        if scope.get('venue_id'):
            venue = get_object_or_404(BookingLocation, group=request.active_group, pk=scope['venue_id'], is_archived=False)
            if venue.revision != scope['venue_revision'] or SuppressionIndex(request.active_group).blocked(venue, sending=True):
                return HttpResponseBadRequest('The venue changed or is suppressed. Request a fresh location review.')
            venue.latitude, venue.longitude = proposed['latitude'], proposed['longitude']
            venue.location_evidence, venue.revision = note, venue.revision + 1
            venue.geocoded_address = proposed['name']
            venue.address_original = venue.address_original or venue.address
            venue.full_clean()
            venue.save()
            BookingEvidence.objects.create(group=request.active_group, record_identity=venue.identity,
                field_name='coordinates', source_type='geocode', source_ref=candidate.source_ref,
                excerpt=candidate.excerpt, content_hash=digest(candidate.excerpt))
        else:
            config = BookingSettings.objects.get(group=request.active_group)
            if config.updated_at.isoformat() != scope['center_revision']:
                return HttpResponseBadRequest('Search information changed. Request a fresh location review.')
            config.search_center = proposed['name']
            config.search_latitude, config.search_longitude = proposed['latitude'], proposed['longitude']
            config.save(update_fields=['search_center', 'search_latitude', 'search_longitude', 'updated_at'])
        candidate.status = 'accepted'
        candidate.save(update_fields=['status'])
        audit(request.active_group, request.user, 'booking.location.reviewed', candidate.pk)
    return redirect('booking:research')


@login_required
@require_GET
def email_retention(request):
    manager(request)
    return render(request, 'booking/email_retention.html', {'nav_active': 'booking'})


@login_required
@require_POST
def purge_mail(request):
    manager(request)
    if request.POST.get('confirm') != 'delete_imported_email':
        return HttpResponseBadRequest('Confirm removal of imported email metadata and excerpts.')
    with transaction.atomic():
        lock_band(request.active_group)
        manager(request)
        runs = BookingResearchRun.objects.filter(group=request.active_group, kind__in=['gmail_import', 'ai_gmail'],
            status__in=['preview', 'queued', 'running'])
        BookingJob.objects.filter(pk__in=runs.values('job_id'), group=request.active_group).update(status='cancelled', lease_until=None)
        runs.update(status='cancelled')
        BookingJob.objects.filter(group=request.active_group, kind='gmail_replies',
            status__in=['pending', 'processing']).update(status='cancelled', lease_until=None)
        count = purge_messages(request.active_group)
        audit(request.active_group, request.user, 'booking.gmail.imported_data_removed', new=count)
    return redirect('booking:email_retention')


@login_required
@require_GET
def export_mail(request):
    manager(request)
    purge_messages(request.active_group, expired_only=True)
    rows = list(BookingConversationReference.objects.filter(group=request.active_group, purged=False).values(
        'subject', 'excerpt', 'correspondents', 'sent_at', 'message_id', 'thread_id', 'expires_at'))
    response = HttpResponse(json.dumps(rows, cls=DjangoJSONEncoder, indent=2), content_type='application/json')
    response['Content-Disposition'] = 'attachment; filename="booking-mail-excerpts.json"'
    response['Cache-Control'] = 'no-store'
    return response
