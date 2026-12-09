from django.conf import settings
from django.db import models
from django.utils import timezone


class Group(models.Model):
    COLOR_SCHEMES = [
        ('blue', 'Blue'), ('green', 'Green'), ('red', 'Red'),
        ('gold', 'Gold'), ('teal', 'Teal'), ('violet', 'Violet'),
        ('pink', 'Pink'), ('cyan', 'Cyan'), ('lime', 'Lime'),
        ('coral', 'Coral'), ('indigo', 'Indigo'), ('mono', 'Monochrome'),
    ]
    name = models.CharField(max_length=120, unique=True)
    logo = models.FileField(upload_to='group-logos/', blank=True, default='')
    color_scheme = models.CharField(
        max_length=20, choices=COLOR_SCHEMES, default='blue')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class GroupMembership(models.Model):
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='group_memberships')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('group', 'user')]

    def __str__(self):
        return f'{self.user} in {self.group}'


class GroupAccessAudit(models.Model):
    """Non-secret feature/role/policy changes; no generic metadata payload."""

    group = models.ForeignKey(Group, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                              on_delete=models.SET_NULL)
    action = models.CharField(max_length=80)
    target = models.CharField(max_length=120, blank=True)
    previous_value = models.CharField(max_length=80, blank=True)
    new_value = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class UserProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='bandmate_profile',
    )
    display_name = models.CharField(max_length=150, blank=True, default='')

    def __str__(self):
        return self.display_name or self.user.get_username()


class Setlist(models.Model):
    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='setlists')
    name = models.CharField(max_length=255)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='setlists',
    )
    gig = models.ForeignKey('booking.BookingGig', null=True, blank=True,
        on_delete=models.PROTECT, related_name='setlists')
    use_gig_name = models.BooleanField(default=False)
    date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return self.name


class SetlistEntry(models.Model):
    setlist = models.ForeignKey(
        Setlist,
        on_delete=models.CASCADE,
        related_name='entries',
    )
    song_name = models.CharField(max_length=500, blank=True, default='')
    position = models.PositiveIntegerField()
    is_break = models.BooleanField(default=False)

    class Meta:
        ordering = ['position']
        unique_together = [('setlist', 'position')]

    def __str__(self):
        if self.is_break:
            return f'{self.setlist.name} #{self.position}: (Break)'
        return f'{self.setlist.name} #{self.position}: {self.song_name}'


class SongWizard(models.Model):
    STEPS = [
        ('song_info', 'Song Info'),
        ('tempo_key', 'Metadata Lookup'),
        ('lyrics', 'Lyrics'),
        ('band_details', 'Band Details'),
        ('track_source', 'Track Source'),
        ('download_upload', 'Download / Upload'),
        ('beat_detect', 'Beat Detection'),
        ('quantize', 'Quantize + Click'),
        ('stem_separation', 'Stem Separation'),
        ('complete', 'Complete'),
        ('failed', 'Failed'),
    ]
    STEP_KEYS = [s[0] for s in STEPS]

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='song_wizards',
    )
    current_step = models.CharField(max_length=20, choices=STEPS, default='song_info')
    title = models.CharField(max_length=255, blank=True, default='')
    artist = models.CharField(max_length=255, blank=True, default='')
    tempo = models.IntegerField(null=True, blank=True)
    click_track_multiplier = models.PositiveSmallIntegerField(
        choices=((1, '1x'), (2, '2x')), default=1)
    key = models.CharField(max_length=20, blank=True, default='')
    time_signature = models.CharField(max_length=10, default='4/4')

    # 'youtube' or 'upload'
    track_source = models.CharField(max_length=20, default='youtube')

    # YouTube selection: {"video_id": "...", "title": "...", "duration": "..."}
    youtube_selection = models.JSONField(default=dict, blank=True)
    spotify_track_uri = models.CharField(max_length=255, blank=True, default='')

    detected_beats = models.JSONField(default=list, blank=True)
    adjusted_beats = models.JSONField(default=list, blank=True)

    band_details = models.JSONField(default=dict, blank=True)

    selected_stems = models.JSONField(default=list, blank=True)

    lyrics_content = models.TextField(blank=True, default='')
    lyric_offset_secs = models.FloatField(default=0)

    # Background task tracking
    bg_task_status = models.CharField(max_length=20, default='idle')
    bg_task_progress = models.IntegerField(default=0)
    bg_task_message = models.TextField(blank=True, default='')

    staging_dir = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f'Wizard: {self.artist} – {self.title}' if self.title else f'Wizard #{self.pk}'

    def get_step_index(self):
        try:
            return self.STEP_KEYS.index(self.current_step)
        except ValueError:
            return 0

    def get_navigable_steps(self):
        """Return steps the user has completed or is currently on."""
        current_idx = self.get_step_index()
        return [
            {'key': key, 'label': label, 'index': i, 'active': key == self.current_step,
             'accessible': i <= current_idx}
            for i, (key, label) in enumerate(self.STEPS)
            if key not in ('complete', 'failed')
        ]


class SiteSettings(models.Model):
    google_calendar_url = models.URLField(max_length=1000, blank=True, default='')

    class Meta:
        verbose_name_plural = 'Site settings'

    def __str__(self):
        return 'Site Settings'

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class BandIntegrationSettings(models.Model):
    group = models.OneToOneField(Group, on_delete=models.CASCADE)
    song_api_key = models.CharField(max_length=255, blank=True, default='')
    song_api_verified = models.BooleanField(default=False)
    spotify_client_id = models.CharField(max_length=255, blank=True, default='')
    spotify_client_secret = models.CharField(max_length=255, blank=True, default='')
    spotify_credentials_changed_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def for_group(cls, group_id):
        return cls.objects.filter(group_id=group_id).first() or cls(group_id=group_id)


class CalendarSource(models.Model):
    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='calendar_sources')
    name = models.CharField(max_length=120)
    ics_url = models.URLField(max_length=2000)
    color = models.CharField(max_length=20, default='#4a9eff')
    is_enabled = models.BooleanField(default=True)
    sync_interval_minutes = models.PositiveIntegerField(default=60)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class CalendarEvent(models.Model):
    source = models.ForeignKey(
        CalendarSource,
        on_delete=models.CASCADE,
        related_name='events',
    )
    uid = models.CharField(max_length=500)
    title = models.CharField(max_length=500, blank=True, default='')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    is_all_day = models.BooleanField(default=False)
    location = models.CharField(max_length=500, blank=True, default='')
    description = models.TextField(blank=True, default='')
    event_url = models.URLField(max_length=2000, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['starts_at', 'title']
        unique_together = [('source', 'uid', 'starts_at')]

    def __str__(self):
        return f'{self.source.name}: {self.title}'


class StemSeparationJob(models.Model):
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('processing', 'Processing'),
        ('paused', 'Paused'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]
    title = models.CharField(max_length=255)
    artist = models.CharField(max_length=255)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='stem_jobs',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    progress = models.IntegerField(default=0)
    message = models.TextField(blank=True, default='')
    selected_stems = models.JSONField(default=list, blank=True)
    staging_dir = models.CharField(max_length=500)
    song_dir = models.CharField(max_length=500, blank=True, default='')
    tempo = models.IntegerField(null=True, blank=True)
    click_track_multiplier = models.PositiveSmallIntegerField(
        choices=((1, '1x'), (2, '2x')), default=1)
    key = models.CharField(max_length=20, blank=True, default='')
    time_signature = models.CharField(max_length=10, default='4/4')
    lyrics_content = models.TextField(blank=True, default='')
    lyric_offset_secs = models.FloatField(default=0)
    band_details = models.JSONField(default=dict, blank=True)
    youtube_selection = models.JSONField(default=dict, blank=True)
    spotify_track_uri = models.CharField(max_length=255, blank=True, default='')
    gpu_used = models.BooleanField(null=True, default=None)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    notified = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.artist} - {self.title} ({self.get_status_display()})'


class PitchShiftJob(models.Model):
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('processing', 'Processing'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]
    song_name = models.CharField(max_length=500, unique=True)
    semitones = models.SmallIntegerField()
    tempo_bpm = models.PositiveSmallIntegerField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='pitch_shift_jobs',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    progress = models.IntegerField(default=0)
    message = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        tempo = f', {self.tempo_bpm} BPM' if self.tempo_bpm else ''
        return (
            f'{self.song_name}: {self.semitones:+d}{tempo} '
            f'({self.get_status_display()})'
        )


class PlaybackPreference(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='playback_preferences',
    )
    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='playback_preferences')
    enabled_categories = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Playback preferences for {self.user}'

    class Meta:
        unique_together = [('user', 'group')]


class GroupSong(models.Model):
    STATUS_CHOICES = [
        ('on_deck', 'On-Deck'),
        ('active', 'Ready to Play'),
        ('retired', 'Retired'),
    ]
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name='songs')
    song_name = models.CharField(max_length=500)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='on_deck')
    ready_date = models.DateField(null=True, blank=True)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['song_name']
        unique_together = [('group', 'song_name')]

    def __str__(self):
        return f'{self.group}: {self.song_name}'


class SongReadiness(models.Model):
    group_song = models.ForeignKey(
        GroupSong, on_delete=models.CASCADE, related_name='readiness')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='song_readiness')
    is_ready = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('group_song', 'user')]


class SongCelebrationDismissal(models.Model):
    group_song = models.ForeignKey(
        GroupSong, on_delete=models.CASCADE, related_name='celebration_dismissals')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='song_celebration_dismissals')
    dismissed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('group_song', 'user')]


class SpotifyConnection(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='spotify_connections',
    )
    group = models.ForeignKey(Group, on_delete=models.CASCADE, null=True)
    spotify_user_id = models.CharField(max_length=128, blank=True, default='')
    access_token = models.TextField(blank=True, default='')
    refresh_token = models.TextField(blank=True, default='')
    token_expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'group'], name='spotify_user_band')]

    def __str__(self):
        return f'SpotifyConnection({self.user_id})'

    def token_expired(self):
        if not self.token_expires_at:
            return True
        return timezone.now() >= self.token_expires_at
