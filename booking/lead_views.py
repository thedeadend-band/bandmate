from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from player.group_permissions import audit
from .models import BookingLead
from .permissions import require_booking
from .services.ai_research import pending_leads
from .services.imports import purge_messages
from .services.lead_import import PREFERRED_COLUMNS, column_choices, import_records, queue_export, read_export, select_columns
from .services.records import lock_band


class LeadForm(forms.ModelForm):
    class Meta:
        model = BookingLead
        fields = ('text',)
        labels = {'text': 'Lead'}
        widgets = {'text': forms.Textarea(attrs={'class': 'form-input', 'rows': 4})}


class LeadImportForm(forms.Form):
    export = forms.FileField(label='CSV or JSON file', widget=forms.FileInput(attrs={'accept': '.csv,.json'}))
    destination = forms.ChoiceField(choices=[('review', 'Review peers, locations and opportunities'),
        ('direct', 'Import directly (skip Review)'),
        ('queue', 'Research these leads with Lead Search')])

    def clean_export(self):
        return read_export(self.cleaned_data['export'])


@login_required
@require_http_methods(['GET', 'POST'])
def leads(request):
    group = request.active_group
    require_booking(request.user, group)
    purge_messages(group, expired_only=True)
    action = request.POST.get('action')
    importing = action in ('preview_import', 'import', 'confirm_import')
    form = LeadForm(request.POST if request.method == 'POST' and not importing else None)
    import_form = LeadImportForm(request.POST if importing else None, request.FILES if importing else None)
    entries = None
    salt = f'booking.lead-import.{group.pk}.{request.user.pk}'
    if action == 'confirm_import':
        import_form = LeadImportForm()
        try:
            preview = signing.loads(request.POST.get('preview', ''), salt=salt, max_age=1800)
        except signing.BadSignature:
            messages.error(request, 'This preview has expired or changed. Choose the file again.', extra_tags='lead-import')
            return redirect('booking:leads')
        destination = preview['destination']
        entries = select_columns(preview['rows'], request.POST.getlist('columns'))
    elif import_form.is_valid():
        entries = import_form.cleaned_data['export']
        destination = import_form.cleaned_data['destination']
        choices = column_choices(entries)
        directory_export = any(isinstance(row, dict) and ('peer_id' in row or 'lead_id' in row) for row in entries)
        if action == 'preview_import' or destination == 'direct':
            preview = signing.dumps({'destination': destination, 'rows': entries}, salt=salt, compress=True)
            return render(request, 'booking/import_columns.html', {'nav_active': 'booking', 'preview': preview,
                'preferred_columns': PREFERRED_COLUMNS, 'select_all': destination == 'queue' and not directory_export,
                'filename': request.FILES['export'].name, 'row_count': len(entries), 'choices': choices,
                'destination': destination, 'peer_file': any(isinstance(row, dict) and 'peer_id' in row for row in entries)})
        if directory_export:
            entries = select_columns(entries, PREFERRED_COLUMNS)
    if entries is not None:
        try:
            with transaction.atomic():
                lock_band(group)
                require_booking(request.user, group)
                if destination in ('review', 'direct'):
                    result = import_records(group, request.user, entries, direct=destination == 'direct')
                else:
                    added = queue_export(group, request.user, entries)
                    result = f'{added} lead{"s" if added != 1 else ""} queued. {len(entries) - added} duplicate rows skipped.'
                audit(group, request.user, 'booking.leads.imported', destination,
                    new=f'{len(entries)} rows submitted')
        except ValidationError as exc:
            if action == 'confirm_import':
                messages.error(request, ' '.join(exc.messages), extra_tags='lead-import')
                return redirect('booking:leads')
            import_form.add_error('export', exc)
        else:
            messages.success(request, result, extra_tags='lead-import')
            return redirect('booking:leads')
    if form.is_valid():
        with transaction.atomic():
            lock_band(group)
            require_booking(request.user, group)
            lead = form.save(commit=False)
            lead.group, lead.submitted_by = group, request.user
            lead.save()
            audit(group, request.user, 'booking.lead.queued', lead.pk)
        return redirect('booking:leads')
    rows = BookingLead.objects.filter(group=group).order_by(F('processed_at').desc(nulls_first=True), 'pk')
    return render(request, 'booking/leads.html', {'nav_active': 'booking', 'form': form, 'import_form': import_form,
        'page': Paginator(rows, 50).get_page(request.GET.get('page')), 'queued_count': pending_leads(group).count()})
