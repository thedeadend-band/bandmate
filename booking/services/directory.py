"""Display values and sortable columns for the Booking directories."""
from urllib.parse import urlsplit

from booking.models import BookingContact, BookingEvidence
from .ai_research import valid_url


LINK_COLUMNS = {'official_url', 'social_media_url', 'contact_url'}


def web_link(value):
    url = valid_url(value)
    if not url:
        return None
    domain = urlsplit(url).hostname.removeprefix('www.')
    label = {'facebook.com': 'Facebook', 'instagram.com': 'Instagram'}.get(domain, domain)
    return {'url': url, 'label': label}


def imported_channels(group, rows):
    # Imports keep the venue's official URL separately from the contact's website.
    # Read the selected source columns once, including for existing imports.
    fields = {row.identity: {} for row in rows}
    sources = BookingEvidence.objects.filter(group=group, source_type='lead_import',
        field_name='discovery', is_archived=False, record_identity__in=fields
    ).order_by('-pk').values_list('record_identity', 'import_fields')
    for identity, data in sources.iterator():
        for key in ('official_url', 'official_website', 'social_media_url', 'contact_url'):
            if data.get(key):
                fields[identity].setdefault(key, data[key])
    return fields


def contact_websites(group, contact):
    imported = imported_channels(group, [contact])[contact.identity]
    destinations = [
        ('Booking form', contact.booking_form), ('Contact form', contact.contact_form),
        ('Contact page', imported.get('contact_url')), ('Facebook', contact.facebook),
        ('Instagram', contact.instagram), ('Social media', imported.get('social_media_url')),
        ('Website', contact.website), ('Official website', imported.get('official_url') or imported.get('official_website')),
    ]
    links = {}
    for label, value in destinations:
        link = web_link(value)
        if link:
            links.setdefault(link['url'], label)
    return links


def digital_channels(contact, imported):
    """One destination per icon, with the preferred available channel first."""
    preference = contact.contact_preference
    choices = BookingContact.Preference
    forms = {
        choices.ARTIST_FORM: valid_url(contact.booking_form),
        choices.GENERAL_FORM: valid_url(contact.contact_form),
        choices.CONTACT_PAGE: valid_url(imported.get('contact_url')),
    }
    social = (valid_url(imported.get('social_media_url')) or valid_url(contact.facebook)
              or valid_url(contact.instagram))
    # A website alone is not a contact channel. Imports can also store a
    # form or social profile here, identified by the saved preference.
    site = web_link(contact.website)
    if site and site['url'] not in forms.values():
        if site['label'] in ('Facebook', 'Instagram') or preference == choices.OFFICIAL_SOCIAL:
            social = social or site['url']
        elif preference in forms and not forms[preference]:
            forms[preference] = site['url']

    channels = []
    if contact.email.strip():
        channels.append({'kind': 'email', 'label': 'Email', 'url': 'mailto:' + contact.email.strip(),
                         'preferred': preference in (choices.ARTIST_EMAIL, choices.PUBLIC_EMAIL)})
    if forms[choices.ARTIST_FORM]:
        channels.append({'kind': 'booking_form', 'label': choices.ARTIST_FORM.label,
                         'url': forms[choices.ARTIST_FORM], 'preferred': preference == choices.ARTIST_FORM})
    # A general contact form and an imported contact page share the contact-card icon.
    general = (choices.GENERAL_FORM, choices.CONTACT_PAGE)
    page = preference if preference in general and forms[preference] else next(
        (key for key in general if forms[key]), None)
    if page:
        channels.append({'kind': 'contact_page', 'label': choices(page).label, 'url': forms[page],
                         'preferred': preference in general})
    if social:
        channels.append({'kind': 'social', 'label': 'Social media', 'url': social,
                         'preferred': preference == choices.OFFICIAL_SOCIAL})
    return sorted(channels, key=lambda channel: not channel['preferred'])


def attach_contact_channels(group, rows, suppressions=None):
    """Campaign audiences have already excluded contacts on hold."""
    imported = imported_channels(group, (row.booking_contact for row in rows if row.booking_contact))
    for row in rows:
        contact = row.booking_contact
        row.contact_channels = digital_channels(contact, imported[contact.identity]) if contact else []
        row.contact_on_hold = bool(contact and (contact.contact_preference == BookingContact.Preference.HOLD
            or (suppressions and (suppressions.blocked(contact, sending=True) or suppressions.blocked(row, sending=True)))))


def contact_links(group, rows):
    fields = imported_channels(group, rows)
    for row in rows:
        data = fields[row.identity]
        official = data.get('official_url') or data.get('official_website')
        if not official:
            official = next((place.website for place in row.locations.all() if place.website
                and place.group_id == group.pk and not place.is_archived), '')
        contact = data.get('contact_url') or row.contact_form or row.booking_form
        if not contact and official and row.website != official:
            contact = row.website
        if not official and row.website != contact:
            official = row.website
        row.official_link = web_link(official)
        row.contact_link = web_link(contact)
        row.social_links = []
        for value in (data.get('social_media_url'), row.facebook, row.instagram):
            link = web_link(value)
            if link and link not in row.social_links:
                row.social_links.append(link)


def link_key(link):
    return (link['label'].casefold(), link['url'].casefold()) if link else None


LOCATION_COLUMNS = {
    'name': ('Name', lambda row: row.name),
    'type': ('Type', lambda row: row.get_location_type_display()),
    'city': ('City / state', lambda row: row.city_state),
    'capacity': ('Capacity', lambda row: row.capacity),
    'contact': ('Contact', lambda row: row.booking_contact.name if row.booking_contact else None),
    'contact_info': ('Contact Info', lambda row: len(row.contact_channels)),
}
CONTACT_COLUMNS = {
    'name': ('Name', lambda row: row.name),
    'email': ('Email', lambda row: row.email),
    'phone': ('Phone', lambda row: ''.join(c for c in row.phone if c.isdigit())),
    'preference': ('Preference', lambda row: row.get_contact_preference_display()),
    'official_url': ('Official website', lambda row: link_key(row.official_link)),
    'social_media_url': ('Social media', lambda row: tuple(map(link_key, row.social_links))),
    'contact_url': ('Contact page', lambda row: link_key(row.contact_link)),
}


def sort_directory(rows, kind, params, home_configured):
    columns = (LOCATION_COLUMNS if kind == 'locations' else CONTACT_COLUMNS).copy()
    columns['last_contacted'] = ('Date Last Contacted', lambda row: row.last_contacted)
    if home_configured:
        columns['distance'] = ('From home' if kind == 'locations' else 'Nearest location', lambda row: row.home_distance)
    sort = params.get('sort')
    if sort not in columns:
        sort = 'name'
    descending = params.get('dir') == 'desc'
    key = columns[sort][1]
    # Start with the stable name order. Keep missing values last in either direction.
    populated, missing = [], []
    for row in rows:
        value = key(row)
        if value in (None, '', ()):
            missing.append(row)
        else:
            populated.append((value.casefold() if isinstance(value, str) else value, row))
    populated.sort(key=lambda pair: pair[0], reverse=descending)
    rows[:] = [row for _, row in populated] + missing
    headers = [{'key': field, 'label': label, 'next_dir': 'desc' if field == sort and not descending else 'asc'}
        for field, (label, _) in columns.items()]
    return {'headers': headers, 'sort': sort, 'direction': 'desc' if descending else 'asc'}
