import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.utils import timezone

from .models import BookingLocation, BookingEmailTemplate
from .outreach_forms import MessageForm


class AudienceFilter(forms.Form):
    type = forms.ChoiceField(label='Location type', required=False,
        choices=[('', 'All types'), *BookingLocation.Type.choices])
    miles = forms.DecimalField(label='Within miles of home', required=False, min_value=0, decimal_places=2,
        widget=forms.NumberInput(attrs={'placeholder': 'Any distance'}))
    contacted = forms.ChoiceField(label='Date last contacted', required=False, choices=[
        ('', 'Any time'), ('never', 'Never contacted'), ('before', 'Before'), ('since', 'On or after')])
    date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    zone = forms.CharField(required=False, max_length=100, widget=forms.HiddenInput)

    def clean_zone(self):
        try:
            return ZoneInfo(self.cleaned_data['zone'] or 'UTC')
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError('Choose a valid time zone.') from None

    def clean(self):
        data = super().clean()
        if data.get('contacted') in ('before', 'since') and not data.get('date'):
            self.add_error('date', 'Choose a contact date.')
        return data

    def matches(self, location):
        data = self.cleaned_data
        if data['type'] and location.location_type != data['type']:
            return False
        if data['miles'] is not None and (location.home_distance is None or location.home_distance > float(data['miles'])):
            return False
        when = location.last_contacted
        if data['contacted'] == 'never':
            return when is None
        if data['contacted']:
            if not when:
                return False
            day = location.last_manual.contacted_on if location.last_manual else timezone.localdate(when, data['zone'])
            return day < data['date'] if data['contacted'] == 'before' else day >= data['date']
        return True


class CampaignForm(forms.Form):
    operation_key = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)
    name = forms.CharField(label='Campaign name', required=False, max_length=200,
        widget=forms.TextInput(attrs={'placeholder': 'e.g. Summer 2027 bookings'}))
    year = forms.IntegerField(min_value=1900, max_value=2200, initial=lambda: timezone.localdate().year)
    available_dates = forms.CharField(required=False, max_length=1000)
    prior_contact_context = forms.CharField(required=False, max_length=1000)
    action = forms.ChoiceField(choices=[('draft', 'Create drafts'), ('send', 'Review and send')])

    def __init__(self, data, *, group, locations, **kwargs):
        super().__init__(data, **kwargs)
        self.selected = set(data.getlist('locations')) if data is not None else set()
        self.targets = [row for row in locations if str(row.pk) in self.selected]
        templates = BookingEmailTemplate.objects.filter(group=group, is_archived=False).order_by('name')
        self.template_fields = []
        for kind, label in BookingLocation.Type.choices:
            options = [(row.pk, row.name) for row in templates if row.category == kind]
            if options:
                key = 'template_' + kind
                self.fields[key] = forms.ChoiceField(label=label, choices=[('', 'Write a message'), *options], required=False)
                self.template_fields.append((kind, self[key]))
        self.use_custom = any(not data.get('template_' + row.location_type) for row in self.targets)
        self.message = MessageForm(data if self.use_custom else None, use_required_attribute=False,
            initial=data.dict() if data is not None else None)

    def clean(self):
        data = super().clean()
        if not self.selected:
            raise forms.ValidationError('Select at least one location.')
        if len(self.targets) != len(self.selected):
            raise forms.ValidationError('A selected location is no longer available. Review the recipients.')
        by_email = {}
        for row in self.targets:
            email = row.booking_contact.email.strip().lower()
            if email in by_email:
                raise forms.ValidationError(f'{by_email[email]} and {row.name} share {email}. Select one location per address.')
            by_email[email] = row.name
        if self.use_custom and not self.message.is_valid():
            raise forms.ValidationError('Complete the message for locations without a selected template.')
        return data
