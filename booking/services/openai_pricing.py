"""Standard text-token prices from OpenAI's public pricing table."""
import re
from http.client import HTTPException
from urllib.request import ProxyHandler, Request, build_opener

from django.core import signing
from django.core.cache import cache
from django.utils import timezone

from calendar_integrations.services.google import NoRedirect, ProviderError
from .budgets import allowed_models, amount

PRICING_URL = 'https://developers.openai.com/api/docs/pricing.md'
CACHE_KEY = 'booking:openai-standard-pricing:v1'
CACHE_SECONDS = 3600
MAX_BYTES = 256 * 1024


def parse_catalog(markdown, version):
    standard = markdown.partition('### Standard pricing data\n')[2].split('\n### ', 1)[0]
    rates = {}
    input_column = output_column = None
    for line in standard.splitlines():
        if not line.startswith('|'):
            continue
        cells = [cell.strip() for cell in line.strip('|').split('|')]
        if cells[0] == 'Model':
            # Booking's context limits stay within standard short-context rates.
            columns = ('Short context input', 'Short context output') if 'Short context input' in cells else ('Input', 'Output')
            input_column, output_column = (cells.index(column) if column in cells else None for column in columns)
            continue
        if input_column is None or output_column is None or len(cells) <= max(input_column, output_column):
            continue
        model = cells[0].partition(' (')[0].strip('`')
        prices = cells[input_column], cells[output_column]
        if not re.fullmatch(r'[\w.:-]+', model, re.ASCII) or not all(re.fullmatch(r'\$\d+(?:\.\d+)?', price) for price in prices):
            continue
        try:
            inputs, outputs = (amount(price[1:]) for price in prices)
        except ValueError:
            continue
        if min(inputs, outputs) > 0:
            rates[model] = {'input': str(inputs), 'output': str(outputs), 'version': version}
    return rates


def catalog():
    cached = cache.get(CACHE_KEY)
    if cached is not None:
        return cached
    try:
        request = Request(PRICING_URL, headers={'Accept': 'text/markdown', 'Accept-Encoding': 'identity'})
        with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=5) as response:
            raw = response.read(MAX_BYTES + 1)
        rates = parse_catalog(raw.decode(), f'openai-standard-{timezone.now().date()}') if len(raw) <= MAX_BYTES else {}
    except (OSError, ValueError, HTTPException):
        rates = {}
    cache.set(CACHE_KEY, rates, CACHE_SECONDS if rates else 60)
    return rates


def saved_pricing(config, model):
    from .extraction import pricing
    if model in allowed_models(config):
        try:
            return pricing(config, model=model)
        except ProviderError:
            pass
    return None


def quote_salt(group_id, model):
    return f'booking.openai-pricing.{group_id}.{model}'


def signed_quote(group_id, model, rates):
    return signing.dumps(rates, salt=quote_salt(group_id, model))


def quoted_pricing(group_id, model, quote):
    try:
        return signing.loads(quote, salt=quote_salt(group_id, model), max_age=CACHE_SECONDS)
    except signing.BadSignature:
        return None
