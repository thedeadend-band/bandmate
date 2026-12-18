import base64
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bandmate.credential_vault import seal
from player.models import Group, GroupMembership
from .models import (BookingAICycle, BookingAISchedule, BookingAIUsage, BookingArtistReference, BookingBudgetReservation, BookingCandidate, BookingContact, BookingConversationReference,
    BookingContactLocation, BookingEvidence, BookingGmailConnection, BookingJob, BookingLead, BookingLocation, BookingOpenAICredential,
    BookingOpportunity, BookingResearchRun, BookingSettings)
from .services.connections import GMAIL_READ_SCOPE
from .services.geography import places_within_radius
from .services.jobs import process_batch
from .services.research_jobs import confirm_preview, enqueue_due, new_preview
from .services.records import digest


SOURCE = 'https://festival.example/apply'
LOCATION = {'name': 'River Concerts', 'city': 'Portland', 'location_type': 'concert_series'}
CONTACT = {'name': 'River Booking', 'email': 'booking@festival.example'}


@override_settings(BOOKING_OPENAI_MODELS=('test-model',),
    BOOKING_AI_PRICING={'test-model': {'input': '1', 'output': '2', 'version': 'test'}})
class ManualAIResearchTests(TestCase):
    def setUp(self):
        self.group = Group.objects.create(name='Local Band')
        self.user = User.objects.create_user('member')
        GroupMembership.objects.create(group=self.group, user=self.user)
        self.config = BookingSettings.objects.create(group=self.group, enabled=True, ai_enabled=True, ai_model='test-model',
            search_center='Portland, OR', genres='Rock', monthly_budget_usd=10, daily_request_limit=10, max_output_tokens=2048)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_group_id'] = self.group.pk
        session.save()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'key'
        path.write_bytes(Fernet.generate_key())
        path.chmod(0o600)
        setting = override_settings(BANDMATE_SECRET_KEY_FILE=str(path))
        setting.enable()
        self.addCleanup(setting.disable)
        BookingOpenAICredential.objects.create(group=self.group,
            key_ciphertext=seal(self.group.pk, 'booking-openai', 'fake-key'), fingerprint='test',
            test_status='succeeded', available_models=['test-model'])

    def start(self, kind):
        page = self.client.post(reverse('booking:research_preview', args=[kind]))
        self.assertEqual(page.status_code, 302)
        run = BookingResearchRun.objects.get(kind=kind, status='preview')
        self.assertContains(self.client.get(page.url), 'Approve and queue research')
        self.assertFalse(BookingJob.objects.filter(kind=kind).exists())
        self.assertEqual(self.client.post(reverse('booking:research_confirm', args=[run.pk]),
            {'consent': 'analyze_evidence'}).status_code, 302)
        return run

    def response(self, rows, web=True):
        output = [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps({'results': rows})}]}]
        if web:
            output.insert(0, {'type': 'web_search_call', 'action': {'sources': [{'url': SOURCE}]}})
        return [{'input_tokens': 200}, {'status': 'completed', 'output': output,
            'usage': {'input_tokens': 500, 'output_tokens': 300}}]

    def confirm(self, candidate):
        date_data = {'event_date': '2027-06-12'} if candidate.proposed.get('kind') == 'opportunity' else {}
        return self.client.post(reverse('booking:candidate', args=[candidate.pk]), {'action': 'accept', **date_data})

    def test_all_jobs_are_available_to_band_members(self):
        review = self.client.get(reverse('booking:research'))
        self.assertNotContains(review, 'aria-label="AI jobs"')
        self.assertNotContains(review, 'aria-label="Recent runs"')
        self.assertNotContains(review, 'aria-label="Scheduled sources"')
        self.assertContains(review, reverse('booking:jobs'))
        page = self.client.get(reverse('booking:jobs'))
        self.assertContains(page, 'Booking · Jobs')
        self.assertContains(page, 'Manual Runs')
        self.assertContains(page, '<th>Start</th><th>Job</th>', html=True)
        self.assertContains(page, 'Automated Runs')
        self.assertLess(page.content.index(b'Automated Runs'), page.content.index(b'aria-label="Recent runs"'))
        self.assertContains(page, 'aria-label="Recent runs"')
        for label in ['Lead Search', 'Peer Search', 'Gmail Search', 'Location Search', 'Opportunity Search', 'URL Search']:
            self.assertContains(page, f'aria-label="Start {label}"')
        for label in ['peers', 'locations', 'opportunities']:
            self.assertContains(page, f'Target {label}')
        self.assertContains(page, 'aria-label="AI jobs"')
        self.assertNotContains(page, 'Import targeted Gmail history')
        self.assertNotContains(page, 'Research a public URL')
        self.assertNotContains(page, 'Start Contact Search')
        self.assertRedirects(self.client.get(reverse('booking:research_preview', args=['ai_peers'])), reverse('booking:jobs'))
        self.assertEqual(self.client.post(reverse('booking:research_preview', args=['ai_contacts'])).status_code, 404)

    def test_automation_requires_admin_and_runs_in_order_with_equal_caps(self):
        url = reverse('booking:jobs')
        form = {'enabled': 'on', 'budget_usd': '0.95', 'interval_days': 7}
        self.assertEqual(self.client.post(url, form).status_code, 404)
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.assertContains(self.client.post(url, {**form, 'budget_usd': '0.01'}), 'Allow enough')
        self.assertRedirects(self.client.post(url, form), url)
        schedule = BookingAISchedule.objects.get(group=self.group)
        caps = []
        for kind in ('ai_peers', 'ai_locations', 'ai_opportunities'):
            self.assertEqual(enqueue_due(), 1)
            self.assertEqual(enqueue_due(), 0)
            cycle = BookingAICycle.objects.get(schedule=schedule)
            self.assertEqual(cycle.current_run.kind, kind)
            caps.append(Decimal(cycle.current_run.scope['total_maximum_usd']))
            with patch('booking.services.ai_research.http_json', side_effect=self.response([]) * 2):
                process_batch(review_ai=True)
                process_batch(review_ai=True)
        self.assertEqual(enqueue_due(), 0)
        cycle.refresh_from_db()
        self.assertEqual(cycle.status, 'succeeded')
        self.assertEqual(len(set(caps)), 1)
        self.assertLessEqual(sum(caps), schedule.budget_usd)

    def test_lead_queue_processes_the_approved_snapshot_into_review(self):
        url = reverse('booking:leads')
        other = Group.objects.create(name='Other band')
        BookingLead.objects.create(group=other, text='Another band’s tip')
        self.assertNotContains(self.client.get(url), 'Another band’s tip')
        self.assertRedirects(self.client.post(url, {'text': 'Look up River Concerts'}), url)
        lead = BookingLead.objects.get(group=self.group)
        self.assertContains(self.client.get(url),
            f'<time datetime="{lead.created_at.isoformat(timespec="milliseconds")}" data-local-time>')
        preview = self.client.post(reverse('booking:research_preview', args=['ai_leads']), follow=True)
        self.assertContains(preview, lead.text)
        run = preview.context['run']
        self.assertEqual(self.client.post(reverse('booking:research_confirm', args=[run.pk]),
            {'consent': 'analyze_evidence'}).status_code, 302)
        later = BookingLead.objects.create(group=self.group, text='A later tip')
        common = {'source_url': SOURCE, 'quote': 'River Concerts is accepting 2027 bookings.'}
        rows = [dict(common, kind='peer', name='River Band'),
            dict(common, kind='location', locations=[LOCATION]),
            dict(common, kind='contact', contact=CONTACT, locations=[LOCATION]),
            dict(common, kind='opportunity', name='River Concerts 2027 bookings', event_year='2027',
                locations=[LOCATION], application_url=SOURCE)]
        with patch('booking.services.ai_research.http_json', side_effect=self.response(rows)) as http:
            process_batch(review_ai=True)
        self.assertEqual(json.loads(http.call_args.kwargs['body']['input'])['lead'], lead.text)
        run.refresh_from_db()
        lead.refresh_from_db()
        self.assertEqual((run.status, run.processed, lead.processed_run_id), ('succeeded', 1, run.pk))
        self.assertCountEqual(run.bookingcandidate_set.values_list('proposed__kind', flat=True),
            ['peer', 'location', 'contact', 'opportunity'])
        self.assertEqual(BookingLead.objects.filter(processed_at__isnull=True).count(), 2)
        self.assertIsNone(later.processed_at)
        self.assertContains(self.client.get(url), 'Researched')

    def upload_export(self, name, body, destination):
        return self.client.post(reverse('booking:leads'), {'action': 'import', 'destination': destination,
            'export': SimpleUploadedFile(name, body.encode())}, follow=True)

    def direct_import(self, rows, columns=()):
        url = reverse('booking:leads')
        preview = self.client.post(url, {'action': 'preview_import', 'destination': 'direct',
            'export': SimpleUploadedFile('data.json', json.dumps(rows).encode())})
        self.assertContains(preview, 'Import directly into Local Band')
        return self.client.post(url, {'action': 'confirm_import', 'preview': preview.context['preview'],
            'columns': columns}, follow=True)

    def test_direct_csv_requires_confirmation_and_imports_only_matching_pending_records(self):
        self.assertContains(self.client.get(reverse('booking:leads')), 'Import directly (skip Review)')
        header = 'lead_id,name,kind,official_url,capacity,region,contact_email\n'
        stage = f'stage,Main Stage,venue,{SOURCE},300,North,hello@stage.example\n'
        other = f'other,Leave Pending,venue,{SOURCE},400,South,other@stage.example\n'
        self.upload_export('venues.csv', header + stage + other, 'review')
        page = self.upload_export('stage.csv', header + stage, 'direct')
        self.assertContains(page, 'Import directly into Local Band')
        self.assertFalse(BookingLocation.objects.exists())
        data = {'action': 'confirm_import', 'preview': page.context['preview'], 'columns': ['capacity']}
        url = reverse('booking:leads')
        self.assertContains(self.client.post(url, data, follow=True), '1 imported directly.')
        venue = BookingLocation.objects.get()
        self.assertEqual((venue.capacity, venue.region), (300, ''))
        self.assertEqual(venue.contacts.get().email, 'hello@stage.example')
        self.assertEqual(BookingCandidate.objects.get(status='pending').title, 'Leave Pending')
        self.assertContains(self.client.post(url, data, follow=True), '1 duplicates skipped')
        self.assertEqual(BookingLocation.objects.count(), 1)
        self.assertFalse(BookingJob.objects.exists())

    def test_direct_import_links_peers_and_saves_incomplete_opportunity_location(self):
        peer = {'peer_id': 'artist', 'band': 'North Sound', 'linked_master_lead_ids': 'park'}
        self.upload_export('artist.json', json.dumps([peer]), 'review')
        self.assertContains(self.direct_import([peer], ['linked_master_lead_ids']), '1 imported directly.')
        event = {'lead_id': 'park', 'name': 'Summer Sounds', 'kind': 'series', 'official_url': SOURCE,
            'season': '2027', 'status': 'open', 'apply_url': SOURCE, 'contact_email': 'parks@city.example'}
        complete = dict(event, lead_id='hall', name='Winter Fair', performance_date='2027-12-01')
        result = self.direct_import([event, complete, complete])
        self.assertContains(result, '1 imported directly.')
        self.assertContains(result, '1 duplicates skipped')
        self.assertEqual(BookingOpportunity.objects.get().name, 'Winter Fair')
        self.assertEqual(BookingArtistReference.objects.get().locations.get().name, 'Summer Sounds')
        self.assertEqual(BookingContact.objects.get().locations.count(), 2)
        pending = BookingCandidate.objects.get(status='pending')
        self.assertContains(self.client.get(reverse('booking:candidate', args=[pending.pk])), 'Location saved')
        self.assertEqual(self.confirm(pending).status_code, 302)
        self.assertEqual(BookingOpportunity.objects.count(), 2)
        self.assertEqual(BookingLocation.objects.count(), 2)
        self.assertEqual(BookingContact.objects.count(), 1)

    def test_direct_import_respects_rejections_suppressions_and_conflicts(self):
        from .models import BookingSuppression
        venue = {'name': 'Rejected', 'kind': 'venue', 'official_url': SOURCE}
        self.upload_export('rejected.json', json.dumps([venue]), 'review')
        BookingCandidate.objects.update(status='rejected')
        BookingSuppression.objects.create(group=self.group, kind='domain', value='blocked.example')
        blocked = dict(venue, name='Blocked', official_url='https://blocked.example/')
        conflict = dict(venue, name='Conflict', contact_email='archived@stage.example')
        BookingContact.objects.create(group=self.group, name='Archived', email=conflict['contact_email'], is_archived=True)
        result = self.direct_import([venue, blocked, conflict, dict(venue, name='Valid')])
        self.assertContains(result, '1 suppressed')
        self.assertEqual(BookingLocation.objects.get().name, 'Valid')
        self.assertEqual(BookingCandidate.objects.get(status='pending').title, 'Conflict')
        self.assertEqual(BookingCandidate.objects.get(status='rejected').title, 'Rejected')

    def test_direct_import_invalid_row_rolls_back_file(self):
        venue = {'name': 'Venue', 'kind': 'venue', 'official_url': SOURCE}
        result = self.direct_import([venue, dict(venue, name='Invalid', latitude='123')])
        self.assertContains(result, 'Row 2')
        self.assertFalse(BookingLocation.objects.exists())
        self.assertFalse(BookingCandidate.objects.exists())

    def test_direct_import_defers_contact_conflict_without_modifying_existing_venue(self):
        venue = BookingLocation.objects.create(group=self.group, name='Hall')
        contact = BookingContact.objects.create(group=self.group, name='Buyer', email='buyer@hall.example')
        BookingContactLocation.objects.create(group=self.group, location=venue, contact=contact)
        result = self.direct_import([{'name': 'Hall', 'kind': 'venue', 'official_url': SOURCE,
            'address': '123 Main St', 'contact_email': 'someone@hall.example'}])
        self.assertContains(result, 'Awaiting Review · 1')
        venue.refresh_from_db()
        self.assertEqual(venue.address, '')
        self.assertEqual(venue.contacts.get(), contact)
        pending = BookingCandidate.objects.get(status='pending')
        self.assertIn('different booking contact', pending.analysis['import_notice'])

    def test_import_sourced_leads_into_review_without_ai(self):
        self.config.ai_enabled = False
        self.config.save()
        rows = [{'id': 'pavilion', 'name': 'Pavilion Nights', 'kind': 'series', 'city': 'Lakewood',
            'organizer': 'Lakewood Parks', 'official_url': SOURCE, 'season': 2027, 'status': 'open',
            'apply_url': 'mailto:parks@city.example', 'deadline_on': '2027-03-01',
            'event_start': '2027-06-10', 'event_end': '2027-06-11'},
            {'id': 'fair', 'name': 'County Fair', 'kind': 'fair', 'status': 'outreach', 'official_url': SOURCE,
             'organizer': 'Fair Board', 'research_note': 'Ask about their outdoor stage.'}]
        result = self.upload_export('dot.json', json.dumps({'leads': rows}), 'review')
        self.assertContains(result, '2 added to Review.')
        self.assertFalse(BookingLocation.objects.exists())
        self.assertFalse(BookingJob.objects.exists())
        opportunity = BookingCandidate.objects.get(title='Pavilion Nights')
        self.assertEqual(opportunity.proposed['kind'], 'opportunity')
        self.assertNotIn('event_date', opportunity.proposed)
        self.assertNotIn('deadline', opportunity.proposed)
        self.assertContains(self.client.get(reverse('booking:research')), 'Accept Pavilion Nights')
        self.assertContains(self.client.get(reverse('booking:candidate', args=[opportunity.pk])), 'Open web source')
        rows[0]['deadline_excerpt'] = 'Apply by March 1 for the 2027 concerts.'
        self.assertContains(self.upload_export('updated.json', json.dumps(rows), 'review'), '1 pending suggestions updated.')
        opportunity.refresh_from_db()
        self.assertEqual(opportunity.proposed['deadline'], '2027-03-01')
        self.assertEqual(self.confirm(opportunity).status_code, 302)
        saved = BookingOpportunity.objects.get()
        self.assertEqual(saved.contact.email, 'parks@city.example')
        self.assertEqual(saved.venue.location_type, 'concert_series')
        location = BookingCandidate.objects.get(title='County Fair')
        self.assertEqual(self.confirm(location).status_code, 302)
        self.assertContains(self.upload_export('again.json', json.dumps(rows), 'review'), '2 duplicates skipped.')
        self.assertEqual(BookingCandidate.objects.count(), 2)
        self.assertEqual(BookingResearchRun.objects.count(), 1)

    def test_watchlist_and_geocoded_import_link_after_review_in_either_order(self):
        url = reverse('booking:leads')
        location = {'lead_id': 'stage', 'name': 'City Stage', 'city': 'Seattle', 'kind': 'venue',
            'latitude': '47.60123', 'longitude': '-122.337', 'coordinate_quality': 'Street match',
            'source_url': SOURCE, 'contact_kind': 'direct_booking', 'email': 'book@stage.example',
            'phone': '555-0123', 'role': 'Talent buyer', 'example_date': '2027-04-30',
            'capacity': '1,200', 'contact_preference': 'artist_email', 'venue': 'River Park',
            'checked_on': '2026-12-10', 'evidence': 'A long list of prior shows. ' * 85}
        peer = {'peer_id': 'peer-river', 'band': 'River Band', 'artist_url': 'https://river.example/',
            'watchlist_group': 'priority', 'linked_master_lead_ids': 'stage; another-stage',
            'aliases': 'Name to exclude'}
        for row, selected in [(location, ['capacity', 'coordinate_quality', 'evidence', 'example_date',
                                        'contact_preference', 'venue', 'checked_on']),
                              (peer, ['watchlist_group', 'linked_master_lead_ids'])]:
            preview = self.client.post(url, {'action': 'preview_import', 'destination': 'review',
                'export': SimpleUploadedFile('data.json', json.dumps([row]).encode())})
            self.assertContains(preview, 'Optional columns')
            if row is location:
                self.assertContains(preview, 'value="capacity" checked')
                self.assertNotContains(preview, 'value="example_date" checked')
            self.assertFalse(BookingCandidate.objects.filter(status='pending').exists())
            confirm = {'action': 'confirm_import', 'preview': preview.context['preview'], 'columns': selected}
            self.assertRedirects(self.client.post(url, confirm), url)
            candidate = BookingCandidate.objects.get(status='pending')
            self.assertNotIn('Name to exclude', str(candidate.proposed))
            self.assertNotIn('Name to exclude', candidate.excerpt)
            self.assertEqual(self.confirm(candidate).status_code, 302)
            self.assertContains(self.client.post(url, confirm, follow=True), '1 duplicates skipped')
        artist = BookingArtistReference.objects.get()
        venue = BookingLocation.objects.get()
        self.assertEqual(venue.latitude, Decimal('47.601230'))
        self.assertEqual(venue.capacity, 1200)
        self.assertEqual(venue.host_site, 'River Park')
        self.assertEqual(venue.checked_on.isoformat(), '2026-12-10')
        self.assertEqual(venue.contacts.get().contact_preference, 'artist_email')
        self.assertEqual(artist.watchlist_group, 'priority')
        self.assertEqual(artist.locations.get(), venue)
        self.assertEqual(artist.pending_lead_ids, ['another-stage'])
        self.assertEqual(artist.aliases, '')
        exported = self.client.get(reverse('booking:export_records')).json()
        self.assertEqual(exported['peer_locations'], [{'peer_id': artist.pk, 'location_id': venue.pk}])
        self.assertIn('Street match', venue.location_evidence)
        self.assertEqual(venue.contacts.get().email, 'book@stage.example')
        self.assertEqual(venue.contacts.get().phone, '555-0123')
        self.assertEqual(BookingEvidence.objects.get(record_identity=venue.identity,
            field_name='discovery').import_fields['evidence'], location['evidence'].strip())
        self.assertFalse(BookingOpportunity.objects.exists())
        self.assertContains(self.client.get(reverse('booking:record_detail', args=['artists', artist.pk])), 'City Stage')
        self.assertContains(self.client.get(reverse('booking:location_detail', args=[venue.pk])), 'River Band')
        self.assertFalse(BookingJob.objects.exists())

    def test_unverified_public_channel_is_saved_with_a_warning(self):
        row = {'name': 'Music in the Park', 'kind': 'series', 'source_url': SOURCE,
            'contact_kind': 'not_found', 'contact_preference': 'contact_page', 'contact_url': SOURCE}
        self.upload_export('public.json', json.dumps([row]), 'review')
        candidate = BookingCandidate.objects.get()
        self.assertEqual(self.confirm(candidate).status_code, 302)
        contact = BookingLocation.objects.get().contacts.get()
        self.assertEqual(contact.tags, 'Unverified booking contact')
        self.assertEqual(contact.website, SOURCE)

    def test_review_import_accepts_large_files_and_protects_prior_approvals(self):
        export = 'lead_id,name,kind,city,source_url,contact_kind,role,season\n'
        export += ''.join(f'id-{i},Hall {i},venue,Olympia,{SOURCE},not_found,Unknown,2027\n' for i in range(1049))
        self.assertContains(self.upload_export('venues.csv', export, 'review'), '1049 added to Review.')
        candidate = BookingCandidate.objects.get(title='Hall 1')
        self.assertEqual(self.confirm(candidate).status_code, 302)
        self.assertFalse(BookingContact.objects.exists())
        changed = {'lead_id': 'id-1', 'name': 'Hall 1', 'kind': 'venue', 'city': 'Olympia',
            'source_url': SOURCE, 'season': '2027', 'address': '100 Main St'}
        self.assertContains(self.upload_export('update.json', json.dumps([changed]), 'review'), '1 added to Review.')
        self.assertEqual(BookingLocation.objects.get().address, '')
        revised = BookingCandidate.objects.get(title='Hall 1', status='pending')
        self.assertEqual(self.confirm(revised).status_code, 302)
        self.assertEqual(BookingLocation.objects.get().address, '100 Main St')
        self.assertContains(self.upload_export('again.json', json.dumps([changed]), 'review'), '1 duplicates skipped.')

    def test_import_preview_rejects_tampering_and_bad_coordinates(self):
        url = reverse('booking:leads')
        response = self.client.post(url, {'action': 'confirm_import', 'preview': 'changed'}, follow=True)
        self.assertContains(response, 'expired or changed')
        row = {'lead_id': 'site', 'name': 'Site', 'kind': 'venue', 'source_url': SOURCE, 'latitude': 47.2}
        response = self.upload_export('bad.json', json.dumps([row]), 'review')
        self.assertContains(response, 'Supply both latitude and longitude')
        self.assertFalse(BookingCandidate.objects.exists())

    def test_invalid_import_rolls_back_and_suppressed_sources_are_skipped(self):
        from .models import BookingSuppression
        header = 'name,kind,official_url\n'
        row = 'First Event,event,' + SOURCE + '\n'
        result = self.upload_export('bad.csv', header + row + 'Another Event,event,javascript:alert(1)', 'review')
        self.assertContains(result, 'Row 2')
        self.assertFalse(BookingCandidate.objects.exists())
        self.assertFalse(BookingResearchRun.objects.exists())
        BookingSuppression.objects.create(group=self.group, kind='domain', value='festival.example')
        self.assertContains(self.upload_export('blocked.csv', header + row, 'review'), '1 suppressed.')
        self.assertFalse(BookingCandidate.objects.exists())

    def test_research_queue_csv_and_json_are_idempotent_within_band(self):
        csv_data = '\ufeffname,notes\r\nHarbor Fest,"Local music, outdoor stage"\r\n'
        self.assertContains(self.upload_export('dot.csv', csv_data, 'queue'), '1 lead queued.')
        lead = BookingLead.objects.get()
        self.assertIn('Local music, outdoor stage', lead.text)
        lead.processed_at = timezone.now()
        lead.save()
        row = {'notes': 'Local music, outdoor stage', 'name': 'Harbor Fest'}
        self.assertContains(self.upload_export('dot.json', json.dumps([row, row]), 'queue'), '2 duplicate rows skipped.')
        self.assertEqual(BookingLead.objects.count(), 1)

    def test_scheduled_research_rotates_after_completed_requests(self):
        from .services.ai_research import scheduled_search_plan
        self.user.is_staff = True
        self.user.save()
        form = {'enabled': 'on', 'budget_usd': '0.95', 'interval_days': 7,
            'research_brief': 'Look for regional fair lineups featuring cover bands.'}
        self.assertRedirects(self.client.post(reverse('booking:jobs'), form), reverse('booking:jobs'))
        self.assertEqual(enqueue_due(), 1)
        run = BookingResearchRun.objects.get()
        self.assertEqual(run.scope['research_brief'], form['research_brief'])
        first = run.scope['search_plan'][0]
        self.assertTrue(first['places'])
        with patch('booking.services.ai_research.http_json', side_effect=self.response([])) as http:
            process_batch(review_ai=True)
        payload = json.loads(http.call_args.kwargs['body']['input'])
        self.assertEqual(payload['research_brief'], form['research_brief'])
        self.assertEqual(payload['research_focus'], first)
        next_plan = scheduled_search_plan(self.group, run.kind, run.scope, form['research_brief'])
        self.assertEqual(next_plan['research_offset'], 1)
        self.assertNotEqual(next_plan['search_plan'][0]['source_type'], first['source_type'])
        self.assertNotEqual(next_plan['search_plan'][0]['places'], first['places'])

    def test_automation_researches_leads_first_within_its_share(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        first = BookingLead.objects.create(group=self.group, text='First lead')
        second = BookingLead.objects.create(group=self.group, text='Second lead')
        schedule = BookingAISchedule.objects.create(group=self.group, actor=self.user, enabled=True,
            budget_usd=Decimal('0.65'))
        caps = []
        for kind in ('ai_leads', 'ai_peers', 'ai_locations', 'ai_opportunities'):
            self.assertEqual(enqueue_due(), 1)
            cycle = BookingAICycle.objects.get(schedule=schedule)
            self.assertEqual(cycle.current_run.kind, kind)
            caps.append(Decimal(cycle.current_run.scope['total_maximum_usd']))
            if kind == 'ai_leads':
                self.assertEqual(cycle.current_run.scope['lead_ids'], [first.pk])
            with patch('booking.services.ai_research.http_json', side_effect=self.response([])):
                process_batch(review_ai=True)
        self.assertEqual(enqueue_due(), 0)
        cycle.refresh_from_db()
        self.assertEqual(cycle.status, 'succeeded')
        self.assertLessEqual(sum(caps), schedule.budget_usd)
        self.assertTrue(BookingLead.objects.filter(pk=second.pk, processed_at__isnull=True).exists())

    def test_disabling_automation_preserves_schedule_fields(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        next_due = timezone.now() + timedelta(days=1)
        schedule = BookingAISchedule.objects.create(group=self.group, actor=self.user,
            enabled=True, interval_days=30, budget_usd=Decimal('3.25'), next_due=next_due)
        url = reverse('booking:jobs')
        self.assertFalse(self.client.get(url).context['automation_form'].fields['budget_usd'].disabled)
        self.assertRedirects(self.client.post(url, {}), url)
        schedule.refresh_from_db()
        self.assertFalse(schedule.enabled)
        self.assertEqual((schedule.interval_days, schedule.budget_usd, schedule.next_due),
            (30, Decimal('3.25'), next_due))
        form = self.client.get(url).context['automation_form']
        for name in ('interval_days', 'next_due', 'budget_usd'):
            self.assertIn(' disabled', str(form[name]))

    def test_automation_saves_browser_local_time_and_rejects_past_times(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        url = reverse('booking:jobs')
        pacific = ZoneInfo('America/Los_Angeles')
        now = timezone.now().astimezone(pacific).replace(second=0, microsecond=0)
        future = now + timedelta(days=2)
        form = {'enabled': 'on', 'budget_usd': '0.95', 'interval_days': 7,
            'browser_timezone': pacific.key, 'next_due': future.strftime('%Y-%m-%dT%H:%M')}
        self.assertRedirects(self.client.post(url, form), url)
        schedule = BookingAISchedule.objects.get(group=self.group)
        self.assertEqual(schedule.next_due, future)
        self.assertContains(self.client.get(url), 'data-scheduled-time')

        past = now - timedelta(days=2)
        response = self.client.post(url, {**form, 'next_due': past.strftime('%Y-%m-%dT%H:%M')})
        self.assertFormError(response.context['automation_form'], 'next_due', 'Choose a future date and time.')
        schedule.refresh_from_db()
        self.assertEqual(schedule.next_due, future)

    def test_previous_public_results_feed_not_clause_and_are_deduplicated(self):
        run = new_preview(self.group, self.user, 'ai_peers', {})
        confirm_preview(self.group, self.user, run.pk)
        row = {'kind': 'peer', 'name': 'Existing Act', 'source_url': SOURCE, 'quote': 'Playing live.'}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row])):
            process_batch()
        followup = new_preview(self.group, self.user, 'ai_peers', {})
        confirm_preview(self.group, self.user, followup.pk)
        with patch('booking.services.ai_research.http_json',
                   side_effect=self.response([row, {**row, 'name': 'New Act'}])) as http:
            process_batch()
        body = http.call_args.kwargs['body']
        self.assertIn('NOT clause', body['instructions'])
        self.assertEqual(json.loads(body['input'])['exclude_previous_results'], [{'name': 'Existing Act'}])
        self.assertEqual(list(followup.bookingcandidate_set.values_list('title', flat=True)), ['New Act'])

    def test_email_retention_controls_are_linked_from_preferences(self):
        retention_url = reverse('booking:email_retention')
        review = self.client.get(reverse('booking:research'))
        self.assertNotContains(review, 'Imported email retention')
        self.assertNotContains(review, 'Remove all imported email data')
        self.assertNotContains(review, retention_url)
        preferences = self.client.get(reverse('booking:preferences'))
        self.assertContains(preferences, retention_url)
        self.assertContains(preferences, 'Search Information')
        self.assertContains(self.client.get(reverse('booking:settings')), 'Booking · Search Information')
        retention = self.client.get(retention_url)
        self.assertContains(retention, 'Booking · Imported email retention')
        self.assertContains(retention, 'Remove all imported email data')
        self.assertContains(retention, reverse('booking:export_mail'))

    def test_url_search_reviews_four_record_types_from_the_approved_page(self):
        self.config.search_center = ''
        self.config.save()
        url = reverse('booking:research_preview', args=['ai_url'])
        self.assertContains(self.client.get(url), 'Public page URL')
        quote = 'Rock Trio plays River Concerts in Portland. River Booking accepts applications for the 2027 season.'
        rows = [
            {'kind': 'peer', 'name': 'Rock Trio'},
            {'kind': 'location', 'locations': [LOCATION]},
            {'kind': 'contact', 'contact': {'name': CONTACT['name']}, 'locations': [LOCATION]},
            {'kind': 'opportunity', 'name': '2027 applications', 'locations': [LOCATION], 'event_year': '2027',
             'application_url': 'https://festival.example/form'},
        ]
        for row in rows:
            row.update(quote=quote, source_url='https://unrelated.example')
        with (patch('booking.services.ai_research.fetch_source', return_value=(SOURCE, 'text/html',
                  f'<p>{quote}</p><a href="/form">Apply</a>')) as fetch,
              patch('booking.services.ai_research.http_json', side_effect=self.response(rows, web=False)) as http):
            response = self.client.post(url, {'url': SOURCE})
            self.assertEqual(response.status_code, 302)
            self.assertContains(self.client.get(response.url), SOURCE)
            fetch.assert_not_called()
            http.assert_not_called()
            run = BookingResearchRun.objects.get(kind='ai_url')
            self.client.post(reverse('booking:research_confirm', args=[run.pk]), {'consent': 'analyze_evidence'})
            process_batch(review_ai=True)
        self.assertEqual(fetch.call_args.args[1], SOURCE)
        self.assertNotIn('tools', http.call_args.kwargs['body'])
        self.assertIn(quote, http.call_args.kwargs['body']['input'])
        run.refresh_from_db()
        self.assertEqual(run.status, 'succeeded', run.last_error_code)
        self.assertEqual(set(run.bookingcandidate_set.values_list('source_ref', flat=True)), {SOURCE})
        self.assertEqual({row['kind'] for row in run.bookingcandidate_set.values_list('proposed', flat=True)},
            {'peer', 'location', 'contact', 'opportunity'})

    def test_second_approval_cannot_queue_same_category(self):
        self.start('ai_peers')
        page = self.client.post(reverse('booking:research_preview', args=['ai_peers']))
        self.assertEqual(page.status_code, 302)
        duplicate = BookingResearchRun.objects.get(kind='ai_peers', status='preview')
        response = self.client.post(reverse('booking:research_confirm', args=[duplicate.pk]),
            {'consent': 'analyze_evidence'})
        self.assertContains(response, 'research_already_running', status_code=400)
        self.assertEqual(BookingJob.objects.filter(kind='ai_peers').count(), 1)

    def test_result_target_batches_and_reports_per_location_cost(self):
        target_url = reverse('booking:research_preview', args=['ai_locations'])
        self.assertContains(self.client.post(target_url, {'target': 25}), 'Enter a result target', status_code=400)
        response = self.client.post(target_url, {'target': 5})
        self.assertContains(self.client.get(response.url), 'Estimated cost per location at the target')
        run = BookingResearchRun.objects.get(kind='ai_locations')
        self.assertEqual(run.scope['request_limit'], 3)
        self.client.post(reverse('booking:research_confirm', args=[run.pk]), {'consent': 'analyze_evidence'})

        def row(name, email=''):
            return {'kind': 'location', 'source_url': SOURCE, 'quote': 'Live music this summer.',
                'contact': {'name': 'Booking', 'email': email},
                'locations': [{**LOCATION, 'name': name}]}

        first = [row('First', 'one@example.org'), row('Second')]
        second = [row('First', 'two@example.org'), row('Third'), row('Fourth'), row('Fifth')]
        with patch('booking.services.ai_research.http_json',
                side_effect=self.response(first) + self.response(second)) as http:
            process_batch(review_ai=True)
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        self.assertEqual(http.call_count, 4)
        self.assertEqual(json.loads(http.call_args.kwargs['body']['input'])['already_found'], ['First', 'Second'])
        run.refresh_from_db()
        self.assertEqual((run.status, run.processed), ('succeeded', 5))
        self.assertEqual(run.bookingcandidate_set.filter(title='First').count(), 1)
        self.assertContains(self.client.get(response.url), 'Estimated cost per location found')

    def test_legacy_contact_search_results_remain_reviewable(self):
        run = new_preview(self.group, self.user, 'ai_contacts', {})
        confirm_preview(self.group, self.user, run.pk)
        row = {'kind': 'contact', 'source_url': SOURCE, 'quote': 'Booking inquiries contact River Booking.',
            'contact': CONTACT, 'locations': [LOCATION]}
        unnamed_channel = {**row, 'contact': {'name': 'No channel'}}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row, unnamed_channel])):
            process_batch(review_ai=True)
        self.assertEqual(self.confirm(run.bookingcandidate_set.get()).status_code, 302)
        self.assertEqual(BookingContact.objects.get().email, CONTACT['email'])

    def test_location_search_fills_fields_and_contacts_without_overwriting_saved_data(self):
        self.config.home_latitude = Decimal('45.523012')
        self.config.home_longitude = Decimal('-122.658012')
        self.config.save()
        existing = BookingLocation.objects.create(group=self.group, name=LOCATION['name'], city='Portland',
            notes='My existing note', location_type='concert_series')
        related = BookingContact.objects.create(group=self.group, **CONTACT)
        previous = BookingLocation.objects.create(group=self.group, name='Previous location')
        BookingContactLocation.objects.create(group=self.group, contact=related, location=previous)
        run = self.start('ai_locations')
        location = {**LOCATION, 'address': '100 River Ave', 'state': 'OR', 'website': SOURCE,
            'latitude': '45.523012', 'longitude': '-122.658012', 'tags': 'outdoors, summer',
            'notes': 'Outdoor concert series.', 'location_evidence': '100 River Ave at 45.523012, -122.658012',
            'location_source_url': SOURCE, 'capacity': '700', 'county': 'Multnomah'}
        row = {'kind': 'location', 'source_url': SOURCE, 'quote': 'The series features live music.',
            'locations': [location], 'contacts': [{**CONTACT, 'phone': '503-555-0110', 'website': SOURCE,
                'tags': 'booking office', 'notes': 'Handles performer scheduling.', 'source_url': SOURCE,
                'contact_preference': 'artist_form', 'booking_form': SOURCE,
                'quote': 'For performer scheduling call River Booking at 503-555-0110.'},
                {'name': 'Festival Programming', 'email': 'programming@festival.example'}]}
        unsupported = {**row, 'locations': [{**location, 'name': 'Unverified Coordinates',
            'longitude': '-123.10'}], 'contacts': []}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row, unsupported])):
            process_batch(review_ai=True)
        candidate = run.bookingcandidate_set.get(title=LOCATION['name'])
        invalid = run.bookingcandidate_set.get(title='Unverified Coordinates')
        self.assertNotIn('latitude', invalid.proposed['locations'][0])
        self.assertNotIn('longitude', invalid.proposed['locations'][0])
        review = self.client.get(reverse('booking:research'), {'miles': '1'})
        self.assertContains(review, '0.0 mi')
        self.assertNotContains(review, 'Unverified Coordinates')
        page = self.client.get(reverse('booking:candidate', args=[candidate.pk]))
        self.assertContains(page, '45.523012, -122.658012')
        self.assertNotContains(page, 'Festival Programming')
        self.assertContains(page, 'Handles performer scheduling.')
        self.assertEqual(self.confirm(candidate).status_code, 302)
        existing.refresh_from_db()
        related.refresh_from_db()
        self.assertEqual((existing.address, existing.state, existing.website, existing.notes),
            ('100 River Ave', 'OR', SOURCE, 'My existing note'))
        self.assertEqual(str(existing.longitude), '-122.658012')
        self.assertEqual(existing.tags, 'outdoors, summer')
        self.assertEqual(existing.capacity, 700)
        self.assertEqual(existing.county, 'Multnomah')
        self.assertEqual(related.booking_form, SOURCE)
        self.assertEqual(related.contact_preference, 'artist_form')
        self.assertEqual(related.phone, '503-555-0110')
        self.assertEqual(related.tags, 'booking office')
        self.assertEqual(set(related.locations.values_list('pk', flat=True)), {previous.pk, existing.pk})
        self.assertEqual(existing.contacts.count(), 1)
        self.assertTrue(BookingEvidence.objects.filter(record_identity=existing.identity, field_name='location', source_ref=SOURCE).exists())

    def test_location_review_can_save_only_the_email_contact(self):
        existing = BookingLocation.objects.create(group=self.group, name=LOCATION['name'],
            city=LOCATION['city'], notes='My location notes')
        BookingGmailConnection.objects.create(group=self.group, is_connected=True, mailbox='band@example.com',
            granted_scopes=[GMAIL_READ_SCOPE])
        run = self.start('ai_gmail')
        candidate = BookingCandidate.objects.create(group=self.group, run=run, source_key='contact-only-location',
            source_type='gmail', title=existing.name, excerpt='Booking contact is River Booking.',
            proposed={'kind': 'location', 'name': existing.name, 'locations': [{**LOCATION, 'address': '100 River Ave'}],
                'contact': {**CONTACT, 'notes': 'Booking office'}})
        url = reverse('booking:candidate', args=[candidate.pk])
        self.assertContains(self.client.get(url), 'Save contact only')
        self.assertRedirects(self.client.post(url, {'action': 'accept_contact'}), reverse('booking:research'))
        candidate.refresh_from_db()
        existing.refresh_from_db()
        contact = BookingContact.objects.get(group=self.group, email=CONTACT['email'])
        self.assertEqual(candidate.status, 'accepted')
        self.assertEqual(contact.notes, 'Booking office')
        self.assertFalse(contact.locations.exists())
        self.assertEqual(BookingLocation.objects.filter(group=self.group).count(), 1)
        self.assertEqual((existing.address, existing.notes), ('', 'My location notes'))

    def test_opportunity_search_preserves_published_fee(self):
        run = self.start('ai_opportunities')
        row = {'kind': 'opportunity', 'name': 'River stage applications', 'city': 'Portland', 'category': 'outdoors',
            'source_url': SOURCE, 'quote': '2027 applications for the River stage.', 'event_year': '2027',
            'application_url': SOURCE, 'expected_fee_usd': '1500', 'fee_evidence': 'Performers receive $1,500 USD.',
            'fee_source_url': SOURCE, 'locations': [LOCATION], 'series': [{**LOCATION, 'name': 'Summer music'}],
            'contacts': [CONTACT], 'tags': 'summer', 'notes': 'Shows are outdoors.'}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row])):
            process_batch(review_ai=True)
        self.assertEqual(self.confirm(run.bookingcandidate_set.get()).status_code, 302)
        opportunity = BookingOpportunity.objects.get()
        self.assertEqual(opportunity.venue.name, LOCATION['name'])
        self.assertEqual(str(opportunity.expected_fee), '1500.00')
        self.assertEqual(opportunity.event_date.isoformat(), '2027-06-12')

    def test_web_jobs_use_sources_and_promote_each_record_type(self):
        rows = [
            ('ai_peers', {'kind': 'peer', 'name': 'Rock Trio', 'city': 'Portland'}),
            ('ai_locations', {'kind': 'location', 'locations': [LOCATION], 'contact': CONTACT}),
            ('ai_opportunities', {'kind': 'opportunity', 'name': 'Open stage applications', 'city': 'Portland',
                'locations': [LOCATION], 'contact': CONTACT, 'event_year': '2027', 'deadline': '2027-04-30',
                'application_url': SOURCE}),
        ]
        for job, row in rows:
            run = self.start(job)
            row.update(source_url=SOURCE, quote='Applications for the 2027 event close April 30, 2027.')
            with patch('booking.services.ai_research.http_json',
                    side_effect=self.response([row, {**row, 'source_url': 'https://invented.example'}])) as http:
                process_batch(review_ai=True)
            run.refresh_from_db()
            self.assertEqual(run.status, 'succeeded', run.last_error_code)
            self.assertEqual(http.call_args.kwargs['body']['tools'], [{'type': 'web_search', 'search_context_size': 'low'}])
            self.assertFalse(http.call_args.kwargs['body']['store'])
            candidate = BookingCandidate.objects.get(run=run)
            self.assertEqual(candidate.status, 'pending')
            confirmation = self.confirm(candidate)
            self.assertEqual(confirmation.status_code, 302, confirmation.context['error'] if confirmation.context else None)
        self.assertEqual(BookingArtistReference.objects.get().name, 'Rock Trio')
        location, contact, opportunity = BookingLocation.objects.get(), BookingContact.objects.get(), BookingOpportunity.objects.get()
        self.assertEqual(location.location_type, 'concert_series')
        self.assertEqual(opportunity.venue, location)
        self.assertEqual(opportunity.contact, contact)
        self.assertEqual(opportunity.application_url, SOURCE)
        self.assertEqual(opportunity.verified_deadline.isoformat(), '2027-04-30')
        self.assertEqual(list(contact.locations.all()), [location])
        self.assertEqual(BookingAIUsage.objects.filter(result='completed').count(), 3)
        hints = json.loads(http.call_args.kwargs['body']['input'])['starting_points']
        self.assertEqual(hints['Peers'][0]['name'], 'Rock Trio')
        self.assertNotIn('booking@', json.dumps(hints))

    def test_review_table_actions_use_the_same_linked_record_confirmation(self):
        run = self.start('ai_opportunities')
        rows = [{'kind': 'opportunity', 'name': name, 'locations': [LOCATION], 'contact': CONTACT,
            'event_year': '2027', 'source_url': SOURCE, 'application_url': SOURCE, 'quote': 'Applications open for 2027.'}
            for name in ('Open stage applications', 'Summer gala auditions')]
        rows[0]['event_date'] = '2027-06-12'
        with patch('booking.services.ai_research.http_json', side_effect=self.response(rows)):
            process_batch(review_ai=True)
        ready = BookingCandidate.objects.get(run=run, title=rows[0]['name'])
        needs_date = BookingCandidate.objects.get(run=run, title=rows[1]['name'])
        self.assertNotContains(self.client.get(reverse('booking:overview')), '+ Opportunity')
        review_page = self.client.get(reverse('booking:research'))
        self.assertContains(review_page, '<th scope="col">Accept</th><th scope="col">Reject</th>', html=True)
        self.assertContains(review_page, f'aria-label="Accept {ready.title}"')
        self.assertContains(review_page, f'aria-label="Reject {needs_date.title}"')

        url = reverse('booking:candidate', args=[needs_date.pk])
        failure = self.client.post(url, {'action': 'accept'}, HTTP_ACCEPT='application/json')
        self.assertEqual(failure.status_code, 422)
        self.assertIn('specific event date', failure.json()['error'])
        self.assertFalse(BookingLocation.objects.exists())
        self.assertFalse(BookingContact.objects.exists())
        needs_date.refresh_from_db()
        self.assertEqual(needs_date.status, 'pending')

        accepted = self.client.post(reverse('booking:candidate', args=[ready.pk]), {'action': 'accept'},
            HTTP_ACCEPT='application/json')
        self.assertEqual(accepted.json(), {'status': 'accepted'})
        opportunity = BookingOpportunity.objects.get()
        self.assertEqual(opportunity.contact.email, CONTACT['email'])
        self.assertEqual(opportunity.venue.name, LOCATION['name'])
        self.assertTrue(BookingContactLocation.objects.filter(contact=opportunity.contact,
            location=opportunity.venue).exists())
        rejected = self.client.post(url, {'action': 'reject'}, HTTP_ACCEPT='application/json')
        self.assertEqual(rejected.json(), {'status': 'rejected'})
        self.assertEqual(self.client.post(url, {'action': 'reject'}, HTTP_ACCEPT='application/json').status_code, 409)
        self.assertNotContains(self.client.get(reverse('booking:research')), needs_date.title)

    def test_location_search_budgets_for_search_context_and_explains_an_overage(self):
        preview = self.client.post(reverse('booking:research_preview', args=['ai_locations']), {'target': 4}, follow=True)
        run = preview.context['run']
        self.assertEqual(run.scope['maximum_usd'], '0.152096')
        self.assertEqual(self.client.post(reverse('booking:research_confirm', args=[run.pk]),
            {'consent': 'analyze_evidence'}).status_code, 302)
        valid = {'kind': 'location', 'source_url': SOURCE, 'quote': 'Live music at River Concerts.', 'locations': [LOCATION]}
        first = self.response([valid])
        first[1]['usage']['input_tokens'] = 60000
        second = self.response([])
        second[1]['usage']['input_tokens'] = 150000
        with patch('booking.services.ai_research.http_json', side_effect=[*first, *second]) as http:
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        run.refresh_from_db()
        self.assertEqual((run.status, run.last_error_code, run.processed), ('failed', 'ai_cost_exceeded', 1))
        self.assertEqual(http.call_args.kwargs['body']['tools'], [{'type': 'web_search', 'search_context_size': 'low'}])
        page = self.client.get(reverse('booking:research_run', args=[run.pk]))
        self.assertContains(page, '150000 input tokens')
        self.assertContains(page, 'Estimated cost $0.160600')
        self.assertContains(page, 'Approved estimate $0.152096')

    def test_location_search_targets_event_organizers_and_saves_named_programs(self):
        run = self.start('ai_locations')
        rows = [
            {'kind': 'location', 'source_url': SOURCE, 'quote': 'The organizer presents local bands.',
             'locations': [{'name': name, 'city': 'Portland', 'location_type': location_type}]}
            for name, location_type in [
                ('Neighborhood Porchfest', 'festival'),
                ('Downtown Arts Walk', 'event'),
                ('City Summer Concerts', 'concert_series'),
                ('Music Hall', 'venue'),
            ]
        ]
        with patch('booking.services.ai_research.http_json', side_effect=self.response(rows)) as http:
            process_batch(review_ai=True)
        request = http.call_args.kwargs['body']
        self.assertEqual(request['max_tool_calls'], 2)
        self.assertIn('porchfests', request['instructions'])
        self.assertIn('parks department summer concert series', request['instructions'])
        self.assertIn('at most one permanent venue', request['instructions'])
        results = {candidate.title: candidate.proposed['locations'][0]['location_type']
            for candidate in run.bookingcandidate_set.all()}
        self.assertEqual(results, {row['locations'][0]['name']: row['locations'][0]['location_type'] for row in rows})

    def test_census_radius_includes_nearby_cities_and_respects_exclusions(self):
        places = places_within_radius(47.252199, -122.459832, 20, 'Lakewood')
        self.assertEqual(places[0], 'Tacoma, WA')
        self.assertIn('Kent, WA', places)
        self.assertIn('Puyallup, WA', places)
        self.assertNotIn('Lakewood, WA', places)
        self.assertNotIn('Seattle, WA', places)

    def test_city_search_approves_exact_places_and_resumes_after_daily_limit(self):
        self.config.search_center = 'Tacoma, WA'
        self.config.daily_request_limit = 1
        self.config.save()
        cities = ['Tacoma, WA', 'Kent, WA']
        url = reverse('booking:research_preview', args=['ai_locations'])
        with patch('booking.services.ai_research.places_within_radius', return_value=cities) as places:
            preview = self.client.post(url, {'city_search': 'yes'})
        self.assertEqual(places.call_args.args[:2], (47.252199, -122.459832))
        self.assertEqual(preview.status_code, 302)
        page = self.client.get(preview.url)
        self.assertContains(page, '2 places in this run')
        self.assertContains(page, 'Kent, WA')
        self.assertFalse(BookingJob.objects.exists())
        run = BookingResearchRun.objects.get(kind='ai_locations')
        self.client.post(reverse('booking:research_confirm', args=[run.pk]), {'consent': 'analyze_evidence'})

        def row(name, city):
            return {'kind': 'location', 'source_url': SOURCE, 'quote': 'Local music on the festival stage.',
                'locations': [{'name': name, 'city': city, 'state': 'WA', 'location_type': 'festival'}]}

        with patch('booking.services.ai_research.http_json',
                side_effect=self.response([row('Tacoma Porchfest', 'Tacoma'), row('Other festival', 'Seattle')])) as http:
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        payload = json.loads(http.call_args.kwargs['body']['input'])
        self.assertEqual(payload['target_city'], 'Tacoma, WA')
        self.assertTrue(all('Tacoma, WA' in query for query in payload['queries']))
        self.assertEqual(http.call_count, 2)
        run.refresh_from_db()
        self.assertEqual((run.status, run.last_error_code, run.processed), ('queued', 'daily_budget_paused', 1))
        self.assertGreater(run.job.run_after, timezone.now())

        BookingBudgetReservation.objects.update(day=timezone.now().date() - timedelta(days=1))
        BookingJob.objects.filter(pk=run.job_id).update(run_after=timezone.now())
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row('Kent series', 'Kent')])) as http:
            process_batch(review_ai=True)
        self.assertEqual(json.loads(http.call_args.kwargs['body']['input'])['target_city'], 'Kent, WA')
        run.refresh_from_db()
        self.assertEqual((run.status, run.processed), ('succeeded', 2))
        self.assertEqual(set(run.bookingcandidate_set.values_list('title', flat=True)), {'Tacoma Porchfest', 'Kent series'})

    def test_confirmation_rolls_back_location_when_opportunity_needs_contact(self):
        run = self.start('ai_opportunities')
        row = {'kind': 'opportunity', 'name': 'Open stage applications', 'city': 'Portland', 'locations': [LOCATION],
            'event_year': '2027', 'application_url': SOURCE, 'source_url': SOURCE, 'quote': '2027 music applications'}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([row])):
            process_batch()
        candidate = BookingCandidate.objects.get(run=run)
        response = self.confirm(candidate)
        self.assertContains(response, 'Choose or enter a booking contact')
        self.assertContains(response, 'aria-controls="existing-contact"')
        self.assertFalse(BookingLocation.objects.exists())
        self.assertFalse(BookingOpportunity.objects.exists())
        self.assertEqual(self.client.post(reverse('booking:candidate', args=[candidate.pk]),
            {'action': 'accept', 'event_date': '2027-06-12', 'contact_name': CONTACT['name'], 'contact_email': CONTACT['email']}).status_code, 302)
        self.assertEqual(BookingOpportunity.objects.get().contact.email, CONTACT['email'])

    def test_gmail_inquiry_queues_public_research_for_a_previously_analyzed_email(self):
        mailbox = 'band@example.com'
        BookingGmailConnection.objects.create(group=self.group, is_connected=True, mailbox=mailbox,
            granted_scopes=[GMAIL_READ_SCOPE])
        message_id = 'pavilion-inquiry'
        reference = BookingConversationReference.objects.create(group=self.group, message_id=message_id,
            source_key=digest(digest(mailbox) + ':' + message_id), ai_analyzed=True,
            expires_at=timezone.now() + timedelta(days=7))
        run = self.start('ai_gmail')
        name = 'Summer Nights at the Pavilion'
        quote = f'Are you currently booking musicians for {name}?'
        text = quote + ' Private production notes can be shared on request.'
        organizer = 'parks@city.example'
        message = {'id': message_id, 'internalDate': '1715900000000', 'payload': {'mimeType': 'text/plain',
            'body': {'data': base64.urlsafe_b64encode(text.encode()).decode()},
            'headers': [{'name': 'From', 'value': mailbox}, {'name': 'To', 'value': organizer}]}}
        extracted = [{'kind': 'opportunity_lead', 'name': name, 'quote': quote}]
        with (patch('booking.services.ai_research.GmailReader') as reader,
              patch('booking.services.ai_research.http_json', side_effect=self.response(extracted, web=False)) as http):
            gmail = reader.return_value
            gmail.messages.return_value = {'messages': [{'id': message_id}]}
            gmail.message_text.return_value = message
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        self.assertNotIn('tools', http.call_args.kwargs['body'])
        self.assertIn(organizer, http.call_args.kwargs['body']['input'])
        run.refresh_from_db()
        reference.refresh_from_db()
        self.assertEqual(run.status, 'succeeded')
        self.assertTrue(reference.opportunity_scanned)
        self.assertFalse(run.bookingcandidate_set.exists())
        lead = BookingLead.objects.get(gmail_reference=reference)
        self.assertEqual(lead.text, f'Look up booking opportunities for {name}. Organizer domain city.example.')

        lead_run = self.start('ai_leads')
        event_date = timezone.localdate() + timedelta(days=30)
        public_result = {'kind': 'opportunity', 'name': name, 'event_year': str(event_date.year),
            'event_date': event_date.isoformat(), 'locations': [LOCATION], 'source_url': SOURCE,
            'contact': {'name': 'Parks Department', 'email': organizer, 'source_url': SOURCE,
                'quote': 'Contact the Parks Department for performer booking.'},
            'quote': f'{name} takes place on {event_date.isoformat()}.'}
        with patch('booking.services.ai_research.http_json', side_effect=self.response([public_result])) as http:
            process_batch(review_ai=True)
        public_request = http.call_args.kwargs['body']
        self.assertIn('tools', public_request)
        self.assertNotIn(organizer, public_request['input'])
        self.assertNotIn('Private production notes', public_request['input'])
        self.assertEqual(lead_run.bookingcandidate_set.get(status='pending').proposed['kind'], 'opportunity')

        later = new_preview(self.group, self.user, 'ai_gmail', {})
        confirm_preview(self.group, self.user, later.pk)
        with (patch('booking.services.ai_research.GmailReader') as reader,
              patch('booking.services.ai_research.http_json') as http):
            gmail = reader.return_value
            gmail.messages.return_value = {'messages': [{'id': message_id}]}
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        gmail.message_text.assert_not_called()
        http.assert_not_called()
        self.client.post(reverse('booking:purge_mail'), {'confirm': 'delete_imported_email'})
        self.assertFalse(BookingLead.objects.filter(pk=lead.pk).exists())

    def test_gmail_uses_mail_text_and_confirms_all_contact_locations(self):
        BookingGmailConnection.objects.create(group=self.group, is_connected=True, mailbox='band@example.com',
            granted_scopes=[GMAIL_READ_SCOPE])
        run = self.start('ai_gmail')
        body = 'River Booking books River Concerts and North Park in Portland.'
        encoded = base64.urlsafe_b64encode(body.encode()).decode()
        message = {'id': 'message-1', 'internalDate': '1715900000000', 'payload': {'mimeType': 'text/plain',
            'body': {'data': encoded}, 'headers': [{'name': 'From', 'value': CONTACT['email']}]}}
        rows = [{'kind': 'contact', 'contact': CONTACT, 'quote': body,
            'locations': [LOCATION, {'name': 'North Park', 'city': 'Portland', 'location_type': 'venue'}]}]
        with (patch('booking.services.ai_research.GmailReader') as reader,
              patch('booking.services.ai_research.http_json', side_effect=self.response(rows, web=False)) as http):
            gmail = reader.return_value
            gmail.messages.return_value = {'messages': [{'id': 'message-1'}]}
            gmail.message_text.return_value = message
            process_batch(review_ai=True)
            process_batch(review_ai=True)
        run.refresh_from_db()
        self.assertEqual(run.status, 'succeeded', run.last_error_code)
        self.assertEqual(run.processed, 1)
        self.assertIn(body, http.call_args.kwargs['body']['input'])
        self.assertNotIn('tools', http.call_args.kwargs['body'])
        self.assertIn('{in:inbox in:sent}', gmail.messages.call_args.args[0])
        candidate = BookingCandidate.objects.get(run=run)
        self.assertFalse(BookingLocation.objects.exists())
        self.assertEqual(self.confirm(candidate).status_code, 302)
        self.assertEqual(set(BookingContact.objects.get().locations.values_list('name', flat=True)), {'River Concerts', 'North Park'})
        self.assertRedirects(self.client.post(reverse('booking:purge_mail'), {'confirm': 'delete_imported_email'}),
            reverse('booking:email_retention'))
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, 'purged')
        self.assertEqual(candidate.proposed, {})
        self.assertEqual(BookingLocation.objects.count(), 2)

    def test_gmail_output_limit_keeps_completed_messages_and_reports_the_cause(self):
        BookingGmailConnection.objects.create(group=self.group, is_connected=True, mailbox='band@example.com',
            granted_scopes=[GMAIL_READ_SCOPE])
        run = self.start('ai_gmail')
        incomplete = {'status': 'incomplete', 'incomplete_details': {'reason': 'max_output_tokens'},
            'usage': {'input_tokens': 200, 'output_tokens': self.config.max_output_tokens}}
        with (patch('booking.services.ai_research.GmailReader') as reader,
              patch('booking.services.ai_research.http_json', side_effect=[*self.response([], web=False),
                  {'input_tokens': 200}, incomplete]) as http):
            gmail = reader.return_value
            gmail.messages.return_value = {'messages': [{'id': 'first'}, {'id': 'second'}]}
            gmail.message_text.side_effect = lambda message_id: {
                'id': message_id, 'internalDate': '1715900000000', 'snippet': 'Booking inquiry'}
            for _ in range(3):
                process_batch(review_ai=True)
        run.refresh_from_db()
        self.assertEqual((run.status, run.last_error_code, run.processed), ('failed', 'ai_output_token_limit', 1))
        self.assertEqual(list(BookingConversationReference.objects.filter(ai_analyzed=True).values_list('message_id', flat=True)), ['first'])
        self.assertEqual(http.call_count, 4)
        self.assertTrue(BookingAIUsage.objects.filter(job=run.job, result='ai_output_token_limit').exists())
        detail_url = reverse('booking:research_run', args=[run.pk])
        detail = self.client.get(detail_url)
        self.assertContains(detail, 'OpenAI reached this run’s output limit of 2048 tokens.')
        self.assertNotContains(detail, 'Preview Gmail Search with the saved limit')

        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        saved = self.client.post(reverse('admin_home'), {'action': 'policy', 'ai_enabled': 'on',
            'ai_model': self.config.ai_model, 'monthly_budget_usd': self.config.monthly_budget_usd,
            'daily_request_limit': self.config.daily_request_limit, 'max_output_tokens': 100000}, follow=True)
        self.assertContains(saved, 'This band’s output limit is 100,000 tokens.')

        detail = self.client.get(detail_url)
        self.assertContains(detail, 'This band’s saved output limit is 100000 tokens per email.')
        self.assertContains(detail, 'Preview Gmail Search with the saved limit')
        preview = self.client.post(reverse('booking:research_preview', args=['ai_gmail']), follow=True)
        self.assertContains(preview, 'Maximum output per email 100000 tokens.')
        self.assertEqual(BookingJob.objects.filter(kind='ai_gmail').count(), 1)

    def test_gmail_uses_the_configured_output_limit_for_new_runs(self):
        from .services.ai_research import validate_scope

        BookingGmailConnection.objects.create(group=self.group, is_connected=True, mailbox='band@example.com',
            granted_scopes=[GMAIL_READ_SCOPE])
        response = self.client.post(reverse('booking:research_preview', args=['ai_gmail']))
        self.assertEqual(response.status_code, 302)
        previous = BookingResearchRun.objects.get(kind='ai_gmail', status='preview')
        self.config.max_output_tokens = 100000
        self.config.save(update_fields=['max_output_tokens'])
        validate_scope(self.group, 'ai_gmail', previous.scope)
        self.assertEqual(previous.scope['max_output_tokens'], 2048)
        approval = self.client.post(reverse('booking:research_confirm', args=[previous.pk]),
            {'consent': 'analyze_evidence'})
        self.assertContains(approval, 'Start a fresh preview from Jobs.', status_code=400)
        self.assertFalse(BookingJob.objects.filter(kind='ai_gmail').exists())
        self.client.post(reverse('booking:research_cancel', args=[previous.pk]))

        run = self.start('ai_gmail')
        self.assertEqual(run.scope['max_output_tokens'], 100000)
        self.assertEqual(Decimal(run.scope['maximum_usd']), Decimal('0.208192'))
        self.assertContains(self.client.get(reverse('booking:research_run', args=[run.pk])),
            'Maximum output per email 100000 tokens.')
        with (patch('booking.services.ai_research.GmailReader') as reader,
              patch('booking.services.ai_research.http_json', side_effect=self.response([], web=False)) as http):
            gmail = reader.return_value
            gmail.messages.return_value = {'messages': [{'id': 'message'}]}
            gmail.message_text.return_value = {'id': 'message', 'internalDate': '1715900000000'}
            process_batch(review_ai=True)
        self.assertEqual(http.call_args.kwargs['body']['max_output_tokens'], 100000)
