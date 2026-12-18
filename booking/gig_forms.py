import uuid
from django import forms
from django.urls import reverse
from django.utils.html import format_html
from calendar_integrations.models import GroupCalendarRole
from player.group_permissions import role_for
from player.models import Setlist
from .models import BookingGig
from .record_forms import OpportunityForm


class GigPlanForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    setlist = forms.ModelChoiceField(queryset=Setlist.objects.none(), required=False,
        label='Gig setlist', help_text='Link an existing setlist without changing its songs, owner or date.')
    notes = forms.CharField(required=False, max_length=5000, label='Private gig preparation notes',
        widget=forms.Textarea(attrs={'rows': 4}))

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['setlist'].queryset = Setlist.objects.filter(group=group).order_by('name', 'pk')


class RehearsalForm(forms.Form):
    revision = forms.IntegerField(min_value=0, initial=0, widget=forms.HiddenInput)
    creation_key = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)
    date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}),
        help_text='Appears as a day reminder in Booking Calendar milestones.')
    focus = forms.CharField(max_length=2000, label='Practice focus', widget=forms.Textarea(attrs={'rows': 3}))
    setlist = forms.ModelChoiceField(queryset=Setlist.objects.none(), required=False,
        help_text='Optional practice setlist. Changing the gig setlist does not change this selection.')

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['setlist'].queryset = Setlist.objects.filter(group=group).order_by('name', 'pk')


class GigCalendarForm(forms.Form):
    calendar = forms.ChoiceField(required=False, label='Add to calendar')
    create_setlist = forms.BooleanField(required=False, label='Create a setlist after saving')

    def set_calendars(self, calendars, request):
        self.fields['calendar'].choices = [('', 'No calendar')] + [
            (key, calendar.name) for key, calendar in calendars.items()
        ]
        if not calendars:
            role = role_for(GroupCalendarRole, request.user, request.active_group)
            if role == GroupCalendarRole.Role.MANAGER:
                hint = format_html(
                    'No calendar is ready for gigs. Open <a href="{}" target="_blank" rel="noopener">Manage Calendars</a> '
                    'to enable editing, then reload this form. You can also save the gig now and add it to a calendar later.',
                    reverse('calendar_integrations:sources'))
            elif role == GroupCalendarRole.Role.EDITOR:
                hint = 'Ask a calendar manager to enable editing on a calendar for this band.'
            else:
                hint = 'Ask a calendar manager for the Calendar editor role to add gigs to calendars.'
            self.fields['calendar'].help_text = hint


class GigForm(OpportunityForm, GigCalendarForm):
    creation_key = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput, required=False)

    class Meta(OpportunityForm.Meta):
        model = BookingGig
        fields = [field for field in OpportunityForm.Meta.fields if field != 'stage']
