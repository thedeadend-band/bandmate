from datetime import datetime

from django import template
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html

from player.user_display import user_display_name


register = template.Library()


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
