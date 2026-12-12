from datetime import date
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from player.models import Group, GroupMembership
from .models import BookingArtistReference, BookingContact, BookingContactLocation, BookingEmailTemplate, BookingLocation, BookingOpportunity, BookingMembershipRole, BookingSettings
from .services.jobs import process_batch


class ContactLocationTests(TestCase):
    def setUp(self):
        self.band = Group.objects.create(name='Local band')
        self.other = Group.objects.create(name='Other band')
        self.manager = User.objects.create_user('booking-manager')
        self.membership = GroupMembership.objects.create(group=self.band, user=self.manager)
        self.role = BookingMembershipRole.objects.create(membership=self.membership, role='booking_manager')
        BookingSettings.objects.create(group=self.band, enabled=True)
        self.client.force_login(self.manager)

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
            'name': 'Local pin', 'lat': 0.0, 'lng': 0.0,
            'url': reverse('booking:location_detail', args=[pin.pk]),
        }])
        self.assertContains(response, 'No coordinates')
        self.assertNotContains(response, 'Foreign pin')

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
            if kind == 'locations':
                self.assertEqual([row['name'] for row in page.context['map_locations']], ['Nearby'])
                self.assertContains(self.client.get(url), 'Unmapped')
            self.assertContains(self.client.get(url, {'miles': '69'}), 'No matching records')
            self.assertContains(self.client.get(url, {'miles': 'NaN'}), 'Enter a nonnegative distance')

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
