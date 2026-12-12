"""Queue and apply OpenCage lookups for saved Booking records."""
import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from booking.models import BookingEvidence, BookingJob, BookingLocation, BookingResearchRun, BookingSettings
from calendar_integrations.services.google import ProviderError
from player.group_permissions import audit
from .providers import configured
from .records import SuppressionIndex, digest, lock_band


def coordinate_values(target):
    if isinstance(target, BookingLocation):
        return target.latitude, target.longitude
    return target.search_latitude, target.search_longitude


def lookup_scope(target):
    if isinstance(target, BookingLocation):
        query = ', '.join(part.strip() for part in (target.address or target.name, target.city, target.state) if part.strip())
        return {'venue_id': target.pk, 'venue_revision': target.revision, 'query': query[:400]}
    return {'venue_id': None, 'center_revision': target.updated_at.isoformat(), 'query': target.search_center[:400]}


def latest_lookup(group, target):
    return BookingResearchRun.objects.filter(group=group, kind='geocode', scope__auto_apply=True,
        scope__venue_id=target.pk if isinstance(target, BookingLocation) else None).order_by('-pk').first()


@transaction.atomic
def queue_coordinates(target, actor):
    group = target.group
    lock_band(group)
    target.refresh_from_db()
    if all(value is not None for value in coordinate_values(target)):
        return None
    if isinstance(target, BookingLocation) and (target.is_archived or SuppressionIndex(group).blocked(target)):
        raise ProviderError('location_changed_or_suppressed')
    scope = lookup_scope(target)
    if not scope['query'].strip():
        raise ProviderError('address_required')
    credential = configured('opencage', group)
    scope.update(auto_apply=True, ai_processing=False, provider_generation=credential.generation if credential else 0)
    existing = latest_lookup(group, target)
    if existing and existing.scope == scope and existing.status in ('queued', 'running') and existing.expires_at > timezone.now():
        return existing
    now = timezone.now()
    run = BookingResearchRun.objects.create(group=group, actor=actor, kind='geocode', scope=scope,
        scope_hash=digest(json.dumps(scope, sort_keys=True)), status='queued', expires_at=now + timedelta(hours=2))
    run.job = BookingJob.objects.create(group=group, actor=actor, kind='geocode', idempotency_key=run.request_key,
        credential_generation=0, run_after=now)
    run.save(update_fields=['job'])
    audit(group, actor, 'booking.geocode.queued', run.pk)
    return run


def queue_if_available(target, actor):
    try:
        queue_coordinates(target, actor)
    except ProviderError:
        # Saving a record still works when a lookup cannot be queued.
        pass


def apply_coordinates(job, run, rows):
    if not rows:
        raise ProviderError('no_coordinate_matches')
    group = job.group
    if run.scope.get('venue_id'):
        target = BookingLocation.objects.filter(pk=run.scope['venue_id'], group=group, is_archived=False).first()
    else:
        target = BookingSettings.objects.filter(group=group).first()
    if not target or any(run.scope.get(key) != value for key, value in lookup_scope(target).items()):
        raise ProviderError('location_changed_or_suppressed')
    if any(value is not None for value in coordinate_values(target)):
        raise ProviderError('coordinates_already_set')
    result = rows[0]
    if isinstance(target, BookingLocation):
        if SuppressionIndex(group).blocked(target):
            raise ProviderError('location_changed_or_suppressed')
        note = f"OpenCage · {result['name']} · confidence {result['precision']}/10"
        target.latitude, target.longitude = result['latitude'], result['longitude']
        target.location_evidence, target.revision = note, target.revision + 1
        target.geocoded_address = result['name']
        target.address_original = target.address_original or target.address
        target.save(update_fields=['latitude', 'longitude', 'location_evidence', 'address_original',
            'geocoded_address', 'revision', 'updated_at'])
        BookingEvidence.objects.create(group=group, record_identity=target.identity, field_name='coordinates',
            source_type='geocode', source_ref='https://opencagedata.com/', excerpt=note, content_hash=digest(note),
            confidence='provider_match')
    else:
        target.search_latitude, target.search_longitude = result['latitude'], result['longitude']
        target.save(update_fields=['search_latitude', 'search_longitude', 'updated_at'])
    run.processed = 1
    run.save(update_fields=['processed'])
    audit(group, job.actor, 'booking.geocode.saved', run.pk)
