from django import template
from django.utils.safestring import mark_safe
from booking.services.email_html import sanitize
from booking.services.contact_sync import sync_status

register = template.Library()
register.simple_tag(sync_status)


@register.filter
def email_html(value):
    return mark_safe(sanitize(value))
