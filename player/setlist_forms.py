from django import forms
from django.db.models import Q

from booking.models import BookingGig


class SetlistDetailsForm(forms.Form):
    name = forms.CharField(max_length=255, required=False)
    date = forms.DateField(required=False)
    gig = forms.ModelChoiceField(queryset=BookingGig.objects.none(), required=False)

    def __init__(self, *args, group, setlist=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['gig'].queryset = BookingGig.objects.filter(group=group).filter(
            Q(cancelled_at__isnull=True) | Q(pk=setlist.gig_id if setlist else None)
        ).select_related('venue').order_by('-event_date', 'name')

    def clean(self):
        values = super().clean()
        gig, name = values.get('gig'), values.get('name')
        if gig:
            values.update(use_gig_name=not name, name=name or gig.setlist_name, date=gig.event_date)
        elif not name and not self.has_error('gig'):
            self.add_error('name', 'Setlist name is required.')
        else:
            values['use_gig_name'] = False
        return values

    def setlist_values(self):
        return {key: self.cleaned_data[key] for key in ('name', 'date', 'gig', 'use_gig_name')}
