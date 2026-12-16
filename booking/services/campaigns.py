"""Location outreach uses the same immutable approvals and mail queue as opportunities."""
import uuid
from datetime import timedelta

from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from booking.models import (BookingCampaign, BookingContact, BookingContactLocation, BookingDraft,
    BookingSettings, BookingTemplateVersion, BookingJob, BookingGmailDraft, BookingOutreachMessage)
from booking.permissions import require_booking
from player.group_permissions import audit
from . import outreach
from .connections import GMAIL_COMPOSE_SCOPE
from .contact_activity import attach_activity
from .geography import home_distance
from .records import EDIT_ROLES, SuppressionIndex, lock_band

SIGNATURE = 'booking.campaign.review'


def deletion_blockers(group, campaign_id):
    # The same check drives the list, detail view and final deletion under lock.
    return BookingDraft.objects.filter(campaign_id=campaign_id).filter(
        ~Q(group=group)
        | ~Q(status__in=('draft', 'approved', 'cancelled', 'failed', 'gmail_pending',
                         'gmail_saved', 'gmail_failed', 'gmail_uncertain'))
        | (Q(outreach__isnull=False) & ~Q(outreach__group=group, outreach__status__in=('approved', 'cancelled', 'failed'),
            outreach__started_at__isnull=True, outreach__sent_at__isnull=True, outreach__gmail_message_id=''))
        | Q(outreach__job__status='processing')
        | Q(gmail_export__job__status='processing')
        | Q(gmail_export__sent_at__isnull=False)
        | (Q(gmail_export__isnull=False) & ~Q(gmail_export__group=group, gmail_export__sent_message_id=''))
    )


def can_delete(campaign):
    return not deletion_blockers(campaign.group, campaign.pk).exists()


@transaction.atomic
def delete(campaign, actor):
    group = campaign.group
    lock_band(group)
    require_booking(actor, group, EDIT_ROLES)
    drafts = campaign.drafts.filter(group=group)
    # Claim pending jobs before the final check. If the worker won the race,
    # the exception rolls back cancellation of the entire campaign.
    outreach.cancel_queued(group, drafts, 'campaign_deleted')
    if not can_delete(campaign):
        raise ValidationError('Cannot delete a campaign with sent emails, work in progress or unconfirmed sends.')
    BookingOutreachMessage.objects.filter(group=group, draft__campaign=campaign).delete()
    BookingGmailDraft.objects.filter(group=group, draft__campaign=campaign).delete()
    drafts.delete()
    audit(group, actor, 'booking.campaign.deleted', campaign.pk)
    campaign.delete()


def delivery_account(group, delivery):
    account = outreach.connection(group, sending=delivery == 'send')
    if delivery == 'draft' and GMAIL_COMPOSE_SCOPE not in account.granted_scopes:
        raise ValidationError('Ask a site admin to authorize Gmail drafts in Settings.')
    return account


def audience(group, config):
    index = SuppressionIndex(group)
    links = BookingContactLocation.objects.filter(group=group, is_archived=False,
        location__group=group, location__is_archived=False, contact__group=group, contact__is_archived=False
    ).exclude(contact__email='').exclude(contact__contact_preference=BookingContact.Preference.HOLD
    ).select_related('contact', 'location').order_by('location__name', 'location_id')
    rows = []
    for link in links:
        row, contact = link.location, link.contact
        try:
            validate_email(contact.email.strip())
        except ValidationError:
            continue
        if (index.blocked(row, sending=True) or index.blocked(contact, sending=True)
                or index.blocks_source(emails=[contact.email])):
            continue
        row.home_distance = home_distance(config, row)
        limit = config.outreach_radius_miles
        if limit is not None and (row.home_distance is None or row.home_distance > float(limit)):
            continue
        row.booking_contact = contact
        rows.append(row)
    attach_activity(group, rows, 'locations')
    return rows


@transaction.atomic
def create(group, actor, form, filters):
    lock_band(group)
    require_booking(actor, group, EDIT_ROLES)
    data = form.cleaned_data
    delivery_account(group, data['action'])
    existing = BookingCampaign.objects.filter(group=group, created_by=actor, identity=data['operation_key']).first()
    if existing:
        if existing.delivery != data['action'] or existing.is_archived:
            raise ValidationError('This campaign was already prepared. Start a new campaign to change delivery.')
        return existing
    # Reload assignments, contact activity and outreach limits under the band lock.
    current = {row.pk: row for row in audience(group, BookingSettings.objects.get(group=group))}
    campaign = BookingCampaign.objects.create(group=group, created_by=actor, identity=data['operation_key'],
        delivery=data['action'], name=data['name'] or (form.targets[0].name if len(form.targets) == 1 else f'Outreach to {len(form.targets)} locations'))
    common = dict(outreach.band_values(group), year=str(data['year']), available_dates=data['available_dates'],
        prior_contact_context=data['prior_contact_context'])
    versions = {}
    for selected in form.targets:
        row = current.get(selected.pk)
        if (not row or not filters.matches(row) or row.location_type != selected.location_type
                or row.booking_contact.pk != selected.booking_contact.pk
                or row.booking_contact.email != selected.booking_contact.email):
            raise ValidationError('A location or contact changed or no longer matches the filters. Review the recipients.')
        contact = row.booking_contact
        context = dict(common, venue_name=row.name, event_name=row.name,
            contact_name=contact.name, organizer_name=contact.name)
        kind = row.location_type
        template_id = data.get('template_' + kind)
        if kind not in versions:
            if template_id:
                version = BookingTemplateVersion.objects.filter(group=group, template__group=group,
                    template_id=template_id, template__category=kind, template__is_archived=False
                ).order_by('-number').first()
                if not version:
                    raise ValidationError('The selected template is unavailable. Choose another message.')
                versions[kind] = version
            else:
                versions[kind] = BookingTemplateVersion(**form.message.cleaned_data)
        version = versions[kind]
        try:
            subject, body = outreach.render_template(version, context)
            draft = BookingDraft(group=group, campaign=campaign, location=row, contact=contact,
                created_by=actor, to=contact.email.strip().lower(), subject=subject, body=body,
                template_version=version if template_id else None, is_html=version.is_html, context=context)
            outreach.eligible(draft)
            draft.full_clean()
            draft.save()
        except ValidationError as exc:
            raise ValidationError(row.name + ' — ' + ' '.join(exc.messages)) from None
    audit(group, actor, 'booking.campaign.created', campaign.pk, new=len(form.targets))
    return campaign


def review(campaign, actor, selected=None):
    group = campaign.group
    require_booking(actor, group, EDIT_ROLES)
    account = delivery_account(group, campaign.delivery)
    drafts = campaign.drafts.filter(group=group, status='draft', is_archived=False).select_related(
        'location', 'contact', 'campaign').order_by('pk')
    items = []
    for draft in drafts:
        if selected is not None and str(draft.pk) not in selected:
            continue
        outreach.eligible(draft, sending=True)
        data = outreach.snapshot(draft, account.mailbox)
        items.append((draft, data))
    if not items or (selected is not None and len(items) != len(selected)):
        raise ValidationError('Select available drafts and review them again.')
    proof = {'campaign': str(campaign.identity), 'delivery': campaign.delivery, 'actor': actor.pk, 'generation': account.generation,
             'messages': {str(draft.pk): outreach.fingerprint(data) for draft, data in items}}
    return items, proof


@transaction.atomic
def approve(campaign, actor, token):
    group = campaign.group
    lock_band(group)
    try:
        reviewed = signing.loads(token, salt=SIGNATURE, max_age=86400)
    except signing.BadSignature:
        raise ValidationError('This preview is invalid or expired. Review the drafts again.') from None
    items, proof = review(campaign, actor, set(reviewed['messages']))
    if proof != reviewed:
        raise ValidationError('The campaign changed. Review the current messages again.')
    # Any failed approval rolls back every approval and queued job in this batch.
    if campaign.delivery == 'draft':
        now = timezone.now()
        for draft, data in items:
            key = uuid.uuid5(campaign.identity, str(draft.pk))
            job = BookingJob.objects.create(group=group, actor=actor, kind=BookingJob.Kind.GMAIL_DRAFT,
                idempotency_key=key, credential_generation=proof['generation'], run_after=now)
            BookingGmailDraft.objects.create(group=group, draft=draft, job=job, mailbox=data['from'],
                content_hash=proof['messages'][str(draft.pk)], expires_at=now + timedelta(hours=24))
            draft.status = 'gmail_pending'
            draft.save(update_fields=['status', 'updated_at'])
    else:
        approvals = [(draft.pk, draft.revision, proof['messages'][str(draft.pk)],
                      uuid.uuid5(campaign.identity, str(draft.pk))) for draft, _ in items]
        outreach.approve_sends(group, actor, approvals, proof['generation'])
    audit(group, actor, 'booking.campaign.approved', campaign.pk, new=len(items))
