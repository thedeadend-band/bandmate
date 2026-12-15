"""Bounded Gmail metadata refresh for existing booking addresses only."""
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from email.utils import getaddresses
from urllib.parse import quote

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from booking.models import BookingContact, BookingContactActivity, BookingContactSync, BookingGmailConnection
from booking.permissions import can_manage_connections
from calendar_integrations.services.google import ProviderError
from .connections import GMAIL_READ_SCOPE
from .contact_activity import email_key
from .gmail import GmailReadClient
from .records import lock_band, SuppressionIndex

INTERVAL = timedelta(minutes=10)
HEADERS = ('From', 'To', 'Cc', 'Bcc')


class ContactReader(GmailReadClient):
    def __init__(self, sync):
        self.sync = sync
        self.group = sync.connection.group

    def check(self):
        sync = self.sync
        if not sync.approved_by_id or not can_manage_connections(sync.approved_by, self.group):
            raise ProviderError('authorization_changed')
        connection = BookingGmailConnection.objects.filter(pk=sync.connection_id, group=self.group,
            contact_sync=sync, generation=sync.generation, is_connected=True, mailbox=sync.connection.mailbox).first()
        if not connection or not connection.mailbox or GMAIL_READ_SCOPE not in connection.granted_scopes:
            raise ProviderError('gmail_authorization_changed')
        return connection


def addresses(group, mailbox):
    index = SuppressionIndex(group)
    result = {}
    for contact in BookingContact.objects.filter(group=group, is_archived=False).exclude(email='').iterator():
        address = contact.email.strip().lower()
        # Keep Gmail query operators out of address terms. Verify actual headers below.
        if (address != mailbox and re.fullmatch(r'[\w.+%&\x27-]+@[\w.-]+', address)
                and not index.blocked(contact)):
            result[email_key(address)] = address
    return result


def collect(data, targets, latest, unread):
    labels = set(data.get('labelIds', []))
    if labels.intersection({'DRAFT', 'TRASH', 'SPAM'}):
        return
    sent = 'SENT' in labels
    names = ('to', 'cc', 'bcc') if sent else ('from',)
    headers = [item['value'] for item in data['payload'].get('headers', []) if item['name'].lower() in names]
    timestamp = int(data['internalDate'])
    for _, email in getaddresses(headers):
        key = email_key(email)
        if key in targets:
            latest[key] = max(timestamp, latest.get(key, 0))
            if not sent and {'INBOX', 'UNREAD'} <= labels:
                unread.add(key)


def query_for(batch, since):
    terms = [f'{header.lower()}:"{address}"' for address in batch.values() for header in HEADERS]
    query = '-in:drafts {' + ' '.join(terms) + '}'
    # Always revisit unread mail, including old messages marked unread again.
    if since:
        query += ' {after:' + str(int(since.timestamp()) - 60) + ' is:unread}'
    return query


def save_page(client, cp, batch, started, latest, unread, next_page):
    with transaction.atomic():
        lock_band(client.group)
        client.check()
        if next_page:
            cp.update(keys=list(batch), latest=latest, unread=list(unread), page=next_page)
        else:
            for key in batch:
                row, _ = BookingContactActivity.objects.get_or_create(group=client.group, email_key=key)
                if key in latest:
                    when = datetime.fromtimestamp(latest[key] / 1000, dt_timezone.utc)
                    if not row.gmail_at or when > row.gmail_at:
                        row.gmail_at = when
                row.gmail_checked_at = started
                row.unread_inbox = key in unread
                row.save(update_fields=['gmail_checked_at', 'gmail_at', 'unread_inbox'])
            cp = {'started': started.isoformat(), 'history': cp['history']}
        BookingContactSync.objects.filter(pk=client.sync.pk).update(checkpoint=cp, error_code='')
        return cp


def refresh(sync):
    client = ContactReader(sync)
    client.check()
    targets = addresses(client.group, sync.connection.mailbox)
    checked = dict(BookingContactActivity.objects.filter(group=client.group,
        gmail_checked_at__isnull=False).values_list('email_key', 'gmail_checked_at'))
    cp = sync.checkpoint
    started = datetime.fromisoformat(cp['started']) if 'started' in cp else timezone.now()
    history = client.profile()['historyId'] if targets else ''
    pending = [key for key in targets if key not in checked or checked[key] < started]
    if 'started' not in cp:
        # No need to repeat searches in an unchanged mailbox. New addresses still
        # get their full history even if the mailbox history ID has not moved.
        if history and cp.get('history') == history:
            pending = [key for key in pending if key not in checked]
        cp = {'started': started.isoformat(), 'history': history}
    if not set(cp.get('keys', [])) <= set(pending):
        cp = {'started': started.isoformat(), 'history': cp['history']}

    # Limit each worker turn. An incomplete page never clears a previous unread flag.
    remaining = 12
    for _ in range(4):
        if not pending or not remaining:
            break
        keys = cp.get('keys') or pending[:16]
        # Keep the encoded search URL small even with unusually long addresses.
        while len(keys) > 1 and sum(len(targets[key].encode()) for key in keys) > 700:
            keys = keys[:-1]
        batch = {key: targets[key] for key in keys}
        since = min(checked[key] for key in batch) if all(key in checked for key in batch) else None
        params = {'q': query_for(batch, since), 'maxResults': remaining, 'includeSpamTrash': 'false',
                  'fields': 'nextPageToken,messages(id)'}
        if cp.get('page'):
            params['pageToken'] = cp['page']
        page = client.request('messages', **params)
        latest, unread = cp.get('latest', {}), set(cp.get('unread', []))
        for item in page.get('messages', []):
            remaining -= 1
            try:
                data = client.request('messages/' + quote(item['id'], safe=''), format='metadata',
                    metadataHeaders=HEADERS, fields='internalDate,labelIds,payload(headers)')
            except ProviderError as exc:
                if exc.status == 404:
                    continue  # Deleted between list and get.
                raise
            collect(data, batch, latest, unread)
        token = page.get('nextPageToken')
        cp = save_page(client, cp, batch, started, latest, unread, token)
        if not token:
            pending = [key for key in pending if key not in batch]

    if not pending:
        BookingContactSync.objects.filter(pk=sync.pk, generation=sync.generation).update(checkpoint={'history': cp['history']},
            synced_at=timezone.now(), error_code='', next_run_at=timezone.now() + INTERVAL)
    else:
        BookingContactSync.objects.filter(pk=sync.pk, generation=sync.generation).update(next_run_at=timezone.now())


def refresh_due():
    """The singleton Booking worker services one due band after ordinary jobs."""
    sync = BookingContactSync.objects.filter(next_run_at__lte=timezone.now(),
        connection__is_connected=True, connection__generation=F('generation'),
        connection__group__booking_settings__enabled=True).select_related(
            'connection__group', 'approved_by').order_by('next_run_at', 'pk').first()
    if not sync:
        return
    try:
        refresh(sync)
    except Exception as exc:
        # Do not retain provider payloads, email addresses or tokens in errors.
        code = exc.code if isinstance(exc, ProviderError) else 'metadata_sync_failed'
        changes = {'error_code': code, 'next_run_at': timezone.now() + INTERVAL}
        if isinstance(exc, ProviderError) and exc.status == 400:
            changes['checkpoint'] = {}  # Retry without an expired page token.
        BookingContactSync.objects.filter(pk=sync.pk, generation=sync.generation).update(**changes)
