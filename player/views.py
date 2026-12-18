import hashlib
import base64
import json
import re
import secrets
import shutil
import subprocess
import zipfile
from functools import lru_cache, wraps
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import numpy as np
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from datetime import date, timedelta
from urllib import request as urlrequest
from urllib import error as urlerror

from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import ensure_csrf_cookie
from django.contrib.auth.models import User
from django.db.models import Count, F
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_safe
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django_ratelimit.decorators import ratelimit

from .models import (
    BandIntegrationSettings, Group, GroupMembership, GroupSong,
    Setlist, SetlistEntry, SongCelebrationDismissal, SongReadiness,
    PitchShiftJob, PlaybackPreference, SpotifyConnection,
    UserProfile,
)
from .user_display import user_display_name
from .setlist_forms import SetlistDetailsForm


def _staff_required(view_func):
    """Allow only authenticated staff (is_staff) users."""
    @wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff:
            raise Http404
        return view_func(request, *args, **kwargs)
    return wrapper

AUDIO_EXTENSIONS = {'.mp3', '.wav', '.flac', '.ogg', '.aiff', '.aif'}
LOSSLESS_EXTENSIONS = {'.flac', '.wav', '.aiff', '.aif'}
TRACK_CATEGORY_ORDER = (
    'master', 'vocals', 'guitars', 'bass', 'keys', 'drums', 'click', 'other',
)

CONTENT_TYPES = {
    '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav',
    '.flac': 'audio/flac',
    '.ogg': 'audio/ogg',
    '.aiff': 'audio/aiff',
    '.aif': 'audio/aiff',
}


def _songs_dir() -> Path:
    return Path(settings.SONGS_DIR)


def _safe_song_path(song_name: str) -> Path:
    """Resolve song directory path, guarding against path traversal."""
    songs_dir = _songs_dir()
    song_path = (songs_dir / song_name).resolve()
    try:
        song_path.relative_to(songs_dir.resolve())
    except ValueError:
        raise Http404
    if not song_path.is_dir():
        raise Http404
    return song_path


def _safe_track_path(song_path: Path, track_filename: str) -> Path:
    """Resolve track file path, guarding against path traversal."""
    track_path = (song_path / track_filename).resolve()
    try:
        track_path.relative_to(song_path.resolve())
    except ValueError:
        raise Http404
    if not track_path.is_file():
        raise Http404
    return track_path


def _get_tracks(song_path: Path) -> list[dict]:
    tracks = []
    for f in sorted(song_path.iterdir()):
        if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS:
            tracks.append({
                'name': f.stem,
                'filename': f.name,
                'extension': f.suffix.lower(),
                'category': _track_category(f.stem),
            })
    tracks.sort(key=lambda t: (0 if t['name'].lower() == 'master' else 1, t['name'].lower()))
    return tracks


def _track_category(track_name: str) -> str:
    name = track_name.lower()
    if name == 'master' or name.startswith('master.'):
        return 'master'
    if 'click' in name or 'metronome' in name:
        return 'click'
    if 'vocal' in name or 'voice' in name:
        return 'vocals'
    if 'guitar' in name or 'gtr' in name:
        return 'guitars'
    if 'bass' in name:
        return 'bass'
    if any(word in name for word in ('piano', 'keys', 'keyboard', 'organ', 'synth')):
        return 'keys'
    if any(word in name for word in ('drum', 'percussion', 'kick', 'snare', 'cymbal')):
        return 'drums'
    return 'other'


def _available_categories(tracks: list[dict]) -> list[str]:
    present = {track['category'] for track in tracks}
    return [category for category in TRACK_CATEGORY_ORDER if category in present]


def _playback_categories(user, group) -> list[str]:
    preference, _ = PlaybackPreference.objects.get_or_create(
        user=user, group=group, defaults={'enabled_categories': ['master']})
    selected = preference.enabled_categories or ['master']
    return [value for value in selected if value in TRACK_CATEGORY_ORDER] or ['master']


def _read_song_info(song_path: Path) -> dict | None:
    info_path = song_path / 'info.json'
    if not info_path.is_file():
        return None
    try:
        return json.loads(info_path.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return None


def _tempo_variant_rate(info: dict) -> float:
    source = info.get('tempo')
    target = info.get('tempo_shift_bpm')
    if (
        isinstance(source, int) and source > 0
        and isinstance(target, int) and target > 0
    ):
        return target / source
    return 1.0


def _active_pitch_manifest(song_path: Path) -> tuple[Path, dict] | None:
    info = _read_song_info(song_path) or {}
    semitones = info.get('pitch_shift_semitones', 0)
    target_tempo = info.get('tempo_shift_bpm')
    original_tempo = info.get('tempo')
    has_pitch_shift = isinstance(semitones, int) and semitones != 0
    has_tempo_shift = (
        isinstance(target_tempo, int)
        and target_tempo > 0
        and target_tempo != original_tempo
    )
    if not has_pitch_shift and not has_tempo_shift:
        return None

    variants_root = song_path / 'pitch-variants'
    variant_dir = variants_root / 'active'
    if not variant_dir.is_dir() and has_pitch_shift and not has_tempo_shift:
        # Backward compatibility for variants generated before tempo changes.
        variant_dir = variants_root / f'{semitones:+d}'
    manifest_path = variant_dir / 'manifest.json'
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if manifest.get('semitones') != semitones:
        return None
    if has_tempo_shift and manifest.get('tempo_bpm') != target_tempo:
        return None
    if not isinstance(manifest.get('tracks'), dict):
        return None
    return variant_dir, manifest


def _playback_track(song_path: Path, original_track: Path) -> Path:
    active = _active_pitch_manifest(song_path)
    if not active:
        return original_track
    variant_dir, manifest = active
    filename = manifest['tracks'].get(original_track.name)
    if not filename:
        return original_track
    candidate = (variant_dir / filename).resolve()
    try:
        candidate.relative_to(variant_dir.resolve())
    except ValueError:
        return original_track
    return candidate if candidate.is_file() else original_track


def _find_original_master_track(song_path: Path):
    """Return the first file whose stem is 'master' (case-insensitive)."""
    for f in song_path.iterdir():
        if (
            f.is_file()
            and f.stem.lower() == 'master'
            and f.suffix.lower() in AUDIO_EXTENSIONS
        ):
            return f
    return None


def _find_master_track(song_path: Path):
    original = _find_original_master_track(song_path)
    return _playback_track(song_path, original) if original else None


def _parse_lrc_time(time_str):
    """Convert 'mm:ss.ms' to float seconds."""
    m = re.match(r'(\d+):(\d+)\.(\d+)', time_str.strip())
    if not m:
        return 0.0
    mins, secs, frac = m.groups()
    return int(mins) * 60 + int(secs) + int(frac) / (10 ** len(frac))


def _transpose_key_label(key: str, semitones: int) -> str:
    match = re.match(r'^([A-Ga-g])([#b]?)(.*)$', key.strip())
    if not match or not semitones:
        return key
    note, accidental, suffix = match.groups()
    pitch_classes = {
        'C': 0, 'C#': 1, 'Db': 1, 'D': 2, 'D#': 3, 'Eb': 3,
        'E': 4, 'F': 5, 'F#': 6, 'Gb': 6, 'G': 7, 'G#': 8,
        'Ab': 8, 'A': 9, 'A#': 10, 'Bb': 10, 'B': 11,
    }
    source = note.upper() + accidental
    if source not in pitch_classes:
        return key
    sharp_names = ('C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B')
    flat_names = ('C', 'Db', 'D', 'Eb', 'E', 'F', 'Gb', 'G', 'Ab', 'A', 'Bb', 'B')
    names = flat_names if accidental == 'b' or semitones < 0 else sharp_names
    return f'{names[(pitch_classes[source] + semitones) % 12]}{suffix}'


def _load_song_info(song_path: Path):
    """Read info.json from a song directory. Returns dict or None."""
    data = _read_song_info(song_path)
    if data is None:
        return None
    try:
        tempo_rate = _tempo_variant_rate(data)
        if data.get('lyric_offset'):
            offset = data['lyric_offset']
            if isinstance(offset, (int, float)):
                data['lyric_offset_secs'] = float(offset)
            else:
                data['lyric_offset_secs'] = _parse_lrc_time(str(offset))
        else:
            data['lyric_offset_secs'] = 0
        data['lyric_offset_secs'] = round(
            data['lyric_offset_secs'] / tempo_rate, 3)
        semitones = data.get('pitch_shift_semitones', 0)
        if isinstance(semitones, int) and semitones and data.get('key'):
            data['original_key'] = data['key']
            data['key'] = _transpose_key_label(str(data['key']), semitones)
        target_tempo = data.get('tempo_shift_bpm')
        if isinstance(target_tempo, int) and target_tempo > 0:
            data['original_tempo'] = data.get('tempo')
            data['tempo'] = target_tempo
        # Normalize optional nested keys to avoid template lookup noise.
        guitars = data.get('guitars')
        if isinstance(guitars, dict):
            for role in ('lead_guitar', 'rhythm_guitar', 'bass_guitar'):
                g = guitars.get(role)
                if isinstance(g, dict):
                    g.setdefault('type', '')
                    g.setdefault('capo', '')
                    g.setdefault('tuning', '')
        return data
    except (json.JSONDecodeError, OSError):
        return None


def _save_song_info(song_path: Path, data: dict):
    info_path = song_path / 'info.json'
    info_path.write_text(json.dumps(data, indent=2), encoding='utf-8')


def _load_lyrics(song_path: Path):
    """Read lyrics.lrc and return list of {time, text} dicts, or None."""
    lrc_path = song_path / 'lyrics.lrc'
    if not lrc_path.is_file():
        return None
    try:
        lines = lrc_path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return None
    tempo_rate = _tempo_variant_rate(_read_song_info(song_path) or {})
    result = []
    pattern = re.compile(r'^\[(\d+:\d+\.\d+)\]\s?(.*)')
    for line in lines:
        m = pattern.match(line.strip())
        if m:
            result.append({
                'time': round(_parse_lrc_time(m.group(1)) / tempo_rate, 3),
                'text': m.group(2),
            })
    return result if result else None


SPOTIFY_SCOPES = (
    'playlist-read-private '
    'playlist-read-collaborative '
    'playlist-modify-private '
    'playlist-modify-public '
    'user-read-private'
)
SPOTIFY_BREAK_TRACK_URI = 'spotify:track:5kiJ9x6eX37H5J9lyyXkua'


def _spotify_config(group_id):
    integration = BandIntegrationSettings.for_group(group_id)
    return integration.spotify_client_id.strip(), integration.spotify_client_secret.strip()


def _spotify_redirect_uri(request):
    return request.build_absolute_uri('/spotify/callback/')


def _spotify_call(method, url, access_token, payload=None):
    data = None
    headers = {'Authorization': f'Bearer {access_token}'}
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urlrequest.Request(url, data=data, method=method, headers=headers)
    try:
        with urlrequest.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode('utf-8') if resp.readable() else ''
            if not raw:
                return {}
            return json.loads(raw)
    except urlerror.HTTPError as e:
        detail = e.read().decode('utf-8', errors='replace') if hasattr(e, 'read') else str(e)
        raise RuntimeError(f'Spotify API error ({e.code}): {detail[:300]}')


def _spotify_refresh(connection):
    client_id, client_secret = _spotify_config(connection.group_id)
    if not client_id or not client_secret:
        raise RuntimeError('Spotify client ID/secret are not configured in admin settings.')
    if not connection.refresh_token:
        raise RuntimeError('Missing Spotify refresh token. Reconnect your account.')

    token_url = 'https://accounts.spotify.com/api/token'
    creds = base64.b64encode(f'{client_id}:{client_secret}'.encode('utf-8')).decode('utf-8')
    body = urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': connection.refresh_token,
    }).encode('utf-8')
    req = urlrequest.Request(
        token_url,
        data=body,
        method='POST',
        headers={
            'Authorization': f'Basic {creds}',
            'Content-Type': 'application/x-www-form-urlencoded',
        },
    )
    with urlrequest.urlopen(req, timeout=30) as resp:
        token_data = json.loads(resp.read().decode('utf-8'))

    with transaction.atomic():
        Group.objects.filter(pk=connection.group_id).update(name=F('name'))
        if _spotify_config(connection.group_id) != (client_id, client_secret):
            raise RuntimeError('Spotify settings changed. Retry the connection.')
        connection.access_token = token_data.get('access_token', '')
        expires_in = int(token_data.get('expires_in', 3600))
        connection.token_expires_at = timezone.now() + timedelta(seconds=max(60, expires_in - 60))
        new_refresh = token_data.get('refresh_token')
        if new_refresh:
            connection.refresh_token = new_refresh
        connection.save(update_fields=['access_token', 'refresh_token', 'token_expires_at', 'updated_at'])


def _spotify_access_token(request):
    conn = SpotifyConnection.objects.filter(user=request.user, group=request.active_group).first()
    if not conn:
        raise RuntimeError('Spotify is not connected for this user.')
    if conn.token_expired():
        _spotify_refresh(conn)
        conn.refresh_from_db()
    return conn.access_token


def _spotify_playlist_id(value):
    raw = (value or '').strip()
    if not raw:
        return ''
    if raw.startswith('spotify:playlist:'):
        return raw.split(':')[-1]
    if '/playlist/' in raw:
        p = urlparse(raw)
        try:
            return p.path.split('/playlist/')[1].split('/')[0]
        except Exception:
            return ''
    return raw


def _spotify_track_uri(value):
    raw = (value or '').strip()
    if not raw:
        return ''
    if raw.startswith('spotify:track:'):
        return raw
    if '/track/' in raw:
        p = urlparse(raw)
        try:
            tid = p.path.split('/track/')[1].split('/')[0]
            return f'spotify:track:{tid}'
        except Exception:
            return ''
    if re.fullmatch(r'[A-Za-z0-9]{22}', raw):
        return f'spotify:track:{raw}'
    return raw if raw.startswith('spotify:') else ''


def _youtube_video_id(value):
    raw = (value or '').strip()
    if not raw:
        return ''
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', raw):
        return raw
    if 'youtu.be/' in raw:
        try:
            return raw.split('youtu.be/')[1].split('?')[0].split('&')[0]
        except Exception:
            return ''
    if 'youtube.com' in raw and 'v=' in raw:
        try:
            return raw.split('v=')[1].split('&')[0]
        except Exception:
            return ''
    return ''


def _spotify_search_tracks(access_token, query, limit=5):
    data = _spotify_call(
        'GET',
        f'https://api.spotify.com/v1/search?{urlencode({"q": query, "type": "track", "limit": limit})}',
        access_token,
    )
    tracks = []
    for t in (data.get('tracks', {}).get('items') or []):
        artists = ', '.join([a.get('name', '') for a in (t.get('artists') or []) if a.get('name')])
        title = t.get('name', '')
        label = f'{artists} - {title}' if artists else title
        tracks.append({
            'uri': t.get('uri', ''),
            'name': title,
            'artist': artists,
            'label': label.strip(' -'),
        })
    return tracks


def _get_available_songs() -> list[dict]:
    """Return all song directories that contain at least one audio track."""
    songs_dir = _songs_dir()
    songs = []
    if songs_dir.exists():
        for d in sorted(songs_dir.iterdir()):
            if d.is_dir() and not d.name.startswith('.'):
                tracks = _get_tracks(d)
                if tracks:
                    has_master = _find_master_track(d) is not None
                    info = _load_song_info(d)
                    entry = {
                        'name': d.name,
                        'track_count': len(tracks),
                        'has_master': has_master,
                        'artist': '',
                        'title': d.name,
                    }
                    if info:
                        if info.get('artist'):
                            entry['artist'] = info['artist']
                        if info.get('title'):
                            entry['title'] = info['title']
                        if info.get('spotify_track_uri'):
                            entry['spotify_track_uri'] = info['spotify_track_uri']
                            if info['spotify_track_uri'].startswith('spotify:track:'):
                                entry['spotify_track_url'] = (
                                    'https://open.spotify.com/track/'
                                    + info['spotify_track_uri'].split(':')[-1]
                                )
                        if info.get('youtube_video_id'):
                            entry['youtube_video_id'] = info['youtube_video_id']
                            entry['youtube_video_url'] = (
                                f'https://www.youtube.com/watch?v={info["youtube_video_id"]}'
                            )
                    songs.append(entry)
    return songs


def _group_catalog_songs(group, statuses=None) -> list[dict]:
    query = GroupSong.objects.filter(group=group)
    if statuses:
        query = query.filter(status__in=statuses)
    names = set(query.values_list('song_name', flat=True))
    return [song for song in _get_available_songs() if song['name'] in names]


def _require_group_song(request, song_name):
    return get_object_or_404(
        GroupSong, group=request.active_group, song_name=song_name)


# ---------------------------------------------------------------------------
# Auth views
# ---------------------------------------------------------------------------

@ratelimit(key='ip', rate='5/m', method='POST', block=False)
def login_view(request):
    if request.user.is_authenticated:
        return redirect('group_select')

    error = None
    if request.method == 'POST':
        if getattr(request, 'limited', False):
            error = 'Too many login attempts. Please wait a minute and try again.'
        else:
            username = request.POST.get('username', '')
            password = request.POST.get('password', '')
            user = authenticate(request, username=username, password=password)
            if user is not None:
                login(request, user)
                return redirect('group_select')
            error = 'Invalid username or password.'

    return render(request, 'player/login.html', {'error': error})


def logout_view(request):
    logout(request)
    return redirect('login')


@login_required
def group_select(request):
    groups = Group.objects.all() if request.user.is_staff else Group.objects.filter(
        memberships__user=request.user)
    groups = groups.distinct().order_by('name')
    if request.method == 'POST':
        group = get_object_or_404(groups, pk=request.POST.get('group_id'))
        request.session['active_group_id'] = group.pk
        return redirect('song_list')
    if groups.count() == 1:
        request.session['active_group_id'] = groups.first().pk
        return redirect('song_list')
    return render(request, 'player/group_select.html', {'groups': groups})


@login_required
def group_logo(request, group_id: int):
    allowed = Group.objects.all() if request.user.is_staff else Group.objects.filter(
        memberships__user=request.user)
    group = get_object_or_404(allowed, pk=group_id)
    if not group.logo:
        raise Http404
    return FileResponse(group.logo.open('rb'))


# ---------------------------------------------------------------------------
# Page views
# ---------------------------------------------------------------------------

@require_safe
def home(request):
    if request.user.is_authenticated:
        return song_list(request)
    return render(request, 'player/public_home.html')


@require_safe
def privacy_policy(request):
    return render(request, 'player/privacy_policy.html', {
        'privacy_contact_email': settings.BANDMATE_PRIVACY_EMAIL,
    })


@login_required
@ensure_csrf_cookie
def song_list(request):
    preference_key = f'catalog_view_preferences_{request.active_group.pk}'
    saved_preferences = request.session.get(preference_key, {})
    valid_statuses = {value for value, _ in GroupSong.STATUS_CHOICES}
    valid_sorts = {'ready_date', 'readiness', 'artist', 'title'}

    status_filter = request.GET.get(
        'status', saved_preferences.get('status', ''))
    sort_by = request.GET.get('sort', saved_preferences.get('sort', 'artist'))
    direction = request.GET.get(
        'direction', saved_preferences.get('direction', 'asc'))

    if status_filter not in valid_statuses:
        status_filter = ''
    if sort_by not in valid_sorts:
        sort_by = 'artist'
    if direction not in {'asc', 'desc'}:
        direction = 'asc'

    preferences = {
        'status': status_filter,
        'sort': sort_by,
        'direction': direction,
    }
    if saved_preferences != preferences:
        request.session[preference_key] = preferences

    group_songs = list(GroupSong.objects.filter(group=request.active_group))
    catalog_names = {item.song_name: item for item in group_songs}
    member_ids = list(GroupMembership.objects.filter(
        group=request.active_group, user__is_staff=False,
    ).values_list('user_id', flat=True))
    ready_counts = {
        row['group_song_id']: row['ready_count']
        for row in SongReadiness.objects.filter(
            group_song__in=group_songs,
            user_id__in=member_ids,
            is_ready=True,
        ).values('group_song_id').annotate(ready_count=Count('user_id'))
    }
    songs = [
        song for song in _get_available_songs() if song['name'] in catalog_names
    ]
    active_pitch_jobs = {
        job.song_name: job
        for job in PitchShiftJob.objects.filter(status__in=('queued', 'processing'))
    }
    for song in songs:
        catalog_item = catalog_names[song['name']]
        song['catalog_id'] = catalog_item.pk
        song['status'] = catalog_item.status
        song['status_label'] = catalog_item.get_status_display()
        song['ready_date'] = (
            catalog_item.ready_date if catalog_item.status == 'active' else None)
        if catalog_item.status == 'on_deck':
            ready_count = ready_counts.get(catalog_item.pk, 0)
            song['readiness_percent'] = (
                round(ready_count * 100 / len(member_ids)) if member_ids else 0)
        else:
            song['readiness_percent'] = 100
        pitch_job = active_pitch_jobs.get(song['name'])
        song['pitch_active'] = pitch_job is not None
        if pitch_job:
            song['pitch_status'] = pitch_job.status
            song['pitch_progress'] = pitch_job.progress
            song['pitch_semitones'] = pitch_job.semitones
            song['pitch_tempo_bpm'] = pitch_job.tempo_bpm
            song['pitch_status_url'] = reverse(
                'song_pitch_status', kwargs={'song_name': song['name']})

    if request.user.is_staff:
        used_songs = set(
            SetlistEntry.objects.filter(
                setlist__group=request.active_group, is_break=False,
            ).values_list('song_name', flat=True).distinct()
        )
        for s in songs:
            s['in_setlist'] = s['name'] in used_songs

    if status_filter in valid_statuses:
        songs = [song for song in songs if song['status'] == status_filter]

    reverse = direction == 'desc'
    if sort_by == 'ready_date':
        songs.sort(
            key=lambda song: (
                song['ready_date'] is None,
                song['ready_date'] or date.min,
            ),
            reverse=reverse,
        )
    elif sort_by == 'readiness':
        readiness_direction = -1 if direction == 'desc' else 1
        songs.sort(key=lambda song: (
            readiness_direction * song['readiness_percent'],
            song['artist'].lower(),
            song['title'].lower(),
        ))
    elif sort_by == 'title':
        songs.sort(key=lambda song: song['title'].lower(), reverse=reverse)
    else:
        songs.sort(key=lambda song: (song['artist'].lower(), song['title'].lower()), reverse=reverse)
    return render(request, 'player/song_list.html', {
        'songs': songs,
        'sort_by': sort_by,
        'sort_direction': direction,
        'status_filter': status_filter,
        'nav_active': 'multitrack',
    })




@login_required
def song_player(request, song_name: str):
    group_song = get_object_or_404(
        GroupSong, group=request.active_group, song_name=song_name)
    song_path = _safe_song_path(song_name)
    if PitchShiftJob.objects.filter(
        song_name=song_name, status__in=('queued', 'processing'),
    ).exists():
        return redirect('song_list')
    tracks = _get_tracks(song_path)
    if not tracks:
        raise Http404
    song_info = _load_song_info(song_path)
    lyrics = _load_lyrics(song_path)
    current_pitch = (song_info or {}).get('pitch_shift_semitones', 0)
    if not isinstance(current_pitch, int):
        current_pitch = 0
    original_tempo = (song_info or {}).get(
        'original_tempo', (song_info or {}).get('tempo'))
    current_tempo = (song_info or {}).get('tempo_shift_bpm') or original_tempo
    return render(request, 'player/song_player.html', {
        'song_name': song_name,
        'tracks': tracks,
        'song_info': song_info,
        'lyrics': lyrics,
        'pitch_job': PitchShiftJob.objects.filter(song_name=song_name).first(),
        'pitch_options': range(-6, 7),
        'current_pitch': current_pitch,
        'original_tempo': original_tempo,
        'current_tempo': current_tempo,
        'instrument_categories': _available_categories(tracks),
        'selected_instruments': _playback_categories(request.user, request.active_group),
        'group_song': group_song,
        'readiness_rows': _readiness_rows(group_song),
        'user_ready': SongReadiness.objects.filter(
            group_song=group_song, user=request.user, is_ready=True).exists(),
        'nav_active': 'multitrack',
    })


def _readiness_rows(group_song):
    members = User.objects.filter(
        group_memberships__group=group_song.group, is_staff=False,
    ).distinct().order_by('username')
    ready_ids = set(SongReadiness.objects.filter(
        group_song=group_song, is_ready=True).values_list('user_id', flat=True))
    return [
        {'user': user, 'is_ready': user.pk in ready_ids}
        for user in members
    ]


def _recalculate_song_status(group_song):
    if group_song.status == 'retired':
        return
    member_ids = list(User.objects.filter(
        group_memberships__group=group_song.group, is_staff=False,
    ).distinct().values_list('pk', flat=True))
    ready_ids = set(SongReadiness.objects.filter(
        group_song=group_song, user_id__in=member_ids, is_ready=True,
    ).values_list('user_id', flat=True))
    all_ready = bool(member_ids) and ready_ids == set(member_ids)
    new_status = 'active' if all_ready else 'on_deck'
    if new_status == 'active' and group_song.status != 'active':
        group_song.status = 'active'
        if not group_song.ready_date:
            group_song.ready_date = timezone.localdate()
        group_song.save(update_fields=['status', 'ready_date'])
        group_song.celebration_dismissals.all().delete()
    elif new_status != group_song.status:
        group_song.status = new_status
        group_song.save(update_fields=['status'])


@login_required
@require_POST
def song_readiness_update(request, song_name: str):
    group_song = get_object_or_404(
        GroupSong, group=request.active_group, song_name=song_name)
    if request.user.is_staff:
        target_user = get_object_or_404(
            User,
            pk=request.POST.get('user_id'),
            is_staff=False,
            group_memberships__group=request.active_group,
        )
    else:
        if not GroupMembership.objects.filter(
            group=request.active_group, user=request.user).exists():
            raise Http404
        target_user = request.user
    SongReadiness.objects.update_or_create(
        group_song=group_song,
        user=target_user,
        defaults={'is_ready': request.POST.get('is_ready') == '1'},
    )
    _recalculate_song_status(group_song)
    return redirect('song_player', song_name=song_name)


@login_required
@require_POST
def song_status_update(request, song_name: str):
    group_song = get_object_or_404(
        GroupSong, group=request.active_group, song_name=song_name)
    status = request.POST.get('status')
    if status == 'retired':
        group_song.status = 'retired'
        group_song.save(update_fields=['status'])
    elif (
        request.user.is_staff and status == 'on_deck'
        and group_song.status == 'retired'
    ):
        group_song.status = 'on_deck'
        group_song.save(update_fields=['status'])
        _recalculate_song_status(group_song)
    else:
        raise Http404
    return redirect('song_player', song_name=song_name)


@login_required
@require_POST
def celebration_dismiss(request, group_song_id: int):
    group_song = get_object_or_404(
        GroupSong, pk=group_song_id, group=request.active_group, status='active')
    SongCelebrationDismissal.objects.get_or_create(
        group_song=group_song, user=request.user)
    return JsonResponse({'ok': True})


@login_required
def group_songs(request):
    existing = set(GroupSong.objects.filter(
        group=request.active_group).values_list('song_name', flat=True))
    available = [song for song in _get_available_songs() if song['name'] not in existing]
    if request.method == 'POST':
        song_name = request.POST.get('song_name', '')
        if song_name not in {song['name'] for song in available}:
            raise Http404
        group_song = GroupSong.objects.create(
            group=request.active_group, song_name=song_name, status='on_deck')
        for user_id in GroupMembership.objects.filter(
            group=request.active_group, user__is_staff=False,
        ).values_list('user_id', flat=True):
            SongReadiness.objects.get_or_create(
                group_song=group_song, user_id=user_id)
        return redirect('group_songs')
    return render(request, 'player/group_songs.html', {
        'available_songs': available,
        'nav_active': 'songs',
    })


@login_required
@require_POST
def playback_preferences(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid request'}, status=400)
    categories = payload.get('enabled_categories', [])
    if not isinstance(categories, list):
        return JsonResponse({'error': 'Invalid categories'}, status=400)
    categories = [
        value for value in TRACK_CATEGORY_ORDER
        if value in categories
    ]
    if 'master' in categories:
        categories = ['master']
    elif not categories:
        categories = ['master']
    PlaybackPreference.objects.update_or_create(
        user=request.user, group=request.active_group,
        defaults={'enabled_categories': categories},
    )
    return JsonResponse({'enabled_categories': categories})


@_staff_required
def song_edit(request, song_name: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    info_path = song_path / 'info.json'
    try:
        info = json.loads(info_path.read_text(encoding='utf-8')) if info_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        info = {}

    if request.method == 'POST':
        for field in ('title', 'artist', 'key', 'time_signature'):
            value = request.POST.get(field, '').strip()
            if value:
                info[field] = value
            else:
                info.pop(field, None)

        tempo = request.POST.get('tempo', '').strip()
        if tempo:
            try:
                info['tempo'] = int(tempo)
            except ValueError:
                return render(request, 'player/song_edit.html', {
                    'song_name': song_name,
                    'info': info,
                    'details': _song_band_details(info),
                    'error': 'Tempo must be a whole number.',
                    'nav_active': 'multitrack',
                })
        else:
            info.pop('tempo', None)

        guitars = {}
        for role in ('lead_guitar', 'rhythm_guitar', 'bass_guitar'):
            setup = {}
            for field in ('type', 'tuning', 'capo'):
                value = request.POST.get(f'{role}_{field}', '').strip()
                if value:
                    setup[field] = value
            if setup:
                guitars[role] = setup
        if guitars:
            info['guitars'] = guitars
        else:
            info.pop('guitars', None)

        vocals = {}
        for form_field, info_field in (
            ('lead_vocal', 'lead'), ('backing_vocal', 'backing'),
        ):
            names = [
                name.strip() for name in request.POST.get(form_field, '').split(',')
                if name.strip()
            ]
            if names:
                vocals[info_field] = names
        if vocals:
            info['vocals'] = vocals
        else:
            info.pop('vocals', None)

        for field in ('starts', 'starts_with'):
            value = request.POST.get(field, '').strip()
            if value:
                info[field] = value
            else:
                info.pop(field, None)

        _save_song_info(song_path, info)
        return redirect('song_player', song_name=song_name)

    return render(request, 'player/song_edit.html', {
        'song_name': song_name,
        'info': info,
        'details': _song_band_details(info),
        'nav_active': 'multitrack',
    })


def _song_band_details(info: dict) -> dict:
    guitars = info.get('guitars') if isinstance(info.get('guitars'), dict) else {}
    vocals = info.get('vocals') if isinstance(info.get('vocals'), dict) else {}
    return {
        'lead_guitar': guitars.get('lead_guitar', {}),
        'rhythm_guitar': guitars.get('rhythm_guitar', {}),
        'bass_guitar': guitars.get('bass_guitar', {}),
        'lead_vocal': ', '.join(vocals.get('lead', [])),
        'backing_vocal': ', '.join(vocals.get('backing', [])),
        'starts': info.get('starts', ''),
        'starts_with': info.get('starts_with', ''),
    }


@login_required
def song_download_zip(request, song_name: str):
    """Stream all audio tracks for a song as a ZIP archive."""
    _require_group_song(request, song_name)
    import io
    import zipfile

    song_path = _safe_song_path(song_name)
    tracks = _get_tracks(song_path)
    if not tracks:
        raise Http404

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as zf:
        for track in tracks:
            file_path = song_path / track['filename']
            if file_path.is_file():
                zf.write(file_path, track['filename'])

        info_path = song_path / 'info.json'
        if info_path.is_file():
            zf.write(info_path, 'info.json')

        lyrics_path = song_path / 'lyrics.lrc'
        if lyrics_path.is_file():
            zf.write(lyrics_path, 'lyrics.lrc')

    buf.seek(0)
    safe_name = re.sub(r'[^\w\s\-]', '', song_name).strip()
    response = HttpResponse(buf.read(), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.zip"'
    return response


# ---------------------------------------------------------------------------
# API views
# ---------------------------------------------------------------------------

def _get_compressed_audio(track_path: Path) -> tuple:
    """Return (file_path, content_type) — transcodes lossless to OGG if needed."""
    if track_path.suffix.lower() not in LOSSLESS_EXTENSIONS:
        ct = CONTENT_TYPES.get(track_path.suffix.lower(), 'application/octet-stream')
        return track_path, ct

    cache_dir = Path(settings.AUDIO_CACHE_DIR)
    cache_dir.mkdir(parents=True, exist_ok=True)
    file_stat = track_path.stat()
    cache_key = hashlib.sha256(
        f'{track_path}:{file_stat.st_mtime_ns}'.encode()
    ).hexdigest()
    cache_path = cache_dir / f'{cache_key}.ogg'

    if not cache_path.exists():
        subprocess.run(
            [
                'ffmpeg', '-v', 'quiet', '-y',
                '-i', str(track_path),
                '-c:a', 'libopus', '-b:a', '192k',
                str(cache_path),
            ],
            check=True,
        )

    return cache_path, 'audio/ogg'


@login_required
def track_audio(request, song_name: str, track_filename: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    original_path = _safe_track_path(song_path, track_filename)
    track_path = _playback_track(song_path, original_path)
    serve_path, content_type = _get_compressed_audio(track_path)
    response = FileResponse(open(serve_path, 'rb'), content_type=content_type)
    response['Accept-Ranges'] = 'bytes'
    return response


WAVEFORM_CACHE_VERSION = 2  # bump to invalidate old caches


def _compute_channel_peaks(samples, num_peaks):
    """Normalise and compute [min, max] peaks from a 1-D float32 array."""
    max_val = np.max(np.abs(samples)) if len(samples) else 0
    if max_val > 0:
        samples = samples / max_val
    chunk_size = max(1, len(samples) // num_peaks)
    usable = chunk_size * min(num_peaks, len(samples) // chunk_size)
    if usable == 0:
        return []
    matrix = samples[:usable].reshape(-1, chunk_size)
    return np.column_stack([
        np.round(matrix.min(axis=1), 4),
        np.round(matrix.max(axis=1), 4),
    ]).tolist()


@login_required
def track_waveform(request, song_name: str, track_filename: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    original_path = _safe_track_path(song_path, track_filename)
    track_path = _playback_track(song_path, original_path)
    num_peaks = min(int(request.GET.get('peaks', 1000)), 4000)

    cache_dir = Path(settings.WAVEFORM_CACHE_DIR)
    cache_dir.mkdir(parents=True, exist_ok=True)

    file_stat = track_path.stat()
    cache_key = hashlib.sha256(
        f'v{WAVEFORM_CACHE_VERSION}:{track_path}:{file_stat.st_mtime_ns}:{num_peaks}'.encode()
    ).hexdigest()
    cache_path = cache_dir / f'{cache_key}.json'

    if cache_path.exists():
        return JsonResponse(json.loads(cache_path.read_text()), safe=False)

    # --- probe duration + channel count -------------------------------------
    probe = subprocess.run(
        [
            'ffprobe', '-v', 'quiet', '-print_format', 'json',
            '-show_format', '-show_streams', str(track_path),
        ],
        capture_output=True, text=True,
    )
    probe_data = json.loads(probe.stdout)
    duration = float(probe_data['format']['duration'])

    src_channels = 1
    for stream in probe_data.get('streams', []):
        if stream.get('codec_type') == 'audio':
            src_channels = int(stream.get('channels', 1))
            break

    WAVEFORM_SR = 8000

    if src_channels >= 2:
        # Keep stereo — interleaved L R L R …
        raw = subprocess.run(
            [
                'ffmpeg', '-v', 'quiet',
                '-i', str(track_path),
                '-ac', '2',
                '-ar', str(WAVEFORM_SR),
                '-f', 's16le',
                '-',
            ],
            capture_output=True,
        )
        interleaved = np.frombuffer(raw.stdout, dtype=np.int16).astype(np.float32)
        left = interleaved[0::2]
        right = interleaved[1::2]

        # Normalise both channels with the same factor for accurate balance
        max_val = max(np.max(np.abs(left)) if len(left) else 0,
                      np.max(np.abs(right)) if len(right) else 0)
        if max_val > 0:
            left = left / max_val
            right = right / max_val

        chunk_size = max(1, len(left) // num_peaks)
        usable = chunk_size * min(num_peaks, len(left) // chunk_size)

        def _peaks_from(arr):
            if usable == 0:
                return []
            m = arr[:usable].reshape(-1, chunk_size)
            return np.column_stack([
                np.round(m.min(axis=1), 4),
                np.round(m.max(axis=1), 4),
            ]).tolist()

        data = {
            'channels': 2,
            'peaks_left': _peaks_from(left),
            'peaks_right': _peaks_from(right),
            'duration': duration,
        }
    else:
        raw = subprocess.run(
            [
                'ffmpeg', '-v', 'quiet',
                '-i', str(track_path),
                '-ac', '1',
                '-ar', str(WAVEFORM_SR),
                '-f', 's16le',
                '-',
            ],
            capture_output=True,
        )
        samples = np.frombuffer(raw.stdout, dtype=np.int16).astype(np.float32)
        data = {
            'channels': 1,
            'peaks': _compute_channel_peaks(samples, num_peaks),
            'duration': duration,
        }

    cache_path.write_text(json.dumps(data))
    return JsonResponse(data)


# ---------------------------------------------------------------------------
# Admin console – user management
# ---------------------------------------------------------------------------

@transaction.atomic
def _save_band_integrations(request, action):
    group = request.active_group
    if request.POST.get('integration_group_id') != str(group.pk):
        return 'The active band changed. Reload Settings before saving.'
    fields = ('song_api_key',) if action == 'song_lookup' else ('spotify_client_id', 'spotify_client_secret')
    posted = {field: request.POST.get(field, '').strip() for field in fields}
    if any(len(value) > 255 for value in posted.values()):
        return 'Enter credentials no longer than 255 characters.'

    Group.objects.filter(pk=group.pk).update(name=F('name'))
    config = BandIntegrationSettings.for_group(group.pk)
    if action == 'song_lookup':
        fields = ['song_api_key']
        old_key = config.song_api_key
        if request.POST.get('remove_song_key'):
            config.song_api_key = ''
        elif posted['song_api_key']:
            config.song_api_key = posted['song_api_key']
        if config.song_api_key != old_key:
            config.song_api_verified = False
            fields.append('song_api_verified')
    else:
        fields = ['spotify_client_id', 'spotify_client_secret']
        old_credentials = (config.spotify_client_id, config.spotify_client_secret)
        client_id = posted['spotify_client_id']
        changed_client = client_id != config.spotify_client_id
        remove = request.POST.get('remove_spotify_client') == 'on'
        if remove:
            config.spotify_client_id = config.spotify_client_secret = ''
        else:
            if not client_id or not (posted['spotify_client_secret'] or (not changed_client and config.spotify_client_secret)):
                return 'Enter the Spotify client ID and its secret, or remove the saved client.'
            config.spotify_client_id = client_id
            config.spotify_client_secret = posted['spotify_client_secret'] or config.spotify_client_secret
        if remove or changed_client:
            SpotifyConnection.objects.filter(group=group).delete()
        if (config.spotify_client_id, config.spotify_client_secret) != old_credentials:
            config.spotify_credentials_changed_at = timezone.now()
            fields.append('spotify_credentials_changed_at')
    config.save(update_fields=fields if config.pk else None)
    return ''


@_staff_required
@sensitive_post_parameters('api_key', 'client_secret', 'spotify_client_secret', 'song_api_key')
@sensitive_variables()
def admin_home(request):
    from booking.connection_views import CONNECTION_SETTINGS_ACTIONS, connection_context, save_connection_settings
    from booking.permissions import can_manage_connections
    from calendar_integrations.forms import CalendarOAuthClientForm
    from calendar_integrations.models import CalendarGoogleAccount
    integration_error = None
    calendar_form = None
    booking_connections = None
    success = None
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'calendar_oauth':
            calendar_form = save_calendar_oauth(request)
            if calendar_form is None:
                return redirect(reverse('admin_home') + '#calendar-oauth')
        elif action in CONNECTION_SETTINGS_ACTIONS:
            section, booking_connections = save_connection_settings(request, action)
            if section:
                return redirect(reverse('admin_home') + section)
        elif action in ('song_lookup', 'spotify'):
            integration_error = _save_band_integrations(request, action)
            if not integration_error:
                success = 'Settings saved.'
        else:
            return HttpResponseBadRequest('Choose a settings section.')
    if booking_connections is None and can_manage_connections(request.user, request.active_group):
        booking_connections = connection_context(request.active_group)
    integrations = BandIntegrationSettings.for_group(request.active_group.pk)
    spotify_connections = SpotifyConnection.objects.filter(group=request.active_group).exclude(
        access_token='').exclude(spotify_user_id='')
    if integrations.spotify_credentials_changed_at:
        spotify_connections = spotify_connections.filter(updated_at__gte=integrations.spotify_credentials_changed_at)
    calendar_form = calendar_form if calendar_form is not None else CalendarOAuthClientForm(group=request.active_group)
    calendar_client = calendar_form.client
    return render(request, 'player/admin_home.html', {
        'booking_connections': booking_connections,
        'calendar_oauth_form': calendar_form,
        'calendar_verified': bool(calendar_client.pk and calendar_client.secret_ciphertext and
            CalendarGoogleAccount.objects.filter(group=request.active_group, is_connected=True,
                calendar_list_requested=False, last_error_code='').exclude(refresh_ciphertext='').exists()),
        'integrations': integrations,
        'spotify_verified': bool(integrations.spotify_client_id and integrations.spotify_client_secret
            and spotify_connections.exists()),
        'integration_error': integration_error,
        'users': User.objects.order_by('username'),
        'success': success,
        'nav_active': 'settings',
    })


@sensitive_variables()
@transaction.atomic
def save_calendar_oauth(request):
    from bandmate.credential_vault import seal, VaultUnavailable
    from calendar_integrations.forms import CalendarOAuthClientForm
    from calendar_integrations.models import CalendarGoogleAccount, GoogleOAuthState
    from calendar_integrations.services.google import lock_calendar_oauth
    from .group_permissions import audit

    group = request.active_group
    lock_calendar_oauth(group.pk)
    form = CalendarOAuthClientForm(request.POST, group=group)
    if not form.is_valid():
        return form
    client = form.client
    data = form.cleaned_data
    if not (data['client_secret'] or data['client_id'] != client.client_id
            or data['redirect_uri'] != client.redirect_uri):
        return None
    try:
        if data['client_secret']:
            client.secret_ciphertext = seal(group.pk, 'calendar-oauth-client', data['client_secret'])
    except VaultUnavailable:
        form.add_error(None, 'Configure the credential vault before saving the OAuth client.')
        return form
    client.client_id = data['client_id']
    client.redirect_uri = data['redirect_uri']
    client.save()
    CalendarGoogleAccount.objects.filter(group=group, is_connected=True).update(
        calendar_list_requested=True, generation=F('generation') + 1)
    GoogleOAuthState.objects.filter(group=group).exclude(verifier_ciphertext='').update(
        consumed=True, verifier_ciphertext='')
    audit(group, request.user, 'calendar.oauth.client_updated')
    return None


@_staff_required
def admin_users(request):
    users = User.objects.order_by('username')
    return render(request, 'player/admin_users.html', {'users': users, 'nav_active': 'settings'})


@_staff_required
def admin_user_add(request):
    error = None
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        display_name = request.POST.get('display_name', '').strip()
        password = request.POST.get('password', '')
        is_staff = request.POST.get('is_staff') == '1'

        if not username:
            error = 'Username is required.'
        elif User.objects.filter(username=username).exists():
            error = 'A user with that username already exists.'
        elif len(password) < 4:
            error = 'Password must be at least 4 characters.'
        else:
            user = User.objects.create_user(
                username=username, password=password, is_staff=is_staff,
            )
            UserProfile.objects.create(user=user, display_name=display_name)
            return redirect(f'{reverse("admin_home")}#users')

    return render(request, 'player/admin_user_form.html', {
        'form_title': 'Add User',
        'error': error,
        'form_username': request.POST.get('username', ''),
        'form_display_name': request.POST.get('display_name', ''),
        'form_is_staff': request.POST.get('is_staff') == '1',
    })


@_staff_required
def admin_user_edit(request, user_id: int):
    target = get_object_or_404(User, pk=user_id)
    error = None
    success = None

    if request.method == 'POST':
        new_username = request.POST.get('username', '').strip()
        display_name = request.POST.get('display_name', '').strip()
        new_password = request.POST.get('password', '')
        is_staff = request.POST.get('is_staff') == '1'

        if not new_username:
            error = 'Username is required.'
        elif (
            new_username != target.username
            and User.objects.filter(username=new_username).exists()
        ):
            error = 'A user with that username already exists.'
        else:
            target.username = new_username
            target.is_staff = is_staff
            if new_password:
                if len(new_password) < 4:
                    error = 'Password must be at least 4 characters.'
                else:
                    target.set_password(new_password)
            if not error:
                target.save()
                profile, _ = UserProfile.objects.get_or_create(user=target)
                profile.display_name = display_name
                profile.save(update_fields=['display_name'])
                success = 'User updated.'

    profile, _ = UserProfile.objects.get_or_create(user=target)

    return render(request, 'player/admin_user_form.html', {
        'form_title': f'Edit User – {user_display_name(target)}',
        'edit_user': target,
        'error': error,
        'success': success,
        'form_username': target.username,
        'form_display_name': profile.display_name,
        'form_is_staff': target.is_staff,
    })


@_staff_required
def admin_user_delete(request, user_id: int):
    target = get_object_or_404(User, pk=user_id)
    if request.method == 'POST':
        if target.pk == request.user.pk:
            return redirect(f'{reverse("admin_home")}#users')
        target.delete()
    return redirect(f'{reverse("admin_home")}#users')


@_staff_required
def admin_groups(request):
    return redirect(reverse('admin_settings') + '#groups')


@_staff_required
@transaction.atomic
def admin_group_edit(request, group_id=None):
    group = get_object_or_404(Group, pk=group_id) if group_id else None
    error = None
    users = User.objects.filter(is_staff=False).order_by('username')
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        scheme = request.POST.get('color_scheme', 'blue')
        if not name:
            error = 'Group name is required.'
        elif Group.objects.exclude(pk=group.pk if group else None).filter(name=name).exists():
            error = 'A group with that name already exists.'
        else:
            if not group:
                group = Group()
            group.name = name
            group.color_scheme = (
                scheme if scheme in dict(Group.COLOR_SCHEMES) else 'blue')
            if request.FILES.get('logo'):
                group.logo = request.FILES['logo']
            group.save()
            selected_ids = {
                int(value) for value in request.POST.getlist('members')
                if value.isdigit()
            }
            removed_ids = list(
                GroupMembership.objects.filter(group=group)
                .exclude(user_id__in=selected_ids)
                .values_list('user_id', flat=True)
            )
            from .group_permissions import audit
            for removed_id in removed_ids:
                audit(group, request.user, 'membership.removed', f'user:{removed_id}')
            GroupMembership.objects.filter(
                group=group, user_id__in=removed_ids).delete()
            SongReadiness.objects.filter(
                group_song__group=group, user_id__in=removed_ids).delete()
            for user_id in selected_ids:
                GroupMembership.objects.get_or_create(
                    group=group, user_id=user_id)
                for group_song in group.songs.all():
                    SongReadiness.objects.get_or_create(
                        group_song=group_song, user_id=user_id)
            for group_song in group.songs.exclude(status='retired'):
                _recalculate_song_status(group_song)
            return redirect(reverse('admin_settings') + '#groups')
    selected_ids = set(
        group.memberships.values_list('user_id', flat=True) if group else [])
    return render(request, 'player/admin_group_form.html', {
        'group': group,
        'users': users,
        'selected_ids': selected_ids,
        'selected_scheme': group.color_scheme if group else 'blue',
        'color_schemes': Group.COLOR_SCHEMES,
        'error': error,
        'nav_active': 'settings',
    })


@_staff_required
@require_GET
def admin_settings(request):
    return render(request, 'player/admin_settings.html', {
        'groups': Group.objects.annotate(member_count=Count('memberships')).order_by('name', 'pk'),
        'nav_active': 'settings',
    })


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

@login_required
def calendar_view(request):
    from booking.presentation import milestones
    from calendar_integrations.models import CalendarWriteOperation, GroupCalendarRole
    from calendar_integrations.presentation import calendar_data
    from .group_permissions import can_access_band, role_for

    now = timezone.now()
    range_start = now - timedelta(days=90)
    range_end = now + timedelta(days=540)
    source_data, event_data = calendar_data(
        request.user, request.active_group, range_start, range_end)
    booking_sources, booking_events = milestones(request.user, request.active_group, range_start, range_end)
    recent_changes = CalendarWriteOperation.objects.filter(
        group=request.active_group).order_by('-created_at')[:10] if can_access_band(request.user, request.active_group) else []
    return render(request, 'player/calendar.html', {
        'recent_calendar_changes': recent_changes,
        'calendar_sources': source_data + booking_sources,
        'calendar_events': event_data + booking_events,
        'can_manage_calendars': role_for(GroupCalendarRole, request.user, request.active_group) == GroupCalendarRole.Role.MANAGER,
        'nav_active': 'calendar',
    })


@login_required
@require_GET
def calendar_sources(request):
    from calendar_integrations.permissions import require_calendar_manager

    require_calendar_manager(request.user, request.active_group)
    return redirect('calendar_integrations:sources')


def attributions(request):
    return render(request, 'player/attributions.html', {
        'nav_active': 'attributions',
    })


# ---------------------------------------------------------------------------
# Setlists
# ---------------------------------------------------------------------------

BREAK_SENTINEL = '__BREAK__'


@lru_cache(maxsize=1024)
def _probe_audio_duration(path_string: str, mtime_ns: int, file_size: int):
    """Return audio duration without decoding; file metadata invalidates the cache."""
    del mtime_ns, file_size
    probe = subprocess.run(
        [
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', path_string,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    duration = float(probe.stdout.strip())
    return duration if duration > 0 else None


def _song_duration_seconds(song_name: str):
    try:
        master = _find_master_track(_safe_song_path(song_name))
        if not master:
            return None
        file_stat = master.stat()
        return _probe_audio_duration(
            str(master), file_stat.st_mtime_ns, file_stat.st_size)
    except (Http404, OSError, ValueError, subprocess.SubprocessError):
        return None


def _format_audio_duration(duration):
    if duration is None:
        return '--:--'
    total_seconds = max(0, int(round(duration)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{seconds:02d}'
    return f'{minutes}:{seconds:02d}'


def _setlist_duration_seconds(setlist):
    total = 0
    for entry in setlist.entries.all():
        if entry.is_break:
            continue
        duration = _song_duration_seconds(entry.song_name)
        if duration is None:
            return None
        total += duration
    return total


@login_required
def setlist_list(request):
    setlists = Setlist.objects.filter(group=request.active_group).select_related(
        'owner').prefetch_related('entries').order_by(
            F('date').desc(nulls_last=True), '-updated_at')
    for setlist in setlists:
        total_duration = _setlist_duration_seconds(setlist)
        setlist.total_duration_display = _format_audio_duration(total_duration)
    has_spotify = SpotifyConnection.objects.filter(user=request.user, group=request.active_group).exists()
    spotify_configured = all(_spotify_config(request.active_group.pk))
    return render(request, 'player/setlist_list.html', {
        'setlists': setlists,
        'has_spotify': has_spotify,
        'spotify_configured': spotify_configured,
        'nav_active': 'setlists',
    })


@login_required
def lyrics_home(request):
    setlists = Setlist.objects.filter(group=request.active_group).select_related(
        'owner').prefetch_related('entries')
    songs = _group_catalog_songs(request.active_group)
    return render(request, 'player/lyrics_list.html', {
        'setlists': setlists,
        'songs': songs,
        'nav_active': 'lyrics',
    })


@login_required
def lyrics_setlist_player(request, setlist_id: int):
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    entries = list(sl.entries.order_by('position'))

    items = []
    for entry in entries:
        if entry.is_break:
            continue
        try:
            song_path = _safe_song_path(entry.song_name)
        except Http404:
            continue
        info = _load_song_info(song_path) or {}
        artist = info.get('artist') or ''
        title = info.get('title') or entry.song_name
        detail_bits = []
        if info.get('tempo'):
            detail_bits.append(f"{info['tempo']} BPM")
        if info.get('key'):
            detail_bits.append(str(info['key']))
        if info.get('time_signature'):
            detail_bits.append(str(info['time_signature']))
        items.append({
            'song_name': entry.song_name,
            'artist': artist,
            'title': title,
            'detail': ' · '.join(detail_bits),
            'display': f'{artist} – {title}' if artist else title,
        })

    return render(request, 'player/lyrics_setlist_player.html', {
        'setlist': sl,
        'items': items,
        'nav_active': 'lyrics',
    })


@login_required
def lyrics_song_player(request, song_name: str):
    get_object_or_404(GroupSong, group=request.active_group, song_name=song_name)
    song_path = _safe_song_path(song_name)
    info = _load_song_info(song_path) or {}
    artist = info.get('artist') or ''
    title = info.get('title') or song_name
    detail_bits = []
    if info.get('tempo'):
        detail_bits.append(f"{info['tempo']} BPM")
    if info.get('key'):
        detail_bits.append(str(info['key']))
    if info.get('time_signature'):
        detail_bits.append(str(info['time_signature']))
    item = {
        'song_name': song_name,
        'artist': artist,
        'title': title,
        'detail': ' · '.join(detail_bits),
        'display': f'{artist} – {title}' if artist else title,
    }
    return render(request, 'player/lyrics_song_player.html', {
        'item': item,
        'nav_active': 'lyrics',
    })


@login_required
def spotify_connect(request):
    group_id = request.active_group.pk
    client_id, client_secret = _spotify_config(group_id)
    if not client_id or not client_secret:
        return JsonResponse({'error': 'Spotify is not configured for this band.'}, status=400)
    state = secrets.token_urlsafe(32)
    next_url = request.GET.get('next', '')
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        next_url = reverse('setlist_list')
    request.session['spotify_oauth'] = {
        'state': state, 'group_id': group_id, 'user_id': request.user.pk, 'client_id': client_id, 'next': next_url,
    }
    params = urlencode({
        'client_id': client_id,
        'response_type': 'code',
        'redirect_uri': _spotify_redirect_uri(request),
        'scope': SPOTIFY_SCOPES,
        'state': state,
        'show_dialog': 'true',
    })
    return redirect(f'https://accounts.spotify.com/authorize?{params}')


@login_required
def spotify_callback(request):
    state = request.GET.get('state', '')
    oauth = request.session.get('spotify_oauth', {})
    if not state or state != oauth.get('state'):
        return JsonResponse({'error': 'Invalid Spotify OAuth state.'}, status=400)
    request.session.pop('spotify_oauth')
    group = request.active_group
    if oauth['group_id'] != group.pk or oauth['user_id'] != request.user.pk:
        return JsonResponse({'error': 'The active band changed. Connect Spotify again.'}, status=400)
    code = request.GET.get('code', '')
    if not code:
        return JsonResponse({'error': 'Missing Spotify authorization code.'}, status=400)

    client_id, client_secret = _spotify_config(group.pk)
    if not client_secret or client_id != oauth['client_id']:
        return JsonResponse({'error': 'Spotify settings changed. Connect Spotify again.'}, status=400)

    token_url = 'https://accounts.spotify.com/api/token'
    creds = base64.b64encode(f'{client_id}:{client_secret}'.encode('utf-8')).decode('utf-8')
    body = urlencode({
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': _spotify_redirect_uri(request),
    }).encode('utf-8')
    req = urlrequest.Request(
        token_url,
        data=body,
        method='POST',
        headers={
            'Authorization': f'Basic {creds}',
            'Content-Type': 'application/x-www-form-urlencoded',
        },
    )
    with urlrequest.urlopen(req, timeout=30) as resp:
        token_data = json.loads(resp.read().decode('utf-8'))

    access = token_data.get('access_token', '')
    refresh = token_data.get('refresh_token', '')
    expires_in = int(token_data.get('expires_in', 3600))
    me = _spotify_call('GET', 'https://api.spotify.com/v1/me', access)

    with transaction.atomic():
        Group.objects.filter(pk=group.pk).update(name=F('name'))
        if _spotify_config(group.pk) != (client_id, client_secret):
            return JsonResponse({'error': 'Spotify settings changed. Connect Spotify again.'}, status=400)
        conn, _ = SpotifyConnection.objects.get_or_create(user=request.user, group=group)
        conn.spotify_user_id = me.get('id', '')
        conn.access_token = access
        conn.refresh_token = refresh or conn.refresh_token
        conn.token_expires_at = timezone.now() + timedelta(seconds=max(60, expires_in - 60))
        conn.save()
    return redirect(oauth['next'])


@login_required
@require_POST
def spotify_disconnect(request):
    SpotifyConnection.objects.filter(user=request.user, group=request.active_group).delete()
    return redirect('setlist_list')


@login_required
def setlist_import_spotify(request):
    error = None
    review_rows = None
    playlist_name = ''
    playlist_ref = ''
    available = _group_catalog_songs(request.active_group, statuses=('active',))
    available_choices = sorted([s['name'] for s in available], key=lambda x: x.lower())
    editable_setlists = Setlist.objects.filter(
        owner=request.user, group=request.active_group).order_by('-updated_at')

    if request.method == 'POST':
        action = request.POST.get('action', 'load')
        if action == 'load':
            playlist_id = _spotify_playlist_id(request.POST.get('playlist', ''))
            if not playlist_id:
                error = 'Enter a Spotify playlist URL, URI, or ID.'
            else:
                try:
                    token = _spotify_access_token(request)
                    playlist = _spotify_call(
                        'GET',
                        f'https://api.spotify.com/v1/playlists/{quote(playlist_id)}',
                        token,
                    )
                    playlist_name = (playlist.get('name') or 'Spotify Playlist').strip()[:255]
                    tracks = playlist.get('tracks', {}).get('items', [])
                    rows = []

                    by_norm = {}
                    by_uri = {}
                    for s in available:
                        key = s.get('name', '').lower().strip()
                        by_norm[key] = s['name']
                        if s.get('artist') and s.get('title'):
                            by_norm[f"{s['artist']} - {s['title']}".lower().strip()] = s['name']
                        if s.get('spotify_track_uri'):
                            by_uri[s['spotify_track_uri']] = s['name']

                    for item in tracks:
                        tr = (item or {}).get('track') or {}
                        tname = (tr.get('name') or '').strip()
                        artists = tr.get('artists') or []
                        aname = (artists[0].get('name') if artists else '') or ''
                        spotify_label = f'{aname} - {tname}'.strip(' -')
                        spotify_uri = tr.get('uri', '')
                        match = by_uri.get(spotify_uri, '')
                        candidates = [spotify_label.lower().strip(), tname.lower().strip()]
                        for c in candidates:
                            if not match and c in by_norm:
                                match = by_norm[c]
                                break
                        rows.append({
                            'spotify_label': spotify_label,
                            'spotify_uri': spotify_uri,
                            'bandmate_match': match,
                        })

                    review_rows = rows
                    playlist_ref = playlist_id
                except RuntimeError as e:
                    error = str(e)
                except Exception:
                    error = 'Failed to load Spotify playlist.'

        elif action == 'apply':
            playlist_ref = request.POST.get('playlist_ref', '').strip()
            playlist_name = (request.POST.get('playlist_name', '').strip() or 'Spotify Import')[:255]
            target = request.POST.get('target_setlist', '__new__').strip()
            labels = request.POST.getlist('spotify_label')
            uris = request.POST.getlist('spotify_uri')
            matches = request.POST.getlist('bandmate_match')
            review_rows = []
            for i, label in enumerate(labels):
                review_rows.append({
                    'spotify_label': label,
                    'spotify_uri': uris[i] if i < len(uris) else '',
                    'bandmate_match': matches[i] if i < len(matches) else '',
                })

            selected = [m.strip() for m in matches if m.strip()]
            if not selected:
                error = 'Select at least one BandMate track (or load another playlist).'
            else:
                if target == '__new__':
                    sl = Setlist.objects.create(
                        name=playlist_name, owner=request.user, group=request.active_group)
                else:
                    sl = get_object_or_404(
                        Setlist, pk=int(target), owner=request.user,
                        group=request.active_group)
                    sl.name = playlist_name or sl.name
                    sl.save(update_fields=['name', 'updated_at'])
                    sl.entries.all().delete()
                for i, song_name in enumerate(selected):
                    SetlistEntry.objects.create(
                        setlist=sl, song_name=song_name, position=i, is_break=False
                    )
                # Persist imported Spotify links for future import/export matching.
                for i, song_name in enumerate(matches):
                    song_name = song_name.strip()
                    if not song_name:
                        continue
                    spotify_uri = (uris[i] if i < len(uris) else '').strip()
                    parsed_uri = _spotify_track_uri(spotify_uri)
                    if not parsed_uri:
                        continue
                    try:
                        spath = _safe_song_path(song_name)
                        sinfo = _load_song_info(spath) or {}
                        sinfo['spotify_track_uri'] = parsed_uri
                        if not sinfo.get('title'):
                            sinfo['title'] = song_name
                        _save_song_info(spath, sinfo)
                    except Http404:
                        continue
                return redirect('setlist_edit', setlist_id=sl.pk)

    return render(request, 'player/setlist_import_spotify.html', {
        'error': error,
        'review_rows': review_rows,
        'playlist_name': playlist_name,
        'playlist_ref': playlist_ref,
        'available_choices': available_choices,
        'editable_setlists': editable_setlists,
        'nav_active': 'setlists',
    })


@login_required
def setlist_export_spotify(request, setlist_id: int):
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    if sl.owner != request.user and not request.user.is_staff:
        raise Http404
    error = None
    rows = []
    playlist_name = sl.name
    target_playlist = ''
    create_new = True

    try:
        token = _spotify_access_token(request)
    except RuntimeError as e:
        token = None
        error = str(e)

    if request.method == 'POST':
        action = request.POST.get('action', 'search')
        labels = request.POST.getlist('bandmate_label')
        uris = request.POST.getlist('spotify_uri')
        queries = request.POST.getlist('spotify_query')
        for i, label in enumerate(labels):
            rows.append({
                'bandmate_label': label,
                'spotify_uri': uris[i] if i < len(uris) else '',
                'spotify_query': queries[i] if i < len(queries) else '',
            })
        playlist_name = request.POST.get('playlist_name', sl.name).strip() or sl.name
        target_playlist = request.POST.get('target_playlist', '').strip()
        create_new = request.POST.get('create_new') == '1'

        if action == 'apply':
            final_uris = [r['spotify_uri'].strip() for r in rows if r['spotify_uri'].strip()]
            try:
                if create_new or not target_playlist:
                    me = _spotify_call('GET', 'https://api.spotify.com/v1/me', token)
                    user_id = me.get('id')
                    if not user_id:
                        raise RuntimeError('Could not determine Spotify user.')
                    playlist = _spotify_call(
                        'POST',
                        f'https://api.spotify.com/v1/users/{quote(user_id)}/playlists',
                        token,
                        payload={
                            'name': playlist_name[:255],
                            'description': f'Exported from BandMate setlist #{sl.pk}',
                            'public': False,
                        },
                    )
                    playlist_id = playlist.get('id')
                    if not playlist_id:
                        raise RuntimeError('Failed to create Spotify playlist.')
                else:
                    playlist_id = _spotify_playlist_id(target_playlist)
                    if not playlist_id:
                        raise RuntimeError('Invalid target Spotify playlist URL/ID.')

                # Replace all tracks in target playlist.
                _spotify_call(
                    'PUT',
                    f'https://api.spotify.com/v1/playlists/{quote(playlist_id)}/tracks',
                    token,
                    payload={'uris': final_uris},
                )
                return redirect('setlist_list')
            except RuntimeError as e:
                error = str(e)
            except Exception:
                error = 'Failed to export to Spotify.'

    if not rows and token:
        for entry in sl.entries.order_by('position'):
            if entry.is_break:
                rows.append({
                    'bandmate_label': '— Break —',
                    'spotify_uri': SPOTIFY_BREAK_TRACK_URI,
                    'spotify_query': '',
                    'is_break': True,
                })
                continue
            try:
                song_path = _safe_song_path(entry.song_name)
                info = _load_song_info(song_path) or {}
            except Http404:
                info = {}
            title = info.get('title') or entry.song_name
            artist = info.get('artist') or ''
            label = f'{artist} - {title}'.strip(' -')
            q = f'track:{title}'
            if artist:
                q += f' artist:{artist}'
            match_uri = ''
            linked_uri = info.get('spotify_track_uri', '').strip()
            if linked_uri:
                match_uri = linked_uri
            try:
                if not match_uri:
                    results = _spotify_search_tracks(token, q, limit=1)
                else:
                    results = []
                if not match_uri and results:
                    match_uri = results[0]['uri']
            except Exception:
                pass
            rows.append({
                'bandmate_label': label,
                'spotify_uri': match_uri,
                'spotify_query': f'{artist} {title}'.strip(),
                'is_break': False,
            })

    return render(request, 'player/setlist_export_spotify_review.html', {
        'setlist': sl,
        'rows': rows,
        'playlist_name': playlist_name,
        'target_playlist': target_playlist,
        'create_new': create_new,
        'error': error,
        'nav_active': 'setlists',
    })


@login_required
def spotify_track_search_api(request):
    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse({'results': []})
    try:
        token = _spotify_access_token(request)
        results = _spotify_search_tracks(token, q, limit=8)
        return JsonResponse({'results': results})
    except Exception:
        return JsonResponse({'results': []})


def setlist_entries(setlist, song_names):
    seen = set()
    entries = []
    for name in song_names:
        if name == BREAK_SENTINEL or name not in seen:
            is_break = name == BREAK_SENTINEL
            entries.append(SetlistEntry(setlist=setlist, song_name='' if is_break else name,
                position=len(entries), is_break=is_break))
            seen.add(name)
    setlist.entries.all().delete()
    SetlistEntry.objects.bulk_create(entries)


def setlist_form(request, sl=None):
    from booking.services.records import lock_band

    group = request.active_group
    songs = _group_catalog_songs(group, statuses=('active',))
    active_names = {song['name'] for song in songs}
    current_songs = []
    if sl:
        current_songs = [BREAK_SENTINEL if entry.is_break else entry.song_name for entry in sl.entries.order_by('position')]
        songs += [song for song in _group_catalog_songs(group, statuses=('retired',))
                  if song['name'] in current_songs and song['name'] not in active_names]
    allowed_song_names = {song['name'] for song in songs}
    error = success = None
    selected_songs = current_songs
    initial = {'name': '' if sl and sl.use_gig_name else sl.name if sl else '',
        'date': sl.date if sl else None, 'gig': sl.gig_id if sl else request.GET.get('gig', '')}
    form = SetlistDetailsForm(group=group, setlist=sl, initial=initial)
    form_name, form_date = initial['name'], initial['date'].isoformat() if initial['date'] else ''
    selected_gig = str(initial['gig'] or '')
    if request.method == 'POST':
        selected_songs = request.POST.getlist('songs')
        form_name, form_date = request.POST.get('name', ''), request.POST.get('date', '')
        data = request.POST.copy()
        selected_gig = data.setdefault('gig', str(sl.gig_id or '') if sl else '')
        with transaction.atomic():
            lock_band(group)
            form = SetlistDetailsForm(data, group=group, setlist=sl)
            if not form.is_valid():
                error = ' '.join(message for errors in form.errors.values() for message in errors)
            elif not selected_songs:
                error = 'Add at least one song.'
            elif any(name != BREAK_SENTINEL and name not in allowed_song_names for name in selected_songs):
                error = 'Only Ready to Play songs can be added to this setlist.'
            else:
                values = form.setlist_values()
                if sl is None:
                    sl = Setlist.objects.create(owner=request.user, group=group, **values)
                    setlist_entries(sl, selected_songs)
                    return redirect('setlist_list')
                for field, value in values.items():
                    setattr(sl, field, value)
                sl.save()
                setlist_entries(sl, selected_songs)
                form_name = '' if sl.use_gig_name else sl.name
                form_date = sl.date.isoformat() if sl.date else ''
                success = 'Setlist saved.'
    return render(request, 'player/setlist_form.html', {
        'form_title': f'Edit – {sl.name}' if sl else 'New Setlist',
        'setlist': sl,
        'available_songs': songs,
        'selected_songs': selected_songs,
        'form_name': form_name,
        'form_date': form_date,
        'gigs': form.fields['gig'].queryset,
        'selected_gig': selected_gig,
        'error': error,
        'success': success,
    })


@login_required
def setlist_create(request):
    return setlist_form(request)


@login_required
def setlist_edit(request, setlist_id: int):
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    if sl.owner_id != request.user.pk and not request.user.is_staff:
        raise Http404
    return setlist_form(request, sl)


@login_required
def setlist_delete(request, setlist_id: int):
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    if sl.owner != request.user and not request.user.is_staff:
        raise Http404
    if request.method == 'POST':
        sl.delete()
    return redirect('setlist_list')


@login_required
def setlist_player(request, setlist_id: int):
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    from booking.presentation import gig_links
    entries = list(sl.entries.order_by('position'))

    setlist_items = []
    for entry in entries:
        if entry.is_break:
            setlist_items.append({'is_break': True})
            continue
        try:
            song_path = _safe_song_path(entry.song_name)
        except Http404:
            continue
        master = _find_master_track(song_path)
        if master:
            tracks = _get_tracks(song_path)
            duration = _song_duration_seconds(entry.song_name)
            setlist_items.append({
                'name': entry.song_name,
                'master_filename': master.name,
                'tracks': tracks,
                'duration': duration,
                'duration_display': _format_audio_duration(duration),
                'is_break': False,
            })

    present_categories = {
        track['category']
        for item in setlist_items if not item.get('is_break')
        for track in item.get('tracks', [])
    }

    return render(request, 'player/setlist_player.html', {
        'setlist': sl,
        'booking_gigs': gig_links(request.user, request.active_group, setlist=sl),
        'setlist_items': setlist_items,
        'can_edit_setlist': sl.owner == request.user or request.user.is_staff,
        'spotify_configured': all(_spotify_config(request.active_group.pk)),
        'instrument_categories': [
            category for category in TRACK_CATEGORY_ORDER
            if category in present_categories
        ],
        'selected_instruments': _playback_categories(request.user, request.active_group),
    })


@login_required
def setlist_export(request, setlist_id: int):
    """Export a setlist as a PDF with one page per set (split by breaks)."""
    from .export import render_setlist_pdf
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    entries = list(sl.entries.order_by('position'))

    song_data = []
    for entry in entries:
        if entry.is_break:
            song_data.append({'is_break': True})
            continue
        info = None
        try:
            song_path = _safe_song_path(entry.song_name)
            info = _load_song_info(song_path)
        except Http404:
            pass
        song_data.append({
            'is_break': False,
            'song_name': entry.song_name,
            'info': info,
        })

    pdf_bytes = render_setlist_pdf(sl, song_data)
    safe_name = sl.name.replace(' ', '_')
    response = FileResponse(
        pdf_bytes,
        content_type='application/pdf',
        filename=f'{safe_name}_setlist.pdf',
    )
    return response


@login_required
def setlist_export_midi(request, setlist_id: int):
    """Export a setlist as a MIDI file with tempo map and markers."""
    from .export import render_setlist_midi
    sl = get_object_or_404(Setlist, pk=setlist_id, group=request.active_group)
    entries = list(sl.entries.order_by('position'))

    song_data = []
    for entry in entries:
        if entry.is_break:
            song_data.append({'is_break': True})
            continue
        info = None
        try:
            song_path = _safe_song_path(entry.song_name)
            info = _load_song_info(song_path)
        except Http404:
            pass
        song_data.append({
            'is_break': False,
            'song_name': entry.song_name,
            'info': info,
        })

    midi_bytes = render_setlist_midi(sl, song_data)
    safe_name = sl.name.replace(' ', '_')
    response = FileResponse(
        midi_bytes,
        content_type='audio/midi',
        filename=f'{safe_name}_setlist.mid',
    )
    return response


@login_required
def master_audio(request, song_name: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    master = _find_master_track(song_path)
    if not master:
        raise Http404
    serve_path, content_type = _get_compressed_audio(master)
    response = FileResponse(open(serve_path, 'rb'), content_type=content_type)
    response['Accept-Ranges'] = 'bytes'
    return response


@login_required
def master_waveform(request, song_name: str):
    """Reuses the same waveform logic but for the master track specifically."""
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    master = _find_original_master_track(song_path)
    if not master:
        raise Http404
    return track_waveform(request, song_name, master.name)


@login_required
def song_info_api(request, song_name: str):
    """Return info.json + lyrics.lrc data as JSON for a given song."""
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    info = _load_song_info(song_path)
    lyrics = _load_lyrics(song_path)
    return JsonResponse({'info': info, 'lyrics': lyrics})


@login_required
@require_POST
def song_pitch_update(request, song_name: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    try:
        semitones = int(request.POST.get('semitones', '0'))
    except ValueError:
        return JsonResponse({'error': 'Invalid pitch value'}, status=400)
    if semitones < -6 or semitones > 6:
        return JsonResponse({'error': 'Pitch must be between -6 and +6 semitones'}, status=400)

    info = _read_song_info(song_path) or {}
    original_tempo = info.get('tempo')
    if not isinstance(original_tempo, int) or original_tempo <= 0:
        original_tempo = None
    tempo_value = request.POST.get('tempo_bpm', '').strip()
    if tempo_value:
        try:
            tempo_bpm = int(tempo_value)
        except ValueError:
            return JsonResponse({'error': 'Invalid tempo value'}, status=400)
        if not original_tempo:
            return JsonResponse(
                {'error': 'The song needs an original tempo before its speed can be changed.'},
                status=400,
            )
        if tempo_bpm < 20 or tempo_bpm > 300:
            return JsonResponse({'error': 'Tempo must be between 20 and 300 BPM'}, status=400)
    else:
        tempo_bpm = original_tempo

    active = PitchShiftJob.objects.filter(
        song_name=song_name, status__in=('queued', 'processing'),
    ).first()
    if active:
        return redirect('song_list')

    if semitones == 0 and tempo_bpm == original_tempo:
        from .pitch_services import reset_pitch_variant
        reset_pitch_variant(song_name)
        PitchShiftJob.objects.filter(song_name=song_name).delete()
        return redirect('song_player', song_name=song_name)

    job, _ = PitchShiftJob.objects.update_or_create(
        song_name=song_name,
        defaults={
            'semitones': semitones,
            'tempo_bpm': tempo_bpm,
            'created_by': request.user,
            'status': 'queued',
            'progress': 0,
            'message': 'Queued',
            'created_at': timezone.now(),
            'completed_at': None,
            'updated_at': timezone.now(),
        },
    )
    from .pitch_services import start_pitch_worker
    start_pitch_worker()
    return redirect('song_list')


@login_required
def song_pitch_status(request, song_name: str):
    _require_group_song(request, song_name)
    _safe_song_path(song_name)
    job = PitchShiftJob.objects.filter(song_name=song_name).first()
    if not job:
        return JsonResponse({'status': 'idle', 'progress': 0, 'message': ''})
    return JsonResponse({
        'status': job.status,
        'progress': job.progress,
        'message': job.message,
        'semitones': job.semitones,
        'tempo_bpm': job.tempo_bpm,
    })


@login_required
@require_POST
def song_links_update(request, song_name: str):
    _require_group_song(request, song_name)
    song_path = _safe_song_path(song_name)
    info = _load_song_info(song_path) or {}

    spotify_uri = _spotify_track_uri(request.POST.get('spotify_track', ''))
    youtube_id = _youtube_video_id(request.POST.get('youtube_video', ''))
    youtube_title = request.POST.get('youtube_title', '').strip()

    if spotify_uri:
        info['spotify_track_uri'] = spotify_uri
    else:
        info.pop('spotify_track_uri', None)

    if youtube_id:
        info['youtube_video_id'] = youtube_id
        if youtube_title:
            info['youtube_title'] = youtube_title
    else:
        info.pop('youtube_video_id', None)
        info.pop('youtube_title', None)

    if not info.get('title'):
        info['title'] = song_name
    _save_song_info(song_path, info)
    return JsonResponse({
        'ok': True,
        'spotify_track_uri': info.get('spotify_track_uri', ''),
        'youtube_video_id': info.get('youtube_video_id', ''),
        'youtube_title': info.get('youtube_title', ''),
    })


# ---------------------------------------------------------------------------
# Song upload
# ---------------------------------------------------------------------------

@login_required
def song_upload(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    uploaded = request.FILES.get('zipfile')
    if not uploaded:
        return JsonResponse({'error': 'No file provided'}, status=400)

    max_size = getattr(settings, 'DATA_UPLOAD_MAX_MEMORY_SIZE', 500 * 1024 * 1024)
    if uploaded.size > max_size:
        limit_mb = max_size // (1024 * 1024)
        return JsonResponse(
            {'error': f'File too large. Maximum upload size is {limit_mb} MB.'},
            status=413,
        )

    try:
        zf = zipfile.ZipFile(uploaded)
    except zipfile.BadZipFile:
        return JsonResponse({'error': 'Invalid zip file'}, status=400)

    names = [n for n in zf.namelist() if not n.startswith('__MACOSX')]
    if not names:
        return JsonResponse({'error': 'Zip file is empty'}, status=400)

    # Determine wrapper directory structure
    top_dirs = set()
    for n in names:
        parts = n.split('/')
        if len(parts) > 1 and parts[0]:
            top_dirs.add(parts[0])

    has_wrapper = len(top_dirs) == 1

    # Validate: at least one audio file in the zip
    audio_found = False
    for n in names:
        if not n.endswith('/') and Path(n).suffix.lower() in AUDIO_EXTENSIONS:
            audio_found = True
            break
    if not audio_found:
        return JsonResponse(
            {'error': 'Zip contains no audio files (mp3, wav, flac, etc.)'},
            status=400,
        )

    # Try to read info.json from the zip to get artist/title
    info_json_path = None
    for n in names:
        rel = '/'.join(n.split('/')[1:]) if has_wrapper else n
        if rel == 'info.json':
            info_json_path = n
            break

    song_artist = ''
    song_title = ''
    if info_json_path:
        try:
            info_data = json.loads(zf.read(info_json_path).decode('utf-8'))
            song_artist = info_data.get('artist', '').strip()
            song_title = info_data.get('title', '').strip()
        except (json.JSONDecodeError, KeyError, UnicodeDecodeError):
            pass

    if song_artist and song_title:
        folder_name = f'{song_artist} - {song_title}'.replace('/', '-').replace('\\', '-')
    elif has_wrapper:
        folder_name = top_dirs.pop()
    else:
        folder_name = Path(uploaded.name).stem

    songs_dir = _songs_dir()
    dest = songs_dir / folder_name

    # Conflict detection — error if song already exists
    if dest.exists():
        return JsonResponse(
            {'error': f'Song "{folder_name}" already exists. Delete it first or rename.'},
            status=409,
        )

    dest.mkdir(parents=True, exist_ok=True)

    for member in names:
        if member.endswith('/'):
            continue
        if has_wrapper:
            rel = '/'.join(member.split('/')[1:])
        else:
            rel = member
        if not rel:
            continue
        out_path = (dest / rel).resolve()
        if not str(out_path).startswith(str(dest.resolve())):
            continue
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member) as src, open(out_path, 'wb') as dst:
            shutil.copyfileobj(src, dst)

    return JsonResponse({'ok': True, 'name': folder_name})


@_staff_required
@require_POST
def catalog_song_remove(request, song_name: str):
    group_song = get_object_or_404(
        GroupSong, group=request.active_group, song_name=song_name)

    if PitchShiftJob.objects.filter(
        song_name=song_name, status__in=('queued', 'processing'),
    ).exists():
        return JsonResponse(
            {'error': 'Cannot remove while playback variant generation is running.'},
            status=400,
        )

    if SetlistEntry.objects.filter(
        setlist__group=request.active_group,
        song_name=song_name,
        is_break=False,
    ).exists():
        return JsonResponse(
            {'error': 'Cannot remove: song is used in one or more setlists.'},
            status=400,
        )

    group_song.delete()
    return redirect('song_list')


@_staff_required
@require_POST
def song_delete(request, song_name: str):
    song_path = _safe_song_path(song_name)

    if PitchShiftJob.objects.filter(
        song_name=song_name, status__in=('queued', 'processing'),
    ).exists():
        return JsonResponse(
            {'error': 'Cannot delete while playback variant generation is running.'},
            status=400,
        )

    in_setlists = SetlistEntry.objects.filter(song_name=song_name, is_break=False).exists()
    if in_setlists:
        return JsonResponse(
            {'error': 'Cannot delete: song is used in one or more setlists.'},
            status=400,
        )

    if song_path.exists():
        shutil.rmtree(song_path)
    GroupSong.objects.filter(song_name=song_name).delete()
    PitchShiftJob.objects.filter(song_name=song_name).delete()

    return redirect('group_songs')


# ---------------------------------------------------------------------------
# Download Tracks page – search YouTube, preview, download as FLAC
# ---------------------------------------------------------------------------

@login_required
def download_tracks(request):
    return render(request, 'player/download_tracks.html')


@login_required
def download_tracks_search(request):
    from .wizard_services import youtube_search

    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse({'results': []})
    results = youtube_search(q, max_results=10)
    return JsonResponse({'results': results})


@login_required
def download_tracks_preview(request, video_id: str):
    """Redirect to a streamable audio URL extracted by yt-dlp."""
    from .wizard_services import get_youtube_audio_stream_url

    stream_url = get_youtube_audio_stream_url(video_id)
    if not stream_url:
        raise Http404
    return redirect(stream_url)


@login_required
def download_tracks_flac(request, video_id: str):
    """Download a YouTube video's audio as FLAC."""
    import tempfile
    from .wizard_services import download_youtube_as_flac

    title = request.GET.get('title', video_id)
    safe_title = re.sub(r'[^\w\s\-]', '', title).strip() or video_id

    tmp_dir = tempfile.mkdtemp(prefix='bandmate_dl_')
    try:
        flac_path = download_youtube_as_flac(video_id, tmp_dir)
        with open(flac_path, 'rb') as f:
            data = f.read()
        response = HttpResponse(data, content_type='audio/flac')
        response['Content-Disposition'] = f'attachment; filename="{safe_title}.flac"'
        return response
    except Exception:
        raise Http404
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
