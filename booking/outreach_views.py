import uuid
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponseBadRequest, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from player.group_permissions import audit
from .models import (BookingEmailTemplate, BookingTemplateVersion, BookingDraft, BookingOpportunity,
    BookingOutreachMessage, BookingReply, BookingJob, BookingSettings, BookingCampaign)
from .campaign_forms import AudienceFilter, CampaignForm
from .permissions import require_booking
from .outreach_forms import TemplateForm, ComposeForm, DraftForm, PATTERN, PLACEHOLDERS
from .services.directory import attach_contact_channels
from .services.email_html import plain_text
from .services.records import EDIT_ROLES, SuppressionIndex, lock_band
from .services import campaigns, outreach
from .services.connections import GMAIL_COMPOSE_SCOPE, can_send_gmail


AUDIENCE_COLUMNS = (
    ('name', 'Location'), ('type', 'Type'), ('contact', 'Booking contact'),
    ('contact_info', 'Contact Info'), ('distance', 'From home'), ('day', 'Date last contacted'),
)


def campaign_access(group):
    try:
        account = outreach.connection(group, sending=False)
    except ValidationError:
        account = None
    return {'account': account, 'window': outreach.send_window(group) if account else None,
        'can_draft': bool(account and GMAIL_COMPOSE_SCOPE in account.granted_scopes),
        'can_send': can_send_gmail(account) and settings.BOOKING_SEND_ENABLED,
        'sending_enabled': settings.BOOKING_SEND_ENABLED}


@login_required
@require_GET
def templates(request):
    role = require_booking(request.user, request.active_group)
    history = BookingCampaign.objects.filter(group=request.active_group, is_archived=False).annotate(
        can_delete=~Exists(campaigns.deletion_blockers(request.active_group, OuterRef('pk'))),
        total=Count('drafts'), saved=Count('drafts', filter=Q(drafts__status='gmail_saved')),
        sent=Count('drafts', filter=Q(drafts__status='sent'))).order_by('-created_at')
    return render(request, 'booking/templates.html', {'nav_active': 'booking', 'is_manager': role in outreach.MANAGERS,
        'campaigns': history, **campaign_access(request.active_group),
        'epk_url': BookingSettings.objects.get(group=request.active_group).epk_url,
        'rows': BookingEmailTemplate.objects.filter(group=request.active_group).order_by('name')})


@login_required
@require_http_methods(['GET', 'POST'])
def campaign_new(request):
    group = request.active_group
    require_booking(request.user, group, EDIT_ROLES)
    access = campaign_access(group)
    if not (access['can_draft'] or access['can_send']):
        return redirect(reverse('booking:drafts') + '#campaigns')
    config = BookingSettings.objects.get(group=group)
    locations = campaigns.audience(group, config)
    applying = request.method == 'POST' and request.POST.get('action') == 'filter'
    posting = request.method == 'POST' and not applying
    filters = AudienceFilter(request.POST if request.method == 'POST' else request.GET)
    form = CampaignForm(request.POST if posting else None, group=group, locations=locations)
    if posting and filters.is_valid() and form.is_valid():
        try:
            if form.cleaned_data['action'] == 'send' and not access['can_send']:
                raise ValidationError('Gmail sending is unavailable. Check your Gmail settings.')
            campaign = campaigns.create(group, request.user, form, filters)
            destination = reverse('booking:campaign', args=[campaign.pk])
            return redirect(destination + '?review=all')
        except ValidationError as exc:
            form.add_error(None, exc)
        except IntegrityError:
            form.add_error(None, 'This campaign could not be created. Check the saved campaigns before retrying.')
    if not posting and filters.is_valid():
        locations = [row for row in locations if filters.matches(row)]
    attach_contact_channels(group, locations)
    return render(request, 'booking/campaign_new.html', {'nav_active': 'booking', **access,
        'audience_columns': AUDIENCE_COLUMNS,
        'form': form, 'filters': filters, 'locations': locations, 'config': config,
        'placeholders': sorted(PLACEHOLDERS)})


@login_required
@require_http_methods(['GET', 'POST'])
def campaign(request, campaign_id):
    group = request.active_group
    require_booking(request.user, group, EDIT_ROLES)
    row = get_object_or_404(BookingCampaign, pk=campaign_id, group=group, is_archived=False)
    context = {'nav_active': 'booking', 'campaign': row, **campaign_access(group)}
    context['available'] = context['can_draft' if row.delivery == 'draft' else 'can_send']
    action = request.POST.get('action') if request.method == 'POST' else ''
    try:
        if action == 'delete':
            if request.POST.get('confirm') != 'delete_draft_campaign':
                raise ValidationError('Confirm deletion of this campaign first.')
            campaigns.delete(row, request.user)
            return redirect(reverse('booking:drafts') + '#campaigns')
        if action == 'approve':
            if request.POST.get('confirm') != row.delivery + '_exact_campaign':
                raise ValidationError('Review and confirm the selected messages first.')
            campaigns.approve(row, request.user, request.POST.get('token', ''))
            return redirect('booking:campaign', campaign_id=row.pk)
        if action == 'review' or (request.method == 'GET' and request.GET.get('review') == 'all'):
            selected = set(request.POST.getlist('drafts')) if action else None
            items, proof = campaigns.review(row, request.user, selected)
            return render(request, 'booking/campaign_review.html', {**context, 'items': items,
                'token': signing.dumps(proof, salt=campaigns.SIGNATURE)})
    except ValidationError as exc:
        context['error'] = ' '.join(exc.messages)
    except IntegrityError:
        context['error'] = 'An approval changed. Check the current delivery status before trying again.'
    context['can_delete'] = campaigns.can_delete(row)
    context['drafts'] = row.drafts.filter(group=group).select_related('location', 'outreach__job', 'gmail_export').order_by('pk')
    restrictions = SuppressionIndex(group)
    for item in context['drafts']:
        item.location_blocked = restrictions.blocked(item.location, sending=True)
    return render(request, 'booking/campaign.html', context)


@login_required
@require_GET
def template_preview(request, template_id):
    group = request.active_group
    require_booking(request.user, group)
    template = get_object_or_404(BookingEmailTemplate, pk=template_id, group=group)
    version = template.versions.filter(group=group).order_by('-number').first()
    if not version:
        raise Http404
    values = outreach.band_values(group)
    used = set(PATTERN.findall(version.subject)) | set(PATTERN.findall(version.body))
    missing = {key for key in used if key in values and not values[key]}
    values.update(venue_name='Harbor Park Pavilion', event_name='Summer Nights at the Pavilion',
        contact_name='Jamie Rivera', organizer_name='Harbor Parks and Recreation',
        year=str(timezone.localdate().year + 1), available_dates='July 10 and August 14',
        prior_contact_context='We enjoyed meeting you at the summer concert series last year.')
    if 'band_website' in missing:
        values['band_website'] = '[Band website not set]'
    if 'epk_url' in missing:
        values['epk_url'] = '[EPK link not set]'
    preview = {'nav_active': 'booking', 'template': template, 'version': version, 'missing': missing}
    try:
        subject, body = outreach.render_template(version, values)
        preview.update(subject=subject, body=body, fallback=plain_text(body) if version.is_html else '')
    except ValidationError as exc:
        preview['error'] = ' '.join(exc.messages)
    return render(request, 'booking/template_preview.html', preview)


@login_required
@require_http_methods(['GET', 'POST'])
def template_edit(request, template_id=None):
    require_booking(request.user, request.active_group, outreach.MANAGERS)
    row = get_object_or_404(BookingEmailTemplate, pk=template_id, group=request.active_group) if template_id else None
    version = row.versions.order_by('-number').first() if row else None
    initial = {'name': row.name, 'category': row.category, 'revision': row.revision,
        'subject': version.subject, 'body': version.body, 'is_html': version.is_html} if version else {}
    form = TemplateForm(request.POST if request.method == 'POST' else None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        try:
            outreach.save_template(request.active_group, request.user, form.cleaned_data, row)
            return redirect('booking:drafts')
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(request, 'booking/outreach_form.html', {'nav_active': 'booking', 'form': form,
        'title': 'Edit template' if row else 'New template', 'button': 'Save new version',
        'placeholders': sorted(PLACEHOLDERS), 'versions': row.versions.order_by('-number') if row else []})


@login_required
@require_http_methods(['GET', 'POST'])
def compose(request, opportunity_id):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    opportunity = get_object_or_404(BookingOpportunity, group=request.active_group, pk=opportunity_id, is_archived=False)
    parent_id = request.POST.get('reply_to') if request.method == 'POST' else request.GET.get('reply_to')
    parent = get_object_or_404(BookingOutreachMessage, group=request.active_group, pk=parent_id,
        draft__opportunity=opportunity, status='sent') if parent_id else None
    location = opportunity.venue
    form = ComposeForm(request.POST if request.method == 'POST' else None, group=request.active_group,
        location_type=location.location_type if location else None,
        initial={'contact': parent.draft.contact_id if parent else opportunity.contact_id,
                 'epk_url': BookingSettings.objects.get(group=request.active_group).epk_url})
    if request.method == 'POST' and form.is_valid():
        try:
            row = outreach.compose(request.active_group, request.user, opportunity, form.cleaned_data, parent)
            return redirect('booking:draft', draft_id=row.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(request, 'booking/outreach_form.html', {'nav_active': 'booking', 'form': form,
        'title': 'Draft for ' + opportunity.name, 'button': 'Create editable draft', 'reply_to': parent})


@login_required
@require_http_methods(['GET', 'POST'])
def draft(request, draft_id):
    role = require_booking(request.user, request.active_group)
    row = get_object_or_404(BookingDraft, group=request.active_group, pk=draft_id)
    can_edit = role in EDIT_ROLES and row.status == 'draft'
    form = DraftForm(request.POST if request.method == 'POST' else None, instance=row,
        initial={'revision': row.revision, 'cc': ', '.join(row.cc), 'bcc': ', '.join(row.bcc)})
    if request.method == 'POST':
        require_booking(request.user, request.active_group, EDIT_ROLES)
        if not can_edit:
            return HttpResponseBadRequest('Approved messages are locked. Inspect their delivery status.')
        if form.is_valid():
            try:
                with transaction.atomic():
                    lock_band(request.active_group)
                    require_booking(request.user, request.active_group, EDIT_ROLES)
                    current = BookingDraft.objects.get(group=request.active_group, pk=row.pk)
                    if current.status != 'draft' or current.revision != form.cleaned_data['revision']:
                        raise ValidationError('Draft changed; reload before saving.')
                    outreach.eligible(row)
                    row.revision = current.revision + 1
                    row.ai_suggestion = {}
                    form.save()
                    audit(request.active_group, request.user, 'booking.draft.saved', row.pk)
                return redirect('booking:draft', draft_id=row.pk)
            except ValidationError as exc:
                form.add_error(None, exc)
    message = BookingOutreachMessage.objects.filter(group=request.active_group, draft=row).first()
    return render(request, 'booking/draft.html', {'nav_active': 'booking', 'draft': row, 'form': form,
        'can_edit': can_edit, 'is_manager': role in outreach.MANAGERS, 'message': message})


@login_required
@require_http_methods(['GET', 'POST'])
def send(request, draft_id):
    require_booking(request.user, request.active_group, outreach.MANAGERS)
    row = get_object_or_404(BookingDraft, group=request.active_group, pk=draft_id)
    if row.campaign_id and row.campaign.delivery != 'send':
        raise Http404
    existing = BookingOutreachMessage.objects.filter(group=request.active_group, draft=row).first()
    if existing:
        return redirect('booking:message', message_id=existing.pk)
    error, data, generation, approval_hash = '', None, None, ''
    try:
        outreach.eligible(row, sending=True)
        account = outreach.connection(request.active_group)
        data = outreach.snapshot(row, account.mailbox)
        generation, approval_hash = account.generation, outreach.fingerprint(data)
        if request.method == 'POST':
            if request.POST.get('confirm') != 'send_exact_message':
                raise ValidationError('Confirm the complete message and recipients before sending.')
            message = outreach.approve_send(request.active_group, request.user, row.pk,
                int(request.POST.get('revision', '')), request.POST.get('approval_hash', ''),
                uuid.UUID(request.POST.get('operation_key', '')), int(request.POST.get('generation', '')))
            return redirect('booking:message', message_id=message.pk)
    except (ValidationError, ValueError, IntegrityError) as exc:
        error = ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'The approval is invalid or already used. Reload the draft.'
    previous = BookingOutreachMessage.objects.filter(group=request.active_group)
    previous = (previous.filter(draft__location_id=row.location_id) if row.campaign_id
                else previous.filter(draft__opportunity_id=row.opportunity_id))
    return render(request, 'booking/send_preview.html', {'nav_active': 'booking', 'draft': row, 'data': data,
        'error': error, 'approval_hash': approval_hash, 'generation': generation, 'operation_key': uuid.uuid4(),
        'previous': previous.order_by('-created_at')[:20]}, status=400 if error and request.method == 'POST' else 200)


@login_required
@require_GET
def message(request, message_id):
    role = require_booking(request.user, request.active_group)
    row = get_object_or_404(BookingOutreachMessage, group=request.active_group, pk=message_id)
    from .services.imports import purge_messages
    purge_messages(request.active_group, expired_only=True)
    return render(request, 'booking/message.html', {'nav_active': 'booking', 'message': row,
        'is_manager': role in outreach.MANAGERS, 'can_edit': role in EDIT_ROLES,
        'replies': BookingReply.objects.filter(group=request.active_group, message__gmail_thread_id=row.gmail_thread_id,
            message__mailbox=row.mailbox, reference__purged=False, reference__expires_at__gt=timezone.now()).select_related('reference'),
        'checks': BookingJob.objects.filter(bookingmailread__message=row, group=request.active_group).order_by('-created_at')[:10]})


@login_required
@require_POST
def mail_read(request, message_id, kind):
    require_booking(request.user, request.active_group, outreach.MANAGERS)
    row = get_object_or_404(BookingOutreachMessage, group=request.active_group, pk=message_id)
    if kind not in ('gmail_reconcile', 'gmail_replies'):
        raise Http404
    if request.POST.get('confirm') != kind:
        return HttpResponseBadRequest('Approve this exact conversation read first.')
    try:
        outreach.queue_read(request.active_group, request.user, row, kind, int(request.POST.get('retention_days', '30')))
    except (ValidationError, ValueError) as exc:
        return HttpResponseBadRequest(' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Invalid retention period.')
    return redirect('booking:message', message_id=row.pk)


@login_required
@require_POST
def cancel_send(request, message_id):
    require_booking(request.user, request.active_group, outreach.MANAGERS)
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, outreach.MANAGERS)
        row = get_object_or_404(BookingOutreachMessage, group=request.active_group, pk=message_id)
        if row.status != 'approved':
            return HttpResponseBadRequest('A started send cannot be cancelled. Inspect delivery or reconcile it.')
        BookingOutreachMessage.objects.filter(pk=row.pk).update(status='cancelled')
        BookingDraft.objects.filter(pk=row.draft_id).update(status='cancelled')
        BookingJob.objects.filter(pk=row.job_id).update(status='cancelled', lease_until=None)
        audit(request.active_group, request.user, 'booking.email.cancelled', row.pk)
    return redirect('booking:message', message_id=row.pk)


@login_required
@require_POST
def ai_preview(request, draft_id):
    require_booking(request.user, request.active_group, outreach.MANAGERS)
    row = get_object_or_404(BookingDraft, group=request.active_group, pk=draft_id, status='draft')
    from .services.research_jobs import new_preview
    from calendar_integrations.services.google import ProviderError
    try:
        run = new_preview(request.active_group, request.user, 'ai_draft', {'draft_id': row.pk})
    except (ProviderError, ValidationError):
        return HttpResponseBadRequest('AI drafting is unavailable. Check the draft, suppression, key, pricing and budget settings.')
    return redirect('booking:research_run', run_id=run.pk)


@login_required
@require_POST
def adopt_ai(request, draft_id):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    if request.POST.get('confirm') != 'reviewed_draft_suggestion':
        return HttpResponseBadRequest('Review and confirm the suggested draft first.')
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, EDIT_ROLES)
        row = get_object_or_404(BookingDraft, group=request.active_group, pk=draft_id, status='draft')
        suggestion = row.ai_suggestion
        if not suggestion or str(suggestion['run_id']) != request.POST.get('run_id') or row.revision != suggestion['scope']['revision']:
            return HttpResponseBadRequest('The draft or suggestion changed; review it again.')
        outreach.eligible(row)
        row.body, row.ai_suggestion = suggestion['body'], {}
        row.revision += 1
        row.save(update_fields=['body', 'ai_suggestion', 'revision', 'updated_at'])
        audit(request.active_group, request.user, 'booking.draft.ai_adopted', row.pk, new=suggestion['run_id'])
    return redirect('booking:draft', draft_id=row.pk)
