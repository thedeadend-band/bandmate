import json
import re
from datetime import date
from urllib.parse import urlencode
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Prefetch
from django.forms.models import model_to_dict
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse
from django.core.serializers.json import DjangoJSONEncoder
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from player.group_permissions import audit
from player.pagination import page_size, table_page
from .permissions import require_booking
from .models import (BookingArtistGig, BookingContact, BookingDraft, BookingLocation, BookingSettings, BookingMembershipRole,
    BookingOpportunity, BookingEvidence, BookingFollowUp, BookingGig, BookingSuppression, BookingManualOutreach)
from .record_choices import merge_choices
from .record_forms import FORMS, BlacklistForm, FollowUpForm, ManualOutreachForm, SuppressionForm
from .services.outreach import cancel_queued
from .services import record_deletion
from .services.contact_activity import attach_activity, manual_history
from .services.directory import LINK_COLUMNS, attach_contact_channels, contact_links, contact_websites, sort_directory
from .services.geography import distance_filter, home_distance, location_map_data, record_distance
from .services.records import RECORDS, EDIT_ROLES, SuppressionIndex, save_record, merge_records, lock_band, remember_aliases


def record_model(kind):
    if kind not in RECORDS:
        raise Http404
    return RECORDS[kind]


def visible_rows(group, kind):
    rows = record_model(kind).objects.filter(group=group, is_archived=False)
    relations = [f.name for f in rows.model._meta.fields if f.is_relation and f.name != 'group']
    if kind in ('contacts', 'artists'):
        rows = rows.prefetch_related('locations')
    if kind == 'locations':
        rows = rows.prefetch_related(Prefetch('contacts', to_attr='linked_contacts',
            queryset=BookingContact.objects.filter(group=group, is_archived=False)))
    if kind == 'artists':
        rows = rows.prefetch_related(Prefetch('bookingartistgig_set',
            queryset=BookingArtistGig.objects.filter(group=group, is_archived=False).select_related('venue')))
    return rows.select_related(*relations)


@login_required
@require_GET
def directory(request, kind):
    role = require_booking(request.user, request.active_group)
    rows = visible_rows(request.active_group, kind)
    location_type = request.GET.get('type', '') if kind == 'locations' else ''
    if location_type in BookingLocation.Type.values:
        rows = rows.filter(location_type=location_type)
    else:
        location_type = ''
    query = request.GET.get('q', '').strip()[:200]
    if query:
        fields = Q(name__icontains=query)
        if kind == 'opportunities':
            fields |= Q(venue__name__icontains=query) | Q(venue__city__icontains=query) | Q(contact__name__icontains=query)
        elif kind == 'contacts':
            fields |= Q(tags__icontains=query)
            fields |= Q(email__icontains=query) | Q(phone__icontains=query)
        else:
            fields |= Q(tags__icontains=query) | Q(city__icontains=query)
            if kind == 'locations':
                fields |= Q(state__icontains=query) | Q(address__icontains=query) | Q(county__icontains=query)
                fields |= Q(host_site__icontains=query) | Q(region__icontains=query) | Q(reported_genres__icontains=query)
            elif kind == 'artists':
                fields |= Q(aliases__icontains=query) | Q(watchlist_group__icontains=query) | Q(base_or_region__icontains=query)
        rows = rows.filter(fields)
    if kind == 'opportunities':
        year = request.GET.get('year', '')
        if year.isdigit():
            rows = rows.filter(event_year=int(year))
        if request.GET.get('stage') in BookingOpportunity.Stage.values:
            rows = rows.filter(stage=request.GET['stage'])
        rows = rows.order_by('-priority', 'verified_deadline', 'name')
    else:
        rows = rows.order_by('name', 'pk')
    suppressions = SuppressionIndex(request.active_group)
    rows = [row for row in rows if not suppressions.blocked(row)]
    config = BookingSettings.objects.get(group=request.active_group)
    miles = '' if kind == 'contacts' else request.GET.get('miles', '').strip()
    rows, distance_error = distance_filter(rows, config, miles)
    sorting = {}
    if kind == 'locations':
        for row in rows:
            row.city_state = ', '.join(filter(None, (row.city, row.state)))
            row.booking_contact = next((contact for contact in row.linked_contacts
                if not suppressions.blocked(contact)), None)
        attach_contact_channels(request.active_group, rows, suppressions)
    if kind in ('locations', 'contacts', 'opportunities'):
        attach_activity(request.active_group, rows, kind)
    if kind in ('locations', 'contacts'):
        if kind == 'contacts' and request.GET.get('sort') in LINK_COLUMNS:
            contact_links(request.active_group, rows)
        sorting = sort_directory(rows, kind, request.GET, config.home_latitude is not None)
    if kind == 'opportunities':
        from .services.ranking import assess
        for row in rows:
            row.ranking = assess(row, config)
        if request.GET.get('local_only') == 'yes':
            rows = [row for row in rows if not row.ranking['excluded'] and not row.ranking['outside_radius']]
        rows.sort(key=lambda row: (-row.ranking['score'], row.name.casefold()))
        if request.GET.get('sort') == 'last_contacted':
            descending = request.GET.get('dir') != 'asc'
            rows.sort(key=lambda row: row.last_contacted.timestamp() if row.last_contacted else
                      float('-inf' if descending else 'inf'), reverse=descending)
            sorting = {'sort': 'last_contacted', 'direction': 'desc' if descending else 'asc'}
    params = {'q': query, 'miles': miles}
    if kind == 'locations':
        params['type'] = location_type
        sorting.update(location_type=location_type, location_types=BookingLocation.Type.choices)
    if kind == 'opportunities':
        params.update({key: request.GET.get(key) for key in ('year', 'stage', 'local_only')})
    if 'per_page' in request.GET:
        params['per_page'] = page_size(request)
    sorting['filter_query'] = urlencode({key: value for key, value in params.items() if value})
    if 'sort' in sorting:
        params.update(sort=sorting['sort'], dir=sorting['direction'])
    page = table_page(request, rows, anchor='booking-records', params=params)
    if kind == 'contacts' and sorting['sort'] not in LINK_COLUMNS:
        contact_links(request.active_group, page.object_list)
    if sorting.get('headers'):
        for row in page:
            row.directory_tags = row.tags.replace('_', ' ')
    return render(request, 'booking/directory.html', {'nav_active': 'booking', 'kind': kind, **sorting, 'miles': miles,
        'page_query': page.query,
        'distance_error': distance_error, 'home_configured': config.home_latitude is not None,
        'page_title': {'contacts': 'Contacts', 'opportunities': 'Opportunities', 'artists': 'Peers', 'artist_gigs': 'Peer gigs'}.get(kind, kind.title()),
        'map_locations': [{'name': row.name, 'type': row.location_type, 'lat': float(row.latitude), 'lng': float(row.longitude),
            'url': reverse('booking:location_detail', args=[row.pk])} for row in rows
            if row.latitude is not None and row.longitude is not None] if kind == 'locations' else [],
        'page': page, 'query': query,
        'bulk_enabled': kind in record_deletion.LABELS and role in EDIT_ROLES and bool(page),
        'stage_choices': BookingOpportunity.Stage.choices, 'can_edit': role in EDIT_ROLES,
        'is_manager': role == BookingMembershipRole.Role.MANAGER, 'kinds': RECORDS})


@login_required
@require_http_methods(['GET', 'POST'])
def edit_record(request, kind, record_id=None):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    model = record_model(kind)
    record = get_object_or_404(model, pk=record_id, group=request.active_group, is_archived=False) if record_id else model(group=request.active_group)
    initial = {}
    if kind == 'opportunities' and not record_id and request.method == 'GET' and request.GET.get('from'):
        original_id = request.GET['from']
        if not original_id.isdigit():
            raise Http404
        original = get_object_or_404(BookingOpportunity, pk=original_id, group=request.active_group, is_archived=False)
        initial.update({field: getattr(original, field) for field in ['name', 'venue', 'priority']})
        # Deliberately do not copy last year's event/application/deadline dates.
    form = FORMS[kind](request.POST if request.method == 'POST' else None, instance=record, group=request.active_group, initial=initial)
    confirmation_form = None
    if kind == 'opportunities' and not hasattr(record, 'gig'):
        from .gig_forms import GigCalendarForm
        from .services.gig_workflow import writable_calendars
        calendars = writable_calendars(request.user, request.active_group)
        confirmation_form = GigCalendarForm(request.POST if request.method == 'POST' else None, prefix='gig')
        confirmation_form.set_calendars(calendars, request)
    status = 200
    if request.method == 'POST' and form.is_valid():
        confirming = confirmation_form is not None and form.cleaned_data['stage'] == BookingOpportunity.Stage.CONFIRMED
        try:
            if confirming and not confirmation_form.is_valid():
                raise ValidationError('Review the gig options before confirming this opportunity.')
            with transaction.atomic():
                record = save_record(form, request.user, request.active_group, form.cleaned_data.get('revision'))
                if confirming:
                    from .scheduled_gig_views import after_save
                    from .services.gig_workflow import add_to_calendar
                    gig = BookingGig.objects.get(group=request.active_group, opportunity=record)
                    target = confirmation_form.cleaned_data['calendar']
                    if target:
                        add_to_calendar(gig, request.user, target, calendars[target])
                    return after_save(gig, confirmation_form)
            if kind in ('contacts', 'locations'):
                return redirect('booking:contact_detail' if kind == 'contacts' else 'booking:location_detail', record_id=record.pk)
            return redirect('booking:record_detail', kind=kind, record_id=record.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 409
        except IntegrityError:
            form.add_error(None, 'This change conflicts with an existing record or relationship.')
            status = 409
    location_contacts = {}
    if kind == 'opportunities':
        from .models import BookingContactLocation
        location_contacts = {str(link.location_id): {
            'name': link.contact.name, 'url': reverse('booking:contact_detail', args=[link.contact_id]),
        } for link in BookingContactLocation.objects.filter(group=request.active_group,
            contact__is_archived=False, location__is_archived=False).select_related('contact')}
    labels = {'opportunities': 'opportunity', 'artist_gigs': 'peer gig', 'artists': 'peer'}
    return render(request, 'booking/record_form.html', {'nav_active': 'booking', 'form': form, 'kind': kind,
        'record': record, 'location_contacts': location_contacts, 'confirmation_form': confirmation_form,
        'title': ('Edit ' if record_id else 'Add ') + labels.get(kind, kind.rstrip('s'))}, status=status)


def location_address(record):
    address = (record.address or record.geocoded_address or record.address_original).strip()
    for part in (record.city, record.state):
        if part and not re.search(r'(?<!\w)' + re.escape(part) + r'(?!\w)', address, re.I):
            address = f'{address}, {part}' if address else part
    return address


def related_bookings(index, **relation):
    def visible(model):
        rows = model.objects.filter(group=index.group, is_archived=False, **relation).select_related('venue', 'contact')
        return [row for row in rows.order_by('-event_date') if not index.blocked(row)]

    return {'opportunities': visible(BookingOpportunity), 'gigs': visible(BookingGig)}


def location_details(record, index):
    contact = record.contacts.filter(group=index.group, is_archived=False).first()
    host = record.host_site if record.host_site.strip().casefold() != record.name.strip().casefold() else ''
    facts = [
        ('Host venue', host), ('Capacity', record.capacity), ('Genres', record.reported_genres),
        ('Tags', record.tags), ('County', record.county), ('Region', record.region),
        ('Address status', record.address_status.replace('_', ' ').capitalize()),
        ('Last checked', record.checked_on),
    ]
    return {
        'address': location_address(record), 'street_map': location_map_data(record),
        'facts': [(label, value) for label, value in facts if value not in (None, '')],
        'contact': contact, 'contact_suppressed': contact and index.blocked(contact, sending=True),
        **related_bookings(index, venue=record),
    }


@transaction.atomic
def update_manual_outreach(request, kind, record_id, form):
    group = request.active_group
    lock_band(group)
    require_booking(request.user, group, EDIT_ROLES)
    record = get_object_or_404(record_model(kind), group=group, pk=record_id, is_archived=False)
    action = request.POST.get('action')
    if action == 'remove_outreach':
        entry_id = request.POST.get('entry', '')
        if not entry_id.isdecimal():
            return HttpResponseBadRequest('Choose a manual outreach entry.')
        entry = get_object_or_404(manual_history(group, [record], kind), pk=entry_id)
        audit(group, request.user, 'booking.manual_outreach.removed', record.identity, previous=entry.identity)
        entry.delete()
    elif action == 'log_outreach':
        if SuppressionIndex(group).blocked(record, sending=True):
            return HttpResponseBadRequest('Outreach is blocked for this record.')
        if not form.is_valid():
            return None
        if kind == 'locations':
            location, opportunity = record, None
            contact = location.contacts.filter(group=group, is_archived=False).first()
        else:
            location, opportunity, contact = record.venue, record, record.contact
        if any(item and item.group_id != group.pk for item in (location, contact)):
            raise Http404
        values = dict(group=group, location=location, opportunity=opportunity, contact=contact, **form.cleaned_data)
        if not BookingManualOutreach.objects.filter(**values).exists():
            entry = BookingManualOutreach.objects.create(**values, created_by=request.user)
            audit(group, request.user, 'booking.manual_outreach.added', record.identity, new=entry.identity)
    else:
        return HttpResponseBadRequest('Choose an outreach action.')
    return redirect(request.path + '#manual-outreach')


@login_required
@require_http_methods(['GET', 'POST'])
def record_detail(request, kind, record_id):
    role = require_booking(request.user, request.active_group)
    manual_form = None
    blacklist_form = None
    blacklisting = kind == 'locations' and request.method == 'POST' and request.POST.get('action') == 'blacklist'
    if kind == 'locations':
        blacklist_form = BlacklistForm(request.POST if blacklisting else None)
        if blacklisting and blacklist_form.is_valid():
            with transaction.atomic():
                group = request.active_group
                lock_band(group)
                require_booking(request.user, group, [BookingMembershipRole.Role.MANAGER])
                location = get_object_or_404(BookingLocation, group=group, pk=record_id, is_archived=False)
                blacklist_records(group, request.user, kind, [location], blacklist_form.cleaned_data['reason'])
            return redirect('booking:location_detail', record_id=record_id)
    if kind in ('locations', 'opportunities'):
        posting = request.method == 'POST' and not blacklisting
        manual_form = ManualOutreachForm(request.POST if posting else None)
        if posting:
            result = update_manual_outreach(request, kind, record_id, manual_form)
            if result is not None:
                return result
    elif request.method == 'POST':
        return HttpResponseNotAllowed(['GET'])
    from .services.imports import purge_messages
    purge_messages(request.active_group, expired_only=True)
    record = get_object_or_404(record_model(kind), pk=record_id, group=request.active_group)
    if getattr(record, 'deleted_at', None):
        raise Http404
    index = SuppressionIndex(request.active_group)
    related = [(field.replace('_', ' ').title(), getattr(record, field)) for field in ['venue', 'contact', 'artist'] if getattr(record, field + '_id', None)] if kind != 'opportunities' else []
    evidence = BookingEvidence.objects.filter(group=request.active_group, record_identity=record.identity).order_by('-created_at')
    links = []
    if kind in ('artists', 'locations'):
        relation = record.locations if kind == 'artists' else record.peers
        links = [row for row in relation.filter(group=request.active_group, is_archived=False).order_by('name')
            if not index.blocked(row)]
    config = BookingSettings.objects.get(group=request.active_group)
    template = 'booking/record_detail.html'
    details = {}
    if kind == 'locations':
        template = 'booking/location_detail.html'
        details = location_details(record, index)
        record.booking_contact = details['contact']
        details['blacklist_form'] = blacklist_form
    elif kind in ('contacts', 'opportunities'):
        template = 'booking/booking_detail.html'
        contact = record if kind == 'contacts' else record.contact
        if any(item and item.group_id != request.active_group.pk for item in (contact, getattr(record, 'venue', None))):
            raise Http404
        details['contact'] = contact
        details['websites'] = contact_websites(request.active_group, contact) if contact else {}
        if kind == 'contacts':
            locations = record.locations.filter(group=request.active_group, is_archived=False).order_by('name')
            for location in locations:
                location.home_distance = home_distance(config, location)
                location.blacklisted = index.blocked(location)
            details['home_distance'] = min((place.home_distance for place in locations
                if place.home_distance is not None), default=None)
            details.update(locations=locations, **related_bookings(index, contact=record))
        elif record.venue_id:
            details.update(address=location_address(record.venue), street_map=location_map_data(record.venue))
    if kind in ('locations', 'contacts', 'opportunities'):
        source_names = {'lead_import': 'Lead import', 'ai_search': 'AI research', 'geocode': 'OpenCage', 'gmail': 'Gmail'}
        for item in evidence:
            item.source_label = source_names.get(item.source_type, item.source_type.replace('_', ' ').capitalize())
            item.field_label = item.field_name.replace('_', ' ').capitalize()
        attach_activity(request.active_group, [record], kind, include_history=manual_form is not None)
        if index.blocked(record, sending=True):
            details['restriction'] = BookingSuppression.objects.filter(group=request.active_group,
                kind='identity', value=str(record.identity)).filter(Q(active=True) | Q(do_not_contact=True)).first()
    if kind != 'contacts':
        details['home_distance'] = record_distance(config, record)
    return render(request, template, {'nav_active': 'booking', 'kind': kind, 'record': record,
        'related': related, 'manual_form': manual_form, 'record_label': record_deletion.LABELS.get(kind),
        **details,
        'blocked': index.blocked(record), 'no_contact': index.blocked(record, sending=True),
        'drafts': BookingDraft.objects.filter(group=request.active_group, opportunity=record).order_by('-created_at') if kind == 'opportunities' else [],
        'can_edit': role in EDIT_ROLES and not record.is_archived,
        'is_manager': role == BookingMembershipRole.Role.MANAGER,
        'evidence': evidence, 'imported_links': links,
        'followups': BookingFollowUp.objects.filter(group=request.active_group, opportunity=record).order_by('due_date') if kind == 'opportunities' else [],
        'followup_form': FollowUpForm(auto_id='id_followup_%s'), 'merge_targets': merge_choices(record)})


@login_required
@require_http_methods(['GET', 'POST'])
@transaction.atomic
def delete_record(request, kind, record_id):
    if kind not in record_deletion.LABELS:
        raise Http404
    group = request.active_group
    posting = request.method == 'POST'
    require_booking(request.user, group, EDIT_ROLES)
    if posting:
        lock_band(group)
        require_booking(request.user, group, EDIT_ROLES)
    record = get_object_or_404(record_model(kind), group=group, pk=record_id, is_archived=False)
    impact = record_deletion.deletion_impacts(group, kind, [record.pk])[record.pk]
    error = ''
    if posting:
        if request.POST.get('confirm') != 'yes':
            return HttpResponseBadRequest('Confirm deletion first.')
        if request.POST.get('revision') != str(record.revision):
            error = 'This record changed. Review it again before deleting.'
        elif not impact['blocked']:
            record_deletion.delete_record(record, kind, request.user)
            if kind in ('contacts', 'locations'):
                return redirect('booking:' + kind)
            return redirect('booking:directory', kind=kind)
    return render(request, 'booking/record_delete.html', {'nav_active': 'booking', 'record': record,
        'kind': kind, 'label': record_deletion.LABELS[kind], 'error': error,
        **impact}, status=409 if posting else 200)


@login_required
@require_POST
def merge(request, kind, record_id):
    require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
    model = record_model(kind)
    get_object_or_404(model, group=request.active_group, pk=record_id, is_archived=False)
    target_id = request.POST.get('target', '')
    if not target_id.isdigit() or request.POST.get('confirm') != 'yes':
        return HttpResponseBadRequest('Choose a target and confirm the merge.')
    get_object_or_404(model, group=request.active_group, pk=target_id, is_archived=False)
    try:
        target = merge_records(request.active_group, request.user, kind, record_id, int(target_id))
    except (ValidationError, IntegrityError):
        return HttpResponseBadRequest('The merge conflicts with an annual edition or record identity. Review both records first.')
    return redirect('booking:record_detail', kind=kind, record_id=target.pk)


@login_required
@require_POST
def followup(request, record_id):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    form = FollowUpForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest('Provide a valid reminder date and note.')
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, EDIT_ROLES)
        opportunity = get_object_or_404(BookingOpportunity, group=request.active_group, pk=record_id, is_archived=False)
        reminder = form.save(commit=False)
        reminder.group, reminder.opportunity = request.active_group, opportunity
        reminder.save()
        audit(request.active_group, request.user, 'booking.reminder.created', reminder.pk)
    return redirect('booking:record_detail', kind='opportunities', record_id=record_id)


@login_required
@require_POST
def complete_followup(request, reminder_id):
    require_booking(request.user, request.active_group, EDIT_ROLES)
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, EDIT_ROLES)
        reminder = get_object_or_404(BookingFollowUp, group=request.active_group, pk=reminder_id,
            opportunity__group=request.active_group, opportunity__is_archived=False)
        reminder.completed = True
        reminder.save(update_fields=['completed', 'updated_at'])
        audit(request.active_group, request.user, 'booking.reminder.completed', reminder.pk)
    return redirect('booking:record_detail', kind='opportunities', record_id=reminder.opportunity_id)


def save_suppression(group, user, kind, value, reason, do_not_contact):
    row, _ = BookingSuppression.objects.get_or_create(group=group, kind=kind, value=value, defaults={'reason': reason})
    row.active, row.reason, row.created_by = True, reason, user
    row.do_not_contact = row.do_not_contact or do_not_contact
    row.resolved_at = None
    row.save()
    audit(group, user, 'booking.suppression.created', row.pk)


def blacklist_records(group, actor, kind, records, reason):
    """Caller holds the band lock. Only suppress the selected identities."""
    for record in records:
        remember_aliases(record)
        save_suppression(group, actor, BookingSuppression.Kind.IDENTITY, str(record.identity), reason, True)
    label = record_deletion.LABELS[kind]
    targets = Q(**{label + '__in': records})
    if kind == 'locations':
        targets |= Q(opportunity__venue__in=records)
    elif kind == 'contacts':
        targets |= Q(opportunity__contact__in=records)
    cancel_queued(group, BookingDraft.objects.filter(targets, group=group), label + '_blacklisted')


@login_required
@require_POST
@transaction.atomic
def bulk_records(request, kind):
    if kind not in record_deletion.LABELS:
        raise Http404
    group = request.active_group
    require_booking(request.user, group, EDIT_ROLES)
    action = request.POST.get('action')
    if action not in ('delete', 'blacklist'):
        return HttpResponseBadRequest('Choose Delete or Blacklist.')
    back = reverse('booking:directory', args=[kind]) if kind == 'opportunities' else reverse('booking:' + kind)
    if request.GET:
        back += '?' + request.GET.urlencode()
    back += '#booking-records'
    context = {'nav_active': 'booking', 'kind': kind, 'label': record_deletion.LABELS[kind],
               'action': action, 'back': back, 'stale': False}
    salt = f'booking.bulk.{group.pk}.{request.user.pk}.{kind}.{action}'
    confirming = request.POST.get('confirm') == 'yes'
    if confirming:
        try:
            reviewed = signing.loads(request.POST.get('preview', ''), salt=salt, max_age=1800)
        except signing.BadSignature:
            return render(request, 'booking/bulk_records.html', {**context, 'stale': True}, status=409)
        ids = [item[0] for item in reviewed]
        lock_band(group)
        require_booking(request.user, group, EDIT_ROLES)
    else:
        selected = request.POST.getlist('selected')
        if len(selected) == 1:
            selected = selected[0].split(',')
        size = page_size(request)
        if (not selected or (size != 'all' and len(selected) > int(size))
                or not all(re.fullmatch(r'[1-9][0-9]{0,17}', pk) for pk in selected)):
            return HttpResponseBadRequest('Select records from one page.')
        ids = list(dict.fromkeys(map(int, selected)))

    rows = record_model(kind).objects.filter(group=group, is_archived=False).select_related('group')
    if kind == 'opportunities':
        rows = rows.select_related('venue', 'contact')
    records = rows.in_bulk(ids)
    index = SuppressionIndex(group)
    if len(records) != len(ids) or any(index.blocked(row) for row in records.values()):
        return render(request, 'booking/bulk_records.html', {**context, 'stale': True}, status=409)

    impacts = record_deletion.deletion_impacts(group, kind, ids) if action == 'delete' else {}
    eligible, protected, snapshot = [], [], []
    for pk in ids:
        record = records[pk]
        impact = impacts.get(pk, {})
        if impact.get('blocked'):
            protected.append((record, impact))
            continue
        eligible.append(record)
        snapshot.append([pk, record.revision, impact.get('unsent', 0),
                         [place.pk for place in impact.get('locations', [])]])
    if confirming and reviewed != snapshot:
        return render(request, 'booking/bulk_records.html', {**context, 'stale': True}, status=409)
    form = BlacklistForm(request.POST if confirming else None) if action == 'blacklist' else None
    if confirming and (form is None or form.is_valid()):
        if action == 'delete':
            for record in eligible:
                record_deletion.delete_record(record, kind, request.user)
        else:
            blacklist_records(group, request.user, kind, eligible, form.cleaned_data['reason'])
        verb = 'Deleted' if action == 'delete' else 'Blacklisted'
        noun = context['label'] if len(eligible) == 1 else kind
        messages.success(request, f'{verb} {len(eligible)} {noun}.', extra_tags='booking-bulk')
        return redirect(back)
    return render(request, 'booking/bulk_records.html', {
        **context, 'eligible': eligible, 'protected': protected, 'form': form,
        'preview': signing.dumps(snapshot, salt=salt, compress=True) if snapshot else '',
        'unsent': sum(impacts[row.pk]['unsent'] for row in eligible) if impacts else 0,
        'unlinked': sum(len(impacts[row.pk]['locations']) for row in eligible) if impacts else 0,
    })


@login_required
@require_GET
def blacklist(request):
    group = request.active_group
    require_booking(request.user, group)
    index = SuppressionIndex(group)
    sections = []
    for kind, label in [('locations', 'Venues & locations'), ('contacts', 'Contacts'),
                        ('opportunities', 'Opportunities')]:
        records = record_model(kind).objects.filter(group=group, is_archived=False).order_by('name', 'pk')
        if kind == 'opportunities':
            records = records.select_related('venue', 'contact')
        rows = []
        for record in records.iterator() if index.active else ():
            matches = index.active_matches(record)
            if not matches:
                continue
            sources = {}
            if kind == 'opportunities':
                for linked in (record.venue, record.contact):
                    if linked:
                        for rule in index.active_matches(linked):
                            sources.setdefault(rule.pk, []).append(linked.name)
            reasons = [(rule, sources.get(rule.pk, [])) for rule in matches]
            rows.append((record, reasons))
        sections.append((kind, label, rows))
    return render(request, 'booking/blacklist.html', {'nav_active': 'booking', 'sections': sections})


@login_required
@require_http_methods(['GET', 'POST'])
def suppressions(request):
    require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
    form = SuppressionForm(request.POST if request.method == 'POST' else None,
        instance=BookingSuppression(group=request.active_group))
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            lock_band(request.active_group)
            require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
            data = form.cleaned_data
            if data['kind'] == 'identity' and not any(model.objects.filter(group=request.active_group, identity=data['value']).exists() for model in RECORDS.values()):
                raise Http404
            save_suppression(request.active_group, request.user, **data)
        return redirect('booking:suppressions')
    entries = list(BookingSuppression.objects.filter(group=request.active_group).order_by('-created_at'))
    identities = [row.value for row in entries if row.kind == 'identity']
    locations = {str(row.identity): row for row in BookingLocation.objects.filter(
        group=request.active_group, identity__in=identities).only('identity', 'name', 'deleted_at')}
    for entry in entries:
        if entry.kind == 'identity':
            entry.location = locations.get(entry.value)
    return render(request, 'booking/suppressions.html', {'nav_active': 'booking', 'form': form,
        'entries': entries})


@login_required
@require_POST
def restore_suppression(request, suppression_id):
    require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
        row = get_object_or_404(BookingSuppression, group=request.active_group, pk=suppression_id)
        row.active = False
        # Restoring visibility never clears an unsubscribe/do-not-contact flag.
        row.save(update_fields=['active'])
        audit(request.active_group, request.user, 'booking.suppression.restored', row.pk)
    return redirect('booking:suppressions')


@login_required
@require_GET
def export_records(request):
    require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
    from .services.imports import purge_messages
    purge_messages(request.active_group, expired_only=True)
    data = {kind: [dict(model_to_dict(row, exclude=['locations']), identity=str(row.identity))
        for row in model.objects.filter(group=request.active_group)] for kind, model in RECORDS.items()}
    from .models import BookingContactLocation
    data['contact_locations'] = list(BookingContactLocation.objects.filter(group=request.active_group)
        .values('contact_id', 'location_id'))
    data['peer_locations'] = list(RECORDS['artists'].objects.filter(group=request.active_group,
        locations__group=request.active_group).values(peer_id=F('pk'), location_id=F('locations__pk')))
    for label, model in [('evidence', BookingEvidence), ('suppressions', BookingSuppression), ('reminders', BookingFollowUp)]:
        data[label] = [model_to_dict(row) for row in model.objects.filter(group=request.active_group)]
    response = HttpResponse(json.dumps(data, cls=DjangoJSONEncoder, indent=2), content_type='application/json')
    response['Content-Disposition'] = 'attachment; filename="booking-records.json"'
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_POST
def resolve_opt_out(request, suppression_id):
    require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
    reason = request.POST.get('reason', '').strip()
    if request.POST.get('confirm') != 'renewed_permission' or not reason or len(reason) > 500:
        return HttpResponseBadRequest('Document the renewed contact permission and explicitly confirm resolving this opt-out.')
    with transaction.atomic():
        lock_band(request.active_group)
        require_booking(request.user, request.active_group, [BookingMembershipRole.Role.MANAGER])
        row = get_object_or_404(BookingSuppression, group=request.active_group, pk=suppression_id)
        row.do_not_contact, row.resolved_at = False, timezone.now()
        row.save(update_fields=['do_not_contact', 'resolved_at'])
        audit(request.active_group, request.user, 'booking.opt_out.resolved', row.pk, new=reason)
    return redirect('booking:suppressions')
