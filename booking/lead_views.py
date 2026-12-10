from django import forms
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
from .services.records import lock_band


class LeadForm(forms.ModelForm):
    class Meta:
        model = BookingLead
        fields = ('text',)
        labels = {'text': 'Lead'}
        widgets = {'text': forms.Textarea(attrs={'class': 'form-input', 'rows': 4})}


@login_required
@require_http_methods(['GET', 'POST'])
def leads(request):
    group = request.active_group
    require_booking(request.user, group)
    purge_messages(group, expired_only=True)
    form = LeadForm(request.POST if request.method == 'POST' else None)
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
    return render(request, 'booking/leads.html', {'nav_active': 'booking', 'form': form,
        'page': Paginator(rows, 50).get_page(request.GET.get('page')), 'queued_count': pending_leads(group).count()})
