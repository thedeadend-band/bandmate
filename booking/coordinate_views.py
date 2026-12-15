from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods

from calendar_integrations.services.google import ProviderError
from .models import BookingLocation, BookingSettings
from .permissions import require_booking
from .services.coordinates import coordinate_values, latest_lookup, queue_coordinates
from .services.geography import home_distance, location_map_data


@login_required
@require_http_methods(['GET', 'POST'])
def coordinates(request, record_id=None):
    group = request.active_group
    require_booking(request.user, group)
    target = (get_object_or_404(BookingLocation, pk=record_id, group=group, is_archived=False)
        if record_id is not None else get_object_or_404(BookingSettings, group=group))
    if request.method == 'POST':
        try:
            run = queue_coordinates(target, request.user)
        except ProviderError as exc:
            return JsonResponse({'status': 'failed', 'error': exc.code}, status=400)
    else:
        run = latest_lookup(group, target)
    latitude, longitude = coordinate_values(target)
    details = {}
    if isinstance(target, BookingLocation) and latitude is not None and longitude is not None:
        details = {'map': location_map_data(target), 'distance': home_distance(group.booking_settings, target)}
    return JsonResponse({'status': run.status if run else 'idle', 'error': run.last_error_code if run else '',
        **details,
        'latitude': latitude, 'longitude': longitude, 'evidence': getattr(target, 'location_evidence', ''),
        'geocoded_address': getattr(target, 'geocoded_address', ''),
        'address_original': getattr(target, 'address_original', ''),
        'revision': getattr(target, 'revision', None),
        'previous_revision': run.scope.get('venue_revision') if run else None})
