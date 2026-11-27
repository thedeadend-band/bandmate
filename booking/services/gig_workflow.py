"""Lifecycle for scheduled gigs and their calendar events."""
import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone

from calendar_integrations.models import BandmateLocalCalendar, ConnectedCalendar, GoogleEvent, LocalEvent
from calendar_integrations.permissions import source_write_allowed
from calendar_integrations.services.mutations import submit
from player.group_permissions import audit
from .records import SuppressionIndex
from ..models import BookingCalendarPublication, BookingGig, Engagement


def writable_calendars(actor, group):
    local = BandmateLocalCalendar.objects.filter(group=group, is_enabled=True)
    google = ConnectedCalendar.objects.filter(account__group=group, account__is_connected=True, is_enabled=True)
    return {
        f'{kind}:{calendar.pk}': calendar
        for kind, calendars in (('local', local), ('google', google))
        for calendar in calendars
        if source_write_allowed(actor, group, calendar)
    }


def linked_gig(group, kind, event):
    return BookingGig.objects.filter(group=group, publications__group=group,
        publications__linked=True,
        publications__event_id=str(event.pk) if kind == 'local' else event.external_id,
        **{f'publications__{kind}_calendar_id': event.calendar_id}).first()


def promote(opportunity, actor):
    """Caller holds the band write lock."""
    existing = BookingGig.objects.filter(group=opportunity.group, opportunity=opportunity).first()
    if existing:
        return existing
    if opportunity.is_archived or SuppressionIndex(opportunity.group).blocked(opportunity):
        raise ValidationError('This opportunity cannot be confirmed.')
    field_names = [field.attname for field in Engagement._meta.fields
                   if field.name not in ('identity', 'revision', 'created_at', 'updated_at')]
    gig = BookingGig(opportunity=opportunity, **{name: getattr(opportunity, name) for name in field_names})
    gig.full_clean()
    gig.save()
    BookingCalendarPublication.objects.filter(group=opportunity.group, opportunity=opportunity).update(gig=gig)
    audit(gig.group, actor, 'booking.gig.confirmed', gig.identity)
    return gig


def event_payload(gig, calendar, event=None):
    if not gig.event_date:
        raise ValidationError('Set the gig date before adding it to the calendar.')
    zone_name = event.timezone if event else calendar.timezone
    zone = ZoneInfo(zone_name)
    if event:
        start, end = event.starts_at.astimezone(zone), event.ends_at.astimezone(zone)
        days = gig.event_date - start.date()
        start, end = start + days, end + days
    else:
        start = datetime.combine(gig.event_date, time.min, zone)
        end = datetime.combine(gig.event_date + timedelta(days=1), time.min, zone)
    location = ''
    if gig.venue_id:
        venue = gig.venue
        location = ', '.join(dict.fromkeys(part for part in (venue.name, venue.address, venue.city, venue.state) if part))
    return {
        'title': ('CANCELLED · ' if gig.cancelled_at else '') + f'{gig.group.name} — {gig.name}',
        'location': location[:500], 'description': event.description if event else '',
        'starts_at': start.isoformat(), 'ends_at': end.isoformat(),
        'timezone': zone_name, 'is_all_day': event.is_all_day if event else True,
    }


def add_to_calendar(gig, actor, target, calendar, key=None):
    if gig.publications.filter(linked=True).exists():
        raise ValidationError('This gig is already linked to a calendar.')
    operation = submit(actor, gig.group, calendar, 'create', key or uuid.uuid4(), event_payload(gig, calendar))
    BookingCalendarPublication.objects.create(gig=gig, opportunity=gig.opportunity, group=gig.group, target=target,
        operation=operation, event_id=operation.event_id,
        local_calendar=calendar if isinstance(calendar, BandmateLocalCalendar) else None,
        google_calendar=calendar if isinstance(calendar, ConnectedCalendar) else None)


def update_calendars(gig, actor):
    for publication in gig.publications.filter(linked=True).select_related('local_calendar', 'google_calendar', 'operation'):
        operation = publication.operation
        if operation.status in ('pending', 'processing', 'ambiguous'):
            raise ValidationError('Wait for the calendar change to finish or resolve its status before changing this gig.')
        if publication.local_calendar_id:
            calendar = publication.local_calendar
            event = LocalEvent.objects.filter(calendar=calendar, pk=publication.event_id, is_deleted=False).first()
            version = event.version if event else ''
        else:
            calendar = publication.google_calendar
            event = GoogleEvent.objects.filter(calendar=calendar, external_id=publication.event_id, is_deleted=False).first()
            version = event.etag if event else ''
        if not event:
            if gig.cancelled_at and (operation.action == 'delete' or operation.status != 'succeeded'):
                continue
            raise ValidationError('The linked calendar event is unavailable. Check the calendar sync status.')
        if not source_write_allowed(actor, gig.group, calendar):
            raise ValidationError('Editing access to the linked calendar is required to update this event.')
        publication.operation = submit(actor, gig.group, calendar, 'update', uuid.uuid4(),
            event_payload(gig, calendar, event), event, version)
        publication.revision += 1
        publication.save(update_fields=['operation', 'revision'])


def record_cancellation(gig):
    gig.cancelled_at = timezone.now()
    gig.revision += 1
    gig.save(update_fields=['cancelled_at', 'revision', 'updated_at'])
