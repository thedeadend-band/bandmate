from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from player.group_permissions import audit, can_access_band
from .gig_forms import GigCalendarForm, GigForm
from .models import BookingContactLocation, BookingGig, BookingOpportunity, BookingSettings
from .permissions import booking_role, require_booking
from .services import gig_workflow
from .services.geography import distance_filter, home_distance
from .services.records import lock_band


def band(request):
    if not can_access_band(request.user, request.active_group):
        raise Http404
    return request.active_group


def after_save(gig, form):
    if form.cleaned_data.get('create_setlist') and not gig.cancelled_at:
        return redirect(f'{reverse("setlist_create")}?gig={gig.pk}')
    return redirect(gig)


@login_required
@require_GET
def directory(request):
    group = band(request)
    gigs = BookingGig.objects.filter(group=group).select_related('venue')
    today = timezone.localdate()
    config = BookingSettings.objects.filter(group=group).first()
    upcoming, error = distance_filter(gigs.filter(Q(event_date__gte=today) | Q(event_date__isnull=True))
        .order_by('event_date', 'name'), config, request.GET.get('miles', '').strip())
    past, error = distance_filter(gigs.filter(event_date__lt=today).order_by('-event_date', 'name'),
        config, request.GET.get('miles', '').strip())
    return render(request, 'booking/scheduled_gigs.html', {
        'nav_active': 'gigs',
        'upcoming': upcoming, 'past': past, 'distance_error': error,
        'home_configured': config and config.home_latitude is not None,
    })


@login_required
@require_GET
def detail(request, gig_id):
    group = band(request)
    gig = get_object_or_404(BookingGig.objects.select_related('venue', 'contact', 'opportunity'), group=group, pk=gig_id)
    return render(request, 'booking/scheduled_gig.html', {
        'nav_active': 'gigs', 'gig': gig,
        'home_distance': home_distance(BookingSettings.objects.filter(group=group).first(), gig.venue),
        'setlists': gig.setlists.all(),
        'publications': gig.publications.filter(linked=True).select_related('operation', 'local_calendar', 'google_calendar'),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def edit(request, gig_id=None):
    group = band(request)
    gig = get_object_or_404(BookingGig, group=group, pk=gig_id) if gig_id else BookingGig(group=group)
    if gig.cancelled_at:
        return redirect(gig)
    original = (gig.name, gig.event_date, gig.venue_id)
    calendars = gig_workflow.writable_calendars(request.user, group)
    data = request.POST if request.method == 'POST' else None
    form = GigForm(data, group=group, instance=gig)
    form.set_calendars(calendars, request)
    linked = bool(gig_id and gig.publications.filter(linked=True).exists())
    if linked:
        form.fields.pop('calendar')
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                lock_band(group)
                band(request)
                if gig_id:
                    current = get_object_or_404(BookingGig, pk=gig_id, group=group)
                    if current.revision != form.cleaned_data['revision'] or current.cancelled_at:
                        raise ValidationError('This gig changed. Reload before saving.')
                    gig.revision += 1
                elif form.cleaned_data['creation_key']:
                    key = form.cleaned_data['creation_key']
                    existing = BookingGig.objects.filter(group=group, identity=key).first()
                    if existing:
                        return after_save(existing, form)
                    gig.identity = key
                gig = form.save()
                target = form.cleaned_data.get('calendar')
                if target:
                    gig_workflow.add_to_calendar(gig, request.user, target, calendars[target])
                elif linked and (original != (gig.name, gig.event_date, gig.venue_id) or
                        gig.publications.filter(linked=True, operation__action='update',
                            operation__status__in=['conflict', 'failed']).exists()):
                    gig_workflow.update_calendars(gig, request.user)
                if gig_id:
                    gig.setlists.update(date=gig.event_date)
                    gig.setlists.filter(use_gig_name=True).update(name=gig.setlist_name)
                audit(group, request.user, 'booking.gig.saved', gig.identity)
            return after_save(gig, form)
        except ValidationError as exc:
            form.add_error(None, exc)
    can_view_booking = booking_role(request.user, group)
    return render(request, 'booking/record_form.html', {
        'nav_active': 'gigs', 'title': 'Edit gig' if gig_id else 'Add gig', 'form': form,
        'kind': 'gigs', 'record': gig,
        'location_contacts': {str(link.location_id): {
            'name': link.contact.name, 'url': reverse('booking:contact_detail', args=[link.contact_id]) if can_view_booking else '',
        } for link in BookingContactLocation.objects.filter(group=group,
            contact__is_archived=False, location__is_archived=False).select_related('contact')},
    })


@login_required
@require_http_methods(['GET', 'POST'])
def confirm(request, opportunity_id):
    group = band(request)
    require_booking(request.user, group)
    opportunity = get_object_or_404(BookingOpportunity, group=group, pk=opportunity_id, is_archived=False)
    existing = BookingGig.objects.filter(group=group, opportunity=opportunity).first()
    if existing:
        return redirect(existing)
    calendars = gig_workflow.writable_calendars(request.user, group)
    form = GigCalendarForm(request.POST if request.method == 'POST' else None)
    form.set_calendars(calendars, request)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                lock_band(group)
                require_booking(request.user, group)
                opportunity.refresh_from_db()
                existing = BookingGig.objects.filter(group=group, opportunity=opportunity).first()
                if existing:
                    return after_save(existing, form)
                gig = gig_workflow.promote(opportunity, request.user)
                opportunity.stage = BookingOpportunity.Stage.CONFIRMED
                opportunity.revision += 1
                opportunity.save(update_fields=['stage', 'revision', 'updated_at'])
                target = form.cleaned_data['calendar']
                if target:
                    gig_workflow.add_to_calendar(gig, request.user, target, calendars[target])
            return after_save(gig, form)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(request, 'booking/outreach_form.html', {
        'nav_active': 'booking', 'title': f'Confirm gig · {opportunity.name}', 'form': form,
        'button': 'Confirm gig',
    })


@login_required
@require_POST
def cancel(request, gig_id):
    group = band(request)
    if request.POST.get('confirm') != 'yes':
        return HttpResponseBadRequest('Confirm cancellation before continuing.')
    try:
        with transaction.atomic():
            lock_band(group)
            band(request)
            gig = get_object_or_404(BookingGig, group=group, pk=gig_id)
            if not gig.cancelled_at:
                gig_workflow.record_cancellation(gig)
                gig_workflow.update_calendars(gig, request.user)
                audit(group, request.user, 'booking.gig.cancelled', gig.identity)
    except ValidationError as exc:
        from django.contrib import messages
        messages.error(request, ' '.join(exc.messages))
        return redirect('gig_detail', gig_id=gig_id)
    return redirect(gig)
