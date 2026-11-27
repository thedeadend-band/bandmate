"""Distance calculations and offline place selection for Booking."""
from csv import reader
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
