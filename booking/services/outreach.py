"""Human-only approvals, immutable email proof and conservative send recovery."""
import base64
import json
import uuid
from datetime import timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from html import escape
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from player.group_permissions import audit
from calendar_integrations.services.google import ProviderError
from booking.permissions import require_booking
from booking.models import (BookingMembershipRole, BookingEmailTemplate, BookingTemplateVersion, BookingDraft,
    BookingOutreachMessage, BookingJob, BookingGmailConnection, BookingMailRead, BookingOpportunity, BookingSettings,
    BookingContact, BookingContactLocation, BookingGmailDraft)
from booking.outreach_forms import PATTERN, validate_template
from .geography import home_distance, record_distance
from .email_html import clean_body, plain_text
from .records import lock_band, SuppressionIndex, EDIT_ROLES, digest
from .connections import GMAIL_READ_SCOPE, can_send_gmail

MANAGERS = [BookingMembershipRole.Role.MANAGER]


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(',', ':')))


def cancel_queued(group, drafts, reason):
    """Cancel unclaimed deliveries under the band lock. Workers recheck restrictions on claimed jobs."""
    sends = BookingOutreachMessage.objects.filter(group=group, draft__in=drafts, status='approved',
        started_at__isnull=True, sent_at__isnull=True)
    exports = BookingGmailDraft.objects.filter(group=group, draft__in=drafts, draft__status='gmail_pending')
    jobs = BookingJob.objects.filter(group=group, status='pending').filter(
        Q(kind='gmail_send', pk__in=sends.values('job_id')) |
        Q(kind='gmail_draft', pk__in=exports.values('job_id')))
    jobs.update(status='cancelled', error_code=reason, finished_at=timezone.now(), lease_until=None)
    sends.filter(job__status='cancelled').update(status='cancelled', error_code=reason)
    drafts.filter(Q(status='approved', outreach__status='cancelled') |
                  Q(status='gmail_pending', gmail_export__job__status='cancelled')).update(status='cancelled')


class OutreachDistanceError(ValidationError):
    """A recipient or venue is outside the configured radius or unmapped."""


def check_outreach_distance(draft, recipients):
    config = BookingSettings.objects.get(group=draft.group)
    limit = config.outreach_radius_miles
    if limit is None:
        return
    distance = home_distance(config, draft.location if draft.campaign_id else draft.opportunity.venue)
    if distance is None:
        if draft.campaign_id:
            raise OutreachDistanceError('Outreach requires home coordinates and a mapped location.')
        raise OutreachDistanceError('Outreach requires home coordinates and a mapped opportunity location.')
    if distance > float(limit):
        target = 'location' if draft.campaign_id else 'opportunity'
        raise OutreachDistanceError(f'This {target} is {distance:.1f} miles from home, beyond the {limit} mile outreach limit.')
    if draft.campaign_id:
        # The sole recipient is already verified against this exact in-range location.
        return
    # Each address, including copies, must have an active in-range location.
    unverified = {email.casefold() for email in recipients}
    contacts = BookingContact.objects.filter(group=draft.group, is_archived=False, email__in=unverified).prefetch_related('locations')
    for contact in contacts:
        miles = record_distance(config, contact)
        if miles is not None and miles <= float(limit):
            unverified.discard(contact.email.casefold())
    if unverified:
        raise OutreachDistanceError('Every recipient must have a saved booking contact within the outreach limit. '
            'Check ' + ', '.join(sorted(unverified)) + '.')


def eligible(draft, *, sending=False):
    index = SuppressionIndex(draft.group)
    if draft.campaign_id:
        if (draft.campaign.group_id != draft.group_id or draft.campaign.is_archived
                or not BookingContactLocation.objects.filter(group_id=draft.group_id,
                    location_id=draft.location_id, contact_id=draft.contact_id, is_archived=False).exists()
                or draft.contact.contact_preference == BookingContact.Preference.HOLD
                or draft.to.lower() != draft.contact.email.strip().lower() or draft.cc or draft.bcc):
            raise ValidationError('The campaign recipient is unavailable or has changed. Check the location’s booking contact.')
        target = draft.location
    elif draft.opportunity.contact_id != draft.contact_id:
        raise ValidationError('Use the booking contact currently assigned to this opportunity’s location.')
    else:
        target = draft.opportunity
    for row in (target, draft.contact):
        if row.group_id != draft.group_id or row.is_archived or index.blocked(row, sending=True):
            raise ValidationError('This booking record or contact is unavailable or suppressed.')
    recipients = [draft.to, *draft.cc, *draft.bcc]
    if not 1 <= len(recipients) <= 9 or len(set(recipients)) != len(recipients):
        raise ValidationError('Use distinct recipients within the message limit.')
    for email in recipients:
        validate_email(email)
        if '\n' in email or '\r' in email:
            raise ValidationError('Invalid recipient.')
    if sending:
        check_outreach_distance(draft, recipients)
    if index.blocks_source(emails=recipients):
        raise ValidationError('A recipient or related identity is suppressed.')
    if not draft.subject.strip() or '\r' in draft.subject or '\n' in draft.subject or not draft.body.strip():
        raise ValidationError('A single-line subject and message body are required.')
    if len(draft.subject) > 300 or len(draft.body) > 12000:
        raise ValidationError('Message exceeds the permitted size.')
    if draft.is_html and clean_body(draft.body) != draft.body:
        raise ValidationError('Save the formatted draft again before sending.')


@transaction.atomic
def save_template(group, actor, data, template=None):
    lock_band(group)
    require_booking(actor, group, MANAGERS)
    if template:
        template = BookingEmailTemplate.objects.get(group=group, pk=template.pk)
        if template.revision != data['revision']:
            raise ValidationError('Template changed; reload before saving.')
        template.revision += 1
    else:
        template = BookingEmailTemplate(group=group)
    template.name, template.category = data['name'], data['category']
    template.full_clean()
    template.save()
    validate_template(data['subject'])
    is_html = data.get('is_html', False)
    body = clean_body(data['body'], template=True) if is_html else data['body']
    validate_template(body)
    version = BookingTemplateVersion.objects.create(group=group, template=template, number=template.revision,
        subject=data['subject'], body=body, is_html=is_html, created_by=actor)
    audit(group, actor, 'booking.template.version_created', version.pk)
    return template


def band_values(group):
    config = BookingSettings.objects.get(group=group)
    return {'band_name': group.name, 'band_website': config.band_website, 'epk_url': config.epk_url}


def render_template(version, context):
    """Use the same substitution and HTML rules for previews and actual drafts."""
    def render(value, rich=False):
        validate_template(value)
        missing = sorted({name for name in PATTERN.findall(value) if not context.get(name)})
        if missing:
            message = 'Missing template values: ' + ', '.join(missing)
            if 'band_website' in missing:
                message += '. Ask a site admin to set the band website in Settings.'
            raise ValidationError(message)
        if rich:
            def substitute(match):
                text = escape(context[match[1]])
                return text.replace('\r\n', '\n').replace('\n', '<br>')
            return clean_body(PATTERN.sub(substitute, value))
        return PATTERN.sub(lambda match: context[match[1]], value)

    return render(version.subject), render(version.body, version.is_html)


@transaction.atomic
def compose(group, actor, opportunity, data, parent=None):
    lock_band(group)
    require_booking(actor, group, EDIT_ROLES)
    contact = data['contact']
    resource = None
    if data.get('epk_resource'):
        from booking.models import BookingResource
        resource = BookingResource.objects.filter(group=group, pk=data['epk_resource'].pk,
            is_archived=False, approved_for_outreach=True, kind='epk').first()
        if not resource or data.get('epk_url'):
            raise ValidationError('Choose an active, approved EPK resource or enter a separate URL.')
    context = {**band_values(group), 'event_name': opportunity.name, 'year': str(opportunity.event_year),
        'venue_name': opportunity.venue.name if opportunity.venue_id else '',
        'organizer_name': opportunity.contact.name if opportunity.contact_id else '',
        'contact_name': contact.name, 'prior_contact_context': opportunity.history_evidence,
        'available_dates': data.get('available_dates', '')}
    context['epk_url'] = resource.url if resource else data.get('epk_url') or context['epk_url']
    if resource:
        context.update(epk_resource_identity=str(resource.identity), epk_resource_revision=resource.revision)
    version = None
    if data.get('template'):
        location = opportunity.venue
        versions = BookingTemplateVersion.objects.filter(group=group, template=data['template'], template__is_archived=False)
        if location:
            versions = versions.filter(template__category=location.location_type)
        version = versions.order_by('-number').first()
        if not version:
            raise ValidationError('No template version is available.')
        subject, body = render_template(version, context)
    else:
        subject, body = 'Booking inquiry: ' + opportunity.name, 'Hello ' + contact.name + ',\n\n'
    if parent:
        if parent.group_id != group.pk or parent.draft.opportunity_id != opportunity.pk or parent.status != 'sent':
            raise ValidationError('Choose a confirmed sent conversation for this opportunity.')
        subject = parent.snapshot['subject']
    draft = BookingDraft(group=group, opportunity=opportunity, contact=contact, template_version=version,
        created_by=actor, to=contact.email, subject=subject, body=body, is_html=bool(version and version.is_html),
        context=context, reply_to=parent)
    eligible(draft)
    draft.full_clean()
    draft.save()
    audit(group, actor, 'booking.draft.created', draft.pk)
    return draft


def connection(group, *, sending=True):
    if sending and not settings.BOOKING_SEND_ENABLED:
        raise ValidationError('Sending is disabled on this server.')
    row = BookingGmailConnection.objects.filter(group=group, is_connected=True).first()
    if not row or not row.mailbox or GMAIL_READ_SCOPE not in row.granted_scopes or (sending and not can_send_gmail(row)):
        raise ValidationError('Connect this band’s Gmail account with the required read/send permission.')
    return row


def snapshot(draft, mailbox):
    parent = draft.reply_to
    if parent and (parent.group_id != draft.group_id or parent.status != 'sent' or parent.mailbox != mailbox):
        raise ValidationError('The conversation belongs to another mailbox or is not confirmed sent.')
    if parent and draft.subject != parent.snapshot['subject']:
        raise ValidationError('A threaded follow-up must retain the original subject. Start a separate draft for a new subject.')
    data = {'to': draft.to, 'cc': draft.cc, 'bcc': draft.bcc, 'subject': draft.subject, 'body': draft.body,
        'from': mailbox, 'draft_revision': draft.revision, 'opportunity_id': draft.opportunity_id,
        'contact_id': draft.contact_id, 'thread_id': parent.gmail_thread_id if parent else '',
        'in_reply_to': parent.rfc_message_id if parent else ''}
    if draft.campaign_id:
        data.update(campaign_id=draft.campaign_id, location_id=draft.location_id)
    if draft.is_html:
        data['body_html'] = clean_body(draft.body)
        data['body'] = plain_text(data['body_html'])
    return data


def raw_message(data, message_id, *, draft_marker=None):
    message = EmailMessage(policy=SMTP)
    for field, key in [('From', 'from'), ('To', 'to'), ('Subject', 'subject')]:
        message[field] = data[key]
    for name in ('cc', 'bcc'):
        if data[name]:
            message[name] = ', '.join(data[name])
    message['Message-ID'] = message_id
    if draft_marker:
        message['X-BandMate-Draft'] = draft_marker
    message['Date'] = format_datetime(timezone.now())
    if data['in_reply_to']:
        message['In-Reply-To'] = data['in_reply_to']
        message['References'] = data['in_reply_to']
    message.set_content(data['body'])
    if 'body_html' in data:
        message.add_alternative(data['body_html'], subtype='html')
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


def send_window(group, now=None):
    """Count actual sends plus unresolved attempts that could already have reached Gmail."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=1)
    limit = BookingSettings.objects.values_list('gmail_daily_send_limit', flat=True).get(group=group)
    messages = BookingOutreachMessage.objects.filter(group=group)
    times = list(messages.filter(status='sent', sent_at__gt=cutoff).values_list('sent_at', flat=True))
    times.extend(messages.filter(status__in=['sending', 'uncertain'], started_at__gt=cutoff)
                 .values_list('started_at', flat=True))
    times.extend(BookingGmailDraft.objects.filter(group=group, sent_at__gt=cutoff).values_list('sent_at', flat=True))
    # The limit may have been lowered below the number already sent.
    next_slot = sorted(times)[-limit] + timedelta(days=1) if len(times) >= limit else None
    return {'limit': limit, 'used': len(times), 'remaining': max(0, limit - len(times)), 'next_slot': next_slot}


def approve_send(group, actor, draft_id, revision, approval_hash, key, generation):
    return approve_sends(group, actor, [(draft_id, revision, approval_hash, key)], generation)[0]


@transaction.atomic
def approve_sends(group, actor, approvals, generation):
    lock_band(group)
    require_booking(actor, group, MANAGERS)
    # Check addresses once under the band lock, including copies and earlier approvals in this batch.
    cutoff = timezone.now() - timedelta(days=1)
    recent = BookingOutreachMessage.objects.filter(
        Q(created_at__gte=cutoff) | Q(sent_at__gte=cutoff) | Q(status__in=['approved', 'sending']),
        group=group).values_list(
        'snapshot__to', 'snapshot__cc', 'snapshot__bcc')
    used = {address.lower() for to, cc, bcc in recent.iterator() for address in (to, *cc, *bcc)}
    used.update(BookingGmailDraft.objects.filter(group=group, sent_at__gte=cutoff).values_list('draft__to', flat=True))
    return [_approve_send(group, actor, draft_id, revision, approval_hash, key, generation, used)
            for draft_id, revision, approval_hash, key in approvals]


def _approve_send(group, actor, draft_id, revision, approval_hash, key, generation, used):
    draft = BookingDraft.objects.get(group=group, pk=draft_id)
    if draft.campaign_id and draft.campaign.delivery != 'send':
        raise ValidationError('This campaign can only create Gmail drafts.')
    existing = BookingOutreachMessage.objects.filter(group=group, draft=draft).first()
    if existing:
        if existing.actor_id == actor.pk and existing.idempotency_key == key:
            return existing
        raise ValidationError('This draft already has a send approval. Open its delivery status.')
    if draft.status != 'draft' or draft.revision != revision:
        raise ValidationError('The draft changed; preview it again before sending.')
    if not draft.campaign_id and not send_window(group)['remaining']:
        raise ValidationError('This band has reached its daily email limit. Try again when space opens up.')
    eligible(draft, sending=True)
    account = connection(group)
    if account.generation != generation:
        raise ValidationError('Gmail authorization changed; review the sender again.')
    data = snapshot(draft, account.mailbox)
    if fingerprint(data) != approval_hash:
        raise ValidationError('The preview changed; review the complete message again.')
    now = timezone.now()
    recipients = {address.lower() for address in [data['to'], *data['cc'], *data['bcc']]}
    if recipients & used:
        raise ValidationError('A message to one of these recipients was approved in the last 24 hours. Review delivery history first.')
    used.update(recipients)
    job = BookingJob.objects.create(group=group, actor=actor, kind='gmail_send', idempotency_key=key,
        credential_generation=account.generation, run_after=now)
    message_id = '<' + key.hex + '@bandmate.invalid>'
    message = BookingOutreachMessage.objects.create(group=group, draft=draft, actor=actor, job=job,
        idempotency_key=key, snapshot=data, content_hash=fingerprint(data), raw=raw_message(data, message_id),
        rfc_message_id=message_id, mailbox=account.mailbox, credential_generation=account.generation,
        expires_at=now+timedelta(hours=24))
    draft.status = 'approved'
    draft.save(update_fields=['status', 'updated_at'])
    audit(group, actor, 'booking.email.approved', message.pk)
    return message


@transaction.atomic
def queue_read(group, actor, message, kind, retention_days=30):
    lock_band(group)
    require_booking(actor, group, MANAGERS)
    account = connection(group, sending=False)
    if message.group_id != group.pk or account.mailbox != message.mailbox:
        raise ValidationError('Reconnect the original mailbox to inspect this conversation.')
    if kind == 'gmail_reconcile' and message.status not in ('uncertain', 'sending'):
        raise ValidationError('Only uncertain sends need reconciliation.')
    if kind == 'gmail_replies' and (message.status != 'sent' or not message.gmail_thread_id):
        raise ValidationError('Only confirmed sent conversations can be checked for replies.')
    if BookingMailRead.objects.filter(message=message, job__kind=kind, job__status__in=['pending', 'processing']).exists():
        raise ValidationError('A conversation check is already queued.')
    if not 1 <= retention_days <= 365:
        raise ValidationError('Choose 1–365 days of snippet retention.')
    job = BookingJob.objects.create(group=group, actor=actor, kind=kind, idempotency_key=uuid.uuid4(),
        credential_generation=account.generation, run_after=timezone.now())
    BookingMailRead.objects.create(group=group, message=message, job=job, retention_days=retention_days,
        expires_at=timezone.now()+timedelta(hours=24))
    audit(group, actor, 'booking.email.' + kind + '_approved', message.pk)
    return job
