from django.utils.formats import date_format

from .models import BookingContact, BookingLocation, BookingOpportunity


def location_label(location):
    city = ', '.join(part for part in (location.city, location.state) if part)
    return f'{location.name} · {city}' if city else location.name


def contact_label(contact):
    return f'{contact.name} · {contact.email}' if contact.email else contact.name


def opportunity_label(opportunity):
    when = date_format(opportunity.event_date, 'n/j/Y') if opportunity.event_date else opportunity.event_year
    return f'{opportunity.name} · {when}'


def merge_choices(record):
    """Load just the columns needed by the merge picker, even for large directories."""
    model = type(record)
    options = model.objects.filter(group_id=record.group_id, is_archived=False).exclude(
        pk=record.pk).order_by('name', 'pk')
    fields, label = {
        BookingContact: (('email',), contact_label),
        BookingLocation: (('city', 'state'), location_label),
        BookingOpportunity: (('event_date', 'event_year'), opportunity_label),
    }.get(model, ((), str))
    for target in options.only('name', *fields):
        yield target.pk, label(target)


def enable_record_search(field):
    """Enhance a scoped model field without changing its choices or selection rules."""
    if field.queryset.model == BookingLocation:
        field.label_from_instance = location_label
        field.widget.template_name = 'booking/widgets/location_select.html'
    elif field.queryset.model == BookingContact:
        field.label_from_instance = contact_label
        field.widget.template_name = 'booking/widgets/contact_select.html'
