"""One activity timeline per address in a band, independent of record names."""
from django.db.models import F
from booking.models import BookingContactActivity, BookingContactSync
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


def attach_activity(group, rows, kind):
    """Decorate the whole result before sorting, without per-record queries."""
    by_key = {}
    for row in rows:
        row.last_contacted = None
        row.unread_inbox = False
        contact = row if kind == 'contacts' else row.booking_contact if kind == 'locations' else row.contact
        if contact and contact.group_id == group.pk and not contact.is_archived and contact.email:
            by_key.setdefault(email_key(contact.email), []).append(row)
    if not by_key:
        return
    synced = BookingContactSync.objects.filter(connection__group=group, connection__is_connected=True,
        connection__generation=F('generation'), approved_by__is_active=True, approved_by__is_staff=True).exists()
    for activity in BookingContactActivity.objects.filter(group=group, email_key__in=by_key):
        for row in by_key[activity.email_key]:
            row.last_contacted = activity.outreach_at
            if synced:
                row.unread_inbox = activity.unread_inbox
                if activity.gmail_at and (not row.last_contacted or activity.gmail_at > row.last_contacted):
                    row.last_contacted = activity.gmail_at
