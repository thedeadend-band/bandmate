from django import forms
from .models import BookingSettings
from .services.records import canonical_url


class BandWebsiteForm(forms.ModelForm):
    band_website = forms.URLField(max_length=1000, required=False, assume_scheme='https',
        label='Website URL', widget=forms.URLInput(attrs={'placeholder': 'https://yourband.com'}))

    class Meta:
        model = BookingSettings
        fields = ['band_website']

    def clean_band_website(self):
        url = self.cleaned_data['band_website']
        return canonical_url(url) if url else ''


class HomeBaseForm(forms.ModelForm):
    class Meta:
        model = BookingSettings
        fields = ['home_latitude', 'home_longitude', 'outreach_radius_miles']
        labels = {'outreach_radius_miles': 'Maximum outreach distance (miles)'}
        help_texts = {'outreach_radius_miles': 'Leave blank for unlimited distance. A limit requires a mapped '
            'opportunity and an in-range booking contact for each recipient, including Cc and Bcc.'}

    def clean(self):
        values = super().clean()
        latitude, longitude = values.get('home_latitude'), values.get('home_longitude')
        if (latitude is None) != (longitude is None):
            raise forms.ValidationError('Enter both home coordinates or leave both blank.')
        if latitude is None and values.get('outreach_radius_miles') is not None:
            raise forms.ValidationError('Enter home coordinates to set an outreach distance.')
        return values


class BookingProfileForm(forms.ModelForm):
    class Meta:
        model = BookingSettings
        fields = ['search_center', 'radius_miles', 'genres', 'search_latitude', 'search_longitude', 'excluded_cities', 'target_years']
        labels = {'search_center': 'Search location', 'radius_miles': 'Radius (straight-line miles)'}
        widgets = {
            'search_center': forms.TextInput(attrs={'class': 'form-input'}),
            'genres': forms.TextInput(attrs={'class': 'form-input'}),
            'radius_miles': forms.NumberInput(attrs={'class': 'form-input'}),
        }
        help_texts = {'search_latitude': 'Enter known coordinates or leave blank to look them up after saving.',
            'excluded_cities': 'Comma-separated city names. These are flagged in ranking and can be filtered out.',
            'target_years': 'Comma-separated years, such as 2026,2027. Historical editions remain separate.'}

    def clean(self):
        cleaned = super().clean()
        if (cleaned.get('search_latitude') is None) != (cleaned.get('search_longitude') is None):
            raise forms.ValidationError('Provide both center coordinates, or neither.')
        years = cleaned.get('target_years', '').strip()
        if years:
            parts = [part.strip() for part in years.split(',')]
            if len(parts) > 10 or any(not part.isdigit() or not 1900 <= int(part) <= 2200 for part in parts):
                raise forms.ValidationError('Enter up to ten valid target years separated by commas.')
            cleaned['target_years'] = ','.join(str(year) for year in sorted({int(part) for part in parts}))
        else:
            cleaned['target_years'] = self.instance.target_years
        return cleaned


class OpenAIKeyForm(forms.Form):
    api_key = forms.CharField(max_length=512, strip=True, widget=forms.PasswordInput(
        render_value=False, attrs={'class': 'form-input', 'autocomplete': 'new-password'}),
        help_text='Stored encrypted for this band. It will not be displayed again.')
    project_label = forms.CharField(max_length=120, required=False,
        widget=forms.TextInput(attrs={'class': 'form-input'}), help_text='A label for your records; this does not verify OpenAI project ownership.')
    project_id = forms.CharField(max_length=120, required=False, widget=forms.TextInput(attrs={'class': 'form-input'}),
        help_text='Optional project identifier for your records. The API key determines access.')

    def clean_api_key(self):
        value = self.cleaned_data['api_key']
        if not value.startswith('sk-') or len(value) < 20 or any(char.isspace() for char in value):
            raise forms.ValidationError('Enter a valid OpenAI API key.')
        return value


class AIPolicyForm(forms.ModelForm):
    ai_model = forms.ChoiceField(required=False, label='Model',
        widget=forms.Select(attrs={'aria-describedby': 'booking-model-rate'}))
    pricing_quote = forms.CharField(required=False, max_length=1024, widget=forms.HiddenInput)

    class Meta:
        model = BookingSettings
        fields = ['ai_enabled', 'ai_model', 'monthly_budget_usd', 'daily_request_limit', 'max_output_tokens']
        labels = {'monthly_budget_usd': 'Monthly estimated cost limit (USD)', 'daily_request_limit': 'Daily request limit (UTC)'}

    def __init__(self, *args, credential=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.imported_pricing = None
        self.key_validated = bool(credential and credential.key_ciphertext and credential.test_status == 'succeeded')
        models = credential.available_models if self.key_validated else []
        self.fields['ai_model'].choices = [('', 'Choose a model')] + [(model, model) for model in models]
        if not self.is_bound:
            self.initial['ai_enabled'] = self.key_validated and self.instance.ai_enabled
        elif not self.data.get('ai_enabled'):
            for name in ('ai_model', 'monthly_budget_usd', 'daily_request_limit', 'max_output_tokens'):
                self.fields[name].disabled = True
            # The old value may no longer be available after rotating a key.
            if self.instance.ai_model and self.instance.ai_model not in models:
                self.fields['ai_model'].choices += [(self.instance.ai_model, self.instance.ai_model)]
        for field in self.fields.values():
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-input'

    def clean(self):
        from .services.openai_pricing import quoted_pricing, saved_pricing
        cleaned = super().clean()
        if not cleaned.get('ai_enabled'):
            return cleaned
        if not self.key_validated:
            self.add_error('ai_enabled', 'Validate the saved API key before enabling AI.')
            return cleaned

        if cleaned.get('monthly_budget_usd') == 0:
            self.add_error('monthly_budget_usd', 'Enter a monthly budget greater than $0.')
        if cleaned.get('daily_request_limit') == 0:
            self.add_error('daily_request_limit', 'Enter a daily request limit of at least 1.')
        model = cleaned.get('ai_model')
        if model == '':
            self.add_error('ai_model', 'Choose an OpenAI model.')
        elif model and not saved_pricing(self.instance, model):
            self.imported_pricing = quoted_pricing(self.instance.group_id, model, cleaned.get('pricing_quote', ''))
            if self.imported_pricing is None:
                self.add_error('ai_model', 'Select the model again to load its rates, or add pricing for this model manually.')
        return cleaned


class GmailSendingForm(forms.ModelForm):
    class Meta:
        model = BookingSettings
        fields = ['gmail_daily_send_limit']
        labels = {'gmail_daily_send_limit': 'Daily email limit'}
        widgets = {'gmail_daily_send_limit': forms.NumberInput(attrs={'min': 1})}
        help_texts = {'gmail_daily_send_limit': 'Maximum emails for this band in a rolling 24 hours. '
            'Campaigns and individual emails share this allowance. Drafts do not count until sent. '
            'Matched manual sends count once synced. BandMate cannot prevent sends made directly in Gmail.'}


class GmailOAuthClientForm(forms.Form):
    client_id = forms.CharField(label='Gmail OAuth client ID', max_length=512,
        widget=forms.TextInput(attrs={'class': 'form-input', 'autocomplete': 'off'}))
    client_secret = forms.CharField(label='Gmail OAuth client secret', max_length=512, required=False,
        widget=forms.PasswordInput(attrs={'class': 'form-input', 'autocomplete': 'new-password'}),
        help_text='Leave blank to retain the saved secret for this client ID.')
    redirect_uri = forms.URLField(label='Gmail OAuth redirect URI', max_length=1000,
        widget=forms.URLInput(attrs={'class': 'form-input'}),
        help_text='Enter the exact callback registered in Google Cloud, ending in /booking/gmail/callback/.')
    generation = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, *args, connection=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection = connection
        self.initial.update(
            client_id=connection.oauth_client_id if connection else '',
            redirect_uri=connection.oauth_redirect_uri if connection else '',
            generation=connection.generation if connection else 0,
        )

    def clean_redirect_uri(self):
        from .services.connections import valid_gmail_redirect
        value = self.cleaned_data['redirect_uri']
        if not valid_gmail_redirect(value):
            raise forms.ValidationError('Use the HTTPS Gmail callback URL, or an HTTP loopback callback in local development.')
        return value

    def clean(self):
        data = super().clean()
        if not data.get('client_secret') and (
            not self.connection or not self.connection.oauth_secret_ciphertext
            or self.connection.oauth_client_id != data.get('client_id')
        ):
            self.add_error('client_secret', 'Enter the secret for this OAuth client ID.')
        return data


class ProviderCredentialForm(forms.Form):
    api_key = forms.CharField(max_length=512, required=False,
        widget=forms.PasswordInput(attrs={'class': 'form-input', 'autocomplete': 'new-password'}),
        help_text='Leave blank to keep the saved key.')
    daily_limit = forms.IntegerField(min_value=0, max_value=1000000,
        widget=forms.NumberInput(attrs={'class': 'form-input'}), help_text='Use zero to pause lookups.')
    remove_key = forms.BooleanField(required=False, label='Remove key and disable this provider')
    generation = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, *args, credential=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.credential = credential
        self.initial.update(daily_limit=credential.daily_limit if credential else 0,
                            generation=credential.generation if credential else 0)

    def clean(self):
        data = super().clean()
        key = data.get('api_key', '')
        if key and any(char.isspace() for char in key):
            self.add_error('api_key', 'Enter the API key without spaces.')
        if key and data.get('remove_key'):
            self.add_error('remove_key', 'Choose whether to save or remove the key.')
        if data.get('daily_limit') and not data.get('remove_key') and not key and not (
                self.credential and self.credential.key_ciphertext):
            self.add_error('api_key', 'Enter an API key to enable this provider.')
        return data


class ModelPricingForm(forms.Form):
    models = forms.CharField(label='Allowed models and pricing', max_length=16000, required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 4}),
        help_text='One model per line as model ID, input USD per million tokens, output USD per million tokens, pricing version. Leave blank to inherit server settings.')

    def __init__(self, *args, config, **kwargs):
        super().__init__(*args, **kwargs)
        prices = config.ai_model_pricing
        if prices is not None:
            self.initial['models'] = '\n'.join(f"{model}, {rate['input']}, {rate['output']}, {rate['version']}"
                for model, rate in prices.items())

    def clean_models(self):
        from .services.budgets import amount
        prices = {}
        for number, line in enumerate(self.cleaned_data['models'].splitlines(), 1):
            if not line.strip():
                continue
            try:
                model, input_price, output_price, version = (item.strip() for item in line.split(','))
                if (not model or len(model) > 120 or any(char.isspace() for char in model)
                        or not version or len(version) > 100 or model in prices):
                    raise ValueError
                inputs, outputs = amount(input_price), amount(output_price)
                if min(inputs, outputs) <= 0:
                    raise ValueError
                prices[model] = {'input': str(inputs), 'output': str(outputs), 'version': version}
            except ValueError:
                raise forms.ValidationError(f'Line {number} needs a unique model ID, two positive prices, and a version.')
        return prices or None
