from django import template
from django.utils.safestring import mark_safe
from booking.services.email_html import sanitize

register = template.Library()


@register.filter
def email_html(value):
    return mark_safe(sanitize(value))
