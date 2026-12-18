from datetime import datetime

from django import template
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html

from player.pagination import DEFAULT_SIZE, PAGE_SIZES, table_page
from player.user_display import user_display_name


register = template.Library()
register.simple_tag(table_page)


@register.inclusion_tag('player/pagination.html')
def pagination(page, label):
    return {'page': page, 'label': label, 'sizes': PAGE_SIZES,
            'size': page.size if page is not None else DEFAULT_SIZE}


@register.filter
def display_name(user):
    return user_display_name(user)


@register.simple_tag
def local_timestamp(value):
    if not isinstance(value, datetime):
        return ''
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_default_timezone())
    return format_html('<time datetime="{}" data-local-time>{} {}</time>',
        value.isoformat(timespec='milliseconds'), date_format(value, 'DATETIME_FORMAT'), value.tzname())
