"""Stage exported booking leads for human review or public research."""
import csv
import io
import json
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

from booking.models import BookingCandidate, BookingContact, BookingLead, BookingResearchRun
from player.group_permissions import audit
from .ai_research import valid_url
from .ai_review import promote, proposal_is_blocked
from .records import SuppressionIndex, digest, normalized

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000


def lead_text(row):
    if isinstance(row, str):
        return row.strip()
    if not isinstance(row, dict):
        raise ValueError('Each lead must be text or a record with named fields.')
    fields = []
    for key, value in sorted(row.items()):
        if value is None or value == '' or value == [] or value == {}:
            continue
        if isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        fields.append((key.strip(), str(value).strip()))
    if len(fields) == 1 and fields[0][0].casefold() in ('lead', 'text'):
        return fields[0][1]
    return '\n'.join(f'{key}: {value}' for key, value in fields if value)


def read_export(upload):
    if upload.size > MAX_BYTES:
        raise ValidationError('Choose a file up to 2 MB.')
    extension = Path(upload.name).suffix.lower()
    try:
        data = upload.read().decode('utf-8-sig')
        if extension == '.csv':
            reader = csv.DictReader(io.StringIO(data, newline=''), strict=True)
            headers = [name.strip().casefold() for name in reader.fieldnames or []]
            if not headers or '' in headers or len(set(headers)) != len(headers):
                raise ValueError('Use a CSV header with a distinct name for every column.')
            rows = reader
        elif extension == '.json':
            rows = json.loads(data)
            if isinstance(rows, dict):
                rows = rows.get('leads', rows.get('results'))
            if not isinstance(rows, list):
                raise ValueError('Use a JSON array or an object with a leads or results array.')
        else:
            raise ValueError('Choose a CSV or JSON file.')
        leads = []
        for index, row in enumerate(rows, 1):
            if index > MAX_ROWS:
                raise ValueError(f'Import up to {MAX_ROWS} rows at a time.')
            if isinstance(row, dict) and None in row:
                raise ValueError(f'Row {index} has extra columns. Quote CSV values containing commas.')
            text = lead_text(row)
            if not text or '\x00' in text or len(text) > BookingLead._meta.get_field('text').max_length:
                raise ValueError(f'Row {index} must contain 1–4,000 characters of lead text.')
            try:
                text.encode('utf-8')
            except UnicodeEncodeError:
                raise ValueError(f'Row {index} contains invalid Unicode text.') from None
            leads.append(row)
        if not leads:
            raise ValueError('The file contains no leads.')
        return leads
    except UnicodeDecodeError:
        raise ValidationError('Save the file with UTF-8 encoding.') from None
    except (ValueError, csv.Error, RecursionError) as exc:
        raise ValidationError(str(exc)) from None


def queue_export(group, actor, entries):
    # The caller holds the band lock. Include researched leads when avoiding repeats.
    records = {}
    for number, row in enumerate(entries, 1):
        text = lead_text(row)
        if not text:
            raise ValidationError(f'Row {number} has no text in the selected columns.')
        fingerprint = digest(' '.join(text.casefold().split()))
        records[fingerprint] = BookingLead(group=group, submitted_by=actor, text=text, import_key=fingerprint)
    for key in BookingLead.objects.filter(group=group).exclude(import_key=None).values_list('import_key', flat=True):
        records.pop(key, None)
    BookingLead.objects.bulk_create(records.values())
    return len(records)


LOCATION_TYPES = {'series': 'concert_series', 'concert_series': 'concert_series', 'fair': 'event',
    'event': 'event', 'festival': 'festival', 'venue': 'venue', 'other': 'other'}


# These columns establish identity, supply native fields, or control classification.
# Every other column can be omitted before any records are written.
CORE_COLUMNS = {
    'id', 'peer_id', 'band', 'artist_url', 'lead_id', 'name', 'kind', 'city', 'state', 'address',
    'latitude', 'longitude', 'official_url', 'official_website', 'source_url', 'organizer', 'contact_name_or_role',
    'contact_email', 'contact_phone', 'email', 'phone', 'role', 'contact_url', 'social_media_url', 'contact_kind', 'contact_source_url',
    'note', 'research_note', 'season', 'status', 'priority', 'apply_url', 'opens_on', 'deadline_on',
    'event_start', 'event_end', 'performance_date', 'deadline_source', 'deadline_excerpt',
}
COLUMN_GROUPS = {
    'Peers': {'watchlist_group', 'aliases', 'base_or_region', 'fit', 'schedule_url', 'linked_master_lead_ids'},
    'Locations': {'county', 'region', 'venue', 'address_status', 'address_original', 'geocoded_address',
        'reported_genres', 'capacity'},
    'Contacts': {'contact_preference', 'booking_form', 'contact_form', 'facebook', 'instagram',
        'email_source_url', 'phone_source_url'},
    'Research': {'checked_on'},
}
PREFERRED_COLUMNS = set().union(*COLUMN_GROUPS.values())


def column_choices(entries):
    counts = Counter()
    for row in entries:
        if isinstance(row, dict):
            counts.update(key.strip().lower() for key, value in row.items() if value is not None and str(value).strip())
    groups = {}
    for key in counts:
        if key in CORE_COLUMNS:
            continue
        label = next((name for name, keys in COLUMN_GROUPS.items() if key in keys), 'Other research')
        groups.setdefault(label, []).append((key, counts[key]))
    return groups


def select_columns(entries, selected):
    keep = CORE_COLUMNS.union(selected)
    return [{key: value for key, value in row.items() if key.strip().lower() in keep}
        if isinstance(row, dict) else row for row in entries]


def peer_proposal(fields):
    name = fields['band']
    website = valid_url(fields.get('artist_url'))
    source = website or valid_url(fields.get('schedule_url'))
    if not name or len(name) > 200 or not (source or fields.get('peer_id')):
        raise ValueError('Supply a band name and a peer ID, artist URL or schedule URL.')
    if fields.get('artist_url') and not website:
        raise ValueError('Check the artist_url link.')
    identity = fields.get('peer_id') or normalized(name)
    proposal = {'kind': 'peer', 'name': name, 'website': website, 'locations': [], 'import_fields': fields}
    for key in COLUMN_GROUPS['Peers']:
        if fields.get(key):
            proposal[key] = fields[key]
    if fields.get('schedule_url') and not valid_url(fields['schedule_url']):
        raise ValueError('Check the schedule_url link.')
    return digest(json.dumps(['peer_import', identity])), proposal, source


def location_coordinates(fields):
    if not (fields.get('latitude') or fields.get('longitude')):
        return {}
    coords = {}
    for key, limit in [('latitude', 90), ('longitude', 180)]:
        try:
            number = Decimal(fields.get(key, ''))
            if not number.is_finite() or abs(number) > limit:
                raise InvalidOperation
            coords[key] = format(number.quantize(Decimal('0.000001')), 'f')
        except InvalidOperation:
            raise ValueError('Supply both latitude and longitude in valid decimal degrees.') from None
    return coords


def review_proposal(row):
    if not isinstance(row, dict) or not all(isinstance(v, (str, int, float, type(None))) for v in row.values()):
        raise ValueError('Use a flat record with name, kind and official_url, or choose the research queue.')
    fields = {k.strip().lower(): str(v).strip() for k, v in row.items() if v is not None and str(v).strip()}
    if 'band' in fields and ('peer_id' in fields or 'kind' not in fields):
        return peer_proposal(fields)

    def get(field):
        return fields.get(field, '')

    name, kind = get('name'), get('kind').lower()
    website = valid_url(get('official_website')) or valid_url(get('official_url'))
    source = valid_url(get('source_url')) or website or valid_url(get('booking_evidence_url'))
    if not name or len(name) > 200 or kind not in LOCATION_TYPES or not source:
        raise ValueError('Supply a name, a supported location kind, and a valid source_url or official website, or choose the research queue.')
    application = get('apply_url') or get('booking_form')
    booking_email = application[7:] if application.lower().startswith('mailto:') else ''
    if application and not booking_email and not valid_url(application):
        raise ValueError('Check the apply_url link.')
    for field in ('support_url', 'deadline_source'):
        if get(field) and not valid_url(get(field)):
            raise ValueError(f'Check the {field} link.')
    contact_email = get('contact_email') or get('email')
    phone = get('contact_phone') or get('phone')
    for email in filter(None, (booking_email, contact_email)):
        try:
            validate_email(email)
        except ValidationError:
            raise ValueError('Check the booking email address.') from None
    email = booking_email or contact_email
    for field in ('event_start', 'event_end', 'performance_date', 'opens_on', 'deadline_on', 'checked_on'):
        if get(field):
            try:
                parsed_date = date.fromisoformat(get(field))
                if parsed_date.isoformat() != get(field):
                    raise ValueError
            except ValueError:
                raise ValueError(f'Use YYYY-MM-DD for {field}.') from None
    for start, end in [('opens_on', 'deadline_on'), ('event_start', 'event_end')]:
        if get(start) and get(end) and get(start) > get(end):
            raise ValueError(f'{start} must be on or before {end}.')
    for field, limit in [('city', 160), ('state', 100), ('address', 400), ('organizer', 200),
            ('contact_name_or_role', 200), ('contact_phone', 80), ('phone', 80)]:
        if len(get(field)) > limit:
            raise ValueError(f'{field} must be at most {limit} characters.')
    notes = get('note') or get('research_note')
    location = {'name': name, 'location_type': LOCATION_TYPES[kind], 'city': get('city'), 'state': get('state'),
        'website': website, 'address': get('address'), 'notes': notes, **location_coordinates(fields)}
    for key in COLUMN_GROUPS['Locations'] | {'checked_on'}:
        if key in fields and key != 'capacity':
            location['host_site' if key == 'venue' else key] = fields[key]
    capacity = get('capacity').replace(',', '')
    if capacity and capacity not in ('—', '-'):
        if not capacity.isascii() or not capacity.isdigit() or int(capacity) > 2147483647:
            raise ValueError('Check the location capacity.')
        location['capacity'] = int(capacity)
    geo = lead_text({key: get(key) for key in ('address_status', 'coordinate_quality', 'address_research_note',
        'geocode_status', 'address_source_url', 'coordinate_source_url')})
    if geo:
        location['location_evidence'] = geo[:1000]
        location['location_source_url'] = valid_url(get('coordinate_source_url')) or valid_url(get('address_source_url'))
    proposal = {'kind': 'location', 'name': name, 'city': get('city'), 'locations': [location], 'import_fields': fields}
    contact_site = valid_url(get('contact_url')) or valid_url(get('booking_form')) or valid_url(get('contact_form'))
    contact = get('organizer') or get('contact_name_or_role')
    preference = get('contact_preference')
    public_channel = phone or email or contact_site or get('facebook') or get('instagram') or valid_url(get('social_media_url'))
    if not contact and public_channel:
        contact = f"{name} ({get('city')})" if get('city') else name
    unverified = get('contact_kind').lower() == 'not_found'
    if contact and (not unverified or (public_channel and preference in BookingContact.Preference.values
            and preference != BookingContact.Preference.UNKNOWN)):
        proposal['contact'] = {'name': contact, 'email': email, 'phone': phone, 'website': contact_site,
            'notes': get('role') or get('contact_name_or_role'),
            'tags': 'Unverified booking contact' if unverified else get('contact_kind'),
            'source_url': valid_url(get('contact_source_url')) or source}
        if preference in BookingContact.Preference.values:
            proposal['contact']['contact_preference'] = preference
        if get('checked_on'):
            proposal['contact']['checked_on'] = get('checked_on')
        for key in COLUMN_GROUPS['Contacts'] - {'contact_preference'}:
            link = get(key)
            if not link:
                continue
            if key == 'instagram' and link.startswith('http://@instagram.com/'):
                link = link.replace('http://@instagram.com/', 'https://instagram.com/', 1)
            if not valid_url(link):
                raise ValueError(f'Check the {key} link.')
            proposal['contact'][key] = valid_url(link)
        if booking_email and contact_email and booking_email.casefold() != contact_email.casefold():
            proposal['contact']['notes'] += f"\nOrganizer email: {contact_email}"
    year = get('season') or get('event_start')[:4]
    if (get('status').lower() in ('open', 'open_window', 'rolling', 'upcoming', 'upcoming_window')
            and (application or get('deadline_on') or get('opens_on')) and year.isascii() and year.isdigit() and len(year) == 4):
        proposal.update(kind='opportunity', event_year=year, application_url=valid_url(application), notes=notes)
        proposal['priority'] = {'A': 3, 'B': 2, 'C': 1}.get(get('priority').upper(), 2)
        # A festival range is not the band's performance date.
        if get('performance_date') and get('performance_date')[:4] == year:
            proposal['event_date'] = get('performance_date')
        elif get('event_start')[:4] == year and get('event_end') in ('', get('event_start')):
            proposal['event_date'] = get('event_start')
        if get('deadline_excerpt') and (get('opens_on') or get('deadline_on')):
            proposal.update(deadline=get('deadline_on'), application_open_date=get('opens_on'),
                deadline_excerpt=get('deadline_excerpt'), deadline_source=valid_url(get('deadline_source') or get('support_url')) or source)
    identity = [get('lead_id') or get('id') or normalized(name) + '|' + normalized(get('city')), year]
    return digest(json.dumps(['lead_import', *identity])), proposal, source


def import_directly(candidate, actor, index):
    """Keep conflicts pending without committing part of a conflicting row."""
    try:
        with transaction.atomic():
            opportunity = promote(candidate, actor, direct_import=True, index=index)
            if candidate.proposed['kind'] == 'opportunity' and opportunity is None:
                notice = ('Location saved. Choose a booking contact to finish importing this opportunity.'
                    if candidate.proposed.get('event_date') else
                    'Location saved. Enter a performance date and check the booking contact to finish importing this opportunity.')
            else:
                candidate.opportunity = opportunity
                candidate.status = 'accepted'
                candidate.analysis = {}
                candidate.save(update_fields=['opportunity', 'status', 'analysis'])
                audit(candidate.group, actor, 'booking.candidate.accepted', candidate.pk, new='direct_import')
                return True
    except ValidationError as exc:
        notice = ' '.join(exc.messages)
    except IntegrityError:
        notice = 'This suggestion conflicts with an existing record.'
    candidate.analysis = {'import_notice': notice}
    candidate.save(update_fields=['analysis'])
    return False


def import_records(group, actor, entries, *, direct=False):
    """Validate the whole file under the band lock before promoting any rows."""
    index = SuppressionIndex(group)
    previous = {}
    for candidate in BookingCandidate.objects.filter(group=group, source_type='lead_import').order_by('pk').iterator():
        key = candidate.proposed.get('import_key', candidate.source_key)
        previous[key] = candidate
    run = None
    new_rows = []
    to_import = {}
    duplicates = blocked = updated = 0
    for number, row in enumerate(entries, 1):
        try:
            key, proposal, source = review_proposal(row)
        except ValueError as exc:
            raise ValidationError(f'Row {number}: {exc}') from None
        if proposal_is_blocked(index, proposal, source):
            blocked += 1
            continue
        proposal['import_key'] = key
        text = lead_text(row)
        content_hash = digest(text)
        # Keep the full selected record in import_fields, including long evidence lists.
        excerpt = text if len(text) <= 2000 else proposal['name']
        existing = previous.get(key)
        if existing:
            if existing.content_hash == content_hash or existing.status not in ('pending', 'accepted'):
                if direct and existing.status == 'pending' and key not in to_import:
                    to_import[key] = existing
                else:
                    duplicates += 1
                continue
            if existing.status == 'pending':
                existing.proposed, existing.source_ref, existing.title = proposal, source, proposal['name']
                existing.excerpt, existing.content_hash = excerpt, content_hash
                existing.analysis = {}
                if existing.pk:
                    existing.save(update_fields=['proposed', 'source_ref', 'title', 'excerpt', 'content_hash', 'analysis'])
                if direct:
                    to_import[key] = existing
                updated += 1
                continue
        if run is None:
            now = timezone.now()
            run = BookingResearchRun.objects.create(group=group, actor=actor, kind='lead_import', status='succeeded',
                expires_at=now, completed_at=now)
        # Preserve the original evidence when a previously accepted row changes.
        source_key = digest(f'{key}:{existing.pk}') if existing else key
        candidate = BookingCandidate(group=group, run=run, source_key=source_key, source_type='lead_import',
            source_ref=source, title=proposal['name'], proposed=proposal, excerpt=excerpt, content_hash=content_hash)
        new_rows.append(candidate)
        previous[key] = candidate
        if direct:
            to_import[key] = candidate
    added = len(new_rows)
    if run:
        BookingCandidate.objects.bulk_create(new_rows)
        run.processed = added
        run.save(update_fields=['processed'])
    if direct:
        saved = sum(import_directly(candidate, actor, index) for candidate in to_import.values())
        return (f'{saved} imported directly. Awaiting Review · {len(to_import) - saved}. '
            f'{duplicates} duplicates skipped. {blocked} suppressed.')
    return f'{added} added to Review. {updated} pending suggestions updated. {duplicates} duplicates skipped. {blocked} suppressed.'
