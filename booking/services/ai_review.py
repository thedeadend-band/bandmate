"""Promote an explicitly confirmed AI candidate and its related records."""
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import model_to_dict

from booking.models import (BookingArtistReference, BookingContact, BookingEvidence,
    BookingLocation, BookingOpportunity)
from booking.record_forms import ArtistForm, ContactForm, LocationForm, OpportunityForm
from .records import SuppressionIndex, digest, save_record, set_location_contact


def suggested_contacts(data):
    return [data['contact']] if data.get('contact') else []


def proposal_is_blocked(index, fields, source=''):
    locations = fields.get('locations', [])
    return (index.blocks_source(url=source) or index.blocks_proposal(fields)
        or any(index.blocks_source(url=fields[key]) for key in ('application_url', 'deadline_source', 'fee_source_url') if fields.get(key))
        or any(index.blocks_source(url=contact.get('website', ''), name=contact.get('name', ''),
            emails=[contact['email']] if contact.get('email') else [])
            or (contact.get('source_url') and index.blocks_source(url=contact['source_url']))
            for contact in suggested_contacts(fields))
        or any(index.blocks_proposal(location)
            or (location.get('location_source_url') and index.blocks_source(url=location['location_source_url']))
            for location in locations if location))


def matched_record(model, group, data):
    rows = model.objects.filter(group=group)
    names = Q(name__iexact=data['name'])
    if model is BookingContact:
        if data.get('email'):
            match = rows.filter(email__iexact=data['email']).first()
            if match:
                return match
            names &= Q(email='')
        if data.get('website'):
            names &= Q(website=data['website']) | Q(website='')
    if model is BookingOpportunity:
        names &= Q(event_date=data['event_date']) | Q(event_date__isnull=True, event_year=data['event_year'])
        names &= Q(venue_id=data['venue']) | Q(venue__isnull=True)
    elif model is not BookingContact:
        city = data.get('city', '')
        exact = list(rows.filter(names, city__iexact=city)[:2])
        if len(exact) > 1:
            raise ValidationError('More than one existing record matches a proposed identity.')
        if exact:
            return exact[0]
        names &= Q(city='')
    matches = list(rows.filter(names)[:2])
    if len(matches) > 1:
        raise ValidationError('More than one existing record matches a proposed identity.')
    return matches[0] if matches else None


def fill_missing(form_class, existing, data):
    current = model_to_dict(existing, fields=form_class.Meta.fields)
    updates = {field: value for field, value in data.items()
        if field in current and value not in ('', None) and current[field] in ('', None)}
    if isinstance(existing, BookingLocation) and (existing.latitude is not None or existing.longitude is not None):
        updates.pop('latitude', None)
        updates.pop('longitude', None)
        if data.get('latitude') and (data['latitude'], data.get('longitude')) != (str(existing.latitude), str(existing.longitude)):
            updates.pop('location_evidence', None)
    if isinstance(existing, BookingOpportunity):
        if existing.application_open_date or existing.verified_deadline:
            for field in ('application_open_date', 'verified_deadline', 'deadline_source', 'deadline_excerpt'):
                updates.pop(field, None)
        if existing.expected_fee is not None:
            updates.pop('fee_evidence', None)
    if not updates:
        return None
    if isinstance(existing, BookingContact):
        current['locations'] = []
    return {**current, **updates}


def save_support(record, data, candidate):
    if not candidate:
        return
    if isinstance(record, BookingLocation):
        field, quote, source = 'location', data.get('location_evidence'), data.get('location_source_url')
        if data.get('latitude') and (str(record.latitude), str(record.longitude)) != (data['latitude'], data['longitude']):
            return
    elif isinstance(record, BookingContact):
        field, quote, source = 'booking_contact', data.get('quote'), data.get('source_url')
    elif isinstance(record, BookingOpportunity):
        field, quote, source = 'expected_fee', data.get('fee_evidence'), data.get('fee_source_url')
        if str(record.expected_fee) != data.get('expected_fee'):
            return
    else:
        return
    if quote:
        source_ref = candidate.source_ref if candidate.source_type == 'gmail' else source or candidate.source_ref
        BookingEvidence.objects.get_or_create(group=record.group, record_identity=record.identity, field_name=field,
            source_type=candidate.source_type, source_ref=source_ref, content_hash=digest(quote), defaults={'excerpt': quote})


def checked_save(form_class, model, group, actor, data, index, candidate):
    existing = matched_record(model, group, data)
    form_data = data
    if existing:
        if existing.is_archived or index.blocked(existing, sending=True):
            raise ValidationError('An existing record is archived or suppressed.')
        form_data = fill_missing(form_class, existing, data)
        if form_data is None:
            save_support(existing, data, candidate)
            if isinstance(existing, BookingLocation):
                from .coordinates import queue_if_available
                queue_if_available(existing, actor)
            return existing
    form = form_class(data=form_data, group=group, instance=existing or model(group=group))
    if not form.is_valid():
        raise ValidationError([message for errors in form.errors.values() for message in errors])
    if index.blocked(form.instance, sending=True):
        raise ValidationError('A proposed identity is suppressed.')
    record = save_record(form, actor, group, existing.revision if existing else None,
        source=candidate, update_contact_locations=False)
    save_support(record, data, candidate)
    return record


def promote_contact_only(candidate, actor):
    data = candidate.proposed
    contact = data.get('contact')
    if data.get('kind') != 'location' or not contact or not contact.get('name'):
        raise ValidationError('This location suggestion has no contact to save.')
    index = SuppressionIndex(candidate.group)
    proposal = {'kind': 'contact', 'name': contact['name'], 'contact': contact}
    source = candidate.source_ref if candidate.source_type in ('ai_search', 'lead_import') else ''
    if proposal_is_blocked(index, proposal, source):
        raise ValidationError('The suggested contact or its source is suppressed.')
    checked_save(ContactForm, BookingContact, candidate.group, actor, contact, index, candidate)


def promote(candidate, actor, *, contact_id='', contact_name='', contact_email='', event_date=''):
    """Called with the candidate's band locked in the enclosing transaction."""
    from datetime import date

    group, data = candidate.group, candidate.proposed
    index = SuppressionIndex(group)
    if proposal_is_blocked(index, data, candidate.source_ref if candidate.source_type in ('ai_search', 'lead_import') else ''):
        raise ValidationError('A source or linked record is suppressed.')
    kind = data['kind']
    if kind == 'peer':
        checked_save(ArtistForm, BookingArtistReference, group, actor, data, index, candidate)
        return None

    locations = [checked_save(LocationForm, BookingLocation, group, actor, location, index, candidate)
        for location in data['locations']]
    proposed_contact = data.get('contact')
    if proposed_contact:
        matching = matched_record(BookingContact, group, proposed_contact)
        if matching and any(location.contacts.filter(pk=matching.pk).exists() for location in locations):
            checked_save(ContactForm, BookingContact, group, actor, proposed_contact, index, candidate)
    contact = locations[0].contacts.filter(group=group, is_archived=False).first() if kind == 'opportunity' else None
    if kind == 'opportunity' and not contact and contact_id:
        if not contact_id.isascii() or not contact_id.isdigit() or len(contact_id) > 18:
            raise ValidationError('Choose an active contact from this band.')
        contact = BookingContact.objects.filter(group=group, pk=contact_id, is_archived=False).first()
        if not contact or index.blocked(contact, sending=True):
            raise ValidationError('Choose an active, unsuppressed contact from this band.')
    elif kind == 'opportunity' and not contact and contact_name:
        contact = checked_save(ContactForm, BookingContact, group, actor,
            {'name': contact_name, 'email': contact_email}, index, None)
    elif proposed_contact and (kind == 'contact' or any(not location.contacts.exists() for location in locations)):
        contact = checked_save(ContactForm, BookingContact, group, actor, proposed_contact, index, candidate)

    if contact:
        for location in locations:
            if not location.contacts.exists():
                set_location_contact(location, contact)

    if kind != 'opportunity':
        return None

    if not contact or index.blocked(contact, sending=True):
        raise ValidationError('Choose or enter a booking contact before confirming this opportunity.')
    try:
        performance_date = date.fromisoformat(event_date or data.get('event_date', ''))
    except ValueError:
        raise ValidationError('Enter a specific event date before confirming this opportunity.') from None
    if data.get('event_year') and performance_date.year != int(data['event_year']):
        raise ValidationError('The event date must match the proposed booking year.')
    dates = {'verified_deadline': data.get('deadline', ''), 'application_open_date': data.get('application_open_date', '')}
    lead = {**data, **dates, 'venue': locations[0].pk, 'event_date': performance_date, 'event_year': performance_date.year,
        'stage': BookingOpportunity.Stage.DISCOVERED, 'priority': data.get('priority', 2), 'response_status': 'unknown'}
    if any(dates.values()):
        lead.update(deadline_source=data.get('deadline_source') or candidate.source_ref,
            deadline_excerpt=data.get('deadline_excerpt') or candidate.excerpt)
    return checked_save(OpportunityForm, BookingOpportunity, group, actor, lead, index, candidate)
