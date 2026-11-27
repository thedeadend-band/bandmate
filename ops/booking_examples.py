"""Fictional South Sound records for the isolated local test launcher."""

from datetime import date, timedelta

from django.utils import timezone

from booking.models import (
    BookingArtistGig, BookingArtistReference, BookingCandidate, BookingContact, BookingContactLocation,
    BookingDraft, BookingEmailTemplate, BookingEvidence, BookingFollowUp, BookingGigPlan, BookingLocation,
    BookingOpportunity, BookingRehearsal, BookingResearchRun, BookingSettings, BookingSuppression,
)
from booking.services.gig_workflow import promote
from booking.services.outreach import compose, save_template
from booking.services.records import digest, remember_aliases
from player.models import Setlist, SetlistEntry


def seed_booking_examples(band, manager, today, song_name):
    locations = {}
    for key, name, kind, address, city, latitude, longitude, tags, notes in [
        ('copperline', 'Copperline Listening Room', 'venue', '415 Foundry Court', 'Tacoma', '47.244910', '-122.437660',
         'listening room, indoor, all ages', '110 seats. House PA and four monitor mixes; bands bring backline.'),
        ('tideflats', 'Tideflats Night Market', 'event', '220 Dockworks Lane', 'Tacoma', '47.252410', '-122.422310',
         'outdoor, night market, family friendly', 'Two 45-minute sets on the courtyard stage. Load in via the south gate.'),
        ('valley-junction', 'Valley Junction Arts & Music Fair', 'festival', '85 Millwheel Plaza', 'Puyallup',
         '47.188860', '-122.292460', 'outdoor, festival, local artists', 'Three stages with local acts. The North Stage has covered power and a 45-minute changeover.'),
        ('cedar-run', 'Cedar Run Summer Concerts', 'concert_series', '170 Meadow Lantern Drive', 'Kent',
         '47.384550', '-122.220310', 'parks, concert series, summer', 'Wednesday evening concerts run June through August. Organizer supplies staging and a sound tech.'),
        ('soundside', 'Soundside Arts Cooperative Courtyard', 'other', '330 Lantern Row', 'Tacoma',
         '47.261120', '-122.473210', 'arts cooperative, courtyard, community', 'The cooperative hosts occasional acoustic showcases. Outdoor sound ends at 8 p.m.'),
    ]:
        location, _ = BookingLocation.objects.get_or_create(group=band, name=name, defaults={
            'location_type': kind, 'address': address, 'city': city, 'state': 'WA', 'website': f'https://{key}.example.invalid/',
            'latitude': latitude, 'longitude': longitude, 'tags': tags, 'notes': notes,
            'location_evidence': f'Fictional fixture pin in {city}, WA for local map testing.',
        })
        locations[key] = location
        remember_aliases(location)

    contacts = {}
    for key, name, phone, tags, notes, assignments in [
        ('mara.ellison', 'Mara Ellison', '253-555-0114', 'talent buyer, Tacoma',
         'Books indie and Americana shows. Include a live video and projected draw.', ('copperline', 'soundside')),
        ('rowan.vega', 'Rowan Vega', '253-555-0126', 'production, stage logistics',
         'Confirms load-in, channel counts, and weather plans for the courtyard stage.', ('tideflats',)),
        ('diego.mercer', 'Diego Mercer', '253-555-0138', 'festival booking, Puyallup',
         'Reviews original local acts for the North Stage. Applications go through the festival portal.', ('valley-junction',)),
        ('lena.park', 'Lena Park', '253-555-0147', 'concert programming, Kent',
         'Requests a family-friendly 60-minute set and links to two live performances.', ('cedar-run',)),
        ('avery.monroe', 'Avery Monroe', '253-555-0153', 'community arts, acoustic',
         'Coordinates quarterly acoustic showcases and confirms courtyard availability.', (),),
    ]:
        website = locations[assignments[0]].website + 'booking' if assignments else 'https://soundside.example.invalid/booking'
        contact, _ = BookingContact.objects.get_or_create(group=band, email=f'{key}@southsound.example.invalid', defaults={
            'name': name, 'phone': phone, 'website': website, 'tags': tags, 'notes': notes,
        })
        contacts[key] = contact
        remember_aliases(contact)
        for assigned in assignments:
            BookingContactLocation.objects.get_or_create(group=band, contact=contact, location=locations[assigned])

    gig_date = today + timedelta(days=14)
    support_date = today + timedelta(days=42)
    support_date += timedelta(days=(4 - support_date.weekday()) % 7)
    festival_date = date(today.year, 7, 18)
    if festival_date < today + timedelta(days=90):
        festival_date = festival_date.replace(year=festival_date.year + 1)
    festival_date += timedelta(days=(5 - festival_date.weekday()) % 7)
    concert_date = festival_date + timedelta(days=7 + (2 - festival_date.weekday()) % 7)
    deadline = festival_date - timedelta(days=45)
    opens = deadline - timedelta(days=45)
    deadline_excerpt = (f'The {festival_date.year} North Stage performer application opens {opens.isoformat()} '
                        f'and closes {deadline.isoformat()} at 5 p.m. Pacific.')
    opportunity_rows = [
        ('copperline', 'Copperline Friday Support Slot', 'mara.ellison', support_date, 'qualified', {
            'priority': 3,
            'notes': 'Opening slot on a three-band bill. Confirm backline sharing and door split.',
        }),
        ('tideflats', 'Tideflats Night Market Courtyard Stage', 'rowan.vega', gig_date, 'confirmed', {
            'notes': 'Arrival 4:30 p.m., line check 5:15 p.m., first set 6:00 p.m.',
            'expected_fee': '650.00', 'fee_evidence': 'The fictional settlement sheet lists a $650 flat band fee.',
        }),
        ('valley-junction', 'Valley Junction Fair North Stage Applications', 'diego.mercer', festival_date, 'researching', {
            'priority': 3,
            'notes': 'Prepare a 45-minute set, a live performance video, and a current stage plot.',
            'application_url': locations['valley-junction'].website + 'apply',
            'application_open_date': opens, 'verified_deadline': deadline,
            'deadline_source': locations['valley-junction'].website + 'performer-guidelines', 'deadline_excerpt': deadline_excerpt,
        }),
        ('cedar-run', 'Cedar Run Wednesday Concert Booking', 'lena.park', concert_date, 'ready_to_contact', {
            'notes': 'Offer two dates and confirm whether the city supplies drum hardware.',
        }),
        ('soundside', 'Soundside Courtyard Acoustic Showcase', 'mara.ellison', today + timedelta(days=35), 'discovered', {
            'notes': 'Consider an acoustic trio with a compact setup and an early finish.',
        }),
    ]
    opportunities = {}
    for key, name, contact, event_date, stage, details in opportunity_rows:
        venue = locations[key]
        opportunity, _ = BookingOpportunity.objects.get_or_create(group=band, name=name, defaults={
            'venue': venue, 'contact': contacts[contact], 'event_year': event_date.year, 'event_date': event_date, 'stage': stage, **details,
        })
        opportunities[key] = opportunity
        remember_aliases(opportunity)

    festival = opportunities['valley-junction']
    if festival.verified_deadline:
        BookingEvidence.objects.get_or_create(group=band, record_identity=festival.identity, field_name='verified_deadline',
            defaults={'source_type': 'manual', 'source_ref': festival.deadline_source, 'excerpt': festival.deadline_excerpt,
                      'content_hash': digest(festival.deadline_excerpt), 'event_year': festival.event_year})
    BookingFollowUp.objects.get_or_create(group=band, opportunity=opportunities['copperline'],
        note='Confirm the load-in window and whether a shared drum kit is available.', defaults={'due_date': today + timedelta(days=3)})
    BookingFollowUp.objects.get_or_create(group=band, opportunity=festival,
        note='Check performer eligibility and gather the live video links.', defaults={'due_date': today + timedelta(days=7)})

    gig = opportunities['tideflats']
    scheduled = promote(gig, manager)
    setlist, _ = Setlist.objects.get_or_create(group=band, name='Tideflats Night Market — Courtyard Set',
        defaults={'owner': manager, 'date': gig.event_date, 'gig': scheduled})
    SetlistEntry.objects.get_or_create(setlist=setlist, position=0, defaults={'song_name': song_name})
    BookingGigPlan.objects.get_or_create(group=band, opportunity=gig, defaults={
        'setlist': setlist, 'notes': 'Use the south gate. Bring two DI boxes and keep guitar amps off the deck if there is rain.',
    })
    BookingRehearsal.objects.get_or_create(group=band, opportunity=gig, focus='Run the opener and transitions without breaks.',
        defaults={'date': today + timedelta(days=5), 'setlist': setlist})

    BookingSettings.objects.filter(group=band, epk_url='').update(
        epk_url='https://southsound-band.example.invalid/press-kit')
    for key, name, body in [
        ('copperline', 'Listening room support inquiry', 'Could we send you a short live clip and discuss a 45-minute support set?'),
        ('tideflats', 'Market stage production check-in', 'Could we confirm load-in, the line check, and the rain plan?'),
        ('valley-junction', 'Festival performer application inquiry', 'Could you confirm the North Stage set length and performer materials?'),
        ('cedar-run', 'Summer concert series availability', 'We can put together a 60-minute all-ages set. Are you reviewing acts for the summer series?'),
        ('soundside', 'Acoustic showcase inquiry', 'Would an acoustic trio work for an early evening slot in the courtyard?'),
    ]:
        template = BookingEmailTemplate.objects.filter(group=band, name=name).first()
        if not template:
            template = save_template(band, manager, {'name': name, 'category': locations[key].location_type,
                'subject': '{{band_name}} for {{event_name}}',
                'body': 'Hi {{contact_name}},\n\n' + body + '\n\nPress kit and live clips: {{epk_url}}\n\nThanks,\n{{band_name}}'})
        opportunity = opportunities[key]
        if key in ('copperline', 'valley-junction', 'cedar-run') and not BookingDraft.objects.filter(group=band, opportunity=opportunity).exists():
            compose(band, manager, opportunity, {'contact': opportunity.contact, 'template': template})

    for artist_name, city, genre, key, show, days_ago in [
        ('Harbor Relay', 'Tacoma', 'Indie rock, power pop', 'copperline', 'South Sound Songwriters Night', 24),
        ('Juniper Static', 'Puyallup', 'Americana, alt-country', 'valley-junction', 'Valley Junction Autumn Showcase', 51),
    ]:
        website = f"https://{artist_name.lower().replace(' ', '-')}.example.invalid/"
        artist, _ = BookingArtistReference.objects.get_or_create(group=band, name=artist_name, defaults={
            'city': city, 'website': website, 'genres': genre, 'tags': 'South Sound, regional touring',
            'notes': 'Plays small rooms and outdoor community bills across the South Sound.',
        })
        remember_aliases(artist)
        BookingArtistGig.objects.get_or_create(group=band, artist=artist, name=show, defaults={
            'venue': locations[key], 'city': locations[key].city, 'event_date': today - timedelta(days=days_ago),
            'website': website + 'shows', 'source_excerpt': f'{artist_name} appeared on the {show} bill.',
        })

    BookingSuppression.objects.get_or_create(group=band, kind='email', value='submissions@shoreline-showcase.example.invalid',
        defaults={'reason': 'Organizer requested that bookings go through its application form.', 'created_by': manager,
                  'active': True, 'do_not_contact': True})
    seed_review_examples(band, manager, festival_date)


def seed_review_examples(band, manager, event_date):
    source = 'https://daybreak-arts.example.invalid/performers'
    quote = 'Daybreak Yard Sessions hosts local musicians on Saturdays. Sydney Bell coordinates performer inquiries.'
    location = {'name': 'Daybreak Yard Sessions', 'location_type': 'concert_series', 'city': 'Tacoma', 'state': 'WA',
                'website': source, 'tags': 'outdoor, summer', 'notes': 'Saturday shows with acoustic and full-band slots.'}
    contact = {'name': 'Sydney Bell', 'email': 'sydney@daybreak-arts.example.invalid',
               'phone': '253-555-0162', 'website': source, 'tags': 'concert programming'}
    rows = [
        (location['name'], {'kind': 'location', 'locations': [location], 'contact': contact}),
        (contact['name'], {'kind': 'contact', 'locations': [location], 'contact': contact}),
        ('Glass Ferry', {'kind': 'peer', 'city': 'Tacoma', 'genres': 'Indie rock, dream pop',
                         'website': 'https://glass-ferry.example.invalid/'}),
        ('Daybreak Saturday Series Performer Call', {'kind': 'opportunity', 'city': 'Tacoma',
            'event_year': str(event_date.year), 'event_date': event_date.isoformat(), 'application_url': source,
            'locations': [location], 'contact': contact, 'notes': 'Include a live clip and artist availability.'}),
    ]
    now = timezone.now()
    run, _ = BookingResearchRun.objects.get_or_create(group=band, kind='ai_url', scope_hash=digest('local-test:' + source),
        defaults={'actor': manager, 'scope': {'url': source, 'model': 'local-example', 'maximum_usd': '0.00'},
                  'status': 'succeeded', 'expires_at': now + timedelta(days=1), 'completed_at': now, 'processed': len(rows)})
    for title, fields in rows:
        excerpt = f'Glass Ferry is listed on the Saturday lineup. {quote}' if fields['kind'] == 'peer' else quote
        BookingCandidate.objects.get_or_create(group=band, source_key=digest(source + ':' + title), defaults={
            'run': run, 'source_type': 'ai_search', 'source_ref': source, 'title': title,
            'proposed': {'name': title, **fields}, 'excerpt': excerpt, 'content_hash': digest(excerpt),
        })
