import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django import forms
from django.forms.utils import from_current_timezone
from django.utils import timezone as django_timezone
from .services.ai_research import MAX_TARGET_RESULTS
from .services.records import canonical_url


class AutomationForm(forms.Form):
    enabled = forms.BooleanField(required=False, label='Enable automated runs')
    interval_days = forms.TypedChoiceField(choices=[(1, 'Daily'), (7, 'Weekly'), (30, 'Every 30 days')],
        coerce=int, label='Frequency', initial=7)
    next_due = forms.DateTimeField(required=False, label='Next Run',
        help_text='Times use your browser’s time zone (UTC without JavaScript). Leave blank to run as soon as possible.',
        input_formats=['%Y-%m-%dT%H:%M'],
        widget=forms.DateTimeInput(format='%Y-%m-%dT%H:%M', attrs={'type': 'datetime-local'}))
    budget_usd = forms.DecimalField(min_value=Decimal('0.01'), max_digits=8, decimal_places=2,
        label='Dollar limit per run (USD)', initial='1.00')
    browser_timezone = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        enabled = self.fields['enabled'].to_python(self['enabled'].value())
        for name in ('interval_days', 'next_due', 'budget_usd'):
            self.fields[name].disabled = not enabled
        if not self.is_bound and self.initial.get('next_due'):
            self.fields['next_due'].widget.attrs['data-scheduled-time'] = self.initial['next_due'].isoformat()

    def clean(self):
        values = super().clean()
        next_due = values.get('next_due')
        if not values.get('enabled') or next_due is None:
            return values
        zone_name = values.get('browser_timezone') or 'UTC'
        try:
            if len(zone_name) > 100:
                raise ValueError
            zone = ZoneInfo(zone_name)
        except (ValueError, ZoneInfoNotFoundError):
            self.add_error('next_due', 'Your browser’s time zone could not be read.')
            return values
        try:
            with django_timezone.override(zone):
                next_due = from_current_timezone(next_due.replace(tzinfo=None))
        except forms.ValidationError:
            self.add_error('next_due', 'Choose a time outside the daylight saving time change.')
            return values
        if next_due <= django_timezone.now():
            self.add_error('next_due', 'Choose a future date and time.')
        else:
            values['next_due'] = next_due
        return values


class GmailImportForm(forms.Form):
    start_date = forms.DateField(initial=date(2024, 1, 1), widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    keywords = forms.CharField(max_length=300, initial='booking gig festival concert entertainment')
    max_messages = forms.IntegerField(min_value=1, max_value=100, initial=50)
    retention_days = forms.IntegerField(min_value=1, max_value=365, initial=90)

    def clean(self):
        values = super().clean()
        if values.get('start_date') and values.get('end_date') and values['end_date'] < values['start_date']:
            raise forms.ValidationError('The end date must follow the start date.')
        keywords = values.get('keywords', '').split()
        if not keywords or len(keywords) > 20 or any(not re.fullmatch(r'[\w@.-]{1,50}', word, flags=re.ASCII) for word in keywords):
            raise forms.ValidationError('Use up to 20 simple keywords separated by spaces. Gmail operators are not accepted.')
        return values

    def scope(self):
        values = self.cleaned_data
        start = int(datetime.combine(values['start_date'], time.min, timezone.utc).timestamp())
        end = int(datetime.combine(values['end_date'] + timedelta(days=1), time.min, timezone.utc).timestamp())
        query = 'after:' + str(start - 1) + ' before:' + str(end) + ' {' + ' '.join(values['keywords'].split()) + '}'
        return {'start_date': values['start_date'].isoformat(), 'end_date': values['end_date'].isoformat(),
                'query': query, 'keywords': values['keywords'], 'max_messages': values['max_messages'],
                'retention_days': values['retention_days'], 'ai_processing': False}


class DiscoveryForm(forms.Form):
    url = forms.URLField(max_length=1000, label='Public organizer, venue or event URL')

    def clean_url(self):
        url = canonical_url(self.cleaned_data['url'])
        if not url.startswith('https://'):
            raise forms.ValidationError('Use a public HTTPS URL.')
        return url


class URLSearchForm(DiscoveryForm):
    url = forms.URLField(max_length=1000, label='Public page URL', help_text='Enter a public HTTPS page to analyze.')


class ResultTargetForm(forms.Form):
    target = forms.IntegerField(min_value=1, max_value=MAX_TARGET_RESULTS, required=False)


class SearchForm(forms.Form):
    query = forms.CharField(max_length=500, help_text='Public places, event categories or artists only. Do not include private correspondence.')
    category = forms.ChoiceField(choices=[('opportunities', 'Venues and opportunities'), ('artists', 'Public artist gig pages')])
    limit = forms.IntegerField(min_value=1, max_value=10, initial=5)

    def clean_query(self):
        value = ' '.join(self.cleaned_data['query'].split())
        if len(value.split()) > 60:
            raise forms.ValidationError('Use at most 60 words.')
        return value


class GeocodeForm(forms.Form):
    query = forms.CharField(max_length=400, label='Public address or place')
    venue = forms.ModelChoiceField(queryset=None, required=False, label='Existing location',
        help_text='Leave blank to update the band’s search center.')

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import BookingLocation
        self.fields['venue'].queryset = BookingLocation.objects.filter(group=group, is_archived=False)
