from datetime import date
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from player.models import Group, GroupMembership
from .models import (BookingArtistReference, BookingContact, BookingContactLocation, BookingEmailTemplate,
    BookingFollowUp, BookingGig, BookingLocation, BookingOpportunity, BookingMembershipRole, BookingSettings,
    BookingSuppression)
from .services.jobs import process_batch
from .services.records import remember_aliases


class ContactLocationTests(TestCase):
    def setUp(self):
        self.band = Group.objects.create(name='Local band')
        self.other = Group.objects.create(name='Other band')
        self.manager = User.objects.create_user('booking-manager')
        self.membership = GroupMembership.objects.create(group=self.band, user=self.manager)
        self.role = BookingMembershipRole.objects.create(membership=self.membership, role='booking_manager')
        BookingSettings.objects.create(group=self.band, enabled=True)
        self.client.force_login(self.manager)

    def test_blacklist_shows_direct_and_linked_reasons_once_per_record(self):
        venue = BookingLocation.objects.create(group=self.band, name='Riverside', city='Tacoma', state='WA')
        buyer = BookingContact.objects.create(group=self.band, name='Jamie', email='buyer@example.org')
        BookingContactLocation.objects.create(group=self.band, contact=buyer, location=venue)
        show = BookingOpportunity.objects.create(group=self.band, venue=venue, contact=buyer,
            name='Summer concert', event_date=date(2027, 7, 12), event_year=2027)
        self.client.post(reverse('booking:location_detail', args=[venue.pk]),
            {'action': 'blacklist', 'reason': 'Room closed'})
        remember_aliases(buyer)
        rule = BookingSuppression.objects.create(group=self.band, kind='email', value=buyer.email,
            reason='Buyer opted out', do_not_contact=True)
        buyer.email = 'new@example.org'
        buyer.save()
        BookingSuppression.objects.create(group=self.band, kind='identity', value=str(show.identity),
            reason='Date unavailable')
        url = reverse('booking:blacklist')
        page = self.client.get(url)
        self.assertContains(page, f'href="{url}" class="sidebar-nav-item active">Blacklist')
        self.assertContains(page, reverse('booking:location_detail', args=[venue.pk]))
        self.assertContains(page, reverse('booking:contact_detail', args=[buyer.pk]))
        self.assertContains(page, reverse('booking:record_detail', args=['opportunities', show.pk]), count=1)
        self.assertContains(page, 'Tacoma, WA')
        self.assertContains(page, buyer.email)
        self.assertContains(page, 'Room closed', count=2)
        self.assertContains(page, 'Buyer opted out', count=2)
        self.assertContains(page, 'Via Riverside')
        self.assertContains(page, 'Via Jamie')
        self.assertContains(page, 'Date unavailable', count=1)
        self.assertContains(page, f"{reverse('booking:suppressions')}#restriction-{rule.pk}")
        self.client.post(reverse('booking:restore_suppression', args=[rule.pk]))
        page = self.client.get(url)
        self.assertContains(page, 'No blacklisted contacts.')
        self.assertNotContains(page, 'Buyer opted out')
        self.assertContains(page, 'Via Riverside')
        self.assertContains(self.client.get(reverse('booking:suppressions')), 'Buyer opted out')

    def test_blacklist_excludes_other_bands_archived_and_unrestricted_records(self):
        for group, name, archived in [(self.band, 'Merged venue', True), (self.other, 'Private venue', False)]:
            venue = BookingLocation.objects.create(group=group, name=name, is_archived=archived)
            BookingSuppression.objects.create(group=group, kind='identity', value=str(venue.identity),
                reason='Excluded venue')
        BookingContact.objects.create(group=self.band, name='Available buyer', email='hello@example.org')
        BookingSuppression.objects.create(group=self.other, kind='domain', value='example.org', reason='Private rule')
        url = reverse('booking:blacklist')
        page = self.client.get(url)
        self.assertContains(page, 'No blacklisted venues or locations.')
        self.assertContains(page, 'No blacklisted contacts.')
        self.assertContains(page, 'No blacklisted opportunities.')
        for text in ('Excluded venue', 'Private venue', 'Private rule', 'Merged venue', 'Available buyer'):
            self.assertNotContains(page, text)
        BookingSettings.objects.filter(group=self.band).update(enabled=False)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_location_contact_search_is_band_scoped_and_preserves_selection(self):
        current = BookingContact.objects.create(group=self.band, name='Zoe', email='zoe@example.org')
        other = BookingContact.objects.create(group=self.band, name='alex', email='alex@example.org')
        BookingContact.objects.create(group=self.band, name='Archived buyer', is_archived=True)
        foreign = BookingContact.objects.create(group=self.other, name='Unrelated buyer')
        venue = BookingLocation.objects.create(group=self.band, name='Live room')
        BookingContactLocation.objects.create(group=self.band, contact=current, location=venue)
        edit = reverse('booking:record_edit', args=['locations', venue.pk])
        for url in [reverse('booking:record_new', args=['locations']), edit]:
            page = self.client.get(url)
            self.assertContains(page, 'aria-controls="id_contact"')
            self.assertContains(page, 'booking/record_search.js')
            self.assertNotContains(page, 'Archived buyer')
            self.assertNotContains(page, 'Unrelated buyer')
            self.assertLess(page.content.index(b'alex@example.org'), page.content.index(b'zoe@example.org'))
        self.assertContains(page, f'<option value="{current.pk}" selected>Zoe · zoe@example.org</option>')
        data = {'name': venue.name, 'location_type': 'venue', 'revision': venue.revision}
        self.assertContains(self.client.post(edit, {**data, 'contact': foreign.pk}), 'Select a valid choice')
        self.assertEqual(venue.contacts.get(), current)
        self.assertEqual(self.client.post(edit, {**data, 'contact': other.pk}).status_code, 302)
        self.assertEqual(venue.contacts.get(), other)

    def test_location_search_for_gigs_opportunities_contacts_and_peers(self):
        place = BookingLocation.objects.create(group=self.band, name='Pavilion', city='Lakewood', state='WA')
        BookingLocation.objects.create(group=self.other, name='Foreign venue')
        BookingLocation.objects.create(group=self.band, name='Archived venue', is_archived=True)
        contact = BookingContact.objects.create(group=self.band, name='Parks', email='parks@example.org')
        BookingContactLocation.objects.create(group=self.band, location=place, contact=contact)
        fields = dict(group=self.band, venue=place, contact=contact, name='Summer concert',
                      event_date=date(2027, 7, 12), event_year=2027)
        opportunity = BookingOpportunity.objects.create(**fields)
        gig = BookingGig.objects.create(**fields)
        for url, field, selected in [
            (reverse('booking:record_new', args=['opportunities']), 'venue', False),
            (reverse('booking:record_edit', args=['opportunities', opportunity.pk]), 'venue', True),
            (reverse('gig_create'), 'venue', False),
            (reverse('gig_edit', args=[gig.pk]), 'venue', True),
            (reverse('booking:record_edit', args=['contacts', contact.pk]), 'locations', True),
            (reverse('booking:record_new', args=['artists']), 'locations', False),
            (reverse('booking:record_new', args=['artist_gigs']), 'venue', False),
        ]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, f'aria-controls="id_{field}"')
                self.assertContains(response, 'aria-label="Search locations"')
                self.assertContains(response, 'booking/record_search.js')
                attr = ' selected' if selected else ''
                self.assertContains(response, f'<option value="{place.pk}"{attr}>Pavilion · Lakewood, WA</option>')
                self.assertNotContains(response, 'Foreign venue')
                self.assertNotContains(response, 'Archived venue')
        response = self.client.get(reverse('booking:compose', args=[opportunity.pk]))
        self.assertContains(response, 'aria-label="Search contacts"')
        self.assertContains(response, 'Parks · parks@example.org')
        BookingOpportunity.objects.create(**{**fields, 'name': 'Autumn concert', 'event_date': date(2027, 10, 3)})
        response = self.client.get(reverse('booking:record_detail', args=['opportunities', opportunity.pk]))
        self.assertContains(response, 'aria-label="Search opportunities"')
        self.assertContains(response, 'Autumn concert · 10/3/2027')
        # New contacts can only select unassigned locations.
        response = self.client.get(reverse('booking:record_new', args=['contacts']))
        self.assertContains(response, 'aria-controls="id_locations"')
        self.assertNotContains(response, 'Pavilion')

    def test_merge_search_includes_scoped_targets_beyond_first_200(self):
        place = BookingLocation.objects.create(group=self.band, name='Current venue')
        BookingLocation.objects.bulk_create([BookingLocation(group=self.band, name=f'Room {i:03}')
                                             for i in range(201)])
        BookingLocation.objects.create(group=self.other, name='Foreign venue')
        response = self.client.get(reverse('booking:location_detail', args=[place.pk]))
        self.assertContains(response, 'aria-controls="merge-target"')
        self.assertContains(response, 'aria-label="Search locations"')
        self.assertContains(response, 'Room 200')
        self.assertNotContains(response, 'Foreign venue')

    def test_bulk_delete_previews_dependencies_and_only_removes_eligible_records(self):
        buyer = BookingContact.objects.create(group=self.band, name='City buyer')
        place = BookingLocation.objects.create(group=self.band, name='Park stage')
        BookingContactLocation.objects.create(group=self.band, contact=buyer, location=place)
        fields = dict(group=self.band, venue=place, contact=buyer, event_date=date(2027, 7, 1), event_year=2027)
        booked = BookingOpportunity.objects.create(name='Summer gig', **fields)
        gig = BookingGig.objects.create(opportunity=booked, name='Summer gig', **fields)
        for kind, model, protected, extra in [
            ('contacts', BookingContact, buyer, {'group': self.band}),
            ('locations', BookingLocation, place, {'group': self.band}),
            ('opportunities', BookingOpportunity, booked, fields),
        ]:
            with self.subTest(kind=kind):
                items = [model.objects.create(name=name, **extra) for name in ['One', 'Two', 'Keep']]
                page = self.client.get(reverse('booking:directory', args=[kind]))
                self.assertContains(page, 'id="directory-edit"')
                self.assertContains(page, 'name="selected"', count=4)
                url = reverse('booking:bulk_records', args=[kind]) + '?page=1&q=Summer'
                preview = self.client.post(url, {'action': 'delete',
                    'selected': [protected.pk, items[0].pk, items[1].pk, items[1].pk]})
                self.assertContains(preview, 'Excluded from deletion (1)')
                self.assertContains(preview, gig.get_absolute_url())
                self.assertContains(preview, f'Delete 2 {kind}')
                self.assertFalse(model.objects.filter(group=self.band, is_archived=True).exists())
                result = self.client.post(url, {'confirm': 'yes', 'action': 'delete',
                    'preview': preview.context['preview'], 'selected': [items[2].pk]})
                self.assertEqual(result.status_code, 302)
                self.assertIn('?page=1&q=Summer#booking-records', result.url)
                self.assertCountEqual(model.objects.filter(group=self.band, is_archived=False), [protected, items[2]])
                self.assertCountEqual(model.objects.filter(group=self.band, deleted_at__isnull=False), items[:2])
                self.assertContains(self.client.get(result.url), f'Deleted 2 {kind}.')

    def test_bulk_actions_require_valid_scoped_selection_and_stable_preview(self):
        url = reverse('booking:bulk_records', args=['contacts'])
        a, b = [BookingContact.objects.create(group=self.band, name=name) for name in ['First', 'Second']]
        other = BookingContact.objects.create(group=self.other, name='Private buyer')
        data = {'action': 'delete', 'selected': [a.pk, b.pk]}
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(reverse('booking:bulk_records', args=['artists']), data).status_code, 404)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.manager)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        for selected in [[], ['x'], ['1'] * 31]:
            self.assertEqual(self.client.post(url, dict(data, selected=selected)).status_code, 400)
        self.assertEqual(self.client.post(url, dict(data, selected=[a.pk, other.pk])).status_code, 409)
        token = self.client.post(url, data).context['preview']
        confirm = {'action': 'delete', 'confirm': 'yes', 'preview': token}
        self.assertEqual(self.client.post(url, dict(confirm, action='blacklist', reason='Test')).status_code, 409)
        self.assertEqual(self.client.post(url, dict(confirm, preview=token + 'x')).status_code, 409)
        place = BookingLocation.objects.create(group=self.band, name='Newly linked')
        BookingContactLocation.objects.create(group=self.band, contact=b, location=place)
        self.assertEqual(self.client.post(url, confirm).status_code, 409)
        confirm['preview'] = self.client.post(url, data).context['preview']
        b.revision += 1
        b.save()
        self.assertEqual(self.client.post(url, confirm).status_code, 409)
        self.assertFalse(BookingContact.objects.filter(is_archived=True).exists())
        self.assertFalse(BookingSuppression.objects.exists())

    def test_bulk_blacklist_requires_reason_and_keeps_unselected_locations_available(self):
        places = [BookingLocation.objects.create(group=self.band, name=name) for name in ['One', 'Two', 'Keep']]
        url = reverse('booking:bulk_records', args=['locations'])
        preview = self.client.post(url, {'action': 'blacklist', 'selected': [places[0].pk, places[1].pk]})
        self.assertContains(preview, 'name="reason"')
        confirm = {'action': 'blacklist', 'confirm': 'yes', 'preview': preview.context['preview']}
        self.assertTrue(self.client.post(url, dict(confirm, reason='  ')).context['form'].errors)
        self.assertFalse(BookingSuppression.objects.exists())
        self.assertEqual(self.client.post(url, dict(confirm, reason='No live music')).status_code, 302)
        self.assertEqual(BookingSuppression.objects.filter(group=self.band, active=True, do_not_contact=True,
            reason='No live music', created_by=self.manager).count(), 2)
        self.assertEqual(list(self.client.get(reverse('booking:locations')).context['page']), places[2:])
        self.assertEqual(self.client.post(url, dict(confirm, reason='Replay')).status_code, 409)

    def test_delete_contact_detaches_locations_and_releases_email(self):
        contact = BookingContact.objects.create(group=self.band, name='Former buyer', email='jules@example.org')
        venue = BookingLocation.objects.create(group=self.band, name='Live room')
        BookingContactLocation.objects.create(group=self.band, contact=contact, location=venue)
        detail = reverse('booking:contact_detail', args=[contact.pk])
        url = reverse('booking:record_delete', args=['contacts', contact.pk])
        self.assertContains(self.client.get(detail), url)
        self.assertContains(self.client.get(url), 'Live room')
        self.assertEqual(self.client.post(url, {}).status_code, 400)
        self.assertEqual(self.client.post(url, {'confirm': 'yes', 'revision': 0}).status_code, 409)
        self.assertTrue(contact.locations.exists())
        data = {'confirm': 'yes', 'revision': contact.revision}
        self.assertRedirects(self.client.post(url, data), reverse('booking:contacts'))
        self.assertFalse(venue.contacts.exists())
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertNotContains(self.client.get(reverse('booking:contacts')), 'Former buyer')
        self.assertEqual(self.client.post(reverse('booking:contact_new'), {
            'name': 'New buyer', 'email': contact.email, 'locations': [venue.pk]}).status_code, 302)
        self.assertEqual(venue.contacts.get().name, 'New buyer')

    def test_delete_location_unlinks_contact_and_peer_and_requires_band_and_csrf(self):
        venue = BookingLocation.objects.create(group=self.band, name='Unused stage', latitude=47, longitude=-122)
        contact = BookingContact.objects.create(group=self.band, name='Booker')
        BookingContactLocation.objects.create(group=self.band, contact=contact, location=venue)
        peer = BookingArtistReference.objects.create(group=self.band, name='The Keys')
        peer.locations.add(venue)
        other = BookingLocation.objects.create(group=self.other, name='Private')
        url = reverse('booking:record_delete', args=['locations', venue.pk])
        data = {'confirm': 'yes', 'revision': venue.revision}
        self.assertContains(self.client.get(reverse('booking:location_detail', args=[venue.pk])), 'Delete location')
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.manager)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        for kind, pk in [('locations', other.pk), ('artists', peer.pk), ('gigs', venue.pk)]:
            forbidden = reverse('booking:record_delete', args=[kind, pk])
            self.assertEqual(self.client.get(forbidden).status_code, 404)
            self.assertEqual(self.client.post(forbidden, data).status_code, 404)
        self.assertRedirects(self.client.post(url, data), reverse('booking:locations'))
        self.assertFalse(contact.locations.exists())
        self.assertFalse(peer.locations.exists())
        self.assertFalse(self.client.get(reverse('booking:locations')).context['map_locations'])
        self.assertFalse(BookingLocation.objects.get(pk=other.pk).is_archived)

    def test_required_links_block_deletion_until_dependencies_are_removed(self):
        venue = BookingLocation.objects.create(group=self.band, name='Community park')
        contact = BookingContact.objects.create(group=self.band, name='Booker')
        BookingContactLocation.objects.create(group=self.band, contact=contact, location=venue)
        fields = dict(group=self.band, venue=venue, contact=contact, event_year=2027, event_date=date(2027, 7, 4))
        event = BookingOpportunity.objects.create(name='July concert', **fields)
        reminder = BookingFollowUp.objects.create(group=self.band, opportunity=event, due_date=date(2027, 3, 1))
        def url(kind, row):
            return reverse('booking:record_delete', args=[kind, row.pk])
        data = {'confirm': 'yes', 'revision': 1}
        for kind, row in [('locations', venue), ('contacts', contact)]:
            self.assertContains(self.client.post(url(kind, row), data), 'July concert', status_code=409)
        detail = reverse('booking:record_detail', args=['opportunities', event.pk])
        self.assertContains(self.client.get(detail), 'Delete opportunity')
        gig = BookingGig.objects.create(opportunity=event, name='Booked show', **fields)
        for kind, row in [('opportunities', event), ('locations', venue), ('contacts', contact)]:
            self.assertContains(self.client.post(url(kind, row), data), gig.get_absolute_url(), status_code=409)
        from django.utils import timezone
        gig.cancelled_at = timezone.now()
        gig.save()
        self.assertRedirects(self.client.post(url('opportunities', event), data),
            reverse('booking:directory', args=['opportunities']))
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.post(reverse('booking:complete_followup', args=[reminder.pk])).status_code, 404)
        self.assertTrue(venue.contacts.filter(pk=contact.pk).exists())
        self.assertEqual(self.client.post(url('locations', venue), data).status_code, 302)
        self.assertEqual(self.client.post(url('contacts', contact), data).status_code, 302)
        page = self.client.get(gig.get_absolute_url())
        self.assertContains(page, 'CANCELLED')
        self.assertNotContains(page, detail)

    def test_contact_can_replace_multiple_locations_and_rejects_foreign_ids(self):
        first = BookingLocation.objects.create(group=self.band, name='Venue')
        second = BookingLocation.objects.create(group=self.band, name='Festival')
        foreign = BookingLocation.objects.create(group=self.other, name='Private venue')
        response = self.client.post(reverse('booking:contact_new'), {
            'name': 'Promoter', 'locations': [first.pk, second.pk],
        })
        contact = BookingContact.objects.get(group=self.band)
        self.assertRedirects(response, reverse('booking:contact_detail', args=[contact.pk]))
        self.assertCountEqual(contact.locations.all(), [first, second])
        self.assertContains(self.client.get(reverse('booking:location_detail', args=[first.pk])), 'Promoter')
        url = reverse('booking:contact_edit', args=[contact.pk])
        self.assertContains(self.client.post(url, {
            'name': 'Changed', 'revision': contact.revision, 'locations': [first.pk, foreign.pk],
        }), 'Select a valid choice')
        self.assertCountEqual(contact.locations.all(), [first, second])
        self.assertEqual(self.client.post(url, {
            'name': 'Promoter', 'revision': contact.revision, 'locations': [second.pk],
        }).status_code, 302)
        self.assertCountEqual(contact.locations.all(), [second])

    def test_map_includes_visible_band_locations_with_coordinates(self):
        pin = BookingLocation.objects.create(group=self.band, name='Local pin', latitude=0, longitude=0)
        BookingLocation.objects.create(group=self.band, name='No coordinates')
        BookingLocation.objects.create(group=self.other, name='Foreign pin', latitude=12, longitude=34)
        response = self.client.get(reverse('booking:locations'))
        self.assertEqual(response.context['map_locations'], [{
            'name': 'Local pin', 'type': 'venue', 'lat': 0.0, 'lng': 0.0,
            'url': reverse('booking:location_detail', args=[pin.pk]),
        }])
        self.assertContains(response, 'No coordinates')
        self.assertNotContains(response, 'Foreign pin')

    def test_location_map_legend_and_points_cover_all_location_types(self):
        for i, (kind, label) in enumerate(BookingLocation.Type.choices):
            BookingLocation.objects.create(group=self.band, name=label, location_type=kind,
                latitude=47, longitude=-122 + i)
        response = self.client.get(reverse('booking:locations'))
        self.assertCountEqual([point['type'] for point in response.context['map_locations']],
            BookingLocation.Type.values)
        for kind in BookingLocation.Type.values:
            self.assertContains(response, f'data-map-type="{kind}"', count=1)
        self.assertContains(response, 'land-110m.geojson')
        empty = self.client.get(reverse('booking:locations'), {'q': 'missing'})
        self.assertNotContains(empty, 'booking-map-legend')
        self.assertNotContains(empty, 'booking/location_map.js')

    def test_contact_and_opportunity_details_share_booking_links_and_activity(self):
        from .models import BookingEvidence
        contact = BookingContact.objects.create(group=self.band, name='Jamie Lee', phone='555-0134',
            email='buyer@example.org', website='https://example.org/', booking_form='https://example.org/apply',
            contact_preference='artist_email', notes='Call in the afternoon.')
        BookingEvidence.objects.create(group=self.band, record_identity=contact.identity, source_type='lead_import',
            field_name='discovery', import_fields={'contact_url': 'https://example.org/contact',
                'official_url': contact.website, 'social_media_url': 'https://instagram.com/summershows'})
        place = BookingLocation.objects.create(group=self.band, name='Lakefront Park', city='Tacoma', state='WA',
            latitude=47.25, longitude=-122.44)
        BookingContactLocation.objects.create(group=self.band, contact=contact, location=place)
        fields = dict(group=self.band, venue=place, contact=contact, event_date=date(2027, 7, 10), event_year=2027)
        show = BookingOpportunity.objects.create(name='Summer festival', stage='applied', expected_fee=650,
            fee_evidence='Published rate', application_url='https://example.org/application', **fields)
        gig = BookingGig.objects.create(name='Market show', **fields)
        BookingOpportunity.objects.create(name='Old show', is_archived=True, **fields)
        reminder = BookingFollowUp.objects.create(group=self.band, opportunity=show,
            note='Confirm set time', due_date=date(2027, 6, 1))
        contact_url = reverse('booking:contact_detail', args=[contact.pk])
        opportunity_url = reverse('booking:record_detail', args=['opportunities', show.pk])
        profile = self.client.get(contact_url)
        self.assertContains(profile, 'Back to Contacts')
        self.assertContains(profile, 'Tacoma, WA')
        self.assertContains(profile, 'Call in the afternoon.')
        self.assertContains(profile, opportunity_url)
        self.assertContains(profile, gig.get_absolute_url())
        self.assertNotContains(profile, 'Old show')
        # The imported evidence also links to the original website.
        self.assertContains(profile, 'href="https://example.org/" target="_blank"', count=1)
        opportunity = self.client.get(opportunity_url)
        self.assertContains(opportunity, 'Back to Opportunities')
        self.assertContains(opportunity, contact_url)
        self.assertContains(opportunity, 'marker=47.250000,-122.440000')
        self.assertContains(opportunity, 'Applied')
        self.assertContains(opportunity, 'Saturday, July 10, 2027')
        self.assertContains(opportunity, '$650.00')
        self.assertContains(opportunity, show.application_url)
        self.assertContains(opportunity, reverse('booking:complete_followup', args=[reminder.pk]))
        self.assertContains(opportunity, reverse('booking:confirm_gig', args=[show.pk]))
        self.assertContains(opportunity, 'id="id_note"', count=1)
        self.assertContains(opportunity, 'id="id_followup_note"')
        for page in (profile, opportunity):
            self.assertContains(page, reverse('booking:location_detail', args=[place.pk]))
            self.assertContains(page, 'mailto:buyer@example.org')
            self.assertContains(page, 'tel:555-0134')
            self.assertContains(page, 'href="https://example.org/contact"')
            self.assertContains(page, 'href="https://instagram.com/summershows"')
            self.assertContains(page, 'Sources and evidence')
            self.assertContains(page, 'Record controls')
        BookingSuppression.objects.create(group=self.band, kind='email', value=contact.email, reason='Opted out')
        for url in (opportunity_url, contact_url):
            blocked = self.client.get(url)
            self.assertContains(blocked, 'Outreach blocked')
            self.assertNotContains(blocked, 'mailto:buyer@example.org')
            self.assertNotContains(blocked, 'Create outreach draft')

    def test_location_detail_combines_address_and_links_its_booking_records(self):
        from .models import BookingGig
        location = BookingLocation.objects.create(group=self.band, name='Lake Park', host_site='Lake Park',
            address='101 Main St, Shoreline, WA 98133', city='Shoreline', state='WA',
            address_status='street_address', latitude=0, longitude=-122.345299, capacity=300)
        contact = BookingContact.objects.create(group=self.band, name='Booking desk', email='desk@example.com',
            phone='555-0177', booking_form='https://example.com/form')
        BookingContactLocation.objects.create(group=self.band, contact=contact, location=location)
        fields = dict(group=self.band, venue=location, contact=contact, event_year=2027, event_date=date(2027, 7, 10))
        opportunity = BookingOpportunity.objects.create(name='Park series', **fields)
        gig = BookingGig.objects.create(name='Summer show', **fields)
        BookingOpportunity.objects.create(name='Archived entry', is_archived=True, **fields)
        result = self.client.get(reverse('booking:location_detail', args=[location.pk]))
        self.assertContains(result, 'Shoreline, WA', count=1)
        self.assertNotContains(result, 'Host venue')
        self.assertContains(result, 'Street address')
        self.assertContains(result, 'marker=0.000000,-122.345299')
        self.assertContains(result, 'destination=0.000000,-122.345299')
        self.assertContains(result, 'mailto:desk@example.com')
        self.assertContains(result, 'tel:555-0177')
        self.assertContains(result, 'https://example.com/form')
        self.assertContains(result, reverse('booking:record_detail', args=['opportunities', opportunity.pk]))
        self.assertContains(result, gig.get_absolute_url())
        self.assertNotContains(result, 'Archived entry')
        self.assertContains(result, 'Record controls')
        self.assertContains(result, 'Sources and address history')

    def test_location_without_coordinates_never_loads_a_default_map(self):
        location = BookingLocation.objects.create(group=self.band, name='Community Center', city='Kent', state='WA')
        page = self.client.get(reverse('booking:record_detail', args=['locations', location.pk]))
        self.assertContains(page, 'Kent, WA')
        self.assertContains(page, 'Assign a contact')
        self.assertContains(page, 'Find location coordinates')
        self.assertNotContains(page, 'openstreetmap.org')
        self.assertNotContains(page, 'Location details')

    def test_home_base_is_per_band_and_validates_coordinate_pairs(self):
        self.manager.is_staff = True
        self.manager.save()
        session = self.client.session
        session['active_group_id'] = self.band.pk
        session.save()
        other = BookingSettings.objects.create(group=self.other)
        url = reverse('admin_home')
        self.assertContains(self.client.get(url), 'Band home base')
        self.assertContains(self.client.post(url, {'action': 'home_base', 'home_longitude': '0'}),
            'Enter both home coordinates')
        self.assertContains(self.client.post(url, {'action': 'home_base', 'outreach_radius_miles': '20'}),
            'Enter home coordinates')
        response = self.client.post(url, {'action': 'home_base', 'home_latitude': '0',
            'home_longitude': '-122.32', 'outreach_radius_miles': '0.01'})
        self.assertRedirects(response, url + '#booking-home-base', fetch_redirect_response=False)
        settings = BookingSettings.objects.get(group=self.band)
        self.assertEqual(settings.home_latitude, 0)
        self.assertEqual(str(settings.home_longitude), '-122.320000')
        self.assertEqual(str(settings.outreach_radius_miles), '0.01')
        self.assertIsNone(settings.search_latitude)
        other.refresh_from_db()
        self.assertIsNone(other.home_latitude)

    def test_home_distance_filters_directories_and_map_using_nearest_link(self):
        BookingSettings.objects.filter(group=self.band).update(home_latitude=0, home_longitude=0)
        near = BookingLocation.objects.create(group=self.band, name='Nearby', latitude=1, longitude=0)
        far = BookingLocation.objects.create(group=self.band, name='Far away', latitude=2, longitude=0)
        BookingLocation.objects.create(group=self.band, name='Unmapped')
        artist = BookingArtistReference.objects.create(group=self.band, name='River Band')
        artist.locations.add(far, near)
        contact = BookingContact.objects.create(group=self.band, name='Promoter')
        for venue in [near, far]:
            BookingContactLocation.objects.create(group=self.band, location=venue, contact=contact)
            BookingOpportunity.objects.create(group=self.band, name=venue.name, venue=venue, contact=contact,
                event_year=2027, event_date=date(2027, 7, 10))
        for kind in ('locations', 'contacts', 'artists', 'opportunities'):
            url = reverse('booking:directory', args=[kind])
            page = self.client.get(url, {'miles': '70'})
            self.assertContains(page, '69.1 mi')
            self.assertEqual(len(page.context['page']), 1)
            if kind == 'contacts':
                self.assertNotContains(page, 'Within miles of home')
                self.assertContains(self.client.get(url, {'miles': '0'}), 'Promoter')
                continue
            if kind == 'locations':
                self.assertEqual([row['name'] for row in page.context['map_locations']], ['Nearby'])
                self.assertContains(self.client.get(url), 'Unmapped')
            self.assertContains(self.client.get(url, {'miles': '69'}), 'No matching records')
            self.assertContains(self.client.get(url, {'miles': 'NaN'}), 'Enter a nonnegative distance')

    def test_location_table_sorts_numeric_columns_and_links_the_assigned_contact(self):
        BookingSettings.objects.filter(group=self.band).update(home_latitude=0, home_longitude=0)
        near = BookingLocation.objects.create(group=self.band, name='Alpha', city='Olympia', state='WA',
            address='123 Hidden Street', capacity=100, latitude=0, longitude=0)
        far = BookingLocation.objects.create(group=self.band, name='Beta', city='Kent', state='WA',
            capacity=20, location_type='festival', latitude=1, longitude=0)
        blank = BookingLocation.objects.create(group=self.band, name='Unmapped')
        buyer = BookingContact.objects.create(group=self.band, name='Booking desk')
        BookingContactLocation.objects.create(group=self.band, location=far, contact=buyer)
        url = reverse('booking:locations')
        result = self.client.get(url, {'sort': 'capacity'})
        self.assertEqual(list(result.context['page']), [far, near, blank])
        self.assertNotContains(result, '123 Hidden Street')
        self.assertContains(result, 'Olympia, WA')
        self.assertContains(result, reverse('booking:contact_detail', args=[buyer.pk]))
        self.assertContains(result, 'sort=capacity&amp;dir=desc')
        self.assertContains(result, 'aria-sort="ascending"')
        for key in ('type', 'contact', 'city'):
            self.assertEqual(self.client.get(url, {'sort': key}).context['page'][0], far)
        self.assertEqual(list(self.client.get(url, {'sort': 'distance', 'dir': 'desc'}).context['page']),
            [far, near, blank])
        self.assertEqual(list(self.client.get(url, {'sort': 'distance', 'miles': '1'}).context['page']), [near])

    def test_contact_links_and_sorting_include_import_fields_and_manual_channels(self):
        from .models import BookingEvidence
        imported = BookingContact.objects.create(group=self.band, name='Alpha', email='z@example.org',
            phone='(555) 901-0000', contact_preference='public_email')
        BookingEvidence.objects.create(group=self.band, record_identity=imported.identity, field_name='discovery',
            source_type='lead_import', import_fields={'official_url': 'https://z.example/home',
            'social_media_url': 'https://z.example/music', 'contact_url': 'https://z.example/contact'})
        manual = BookingContact.objects.create(group=self.band, name='Beta', email='a@example.org', phone='555-123-0000',
            website='https://a.example/', facebook='https://facebook.com/beta', instagram='https://instagram.com/beta',
            contact_form='https://a.example/contact', contact_preference='artist_email')
        empty = BookingContact.objects.create(group=self.band, name='Empty')
        url = reverse('booking:contacts')
        response = self.client.get(url)
        for link in ('mailto:z@example.org', 'tel:(555) 901-0000', 'https://z.example/home',
                     'https://z.example/music', 'https://z.example/contact', 'https://facebook.com/beta',
                     'https://instagram.com/beta', 'https://a.example/', 'https://a.example/contact'):
            self.assertContains(response, f'href="{link}"')
        for key in ('official_url', 'social_media_url', 'contact_url', 'email', 'phone', 'preference'):
            with self.subTest(sort=key):
                result = self.client.get(url, {'sort': key})
                self.assertEqual(list(result.context['page']), [manual, imported, empty])
                result = self.client.get(url, {'sort': key, 'dir': 'desc'})
                self.assertEqual(list(result.context['page']), [imported, manual, empty])

    def test_page_size_choices_and_bulk_selection_follow_filtered_directory(self):
        BookingLocation.objects.bulk_create([BookingLocation(group=self.band, name=f'Park {i:03}',
            latitude=47, longitude=-122) for i in range(103)])
        BookingLocation.objects.create(group=self.band, name='Another location')
        url = reverse('booking:locations')
        for choice, count in [('10', 10), ('25', 25), ('50', 50), ('100', 100), ('all', 103), ('-1', 25)]:
            with self.subTest(per_page=choice):
                result = self.client.get(url, {'q': 'Park', 'per_page': choice})
                self.assertEqual(len(result.context['page']), count)
                self.assertEqual(len(result.context['map_locations']), 103)
                self.assertContains(result, 'name="selected"', count=count)
                self.assertContains(result, 'Rows per page')
                self.assertNotContains(result, 'Another location')
        result = self.client.get(url, {'q': 'Park', 'per_page': 50, 'page': 2, 'sort': 'name'})
        self.assertContains(result, 'Page 2 of 3')
        self.assertContains(result, '<option value="50" selected>50</option>')
        self.assertContains(result, '?sort=name&amp;dir=desc&amp;q=Park&amp;per_page=50#booking-records')
        self.assertContains(result, '?page=3&amp;q=Park&amp;sort=name&amp;dir=asc&amp;per_page=50#booking-records')
        self.assertContains(result, 'name="per_page" value="50"')
        self.assertEqual(result.context['page'][0].name, 'Park 050')
        bulk = reverse('booking:bulk_records', args=['locations'])
        ids = [str(row.pk) for row in result.context['page']]
        self.assertEqual(self.client.post(bulk + '?per_page=10', {'action': 'delete', 'selected': ids}).status_code, 400)
        self.assertContains(self.client.post(bulk + '?per_page=50',
            {'action': 'delete', 'selected': ids}), 'Delete 50 locations')
        ids = BookingLocation.objects.filter(group=self.band, name__startswith='Park').values_list('pk', flat=True)
        self.assertContains(self.client.post(bulk + '?per_page=all',
            {'action': 'blacklist', 'selected': ','.join(map(str, ids))}), 'Blacklist 103 locations')
        empty = self.client.get(url, {'q': 'missing', 'per_page': 'all', 'page': 7})
        self.assertContains(empty, 'Page 1 of 1')
        self.assertContains(empty, '<option value="all" selected>All</option>')

    def test_leads_and_review_use_shared_page_controls(self):
        from .models import BookingLead
        BookingLead.objects.bulk_create([BookingLead(group=self.band, text=f'Tip {i}') for i in range(55)])
        leads = reverse('booking:leads')
        self.assertContains(self.client.get(leads, {'per_page': 10, 'page': 3}), 'Page 3 of 6')
        page = self.client.get(leads, {'per_page': 'all'})
        self.assertEqual(len(page.context['page']), 55)
        self.assertContains(page, 'Page 1 of 1')
        review = self.client.get(reverse('booking:research'), {'per_page': '100'})
        self.assertContains(review, '<option value="100" selected>100</option>')

    def test_blacklist_tables_page_independently(self):
        for model in [BookingLocation, BookingContact]:
            for i in range(12):
                record = model.objects.create(group=self.band, name=f'{model.__name__} {i:02}')
                BookingSuppression.objects.create(group=self.band, kind='identity', value=str(record.identity),
                    reason='Closed')
        response = self.client.get(reverse('booking:blacklist'), {
            'locations_page': 2, 'locations_per_page': '10', 'contacts_per_page': 'all'})
        self.assertContains(response, 'Page 2 of 2')
        self.assertNotContains(response, 'BookingLocation 00')
        self.assertContains(response, 'BookingLocation 10')
        self.assertContains(response, 'BookingContact 00')
        self.assertContains(response, 'BookingContact 11')
        self.assertContains(response, 'name="contacts_per_page" value="all"')
        self.assertContains(response, 'name="locations_page" value="2"')

    def test_location_type_filters_table_and_map_and_survives_sorting_and_pagination(self):
        BookingSettings.objects.filter(group=self.band).update(home_latitude=0, home_longitude=0)
        BookingLocation.objects.bulk_create([BookingLocation(group=self.band, name=f'Park {i:02}',
            location_type='concert_series', latitude=0, longitude=0) for i in range(31)])
        BookingLocation.objects.create(group=self.band, name='Park venue', latitude=0, longitude=0)
        BookingLocation.objects.create(group=self.band, name='Park festival', location_type='festival')
        url = reverse('booking:locations')
        params = {'type': 'concert_series', 'q': 'Park', 'miles': '15', 'sort': 'name', 'dir': 'desc'}
        page = self.client.get(url, params)
        self.assertContains(page, '<option value="concert_series" selected>Concert Series</option>')
        self.assertEqual(page.context['page'].paginator.count, 31)
        self.assertEqual(len(page.context['map_locations']), 31)
        self.assertNotContains(page, 'Park venue')
        self.assertContains(page, '?sort=name&amp;dir=asc&amp;q=Park&amp;miles=15&amp;type=concert_series#booking-records')
        self.assertContains(page, '?page=2&amp;q=Park&amp;miles=15&amp;type=concert_series&amp;sort=name&amp;dir=desc')
        second = self.client.get(url, {**params, 'page': 2})
        self.assertEqual([row.name for row in second.context['page']], [f'Park {i:02}' for i in range(5, -1, -1)])
        self.assertEqual(self.client.get(url, {'type': 'festival'}).context['page'].paginator.count, 1)
        self.assertEqual(self.client.get(url, {'type': 'invalid'}).context['page'].paginator.count, 33)

    def test_location_sort_precedes_pagination_and_preserves_filters(self):
        BookingSettings.objects.filter(group=self.band).update(home_latitude=0, home_longitude=0)
        BookingLocation.objects.bulk_create([BookingLocation(group=self.band, name=f'Room {i:02}', capacity=i,
            latitude=0, longitude=0) for i in range(32)])
        url = reverse('booking:locations')
        params = {'q': 'Room', 'miles': '15', 'sort': 'capacity', 'dir': 'desc'}
        page = self.client.get(url, params)
        self.assertEqual(page.context['page'][0].capacity, 31)
        self.assertContains(page, '?page=2&amp;q=Room&amp;miles=15&amp;sort=capacity&amp;dir=desc#booking-records')
        page = self.client.get(url, {**params, 'page': 2})
        self.assertEqual([row.capacity for row in page.context['page']], list(range(6, -1, -1)))
        self.assertContains(page, '?sort=capacity&amp;dir=asc&amp;q=Room&amp;miles=15#booking-records')

    def test_connection_settings_require_a_site_admin_in_the_band(self):
        self.assertEqual(self.client.get(reverse('admin_home')).status_code, 404)
        self.assertEqual(self.client.get(reverse('booking:connections')).status_code, 404)
        self.manager.is_staff = True
        self.manager.save()
        page = self.client.get(reverse('admin_home'))
        self.assertContains(page, 'Add OpenAI API key')
        self.assertContains(page, 'Gmail')
        self.assertTrue(page.context['booking_connections'])


    def test_location_type_controls_available_outreach_templates(self):
        location = BookingLocation.objects.create(group=self.band, name='Summer Festival', location_type='festival')
        contact = BookingContact.objects.create(group=self.band, name='Booker')
        BookingContactLocation.objects.create(group=self.band, location=location, contact=contact)
        opportunity = BookingOpportunity.objects.create(group=self.band, name='Summer gig', venue=location, contact=contact,
            event_year=2027, event_date=date(2027, 7, 10))
        festival = BookingEmailTemplate.objects.create(group=self.band, name='Festival message', category='festival')
        BookingEmailTemplate.objects.create(group=self.band, name='Venue message', category='venue')
        page = self.client.get(reverse('booking:compose', args=[opportunity.pk]))
        self.assertEqual(list(page.context['form'].fields['template'].queryset), [festival])
        outreach = self.client.get(reverse('booking:drafts'))
        self.assertContains(outreach, 'Location type')
        self.assertNotContains(outreach, 'Export approved messages')

    @override_settings(BOOKING_GEOCODER='opencage', BOOKING_OPENCAGE_KEY='mock-key',
        BOOKING_PROVIDER_DAILY_LIMIT=10, BOOKING_PROVIDER_BAND_DAILY_LIMIT=10)
    def test_manual_location_save_queues_and_persists_coordinates(self):
        BookingSettings.objects.filter(group=self.band).update(home_latitude=47.25, home_longitude=-122.43)
        response = self.client.post(reverse('booking:record_new', args=['locations']), {
            'name': 'Loading dock', 'location_type': 'venue', 'address': '200 Dock St', 'city': 'Tacoma', 'state': 'WA',
        })
        self.assertEqual(response.status_code, 302)
        location = BookingLocation.objects.get(group=self.band)
        endpoint = reverse('booking:location_coordinates', args=[location.pk])
        self.assertContains(self.client.get(response.url), 'Find location coordinates')
        self.assertNotContains(self.client.get(reverse('booking:research')), 'Find location coordinates')
        self.assertEqual(self.client.get(endpoint).json()['status'], 'queued')
        self.assertEqual(self.client.post(endpoint).json()['status'], 'queued')
        results = [{'name': '200 Dock St, Tacoma, WA', 'precision': 9, 'latitude': '47.250000', 'longitude': '-122.430000'}]
        with patch('booking.services.providers.OpenCageGeocoder.locate', return_value=results) as lookup:
            process_batch(review_ai=True)
        lookup.assert_called_once_with('200 Dock St, Tacoma, WA')
        status = self.client.get(endpoint).json()
        self.assertEqual((status['status'], status['latitude'], status['longitude']), ('succeeded', '47.250000', '-122.430000'))
        self.assertIn('marker=47.250000,-122.430000', status['map']['embed'])
        self.assertEqual(status['distance'], 0)
        location.refresh_from_db()
        self.assertEqual(location.revision, 2)
        self.assertIn('OpenCage', location.location_evidence)
        self.assertEqual(location.geocoded_address, results[0]['name'])
        self.assertIn('200 Dock St', location.address_original)

    def test_opportunity_contact_is_derived_and_updates_with_location(self):
        location = BookingLocation.objects.create(group=self.band, name='Stage')
        contacts = [BookingContact.objects.create(group=self.band, name=name) for name in ('Primary', 'Replacement')]
        new = reverse('booking:record_new', args=['opportunities'])
        data = {'name': 'Set at the stage', 'venue': location.pk, 'event_date': '2027-07-10',
                'priority': 2, 'stage': 'qualified', 'contact': contacts[1].pk}
        self.assertContains(self.client.post(new, data), 'Choose a location with a booking contact')
        BookingContactLocation.objects.create(group=self.band, location=location, contact=contacts[0])
        response = self.client.post(new, data)
        self.assertEqual(response.status_code, 302)
        opportunity = BookingOpportunity.objects.get(group=self.band)
        self.assertEqual(opportunity.contact, contacts[0])
        self.assertEqual(opportunity.stage, 'qualified')
        self.assertContains(self.client.get(response.url), reverse('booking:contact_detail', args=[contacts[0].pk]))
        edit_location = reverse('booking:record_edit', args=['locations', location.pk])
        self.assertEqual(self.client.post(edit_location, {'name': 'Stage', 'location_type': 'venue',
            'revision': location.revision, 'contact': contacts[1].pk}).status_code, 302)
        opportunity.refresh_from_db()
        self.assertEqual(opportunity.contact, contacts[1])
        self.assertEqual(location.contacts.count(), 1)
