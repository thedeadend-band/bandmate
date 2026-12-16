"""Combine address-based mail activity and dated outreach logged on booking records."""
from collections import defaultdict
from datetime import datetime, time
from zoneinfo import ZoneInfo
from django.db.models import F, Q
from booking.models import BookingContactActivity, BookingContactSync, BookingManualOutreach
from .records import digest


def email_key(email):
    return digest(email.strip().lower())


def record_outreach(group, snapshot, sent_at):
    # Called under the send confirmation's band lock, including reconciliation.
    for address in [snapshot['to'], *snapshot['cc'], *snapshot['bcc']]:
        activity, _ = BookingContactActivity.objects.get_or_create(group=group, email_key=email_key(address))
        if not activity.outreach_at or sent_at > activity.outreach_at:
            activity.outreach_at = sent_at
            activity.save(update_fields=['outreach_at'])


def clear_contact_sync(group):
    BookingContactSync.objects.filter(connection__group=group).delete()
    activity = BookingContactActivity.objects.filter(group=group)
    activity.filter(outreach_at__isnull=True).delete()
    activity.update(gmail_at=None, gmail_checked_at=None, unread_inbox=False)


def manual_history(group, rows, kind):
    entries = BookingManualOutreach.objects.filter(group=group, is_archived=False)
    ids = [row.pk for row in rows]
    if kind == 'locations':
        return entries.filter(location_id__in=ids)
    if kind == 'contacts':
        return entries.filter(contact_id__in=ids)
    # A general location inquiry applies to its opportunities. Outreach for a
    # specific opportunity shouldn't be attributed to other dates at that venue.
    venues = {row.venue_id for row in rows if row.venue_id}
    return entries.filter(Q(opportunity_id__in=ids) | Q(opportunity=None, location_id__in=venues))


def attach_activity(group, rows, kind, *, include_history=False):
    """Decorate the whole result before sorting, without per-record queries."""
    by_key = {}
    for row in rows:
        row.last_contacted = None
        row.last_manual = None
        row.unread_inbox = False
        if include_history:
            row.manual_entries = []
        contact = row if kind == 'contacts' else row.booking_contact if kind == 'locations' else row.contact
        if contact and contact.group_id == group.pk and not contact.is_archived and contact.email:
            by_key.setdefault(email_key(contact.email), []).append(row)
    synced = by_key and BookingContactSync.objects.filter(connection__group=group, connection__is_connected=True,
        connection__generation=F('generation'), approved_by__is_active=True, approved_by__is_staff=True).exists()
    for activity in BookingContactActivity.objects.filter(group=group, email_key__in=by_key):
        for row in by_key[activity.email_key]:
            row.last_contacted = activity.outreach_at
            if synced:
                row.unread_inbox = activity.unread_inbox
                if activity.gmail_at and (not row.last_contacted or activity.gmail_at > row.last_contacted):
                    row.last_contacted = activity.gmail_at

    by_id = {row.pk: row for row in rows}
    by_venue = defaultdict(list)
    if kind == 'opportunities':
        for row in rows:
            by_venue[row.venue_id].append(row)
    field = {'locations': 'location_id', 'contacts': 'contact_id', 'opportunities': 'opportunity_id'}[kind]
    entries = manual_history(group, rows, kind)
    if include_history and kind == 'locations':
        entries = entries.select_related('opportunity')
    if not include_history:
        entries = entries.only(field, 'location_id', 'contacted_on', 'zone', 'channel')
    for entry in entries.iterator():
        target = getattr(entry, field)
        targets = [by_id[target]] if target else by_venue[entry.location_id]
        for row in targets:
            if include_history:
                row.manual_entries.append(entry)
            if row.last_manual:
                continue
            # Use local midnight only for ordering. Display the entered calendar
            # date unchanged, and retain precise email times on the same day.
            start = datetime.combine(entry.contacted_on, time.min, ZoneInfo(entry.zone))
            if not row.last_contacted or start > row.last_contacted:
                row.last_manual = entry
                row.last_contacted = start
