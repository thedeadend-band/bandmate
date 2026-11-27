"""Persistent local UI testing with its own database, files and credentials.

Run with the repository venv: python ops/local_test.py setup | run | check.
Public search and geocoding are disabled by default in this profile.
"""
import argparse
import json
import math
import os
from pathlib import Path
import secrets
import struct
import subprocess
import sys
import wave

REPO = Path(__file__).resolve().parent.parent
ROOT = REPO / '.local-test'


def private_file(path, value):
    if not path.exists():
        with path.open('x', encoding='utf-8') as stream:
            stream.write(value)
    path.chmod(0o600)
    return path.read_text(encoding='utf-8')


def configure(providers=False):
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    ROOT.chmod(0o700)
    sys.path.insert(0, str(REPO))
    os.environ['DJANGO_SETTINGS_MODULE'] = 'bandmate.settings'
    os.environ['DJANGO_LOG_LEVEL'] = 'WARNING'
    from django.conf import settings
    from cryptography.fernet import Fernet
    settings.SECRET_KEY = private_file(ROOT / 'django-secret', secrets.token_urlsafe(48))
    private_file(ROOT / 'credential-keys', Fernet.generate_key().decode())
    settings.BANDMATE_SECRET_KEY_FILE = str(ROOT / 'credential-keys')
    settings.DATABASES['default']['NAME'] = ROOT / 'db.sqlite3'
    settings.DEBUG = True
    settings.ALLOWED_HOSTS = ['127.0.0.1', 'localhost', 'testserver']
    settings.SECURE_PROXY_SSL_HEADER = None
    settings.SECURE_SSL_REDIRECT = False
    settings.CSRF_TRUSTED_ORIGINS = []
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    for setting, directory in [('SONGS_DIR', 'songs'), ('MEDIA_ROOT', 'media'),
            ('STATIC_ROOT', 'static'), ('WAVEFORM_CACHE_DIR', 'waveforms'),
            ('AUDIO_CACHE_DIR', 'audio-cache'), ('STAGING_DIR', 'song-staging')]:
        path = ROOT / directory
        path.mkdir(exist_ok=True)
        setattr(settings, setting, str(path))
    for name in ('GOOGLE_CALENDAR_CLIENT_ID', 'GOOGLE_CALENDAR_CLIENT_SECRET',
            'GOOGLE_CALENDAR_REDIRECT_URI',
            'BOOKING_GEOCODER', 'BOOKING_OPENCAGE_KEY'):
        setattr(settings, name, '')
    if not providers:
        settings.BOOKING_SEARCH_PROVIDER = ''
        settings.BOOKING_BRAVE_KEY = ''
        settings.BOOKING_PROVIDER_DAILY_LIMIT = 0
        settings.BOOKING_PROVIDER_BAND_DAILY_LIMIT = 0
    if not providers or (not settings.BOOKING_OPENAI_MODELS and not settings.BOOKING_AI_PRICING):
        model_config = ROOT / 'openai-models.json'
        pricing = json.loads(model_config.read_text(encoding='utf-8')) if model_config.is_file() else {}
        settings.BOOKING_OPENAI_MODELS = tuple(pricing)
        settings.BOOKING_AI_PRICING = pricing
    settings.BOOKING_SEND_DAILY_LIMIT = 0
    import django
    django.setup()


def sample_audio():
    folder = ROOT / 'songs' / 'Local Test - Sound Check'
    folder.mkdir(exist_ok=True)
    if not (folder / 'master.wav').exists():
        rate = 22050
        with wave.open(str(folder / 'master.wav'), 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(rate)
            audio.writeframes(b''.join(struct.pack('<h', int(1600 * math.sin(2 * math.pi * 220 * n / rate)
                * min(1, n / 220, (rate * 8 - n) / 220))) for n in range(rate * 8)))
        (folder / 'info.json').write_text(json.dumps({'title': 'Sound Check', 'artist': 'Local Test',
            'tempo': 120, 'key': 'A', 'time_signature': '4/4'}))
        (folder / 'lyrics.lrc').write_text('[00:00.00]Local playback test\n[00:04.00]Eight-second test tone\n')
    return folder.name


def setup():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from django.contrib.auth.models import User
    from django.core.management import call_command
    from django.db import transaction
    from player.models import Group, GroupMembership, GroupSong
    from booking.models import BookingSettings
    from ops.booking_examples import seed_booking_examples
    from calendar_integrations.models import GroupCalendarRole, BandmateLocalCalendar, LocalEvent

    call_command('migrate', interactive=False, verbosity=0)
    call_command('collectstatic', interactive=False, verbosity=0)
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    booking_marker = ROOT / 'seed-booking-v2.complete'
    if (ROOT / 'seed-v1.complete').exists():
        if not booking_marker.exists():
            band = Group.objects.filter(name='Local Test Band', booking_settings__enabled=True).first()
            manager = User.objects.filter(username='localmanager', group_memberships__group=band).first() if band else None
            if manager:
                with transaction.atomic():
                    seed_booking_examples(band, manager, today, sample_audio())
                private_file(booking_marker, 'Added fictional South Sound booking records.\n')
                print('Added South Sound Booking examples to the existing test band.')
            else:
                print('South Sound examples need the enabled Local Test Band and its localmanager account.')
        print('Existing test data retained; migrations/static files checked.')
        return
    passwords = json.loads(private_file(ROOT / 'accounts.json', json.dumps({
        name: secrets.token_urlsafe(15) for name in ('localmanager', 'localeditor', 'localviewer')})))
    private_file(ROOT / 'login.txt', 'LOCAL TEST ACCOUNTS — http://127.0.0.1:8000\n\n' + '\n\n'.join(
        f'Username: {name}\nPassword: {password}' for name, password in passwords.items()) +
        '\n\nlocalmanager: site admin + Calendar manager\nlocaleditor: Calendar editor\nlocalviewer: Calendar viewer\n')
    song_name = sample_audio()
    with transaction.atomic():
        band, _ = Group.objects.get_or_create(name='Local Test Band')
        control, _ = Group.objects.get_or_create(name='Local Control Band (Booking off)')
        BookingSettings.objects.get_or_create(group=band, defaults={'enabled': True,
            'search_center': 'Tacoma, WA', 'genres': 'Indie rock, Americana', 'ai_enabled': False})
        BookingSettings.objects.get_or_create(group=control, defaults={'enabled': False})
        users = {}
        for name, role in [('localmanager', 'manager'), ('localeditor', 'editor'), ('localviewer', 'viewer')]:
            user, created = User.objects.get_or_create(username=name, defaults={
                'is_staff': role == 'manager', 'is_superuser': role == 'manager'})
            if created:
                user.set_password(passwords[name]); user.save()
            users[name] = user
            for group in (band, control):
                membership, _ = GroupMembership.objects.get_or_create(group=group, user=user)
                GroupCalendarRole.objects.get_or_create(membership=membership, defaults={'role': 'calendar_' + role})
        manager = users['localmanager']
        for group in (band, control):
            calendar, _ = BandmateLocalCalendar.objects.get_or_create(group=group, name='Local test calendar',
                defaults={'timezone': 'America/Los_Angeles', 'write_enabled': True})
            start = datetime.combine(today + timedelta(days=1), datetime.min.time(), ZoneInfo('America/Los_Angeles')).replace(hour=18)
            LocalEvent.objects.get_or_create(calendar=calendar, title='Local sound check', defaults={
                'starts_at': start, 'ends_at': start + timedelta(hours=2), 'timezone': 'America/Los_Angeles',
                'location': 'Practice room (sample)', 'created_by': manager, 'updated_by': manager})
        GroupSong.objects.get_or_create(group=band, song_name=song_name, defaults={'status': 'active'})
        seed_booking_examples(band, manager, today, song_name)
    private_file(booking_marker, 'Added fictional South Sound booking records.\n')
    private_file(ROOT / 'seed-v1.complete', 'Seeded once. Restarting or repeating setup preserves edits.\n')
    print('Created test bands, three role accounts, calendars, opportunities, draft, resources, rehearsal and sample audio.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['setup', 'run', 'check', 'worker', '_openai_worker'])
    parser.add_argument('--providers', action='store_true', help='Load OpenAI and Brave Search settings from the environment.')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('Use a port between 1024 and 65535.')
    if args.action == 'worker' and not args.providers:
        parser.error('Use worker --providers when testing live providers.')
    configure(args.providers)
    from django.core.management import call_command
    if args.action == 'setup':
        setup()
    elif not (ROOT / 'seed-v1.complete').exists():
        parser.error('Run setup first.')
    call_command('check')
    print(f'Isolated data: {ROOT}')
    print(f'Login details: {ROOT / "login.txt"}')
    if args.action in ('worker', '_openai_worker'):
        call_command('booking_worker', once=args.action == 'worker',
            review_ai=args.action == '_openai_worker', lock_file=str(ROOT / ('openai-worker.lock' if args.action == '_openai_worker' else 'booking-worker.lock')))
    if args.action == 'run':
        print(f'Local test server: http://127.0.0.1:{args.port}', flush=True)
        launcher = [sys.executable, str(Path(__file__).resolve()), '_openai_worker']
        if args.providers:
            launcher.append('--providers')
        worker = subprocess.Popen(launcher)
        try:
            call_command('runserver', f'127.0.0.1:{args.port}', use_reloader=False)
        finally:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()


if __name__ == '__main__':
    main()
