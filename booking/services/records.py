"""Human-reviewed records, durable identities and band-local suppression."""
import hashlib
import json
import unicodedata
from urllib.parse import urlsplit, urlunsplit
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from player.group_permissions import audit
from booking.permissions import require_booking
from booking.models import (BookingSettings, BookingMembershipRole, BookingLocation, BookingContact,
    BookingContactLocation, BookingOpportunity, BookingGig, BookingIdentityAlias, BookingSuppression, BookingEvidence,
    BookingArtistReference, BookingArtistGig, BookingManualOutreach)

RECORDS = {'locations': BookingLocation, 'contacts': BookingContact, 'opportunities': BookingOpportunity,
           'artists': BookingArtistReference, 'artist_gigs': BookingArtistGig}
EDIT_ROLES = [BookingMembershipRole.Role.MANAGER, BookingMembershipRole.Role.EDITOR]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def normalized(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def canonical_url(value):
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError
        host = parsed.hostname.encode('idna').decode().lower()
        port = parsed.port
        netloc = host if port in (None, 443 if parsed.scheme == 'https' else 80) else f'{host}:{port}'
        return urlunsplit((parsed.scheme, netloc, parsed.path or '/', parsed.query, ''))
    except (ValueError, UnicodeError):
        raise ValidationError('Enter a valid public HTTP or HTTPS URL without credentials.') from None


def direct_keys(record):
    keys = {('identity', str(record.identity)), ('name_city', normalized(record.name) + '|' + normalized(getattr(record, 'city', '')))}
    if getattr(record, 'email', ''):
        keys.add(('email', record.email.lower()))
        keys.add(('domain', record.email.rsplit('@', 1)[-1].lower()))
    if getattr(record, 'website', ''):
        url = canonical_url(record.website)
        keys.add(('url', url))
        keys.add(('domain', urlsplit(url).hostname))
    return keys


def remember_aliases(record):
    for kind, value in direct_keys(record):
        BookingIdentityAlias.objects.get_or_create(group=record.group, identity=record.identity, kind=kind, value=value)


class SuppressionIndex:
    def __init__(self, group):
        self.group = group
        self.active, self.contact = {}, set()
        for row in BookingSuppression.objects.filter(group=group):
            if row.active:
                self.active[row.kind, row.value] = row
            if row.active or row.do_not_contact:
                self.contact.add((row.kind, row.value))
        self.aliases = {}
        if self.contact:
            aliases = BookingIdentityAlias.objects.filter(group=group).values_list('identity', 'kind', 'value')
            for identity, kind, value in aliases:
                self.aliases.setdefault(identity, set()).add((kind, value))

    def record_keys(self, record):
        keys = direct_keys(record) | self.aliases.get(record.identity, set())
        for field in ['venue', 'contact', 'series', 'artist']:
            if getattr(record, field + '_id', None):
                related = getattr(record, field)
                if related.group_id != self.group.pk:
                    # Corrupt cross-band references must not become a read shortcut.
                    raise ValidationError('Invalid band relationship.')
                keys |= self.record_keys(related)
        return keys

    def blocked(self, record, *, sending=False):
        return bool(self.record_keys(record) & (self.contact if sending else self.active.keys()))

    def active_matches(self, record):
        keys = self.record_keys(record) & self.active.keys()
        return sorted((self.active[key] for key in keys), key=lambda rule: rule.pk, reverse=True)

    def blocks_source(self, *, url='', emails=(), name='', city=''):
        keys = {('name_city', normalized(name) + '|' + normalized(city))}
        if url:
            url = canonical_url(url)
            keys |= {('url', url), ('domain', urlsplit(url).hostname)}
        for email in emails:
            keys |= {('email', email.lower()), ('domain', email.rsplit('@', 1)[-1].lower())}
        # Follow retained aliases so renamed/merged/blacklisted entities cannot
        # silently reappear through an old email, source URL or name.
        for identity, aliases in self.aliases.items():
            if {key for key in keys & aliases if key[0] != 'domain'}:
                keys |= aliases | {('identity', str(identity))}
        return bool(keys & self.contact)

    def blocks_proposal(self, proposed, *, title=''):
        if self.blocks_source(url=proposed.get('website', ''),
                emails=[proposed['contact_email']] if proposed.get('contact_email') else [],
                name=proposed.get('name') or title, city=proposed.get('city', '')):
            return True
        return any(self.blocks_source(name=proposed[field], city=proposed.get('city', ''))
            for field in ('venue_name', 'artist_name', 'organization_name', 'series_name') if proposed.get(field))


def lock_band(group):
    if not BookingSettings.objects.filter(group=group).update(updated_at=F('updated_at')):
        type(group).objects.filter(pk=group.pk).update(name=F('name'))


def set_location_contact(location, contact):
    opportunities = BookingOpportunity.objects.filter(group=location.group, venue=location)
    gigs = BookingGig.objects.filter(group=location.group, venue=location)
    links = BookingContactLocation.objects.filter(group=location.group, location=location)
    if contact is None:
        if opportunities.filter(is_archived=False).exists() or gigs.filter(cancelled_at__isnull=True).exists():
            raise ValidationError('Assign another booking contact before removing this location’s contact.')
        links.delete()
        return
    if contact.group_id != location.group_id or contact.is_archived:
        raise ValidationError('Choose an active contact from this band.')
    BookingContactLocation.objects.update_or_create(group=location.group, location=location, defaults={'contact': contact})
    opportunities.exclude(contact=contact).update(contact=contact, revision=F('revision') + 1)
    gigs.exclude(contact=contact).update(contact=contact, revision=F('revision') + 1)


@transaction.atomic
def save_record(form, actor, group, revision=None, *, source=None, update_contact_locations=True):
    lock_band(group)
    require_booking(actor, group, EDIT_ROLES)
    record = form.instance
    if record.group_id != group.pk:
        raise ValidationError('Invalid band.')
    if record.pk:
        current = type(record).objects.get(pk=record.pk, group=group)
        if current.revision != revision or current.is_archived:
            raise ValidationError('This record changed. Reload it before saving.')
        remember_aliases(current)
        record.revision = current.revision + 1
    dates_changed = isinstance(record, BookingOpportunity) and (record.verified_deadline or record.application_open_date) and (not record.pk or any(
        getattr(current, field) != getattr(record, field) for field in ['application_open_date', 'verified_deadline', 'deadline_source', 'deadline_excerpt', 'event_year']))
    if isinstance(record, BookingOpportunity):
        if not record.venue_id or not record.event_date:
            raise ValidationError('Choose a location and event date.')
        contact = record.venue.contacts.filter(group=group, is_archived=False).first()
        if not contact:
            raise ValidationError('Assign a booking contact to this location first.')
        record.contact = contact
    if dates_changed:
        record.last_verified_at = timezone.now()
    if isinstance(record, BookingContact):
        if update_contact_locations:
            selected_ids = {location.pk for location in form.cleaned_data['locations']}
            locations = BookingLocation.objects.filter(group=group, is_archived=False, pk__in=selected_ids)
            if set(locations.values_list('pk', flat=True)) != selected_ids:
                raise ValidationError('Choose active locations from this band.')
        record.save()
        if update_contact_locations:
            links = BookingContactLocation.objects.filter(group=group, contact=record)
            for link in links.exclude(location__in=locations):
                set_location_contact(link.location, None)
            for location in locations:
                if BookingContactLocation.objects.filter(group=group, location=location).exclude(contact=record).exists():
                    raise ValidationError('This location already has a booking contact. Change it from the location page.')
                set_location_contact(location, record)
    else:
        record = form.save()
        if isinstance(record, BookingLocation) and update_contact_locations:
            set_location_contact(record, form.cleaned_data['contact'])
        if isinstance(record, BookingOpportunity) and record.stage == BookingOpportunity.Stage.CONFIRMED:
            from .gig_workflow import promote
            promote(record, actor)
    remember_aliases(record)
    if dates_changed:
        for field in ['application_open_date', 'verified_deadline']:
            if getattr(record, field):
                BookingEvidence.objects.create(group=group, record_identity=record.identity, field_name=field,
                    source_type='manual', source_ref=record.deadline_source, excerpt=record.deadline_excerpt,
                    content_hash=digest(record.deadline_excerpt), event_year=record.event_year)
    if source:
        BookingEvidence.objects.create(group=group, record_identity=record.identity, field_name='discovery',
            source_type=source.source_type, source_ref=source.source_ref, excerpt=source.excerpt,
            content_hash=source.content_hash, confidence='human_reviewed', event_year=getattr(record, 'event_year', None),
            import_fields=source.proposed.get('import_fields', {}) if source.source_type == 'lead_import' else {})
    audit(group, actor, 'booking.record.saved', record.identity, new=record._meta.model_name)
    if isinstance(record, BookingLocation):
        from .coordinates import queue_if_available
        queue_if_available(record, actor)
    return record


@transaction.atomic
def merge_records(group, actor, kind, source_id, target_id):
    lock_band(group)
    require_booking(actor, group, [BookingMembershipRole.Role.MANAGER])
    model = RECORDS[kind]
    source = model.objects.get(group=group, pk=source_id, is_archived=False)
    target = model.objects.get(group=group, pk=target_id, is_archived=False)
    if source.pk == target.pk:
        raise ValidationError('Choose two different records.')
    if kind == 'opportunities' and source.event_year != target.event_year:
        raise ValidationError('Annual editions from different years cannot be merged.')
    remember_aliases(source)
    remember_aliases(target)
    # Preserve all source identities, including suppression matches, on the target.
    for alias in BookingIdentityAlias.objects.filter(group=group, identity=source.identity):
        BookingIdentityAlias.objects.get_or_create(group=group, identity=target.identity, kind=alias.kind, value=alias.value)
    if model in (BookingContact, BookingLocation):
        if model == BookingContact:
            for link in BookingContactLocation.objects.filter(group=group, contact=source):
                set_location_contact(link.location, target)
        else:
            source_link = BookingContactLocation.objects.filter(group=group, location=source).first()
            target_link = BookingContactLocation.objects.filter(group=group, location=target).first()
            if source_link and target_link and source_link.contact_id != target_link.contact_id:
                raise ValidationError('Assign the same booking contact to both locations before merging.')
            if source_link:
                if not target_link:
                    set_location_contact(target, source_link.contact)
                source_link.delete()
    if model == BookingArtistReference:
        target.locations.add(*source.locations.filter(group=group))
        target.pending_lead_ids = sorted(set(target.pending_lead_ids + source.pending_lead_ids))
        target.save(update_fields=['pending_lead_ids'])
        source.locations.clear()
    elif model == BookingLocation:
        target.peers.add(*source.peers.filter(group=group))
        source.peers.clear()
        if source.lead_id and not target.lead_id:
            target.lead_id = source.lead_id
            target.save(update_fields=['lead_id'])
    for other in RECORDS.values():
        for field in other._meta.fields:
            if field.many_to_one and field.related_model == model:
                other.objects.filter(group=group, **{field.name: source}).update(**{field.name: target}, revision=F('revision') + 1)
    if kind == 'opportunities':
        from booking.models import BookingFollowUp, BookingCandidate
        BookingFollowUp.objects.filter(group=group, opportunity=source).update(opportunity=target)
        BookingCandidate.objects.filter(group=group, opportunity=source).update(opportunity=target)
    outreach_field = {'locations': 'location', 'contacts': 'contact', 'opportunities': 'opportunity'}.get(kind)
    if outreach_field:
        BookingManualOutreach.objects.filter(group=group, **{outreach_field: source}).update(**{outreach_field: target})
    BookingEvidence.objects.filter(group=group, record_identity=source.identity).update(record_identity=target.identity)
    source.is_archived = True
    source.revision += 1
    source.save(update_fields=['is_archived', 'revision', 'updated_at'])
    target.revision += 1
    target.save(update_fields=['revision', 'updated_at'])
    audit(group, actor, 'booking.record.merged', source.identity, new=target.identity)
    return target
