"""Remove active Booking records while retaining historical references."""
from django.db.models import F, Q
from django.utils import timezone

from booking.models import (BookingArtistGig, BookingContactLocation, BookingDraft,
    BookingGig, BookingOpportunity)
from player.group_permissions import audit
from .outreach import cancel_queued
from .records import remember_aliases


LABELS = {'locations': 'location', 'contacts': 'contact', 'opportunities': 'opportunity'}


def deletion_impact(record, kind):
    group = record.group
    field = LABELS[kind]
    relation = {'venue' if kind == 'locations' else field: record}
    opportunities = BookingOpportunity.objects.none()
    if kind != 'opportunities':
        opportunities = BookingOpportunity.objects.filter(group=group, is_archived=False,
            **relation).select_related('venue')
    gigs = BookingGig.objects.filter(group=group, cancelled_at__isnull=True, **relation)
    drafts = BookingDraft.objects.filter(group=group, **{field: record})
    in_progress = drafts.filter(Q(outreach__job__status='processing') | Q(gmail_export__job__status='processing')
        | Q(outreach__status='sending') | Q(status='gmail_creating')).exists()
    return {
        'opportunities': opportunities.order_by('name'),
        'gigs': gigs.order_by('event_date'),
        'in_progress': in_progress,
        'unsent': drafts.filter(status__in=['draft', 'approved', 'gmail_pending']).count(),
        'locations': record.locations.filter(group=group, is_archived=False).order_by('name')
            if kind == 'contacts' else [],
    }


def delete_record(record, kind, actor):
    """Caller has locked the band and checked the revision and dependencies."""
    group = record.group
    # Keep existing opt-outs effective even when an address is added again.
    remember_aliases(record)
    drafts = BookingDraft.objects.filter(group=group, **{LABELS[kind]: record})
    cancel_queued(group, drafts, 'record_deleted')
    drafts.filter(status='draft').update(status='cancelled', updated_at=timezone.now())
    if kind == 'contacts':
        BookingContactLocation.objects.filter(group=group, contact=record).delete()
    elif kind == 'locations':
        BookingContactLocation.objects.filter(group=group, location=record).delete()
        record.peers.clear()
        BookingArtistGig.objects.filter(group=group, venue=record).update(venue=None, revision=F('revision') + 1)

    # Archived rows are excluded from active queries. The deletion timestamp
    # distinguishes deletion from merging and releases the contact email.
    now = timezone.now()
    type(record).objects.filter(group=group, pk=record.pk).update(
        is_archived=True, deleted_at=now, updated_at=now, revision=F('revision') + 1)
    audit(group, actor, 'booking.record.deleted', record.identity, previous=kind)
