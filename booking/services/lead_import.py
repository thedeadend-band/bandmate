"""Stage exported booking leads for human review or public research."""
import csv
import io
import json
from datetime import date
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from booking.models import BookingCandidate, BookingLead, BookingResearchRun
from .ai_research import valid_url
from .ai_review import proposal_is_blocked
from .records import SuppressionIndex, digest, normalized

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000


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
                raise ValueError(f'Row {index} must contain 1–2,000 characters of lead text.')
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
    for row in entries:
        text = lead_text(row)
        fingerprint = digest(' '.join(text.casefold().split()))
        records[fingerprint] = BookingLead(group=group, submitted_by=actor, text=text, import_key=fingerprint)
    existing = BookingLead.objects.filter(group=group, import_key__in=records).values_list('import_key', flat=True)
    for key in list(existing):
        del records[key]
    BookingLead.objects.bulk_create(records.values())
    return len(records)


LOCATION_TYPES = {'series': 'concert_series', 'concert_series': 'concert_series', 'fair': 'event',
    'event': 'event', 'festival': 'festival', 'venue': 'venue', 'other': 'other'}


def review_proposal(row):
    if not isinstance(row, dict) or not all(isinstance(v, (str, int, type(None))) for v in row.values()):
        raise ValueError('Use a flat record with name, kind and official_url, or choose the research queue.')
    fields = {k.strip().lower(): str(v).strip() for k, v in row.items() if v is not None}

    def get(field):
        return fields.get(field, '')

    name, kind, source = get('name'), get('kind').lower(), valid_url(get('official_url'))
    if not name or len(name) > 200 or kind not in LOCATION_TYPES or not source:
        raise ValueError('Supply a name, a supported location kind, and a valid official_url, or choose the research queue.')
    application = get('apply_url')
    booking_email = application[7:] if application.lower().startswith('mailto:') else ''
    if application and not booking_email and not valid_url(application):
        raise ValueError('Check the apply_url link.')
    for field in ('support_url', 'deadline_source'):
        if get(field) and not valid_url(get(field)):
            raise ValueError(f'Check the {field} link.')
    for email in filter(None, (booking_email, get('contact_email'))):
        try:
            validate_email(email)
        except ValidationError:
            raise ValueError('Check the booking email address.') from None
    email = booking_email or get('contact_email')
    for field in ('event_start', 'event_end', 'performance_date', 'opens_on', 'deadline_on'):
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
            ('contact_name_or_role', 200), ('contact_phone', 80)]:
        if len(get(field)) > limit:
            raise ValueError(f'{field} must be at most {limit} characters.')
    notes = lead_text({key: value for key, value in fields.items() if key not in
        ('id', 'name', 'city', 'state', 'kind', 'official_url', 'contact_email', 'contact_phone')})
    location = {'name': name, 'location_type': LOCATION_TYPES[kind], 'city': get('city'), 'state': get('state'),
        'website': source, 'address': get('address'), 'notes': notes}
    proposal = {'kind': 'location', 'name': name, 'city': get('city'), 'locations': [location]}
    contact = get('organizer') or get('contact_name_or_role') or email
    if contact:
        proposal['contact'] = {'name': contact, 'email': email, 'phone': get('contact_phone'),
            'notes': get('contact_name_or_role'), 'source_url': source}
        if booking_email and get('contact_email') and booking_email.casefold() != get('contact_email').casefold():
            proposal['contact']['notes'] += f"\nOrganizer email: {get('contact_email')}"
    year = get('season') or get('event_start')[:4]
    if (get('status').lower() in ('open', 'open_window', 'rolling', 'upcoming', 'upcoming_window')
            and (get('apply_url') or get('deadline_on')) and year.isascii() and year.isdigit() and len(year) == 4):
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
    identity = [get('id') or normalized(name) + '|' + normalized(get('city')), year]
    return digest(json.dumps(['lead_import', *identity])), proposal, source


def import_for_review(group, actor, entries):
    index = SuppressionIndex(group)
    run = None
    added = duplicates = blocked = updated = 0
    for number, row in enumerate(entries, 1):
        try:
            key, proposal, source = review_proposal(row)
        except ValueError as exc:
            raise ValidationError(f'Row {number}: {exc}') from None
        if proposal_is_blocked(index, proposal, source):
            blocked += 1
            continue
        excerpt = lead_text(row)
        content_hash = digest(excerpt)
        existing = BookingCandidate.objects.filter(group=group, source_key=key).first()
        if existing:
            if existing.status == 'pending' and existing.content_hash != content_hash:
                existing.proposed, existing.source_ref, existing.title = proposal, source, proposal['name']
                existing.excerpt, existing.content_hash = excerpt, content_hash
                existing.save(update_fields=['proposed', 'source_ref', 'title', 'excerpt', 'content_hash'])
                updated += 1
            else:
                duplicates += 1
            continue
        if run is None:
            now = timezone.now()
            run = BookingResearchRun.objects.create(group=group, actor=actor, kind='lead_import', status='succeeded',
                expires_at=now, completed_at=now)
        BookingCandidate.objects.create(group=group, run=run, source_key=key, source_type='lead_import',
            source_ref=source, title=proposal['name'], proposed=proposal, excerpt=excerpt, content_hash=content_hash)
        added += 1
    if run:
        run.processed = added
        run.save(update_fields=['processed'])
    return f'{added} added to Review. {updated} pending suggestions updated. {duplicates} duplicates skipped. {blocked} suppressed.'
