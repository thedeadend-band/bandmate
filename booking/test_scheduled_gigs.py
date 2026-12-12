from datetime import date
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from calendar_integrations.models import BandmateLocalCalendar, CalendarGoogleAccount, ConnectedCalendar, GroupCalendarRole, LocalEvent
from calendar_integrations.permissions import GOOGLE_EVENT_WRITE_SCOPE
from calendar_integrations.services.google import ProviderError
from calendar_integrations.services.google_mutations import process_operation
from player.models import Group, GroupMembership, GroupSong, Setlist
from .models import BookingContact, BookingContactLocation, BookingGig, BookingLocation, BookingOpportunity, BookingSettings


class ScheduledGigTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = Group.objects.create(name='The Band')
        cls.user = User.objects.create_user('musician')
        member = GroupMembership.objects.create(group=cls.group, user=cls.user)
        GroupCalendarRole.objects.create(membership=member, role=GroupCalendarRole.Role.EDITOR)
        BookingSettings.objects.create(group=cls.group, enabled=True)
        cls.venue = BookingLocation.objects.create(group=cls.group, name='The Spanish Ballroom')
        cls.contact = BookingContact.objects.create(group=cls.group, name='Booking desk')
        BookingContactLocation.objects.create(group=cls.group, location=cls.venue, contact=cls.contact)
        cls.calendar = BandmateLocalCalendar.objects.create(group=cls.group, name='Band Shows', write_enabled=True)
        cls.opportunity = BookingOpportunity.objects.create(group=cls.group, name='Autumn showcase',
            venue=cls.venue, contact=cls.contact, event_date=date(2026, 10, 5), event_year=2026, stage='offered')
        GroupSong.objects.create(group=cls.group, song_name='Opening Song', status='active')

    def setUp(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['active_group_id'] = self.group.pk
        session.save()

    def gig_data(self, **overrides):
        return {'name': 'Autumn showcase', 'venue': self.venue.pk,
            'priority': 2, 'event_date': '2026-10-05', **overrides}

    def test_confirm_edit_and_cancel_updates_linked_calendar_and_setlist(self):
        confirm_url = reverse('booking:confirm_gig', args=[self.opportunity.pk])
        calendar_key = f'local:{self.calendar.pk}'
        self.assertContains(self.client.get(confirm_url), 'Band Shows')
        response = self.client.post(confirm_url, {'calendar': calendar_key, 'create_setlist': 'on'})
        gig = BookingGig.objects.get(opportunity=self.opportunity)
        self.assertRedirects(response, reverse('setlist_create') + f'?gig={gig.pk}')
        self.assertContains(self.client.get(response.url), 'The Spanish Ballroom - 10/5/26')
        self.opportunity.refresh_from_db()
        self.assertEqual(self.opportunity.stage, 'confirmed')
        event = LocalEvent.objects.get(calendar=self.calendar)
        self.assertTrue(event.is_all_day)
        self.assertEqual(event.starts_at.date(), gig.event_date)
        self.assertNotContains(self.client.get(reverse('calendar')), 'New event')
        event_url = reverse('calendar_events:detail', args=['local', event.pk])
        self.assertContains(self.client.get(event_url), gig.get_absolute_url())
        self.assertEqual(self.client.get(reverse('calendar_events:edit', args=['local', event.pk])).status_code, 404)

        with patch('player.views._group_catalog_songs', return_value=[{'name': 'Opening Song'}]):
            self.assertRedirects(self.client.post(reverse('setlist_create'), {
                'gig': gig.pk, 'songs': ['Opening Song'],
            }), reverse('setlist_list'))
            self.assertRedirects(self.client.post(reverse('setlist_create'), {
                'gig': gig.pk, 'name': 'Encore Set', 'songs': ['Opening Song'],
            }), reverse('setlist_list'))
        setlist = Setlist.objects.get(gig=gig, use_gig_name=True)
        self.assertEqual(setlist.name, 'The Spanish Ballroom - 10/5/26')

        response = self.client.post(reverse('gig_edit', args=[gig.pk]),
            self.gig_data(name='Moved showcase', event_date='2026-10-06', revision=gig.revision))
        self.assertRedirects(response, gig.get_absolute_url())
        event.refresh_from_db()
        self.assertEqual(event.title, 'The Band — Moved showcase')
        self.assertEqual(event.starts_at.date(), date(2026, 10, 6))
        self.opportunity.refresh_from_db()
        self.assertEqual(self.opportunity.event_date, date(2026, 10, 5))
        setlist.refresh_from_db()
        self.assertEqual((setlist.name, setlist.date), ('The Spanish Ballroom - 10/6/26', date(2026, 10, 6)))
        self.assertEqual(Setlist.objects.get(gig=gig, use_gig_name=False).name, 'Encore Set')

        cancel_url = reverse('gig_cancel', args=[gig.pk])
        self.assertRedirects(self.client.post(cancel_url, {'confirm': 'yes'}), gig.get_absolute_url())
        self.assertRedirects(self.client.post(cancel_url, {'confirm': 'yes'}), gig.get_absolute_url())
        event.refresh_from_db()
        gig.refresh_from_db()
        self.assertIsNotNone(gig.cancelled_at)
        self.assertTrue(event.title.startswith('CANCELLED'))
        self.assertFalse(event.is_deleted)
        self.assertContains(self.client.get(reverse('gig_list')), 'CANCELLED')

    def test_gigs_use_the_venue_for_mileage(self):
        BookingSettings.objects.filter(group=self.group).update(home_latitude=0, home_longitude=0)
        BookingLocation.objects.filter(pk=self.venue.pk).update(latitude=0, longitude=1)
        self.client.post(reverse('gig_create'), self.gig_data())
        url = reverse('gig_list')
        self.assertContains(self.client.get(url, {'miles': 70}), '69.1 mi')
        self.assertNotContains(self.client.get(url, {'miles': 60}), self.venue.name)

    def test_manual_gig_does_not_create_opportunity_and_can_skip_calendar(self):
        response = self.client.post(reverse('gig_create'), self.gig_data(name='Private showcase'))
        gig = BookingGig.objects.get(name='Private showcase')
        self.assertRedirects(response, gig.get_absolute_url())
        self.assertIsNone(gig.opportunity_id)
        self.assertEqual(gig.contact_id, self.contact.pk)
        self.assertFalse(gig.publications.exists())
        self.assertEqual(BookingOpportunity.objects.count(), 1)

    def test_manual_gig_can_publish_to_google_independently_of_booking(self):
        BookingSettings.objects.filter(group=self.group).update(enabled=False)
        account = CalendarGoogleAccount.objects.create(group=self.group, email='band@example.test',
            is_connected=True, granted_scopes=[GOOGLE_EVENT_WRITE_SCOPE])
        calendar = ConnectedCalendar.objects.create(account=account, external_calendar_id='shows',
            name='Google shows', access_role='writer', write_enabled=True)
        self.client.post(reverse('gig_create'), self.gig_data(calendar=f'google:{calendar.pk}'))
        gig = BookingGig.objects.get()
        operation = gig.publications.get().operation
        self.assertEqual(operation.status, 'pending')
        provider = Mock()
        provider.calendar.return_value = {'accessRole': 'writer'}
        provider.event.side_effect = ProviderError('event_missing', 404)
        provider.write.return_value = {'id': operation.event_id, 'summary': 'The Band — Autumn showcase',
            'start': {'date': '2026-10-05'}, 'end': {'date': '2026-10-06'}}
        process_operation(operation, provider)
        operation.refresh_from_db()
        self.assertEqual(operation.status, 'succeeded')
        self.assertEqual(calendar.events.get().title, 'The Band — Autumn showcase')

    def test_saving_confirmed_stage_creates_one_gig(self):
        url = reverse('booking:record_edit', args=['opportunities', self.opportunity.pk])
        response = self.client.post(url, self.gig_data(stage='confirmed', revision=self.opportunity.revision,
            **{'gig-calendar': f'local:{self.calendar.pk}', 'gig-create_setlist': 'on'}))
        gig = BookingGig.objects.get(opportunity=self.opportunity)
        self.assertRedirects(response, reverse('setlist_create') + f'?gig={gig.pk}')
        self.assertTrue(gig.publications.filter(local_calendar=self.calendar).exists())
        self.assertRedirects(self.client.get(reverse('booking:confirm_gig', args=[self.opportunity.pk])),
            gig.get_absolute_url())
        self.assertEqual(BookingGig.objects.filter(opportunity=self.opportunity).count(), 1)

    def test_calendar_and_gig_selection_stays_in_band(self):
        other = Group.objects.create(name='Other')
        foreign = BandmateLocalCalendar.objects.create(group=other, name='Other', write_enabled=True)
        self.assertContains(self.client.post(reverse('gig_create'), self.gig_data(calendar=f'local:{foreign.pk}')),
            'Select a valid choice')
        foreign_gig = BookingGig.objects.bulk_create([BookingGig(group=other, name='Foreign', event_year=2026)])[0]
        self.assertEqual(self.client.get(reverse('gig_detail', args=[foreign_gig.pk])).status_code, 404)
        self.assertContains(self.client.post(reverse('setlist_create'), {'gig': foreign_gig.pk}),
            'Select a valid choice')
        self.assertFalse(LocalEvent.objects.exists())
