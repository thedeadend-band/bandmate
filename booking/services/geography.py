"""Distance calculations and offline place selection for Booking."""
from csv import reader
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from gzip import open as gzip_open
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

from .records import normalized

PLACES_FILE = Path(__file__).resolve().parents[1] / 'data' / 'us-census-places-2025.tsv.gz'


def distance_miles(latitude, longitude, other_latitude, other_longitude):
    a, b, c, d = map(radians, (latitude, longitude, other_latitude, other_longitude))
    haversine = sin((c - a) / 2) ** 2 + cos(a) * cos(c) * sin((d - b) / 2) ** 2
    return 3958.7613 * 2 * asin(sqrt(min(1, max(0, haversine))))


@lru_cache(maxsize=1)
def census_places():
    with gzip_open(PLACES_FILE, 'rt', encoding='utf-8', newline='') as stream:
        return tuple((name, state, float(latitude), float(longitude))
            for name, state, latitude, longitude in reader(stream, delimiter='\t'))


@lru_cache(maxsize=128)
def census_center(label):
    target = normalized(label)
    matches = []
    for name, state, latitude, longitude in census_places():
        if target in (normalized(name), normalized(f'{name}, {state}'), normalized(f'{name} {state}')):
            matches.append((latitude, longitude))
            if len(matches) > 1:
                return None
    return matches[0] if matches else None


def places_within_radius(latitude, longitude, radius, excluded_cities):
    excluded = {normalized(name) for name in excluded_cities.split(',') if name.strip()}
    matches = []
    for name, state, place_latitude, place_longitude in census_places():
        if normalized(name) in excluded:
            continue
        distance = distance_miles(latitude, longitude, place_latitude, place_longitude)
        if distance <= radius:
            matches.append((distance, name, state))
    return list(dict.fromkeys(f'{name}, {state}' for _, name, state in sorted(matches)))


def home_distance(config, location):
    """Great-circle miles from the band's home base, or None for an unmapped point."""
    if config is None or location is None or location.group_id != config.group_id or location.is_archived:
        return None
    points = (config.home_latitude, config.home_longitude, location.latitude, location.longitude)
    return None if None in points else distance_miles(*points)


def location_map_data(location):
    """Use only the venue's saved coordinates for the hosted street map."""
    if location.latitude is None or location.longitude is None:
        return None
    lat, lon = float(location.latitude), float(location.longitude)
    point = f'{lat:.6f},{lon:.6f}'
    # Keep the view at neighborhood scale as longitude lines converge.
    dx = 0.005 / max(0.1, cos(radians(lat)))
    bounds = f'{lon-dx:.6f},{lat-0.0035:.6f},{lon+dx:.6f},{lat+0.0035:.6f}'
    return {
        'embed': f'https://www.openstreetmap.org/export/embed.html?bbox={bounds}&layer=mapnik&marker={point}',
        'directions': f'https://www.google.com/maps/dir/?api=1&destination={point}',
        'coordinates': point.replace(',', ', '),
    }


def record_distance(config, record):
    from booking.models import BookingArtistReference, BookingCandidate, BookingContact, BookingLocation

    if not config or config.home_latitude is None or config.home_longitude is None:
        return None
    if isinstance(record, BookingCandidate):
        distances = []
        for location in record.proposed.get('locations', []):
            try:
                lat, lon = float(location['latitude']), float(location['longitude'])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                distances.append(distance_miles(config.home_latitude, config.home_longitude, lat, lon))
        return min(distances, default=None)
    if isinstance(record, BookingLocation):
        return home_distance(config, record)
    if isinstance(record, (BookingContact, BookingArtistReference)):
        locations = list(record.locations.all())
        if isinstance(record, BookingArtistReference):
            locations.extend(gig.venue for gig in record.bookingartistgig_set.all()
                if gig.group_id == record.group_id and not gig.is_archived)
        distances = (home_distance(config, location) for location in locations)
        return min((distance for distance in distances if distance is not None), default=None)
    return home_distance(config, record.venue)


def distance_filter(rows, config, value):
    """Apply a radius before pagination. Keep unmapped records visible without a filter."""
    limit = None
    error = ''
    if value:
        try:
            limit = Decimal(value)
            if not limit.is_finite() or limit < 0:
                raise InvalidOperation
        except InvalidOperation:
            error = 'Enter a nonnegative distance in miles.'
        if not config or config.home_latitude is None or config.home_longitude is None:
            error = 'Set the band’s home coordinates in Settings to filter by distance.'
    results = []
    if not error:
        for record in rows:
            record.home_distance = record_distance(config, record)
            if limit is None or (record.home_distance is not None and record.home_distance <= float(limit)):
                results.append(record)
    return results, error
