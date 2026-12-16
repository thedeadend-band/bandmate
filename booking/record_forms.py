from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django import forms
from django.utils import timezone
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models.functions import Lower
from .models import (BookingLocation, BookingContact, BookingContactLocation, BookingOpportunity, BookingFollowUp,
                     BookingSuppression, BookingArtistReference, BookingArtistGig, BookingManualOutreach)
from .services.records import canonical_url, normalized


class LocationBlacklistForm(forms.Form):
    reason = forms.CharField(max_length=1000, widget=forms.Textarea(attrs={
        'class': 'form-input', 'rows': 3, 'placeholder': 'Why should this location be excluded from outreach?'}))


class ManualOutreachForm(forms.Form):
    contacted_on = forms.DateField(label='Outreach date',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}))
    channel = forms.ChoiceField(label='Method', choices=BookingManualOutreach.Channel.choices)
    note = forms.CharField(label='Note (optional)', max_length=500, required=False,
        widget=forms.TextInput(attrs={'placeholder': 'e.g. Messaged the booker on Instagram'}))
    zone = forms.CharField(required=False, max_length=100, widget=forms.HiddenInput)

    def clean(self):
        values = super().clean()
        values['zone'] = values.get('zone') or 'UTC'
        try:
            zone = ZoneInfo(values['zone'])
        except (ValueError, ZoneInfoNotFoundError):
            raise forms.ValidationError('Your time zone could not be read. Reload and try again.') from None
        day = values.get('contacted_on')
        if day and day > timezone.localdate(timezone=zone):
            self.add_error('contacted_on', 'Choose today or an earlier date.')
        return values


class RecordForm(forms.ModelForm):
    revision = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.group = group
        for name, field in self.fields.items():
            if isinstance(field, forms.ModelChoiceField):
                field.queryset = field.queryset.filter(group_memberships__group=group, is_active=True).distinct() if field.queryset.model == User else field.queryset.filter(group=group, is_archived=False)
            if isinstance(field, forms.DateField):
                field.widget = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs['rows'] = 4
            field.widget.attrs['class'] = 'form-input'
        self.initial['revision'] = self.instance.revision

    def clean_website(self):
        value = self.cleaned_data.get('website', '')
        return canonical_url(value) if value else ''


COMMON = ['name', 'city', 'website', 'tags', 'notes']


class ContactForm(RecordForm):
    locations = forms.ModelMultipleChoiceField(queryset=BookingLocation.objects.none(), required=False,
        help_text='Select one or more locations. Use Command on Mac or Ctrl on Windows to select multiple.')

    class Meta:
        model = BookingContact
        fields = ['name', 'website', 'tags', 'notes', 'email', 'phone', 'contact_preference', 'booking_form',
            'contact_form', 'facebook', 'instagram', 'email_source_url', 'phone_source_url', 'checked_on', 'locations']

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, group=group, **kwargs)
        self.fields['locations'].queryset = BookingLocation.objects.filter(group=group, is_archived=False).exclude(
            pk__in=BookingContactLocation.objects.filter(group=group).exclude(contact_id=self.instance.pk).values('location_id')
        ).order_by('name')
        if self.instance.pk:
            self.initial['locations'] = self.instance.locations.filter(group=group, is_archived=False)


class LocationContactSelect(forms.Select):
    template_name = 'booking/widgets/location_contact_select.html'


class LocationContactChoice(forms.ModelChoiceField):
    widget = LocationContactSelect

    def label_from_instance(self, contact):
        return f'{contact.name} · {contact.email}' if contact.email else contact.name


class LocationForm(RecordForm):
    contact = LocationContactChoice(
        queryset=BookingContact.objects.order_by(Lower('name'), Lower('email'), 'pk'),
        required=False, label='Booking contact', empty_label='No booking contact')

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, group=group, **kwargs)
        if self.instance.pk and 'contact' not in self.initial:
            self.initial['contact'] = BookingContactLocation.objects.filter(group=group, location=self.instance).values_list('contact_id', flat=True).first()

    def clean_contact(self):
        if self.instance.pk and 'contact' not in self.data:
            return self.fields['contact'].queryset.filter(pk=self.initial.get('contact')).first()
        return self.cleaned_data['contact']

    class Meta:
        model = BookingLocation
        fields = ['name', 'location_type', 'host_site', 'address', 'city', 'state', 'county', 'region', 'website',
            'capacity', 'reported_genres', 'tags', 'notes', 'contact', 'longitude', 'latitude', 'address_original',
            'geocoded_address', 'address_status', 'location_evidence', 'checked_on']


class OpportunityForm(RecordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['response_status'].required = False
        self.fields['venue'].required = self.fields['event_date'].required = True

    def clean(self):
        values = super().clean()
        if values.get('event_date'):
            self.instance.event_year = values['event_date'].year
        location = values.get('venue')
        if location:
            contact = location.contacts.filter(group=self.instance.group, is_archived=False).first()
            if contact is None:
                self.add_error('venue', 'Choose a location with a booking contact.')
            else:
                self.instance.contact = contact
        return values

    def clean_response_status(self):
        return self.cleaned_data.get('response_status') or 'unknown'

    class Meta:
        model = BookingOpportunity
        fields = ['name', 'notes', 'venue', 'stage',
            'priority', 'event_date', 'application_url', 'application_open_date', 'verified_deadline', 'deadline_source',
            'deadline_excerpt', 'prior_booking', 'response_status', 'history_evidence', 'expected_fee', 'fee_evidence']
        labels = {'venue': 'Location', 'deadline_source': 'Application dates source', 'deadline_excerpt': 'Application dates excerpt'}
        help_texts = {'verified_deadline': 'Use only a published deadline for this event cycle.',
            'application_open_date': 'Use only a published opening date, with source evidence below.',
            'deadline_excerpt': 'Quote the source text identifying the opening date or deadline and relevant application cycle.'}


class ArtistForm(RecordForm):
    class Meta:
        model = BookingArtistReference
        fields = COMMON + ['genres', 'watchlist_group', 'aliases', 'base_or_region', 'fit', 'schedule_url', 'locations']


class ArtistGigForm(RecordForm):
    class Meta:
        model = BookingArtistGig
        fields = COMMON + ['artist', 'venue', 'event_date', 'source_excerpt']


FORMS = {'locations': LocationForm, 'contacts': ContactForm, 'opportunities': OpportunityForm, 'artists': ArtistForm, 'artist_gigs': ArtistGigForm}


class FollowUpForm(forms.ModelForm):
    class Meta:
        model = BookingFollowUp
        fields = ['due_date', 'note']
        widgets = {'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-input'}),
                   'note': forms.TextInput(attrs={'class': 'form-input'})}


class SuppressionForm(forms.ModelForm):
    def validate_unique(self):
        # The service intentionally reactivates an existing normalized rule.
        pass
    class Meta:
        model = BookingSuppression
        fields = ['kind', 'value', 'reason', 'do_not_contact']
        help_texts = {'value': 'Email, domain, exact URL, record UUID, or name|city.',
                     'do_not_contact': 'Keeps outreach blocked even if this blacklist entry is restored.'}

    def clean(self):
        values = super().clean()
        kind, value = values.get('kind'), values.get('value', '').strip()
        if kind == 'url':
            value = canonical_url(value)
        elif kind == 'email':
            forms.EmailField().clean(value)
            value = value.lower()
        elif kind == 'domain':
            import re
            if not re.fullmatch(r'[A-Za-z0-9.-]+\.[A-Za-z]{2,63}', value):
                raise ValidationError('Enter a domain without a URL path or email address.')
            value = value.lower().strip('.')
        elif kind == 'identity':
            import uuid
            try:
                value = str(uuid.UUID(value))
            except ValueError:
                raise ValidationError('Enter a valid record UUID.') from None
        else:
            if '|' not in value:
                raise ValidationError('Use name|city for a name match.')
            value = '|'.join(normalized(part) for part in value.split('|', 1))
        values['value'] = value
        return values
