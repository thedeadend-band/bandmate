"""Remove active Booking records while retaining historical references."""
from django.db.models import Count, F, Q
from django.utils import timezone

from booking.models import (BookingArtistGig, BookingContactLocation, BookingDraft,
    BookingGig, BookingOpportunity)
from player.group_permissions import audit
from .outreach import cancel_queued
from .records import remember_aliases


LABELS = {'locations': 'location', 'contacts': 'contact', 'opportunities': 'opportunity'}


def deletion_impacts(group, kind, ids):
    """Use the same dependency checks for single deletions and directory selections."""
    field = LABELS[kind]
    key = 'venue_id' if kind == 'locations' else field + '_id'
    relation = {key + '__in': ids}
    impacts = {pk: {'opportunities': [], 'gigs': [], 'locations': [], 'in_progress': False, 'unsent': 0}
               for pk in ids}
    if kind != 'opportunities':
        opportunities = BookingOpportunity.objects.filter(group=group, is_archived=False, **relation)
        for row in opportunities.select_related('venue').order_by('name'):
            impacts[getattr(row, key)]['opportunities'].append(row)
    for gig in BookingGig.objects.filter(group=group, cancelled_at__isnull=True, **relation).order_by('event_date'):
        impacts[getattr(gig, key)]['gigs'].append(gig)
    if kind == 'contacts':
        links = BookingContactLocation.objects.filter(group=group, contact_id__in=ids,
            location__group=group, location__is_archived=False).select_related('location')
        for link in links.order_by('location__name', 'location_id'):
            impacts[link.contact_id]['locations'].append(link.location)
    drafts = BookingDraft.objects.filter(group=group, **{field + '__in': ids})
    processing = drafts.filter(Q(outreach__job__status='processing') | Q(gmail_export__job__status='processing')
        | Q(outreach__status='sending') | Q(status='gmail_creating'))
    for pk in processing.values_list(field, flat=True):
        impacts[pk]['in_progress'] = True
    pending = drafts.filter(status__in=['draft', 'approved', 'gmail_pending'])
    for row in pending.values(field).annotate(total=Count('pk')):
        impacts[row[field]]['unsent'] = row['total']
    for impact in impacts.values():
        impact['blocked'] = bool(impact['opportunities'] or impact['gigs'] or impact['in_progress'])
    return impacts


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
