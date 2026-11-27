"""Staff can enable Booking and designate the first Calendar manager."""
from django import forms
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from booking.models import BookingSettings
from calendar_integrations.models import GroupCalendarRole
from .group_permissions import audit
from .models import Group, GroupMembership


class GroupFeaturesForm(forms.Form):
    booking_enabled = forms.BooleanField(required=False, label='Enable Booking for this band')
    calendar_manager = forms.ModelChoiceField(
        queryset=GroupMembership.objects.none(), required=False, label='First Calendar manager')

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        if GroupCalendarRole.objects.filter(membership__group=group, membership__user__is_active=True,
                role=GroupCalendarRole.Role.MANAGER).exists():
            del self.fields['calendar_manager']
        else:
            self.fields['calendar_manager'].queryset = group.memberships.filter(
                user__is_active=True).select_related('user')


@login_required
@require_http_methods(['GET', 'POST'])
@transaction.atomic
def group_features(request, group_id):
    if not request.user.is_staff:
        raise Http404
    group = get_object_or_404(Group, pk=group_id)
    enabled = BookingSettings.objects.filter(group=group, enabled=True).exists()
    form = GroupFeaturesForm(
        request.POST if request.method == 'POST' else None,
        group=group, initial={'booking_enabled': enabled})
    if request.method == 'POST' and form.is_valid():
        config, _ = BookingSettings.objects.get_or_create(group=group)
        config.enabled = form.cleaned_data['booking_enabled']
        config.save(update_fields=['enabled', 'updated_at'])
        if enabled != config.enabled:
            audit(group, request.user, 'booking.enabled', group.pk, enabled, config.enabled)
        membership = form.cleaned_data.get('calendar_manager')
        if membership:
            role = GroupCalendarRole.Role.MANAGER
            GroupCalendarRole.objects.update_or_create(membership=membership, defaults={'role': role})
            audit(group, request.user, 'calendar_integrations.groupcalendarrole.bootstrap', membership.pk, new=role)
        return redirect('admin_group_features', group_id=group.pk)
    return render(request, 'player/admin_group_features.html', {
        'group': group, 'form': form, 'nav_active': 'settings',
    })
