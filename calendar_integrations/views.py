import uuid
import hashlib
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from booking.permissions import can_manage_connections
from player.group_permissions import audit, change_role
from .forms import LocalCalendarForm
from .models import BandmateLocalCalendar, ConnectedCalendar, GroupCalendarRole, CalendarWriteOperation
from .permissions import require_calendar_manager, GOOGLE_EVENT_WRITE_SCOPE, GOOGLE_WRITER_ROLES
from .services.google import GoogleCalendarClient, lock_calendar_oauth
from .services.google_mutations import finish, process_operation


@login_required
@require_http_methods(['GET', 'POST'])
def sources(request):
    group = request.active_group
    require_calendar_manager(request.user, group)
    form = LocalCalendarForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            require_calendar_manager(request.user, group)
            source = form.save(commit=False)
            source.group = group
            source.save()
            audit(group, request.user, 'calendar.local.created', source.pk,
                  new=source.write_enabled)
        return redirect('calendar_integrations:sources')
    google_calendars = ConnectedCalendar.objects.filter(account__group=group).select_related('account')
    latest = CalendarWriteOperation.objects.filter(group=group, action='enable').values(
        'google_calendar_id').annotate(last_id=Max('pk')).values('last_id')
    checks = {op.google_calendar_id: op for op in CalendarWriteOperation.objects.filter(pk__in=latest)}
    for calendar in google_calendars:
        calendar.verification = calendar.failed_check = None
        check = checks.get(calendar.pk)
        if check and check.expected_version == str(calendar.policy_version):
            if check.status in ('pending', 'processing'):
                calendar.verification = check
                calendar.can_check_now = not check.retry_at or check.retry_at <= timezone.now()
            elif check.status != 'succeeded' and not calendar.write_enabled:
                calendar.failed_check = check
        calendar.needs_consent = (not calendar.account.is_connected or not calendar.account.refresh_ciphertext
                                  or GOOGLE_EVENT_WRITE_SCOPE not in calendar.account.granted_scopes)
        calendar.google_read_only = bool(calendar.access_role and calendar.access_role not in GOOGLE_WRITER_ROLES)
    return render(request, 'calendar_integrations/sources.html', {
        'form': form, 'local_calendars': BandmateLocalCalendar.objects.filter(group=group),
        'google_calendars': google_calendars,
        'can_manage_gmail': can_manage_connections(request.user, group),
        'nav_active': 'calendar',
    })


@login_required
@require_POST
def write_mode(request, kind, source_id):
    group = request.active_group
    require_calendar_manager(request.user, group)
    value = request.POST.get('write_enabled')
    if value not in ('true', 'false'):
        return HttpResponseBadRequest('Choose an explicit write mode.')
    if kind == 'google' and value == 'true':
        return enable_google_editing(request, source_id)
    with transaction.atomic():
        require_calendar_manager(request.user, group)
        if kind == 'local':
            source = get_object_or_404(BandmateLocalCalendar, pk=source_id, group=group)
        elif kind == 'google':
            source = get_object_or_404(ConnectedCalendar, pk=source_id, account__group=group)
            for op in CalendarWriteOperation.objects.filter(group=group, google_calendar=source,
                    action='enable', status__in=['pending', 'processing']):
                finish(op, 'failed', 'policy_changed')
        else:
            raise Http404
        old = source.write_enabled
        source.write_enabled = value == 'true'
        source.policy_version += 1
        source.save(update_fields=['write_enabled', 'policy_version', 'updated_at'])
        if old != source.write_enabled:
            audit(group, request.user, f'calendar.{kind}.write_mode', source.pk,
                  old, source.write_enabled)
    return redirect('calendar_integrations:sources')


def enable_google_editing(request, source_id):
    group = request.active_group
    settings_url = reverse('calendar_integrations:sources') + f'#google-calendar-{source_id}'
    with transaction.atomic():
        lock_calendar_oauth(group.pk)
        require_calendar_manager(request.user, group)
        source = get_object_or_404(ConnectedCalendar.objects.select_related('account'),
            pk=source_id, account__group=group, is_enabled=True)
        account = source.account
        if not account.is_connected or not account.refresh_ciphertext or GOOGLE_EVENT_WRITE_SCOPE not in account.granted_scopes:
            audit(group, request.user, 'calendar.google.write_enable_blocked', source.pk)
            return HttpResponseBadRequest('Authorize event editing for this Google account first.')
        if source.write_enabled or request.POST.get('policy_version', str(source.policy_version)) != str(source.policy_version):
            return redirect(settings_url)
        pending = CalendarWriteOperation.objects.filter(group=group, google_calendar=source, action='enable',
            expected_version=str(source.policy_version), status__in=['pending', 'processing'])
        if 'verification_id' in request.POST:
            # A stale browser tab must not recreate a completed or cancelled check.
            check_id = request.POST['verification_id']
            operation = pending.filter(pk=check_id).first() if check_id.isdigit() else None
            if not operation:
                return redirect(settings_url)
        else:
            operation = pending.order_by('-pk').first()
            if not operation:
                key = uuid.uuid4()
                operation = CalendarWriteOperation.objects.create(group=group, actor=request.user, key=key,
                    fingerprint=hashlib.sha256(str(key).encode()).hexdigest(), google_calendar=source,
                    action='enable', expected_version=str(source.policy_version))
    if request.POST.get('verify_now') == 'yes':
        # Only the permission lookup runs here, outside the transaction. Event
        # writes and scheduled retries are still handled by sync_google_calendars.
        process_operation(operation, GoogleCalendarClient(account, timeout=6))
        return redirect(settings_url)
    return redirect('calendar_events:operation', operation_id=operation.pk)


@login_required
@require_http_methods(['GET', 'POST'])
def roles(request):
    group = request.active_group
    require_calendar_manager(request.user, group)
    error = None
    if request.method == 'POST':
        membership_id = request.POST.get('membership', '')
        if not membership_id.isdigit():
            error = 'Choose a band member.'
        else:
            try:
                change_role(GroupCalendarRole, group, request.user,
                            int(membership_id), request.POST.get('role', ''))
                return redirect('calendar_integrations:roles')
            except ValidationError as exc:
                error = '; '.join(exc.messages)
    return render(request, 'calendar_integrations/roles.html', {
        'members': group.memberships.select_related('user', 'calendar_role').order_by('user__username'),
        'role_choices': GroupCalendarRole.Role.choices, 'error': error, 'nav_active': 'calendar',
    })
