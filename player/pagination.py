"""Pagination for record lists, including independent tables on the same page."""
from urllib.parse import urlencode

from django.core.paginator import Paginator


PAGE_SIZES = ('10', '25', '50', '100', 'all')
DEFAULT_SIZE = '25'


def page_size(request, name='per_page'):
    value = request.GET.get(name, '').lower()
    return value if value in PAGE_SIZES else DEFAULT_SIZE


def table_page(request, rows, key='', anchor='', params=None):
    prefix = f'{key}_' if key else ''
    number_key, size_key = prefix + 'page', prefix + 'per_page'
    size = page_size(request, size_key)
    limit = max(1, len(rows)) if size == 'all' else int(size)
    page = Paginator(rows, limit).get_page(request.GET.get(number_key))
    # Only carry filters and other tables' page controls across GET requests.
    if params is None:
        params = {name: value for name, value in request.GET.items()
                  if name.endswith('_page') or name in ('miles', 'sort', 'direction', 'status')}
    filters = {k: v for k, v in params.items() if v and k not in (number_key, size_key)}
    query = dict(filters)
    if size_key in request.GET:
        query[size_key] = size
    page.size = size
    page.size_key = size_key
    page.filters = filters
    page.query = urlencode(query)
    page.anchor = '#' + anchor if anchor else ''

    def url(number):
        return '?' + urlencode({number_key: number, **query}) + page.anchor

    page.previous_url = url(page.previous_page_number()) if page.has_previous() else ''
    page.next_url = url(page.next_page_number()) if page.has_next() else ''
    return page
