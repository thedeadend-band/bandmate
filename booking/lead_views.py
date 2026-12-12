from django import forms
from django.contrib import messages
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
from .services.lead_import import import_for_review, queue_export, read_export
from .services.records import lock_band


class LeadForm(forms.ModelForm):
    class Meta:
        model = BookingLead
        fields = ('text',)
        labels = {'text': 'Lead'}
        widgets = {'text': forms.Textarea(attrs={'class': 'form-input', 'rows': 4})}


class LeadImportForm(forms.Form):
    export = forms.FileField(label='CSV or JSON file', widget=forms.FileInput(attrs={'accept': '.csv,.json'}))
    destination = forms.ChoiceField(choices=[('review', 'Review sourced events and locations'),
        ('queue', 'Research these leads with Lead Search')])

    def clean_export(self):
        return read_export(self.cleaned_data['export'])


@login_required
@require_http_methods(['GET', 'POST'])
def leads(request):
    group = request.active_group
    require_booking(request.user, group)
    purge_messages(group, expired_only=True)
    importing = request.method == 'POST' and request.POST.get('action') == 'import'
    form = LeadForm(request.POST if request.method == 'POST' and not importing else None)
    import_form = LeadImportForm(request.POST if importing else None, request.FILES if importing else None)
    if import_form.is_valid():
        entries = import_form.cleaned_data['export']
        try:
            with transaction.atomic():
                lock_band(group)
                require_booking(request.user, group)
                if import_form.cleaned_data['destination'] == 'review':
                    result = import_for_review(group, request.user, entries)
                else:
                    added = queue_export(group, request.user, entries)
                    result = f'{added} lead{"s" if added != 1 else ""} queued. {len(entries) - added} duplicate rows skipped.'
                audit(group, request.user, 'booking.leads.imported', import_form.cleaned_data['destination'],
                    new=f'{len(entries)} rows submitted')
        except ValidationError as exc:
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
