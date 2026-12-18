import re
from django import forms
from django.core.validators import validate_email
from .models import BookingContact, BookingEmailTemplate, BookingDraft
from .record_choices import enable_record_search
from .services.email_html import clean_body

PLACEHOLDERS = {'band_name', 'band_website', 'venue_name', 'event_name', 'organizer_name', 'prior_contact_context',
    'year', 'epk_url', 'available_dates', 'contact_name'}
PATTERN = re.compile(r'{{\s*([a-z_]+)\s*}}')


def validate_template(text):
    names = set(PATTERN.findall(text))
    if names - PLACEHOLDERS or '{{' in PATTERN.sub('', text) or '}}' in PATTERN.sub('', text):
        raise forms.ValidationError('Use only the documented placeholders; template code is not supported.')
    return text


def clean_rich_body(form, *, template=False):
    data = form.cleaned_data
    if data.get('is_html') and 'body' in data:
        try:
            data['body'] = clean_body(data['body'], template=template)
            if template:
                validate_template(data['body'])
        except forms.ValidationError as exc:
            form.add_error('body', exc)


class MessageForm(forms.Form):
    subject = forms.CharField(max_length=300, validators=[validate_template])
    body = forms.CharField(max_length=12000, widget=forms.Textarea(attrs={'data-rich-body': 'template'}),
                           validators=[validate_template])
    is_html = forms.BooleanField(required=False, widget=forms.HiddenInput)

    def clean(self):
        super().clean()
        clean_rich_body(self, template=True)

    def clean_subject(self):
        value = self.cleaned_data['subject']
        if '\n' in value or '\r' in value:
            raise forms.ValidationError('Use a single-line subject.')
        return value


class TemplateForm(MessageForm):
    name = forms.CharField(max_length=200)
    category = forms.ChoiceField(label='Location type', choices=BookingEmailTemplate._meta.get_field('category').choices)
    revision = forms.IntegerField(required=False, widget=forms.HiddenInput)
    field_order = ['name', 'category', 'subject', 'body']


class ComposeForm(forms.Form):
    contact = forms.ModelChoiceField(queryset=BookingContact.objects.none())
    template = forms.ModelChoiceField(queryset=BookingEmailTemplate.objects.none(), required=False)
    epk_url = forms.URLField(required=False, max_length=1000, label='EPK link')
    available_dates = forms.CharField(required=False, max_length=1000)

    def __init__(self, *args, group, location_type=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['contact'].queryset = BookingContact.objects.filter(group=group, is_archived=False).exclude(email='')
        enable_record_search(self.fields['contact'])
        self.fields['template'].queryset = BookingEmailTemplate.objects.filter(group=group, is_archived=False)
        if location_type:
            self.fields['template'].queryset = self.fields['template'].queryset.filter(category=location_type)


def addresses(value):
    items = [v.strip().lower() for v in value.split(',') if v.strip()]
    if len(items) > 4 or len(items) != len(set(items)):
        raise forms.ValidationError('Use at most four distinct addresses, separated by commas.')
    for address in items:
        validate_email(address)
        if '\n' in address or '\r' in address:
            raise forms.ValidationError('Invalid address.')
    return items


class DraftForm(forms.ModelForm):
    cc = forms.CharField(required=False, max_length=1000)
    bcc = forms.CharField(required=False, max_length=1000)
    revision = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.campaign_id:
            self.fields['to'].disabled = True
            del self.fields['cc'], self.fields['bcc']

    class Meta:
        model = BookingDraft
        fields = ['to', 'cc', 'bcc', 'subject', 'body', 'is_html']
        widgets = {'body': forms.Textarea(attrs={'rows': 14, 'data-rich-body': 'draft'}),
                   'is_html': forms.HiddenInput}

    def clean_cc(self):
        return addresses(self.cleaned_data['cc'])

    def clean_bcc(self):
        return addresses(self.cleaned_data['bcc'])

    def clean_subject(self):
        value = self.cleaned_data['subject']
        if '\r' in value or '\n' in value:
            raise forms.ValidationError('Use a single-line subject.')
        return value

    def clean(self):
        data = super().clean()
        clean_rich_body(self)
        recipients = [data.get('to', '').lower(), *data.get('cc', []), *data.get('bcc', [])]
        if len(recipients) != len(set(recipients)):
            raise forms.ValidationError('Do not repeat recipients between To, Cc and Bcc.')
        return data
