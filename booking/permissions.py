from django.http import Http404

from player.group_permissions import can_access_band, is_site_admin
from .models import BookingMembershipRole, BookingSettings


def booking_role(user, group):
    if can_access_band(user, group) and BookingSettings.objects.filter(group=group, enabled=True).exists():
        # Existing Booking handlers use this capability level. Membership now grants it uniformly.
        return BookingMembershipRole.Role.MANAGER
    return None


def require_booking(user, group, roles=None):
    role = booking_role(user, group)
    if not role:
        raise Http404
    return role


def can_manage_connections(user, group):
    return bool(group and is_site_admin(user) and BookingSettings.objects.filter(group=group, enabled=True).exists())
