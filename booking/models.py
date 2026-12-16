import uuid
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.utils import timezone


def default_target_years():
    year = timezone.now().year
    return f'{year},{year + 1}'


class BookingSettings(models.Model):
    group = models.OneToOneField('player.Group', on_delete=models.CASCADE,
                                 related_name='booking_settings')
    enabled = models.BooleanField(default=False)
    band_website = models.URLField(max_length=1000, blank=True)
    epk_url = models.URLField(max_length=1000, blank=True)
    gmail_daily_send_limit = models.PositiveIntegerField(default=100, validators=[MinValueValidator(1)])
    search_center = models.CharField(max_length=200, blank=True)
    radius_miles = models.PositiveIntegerField(
        default=100, validators=[MinValueValidator(1), MaxValueValidator(10000)])
    genres = models.CharField(max_length=300, blank=True)
    search_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)])
    search_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)])
    home_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)])
    home_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)])
    outreach_radius_miles = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0.01'))])
    excluded_cities = models.CharField(max_length=1000, blank=True)
    target_years = models.CharField(max_length=100, default=default_target_years, blank=True)
    ai_enabled = models.BooleanField(default=False)
    ai_model = models.CharField(max_length=120, blank=True)
    ai_model_pricing = models.JSONField(null=True, blank=True)
    monthly_budget_usd = models.DecimalField(max_digits=10, decimal_places=4, default=0,
                                             validators=[MinValueValidator(0)])
    daily_request_limit = models.PositiveIntegerField(default=0)
    max_output_tokens = models.PositiveIntegerField(default=1000,
        validators=[MinValueValidator(1), MaxValueValidator(100000)])
    updated_at = models.DateTimeField(auto_now=True)


class BookingMembershipRole(models.Model):
    class Role(models.TextChoices):
        MANAGER = 'booking_manager', 'Booking manager'
        EDITOR = 'booking_editor', 'Booking editor'
        VIEWER = 'booking_viewer', 'Booking viewer'

    membership = models.OneToOneField('player.GroupMembership', on_delete=models.CASCADE,
                                      related_name='booking_role')
    role = models.CharField(max_length=24, choices=Role.choices)

    class Meta:
        constraints = [models.CheckConstraint(
            check=models.Q(role__in=['booking_manager', 'booking_editor', 'booking_viewer']),
            name='booking_valid_role')]


class BookingOpenAICredential(models.Model):
    group = models.OneToOneField('player.Group', on_delete=models.CASCADE)
    key_ciphertext = models.TextField(blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)
    project_label = models.CharField(max_length=120, blank=True)
    project_id = models.CharField(max_length=120, blank=True)
    generation = models.PositiveIntegerField(default=1)
    tested_at = models.DateTimeField(null=True, blank=True)
    test_status = models.CharField(max_length=24, default='untested')
    available_models = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)


class BookingGmailConnection(models.Model):
    group = models.OneToOneField('player.Group', on_delete=models.CASCADE)
    oauth_client_id = models.CharField(max_length=512, blank=True)
    oauth_secret_ciphertext = models.TextField(blank=True)
    oauth_redirect_uri = models.URLField(max_length=1000, blank=True)
    # NULL releases the mailbox when disconnected; uniqueness also covers races.
    mailbox = models.EmailField(unique=True, null=True, blank=True)
    refresh_ciphertext = models.TextField(blank=True)
    granted_scopes = models.JSONField(default=list)
    is_connected = models.BooleanField(default=False)
    generation = models.PositiveIntegerField(default=1)
    connected_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    connected_at = models.DateTimeField(null=True, blank=True)
    tested_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=64, blank=True)
    history_id = models.CharField(max_length=100, blank=True)
    history_scope_hash = models.CharField(max_length=64, blank=True)


class BookingContactSync(models.Model):
    """Continuous metadata access is approved separately for one Gmail grant."""
    connection = models.OneToOneField(BookingGmailConnection, on_delete=models.CASCADE, related_name='contact_sync')
    generation = models.PositiveIntegerField()
    approved_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    next_run_at = models.DateTimeField(default=timezone.now)
    synced_at = models.DateTimeField(null=True)
    checkpoint = models.JSONField(default=dict)
    error_code = models.CharField(max_length=64, blank=True)


class BookingContactActivity(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    email_key = models.CharField(max_length=64)
    outreach_at = models.DateTimeField(null=True)
    gmail_at = models.DateTimeField(null=True)
    gmail_checked_at = models.DateTimeField(null=True)
    unread_inbox = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'email_key'], name='booking_activity_address')]


class GmailOAuthState(models.Model):
    digest = models.CharField(max_length=64, unique=True)
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    user = models.ForeignKey('auth.User', on_delete=models.CASCADE)
    session_digest = models.CharField(max_length=64)
    verifier_ciphertext = models.TextField()
    connection_generation = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField()
    consumed = models.BooleanField(default=False)
    request_compose = models.BooleanField(default=False)
    request_send = models.BooleanField(default=False)
    expected_mailbox = models.EmailField(blank=True)


class BookingJob(models.Model):
    class Kind(models.TextChoices):
        OPENAI_TEST = 'openai_test', 'OpenAI connection test'
        GMAIL_TEST = 'gmail_test', 'Gmail connection test'
        GMAIL_IMPORT = 'gmail_import', 'Targeted Gmail import'
        WEB_DISCOVERY = 'web_discovery', 'Public source discovery'
        GEOCODE = 'geocode', 'Review location matches'
        AI_EXTRACT = 'ai_extract', 'AI evidence extraction'
        AI_DRAFT = 'ai_draft', 'Review AI draft arrangement'
        AI_PEERS = 'ai_peers', 'Peer Search'
        AI_GMAIL = 'ai_gmail', 'Gmail Search'
        AI_LOCATIONS = 'ai_locations', 'Location Search'
        AI_OPPORTUNITIES = 'ai_opportunities', 'Opportunity Search'
        AI_CONTACTS = 'ai_contacts', 'Contact Search'
        AI_URL = 'ai_url', 'URL Search'
        AI_LEADS = 'ai_leads', 'Lead Search'
        GMAIL_DRAFT = 'gmail_draft', 'Create Gmail draft'
        GMAIL_SEND = 'gmail_send', 'Approved Gmail send'
        GMAIL_RECONCILE = 'gmail_reconcile', 'Check uncertain send'
        GMAIL_REPLIES = 'gmail_replies', 'Read approved conversation replies'

    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    actor = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=24, choices=Kind.choices)
    idempotency_key = models.UUIDField()
    credential_generation = models.PositiveIntegerField()
    status = models.CharField(max_length=24, default='pending')
    error_code = models.CharField(max_length=64, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    run_after = models.DateTimeField()
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['group', 'idempotency_key'], name='booking_job_idempotency'),
            models.UniqueConstraint(fields=['group'], condition=models.Q(
                kind='openai_test', status__in=['pending', 'processing']), name='booking_active_openai_test'),
        ]
        indexes = [models.Index(fields=['status', 'run_after'])]


class BookingBudgetReservation(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    job_key = models.UUIDField()
    model = models.CharField(max_length=120)
    credential_generation = models.PositiveIntegerField()
    key_fingerprint = models.CharField(max_length=64)
    authorized_usd = models.DecimalField(max_digits=12, decimal_places=6)
    charged_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    status = models.CharField(max_length=20, default='reserved')
    period = models.DateField()
    day = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['group', 'job_key'], name='booking_budget_job'),
            models.CheckConstraint(check=models.Q(authorized_usd__gte=0, charged_usd__gte=0), name='booking_budget_nonnegative'),
        ]


class BookingAIUsage(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    job = models.ForeignKey(BookingJob, null=True, blank=True, on_delete=models.PROTECT)
    attempt = models.PositiveIntegerField(default=1)
    reservation = models.OneToOneField(BookingBudgetReservation, null=True, blank=True, on_delete=models.PROTECT)
    task_type = models.CharField(max_length=40)
    model = models.CharField(max_length=120, blank=True)
    key_fingerprint = models.CharField(max_length=64)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    estimated_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    pricing_version = models.CharField(max_length=100, default='connection-test-no-inference')
    result = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job', 'attempt'], name='booking_usage_attempt')]


class BandRecord(models.Model):
    """Group-owned records with stable identity across names and human merges."""
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    identity = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    revision = models.PositiveIntegerField(default=1)
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        for field in self._meta.fields:
            if field.is_relation and field.name != 'group' and getattr(self, field.attname):
                related = getattr(self, field.name)
                if hasattr(related, 'group_id') and related.group_id != self.group_id:
                    raise ValidationError({field.name: 'Choose a record from this band.'})

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class NamedRecord(BandRecord):
    name = models.CharField(max_length=200)
    city = models.CharField(max_length=160, blank=True)
    website = models.URLField(max_length=1000, blank=True)
    notes = models.TextField(blank=True, max_length=20000)
    tags = models.CharField(max_length=300, blank=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name


class BookingLocation(NamedRecord):
    deleted_at = models.DateTimeField(null=True, editable=False)

    class Type(models.TextChoices):
        VENUE = 'venue', 'Venue'
        EVENT = 'event', 'Event'
        FESTIVAL = 'festival', 'Festival'
        CONCERT_SERIES = 'concert_series', 'Concert Series'
        OTHER = 'other', 'Other'

    location_type = models.CharField(max_length=20, choices=Type.choices, default=Type.VENUE)
    address = models.CharField(max_length=400, blank=True)
    state = models.CharField(max_length=100, blank=True)
    lead_id = models.CharField(max_length=200, blank=True, db_index=True, editable=False)
    county = models.CharField(max_length=120, blank=True)
    region = models.CharField(max_length=160, blank=True)
    host_site = models.CharField('Venue / host site', max_length=400, blank=True)
    reported_genres = models.CharField(max_length=300, blank=True)
    capacity = models.PositiveIntegerField(null=True, blank=True)
    address_original = models.CharField('Original address', max_length=400, blank=True)
    geocoded_address = models.CharField(max_length=400, blank=True)
    address_status = models.CharField('Address verification status', max_length=120, blank=True)
    checked_on = models.DateField('Last checked', blank=True, null=True)
    location_evidence = models.CharField(max_length=1000, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)])
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)])

    def clean(self):
        super().clean()
        if (self.latitude is None) != (self.longitude is None):
            raise ValidationError('Provide both latitude and longitude, or neither.')


class BookingContact(BandRecord):
    deleted_at = models.DateTimeField(null=True, editable=False)

    class Preference(models.TextChoices):
        ARTIST_EMAIL = 'artist_email', 'Booking email'
        PUBLIC_EMAIL = 'public_email', 'Public email'
        ARTIST_FORM = 'artist_form', 'Booking form'
        GENERAL_FORM = 'general_form', 'Contact form'
        CONTACT_PAGE = 'contact_page', 'Contact page'
        OFFICIAL_SOCIAL = 'official_social', 'Social media'
        PHONE = 'phone_fallback', 'Phone'
        HOLD = 'hold_no_pitch', 'Hold outreach'
        UNKNOWN = 'not_found', 'Unknown'

    contact_preference = models.CharField(max_length=30, choices=Preference.choices, blank=True)
    booking_form = models.URLField('Booking form URL', max_length=1000, blank=True)
    contact_form = models.URLField('Contact form URL', max_length=1000, blank=True)
    facebook = models.URLField('Facebook URL', max_length=1000, blank=True)
    instagram = models.URLField('Instagram URL', max_length=1000, blank=True)
    email_source_url = models.URLField('Email source URL', max_length=1000, blank=True)
    phone_source_url = models.URLField('Phone source URL', max_length=1000, blank=True)
    checked_on = models.DateField('Last checked', blank=True, null=True)
    name = models.CharField(max_length=200)
    website = models.URLField(max_length=1000, blank=True)
    tags = models.CharField(max_length=300, blank=True)
    notes = models.TextField(blank=True, max_length=20000)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=80, blank=True)
    locations = models.ManyToManyField(BookingLocation, through='BookingContactLocation',
        related_name='contacts', blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'email'],
            condition=models.Q(deleted_at__isnull=True) & ~models.Q(email=''), name='booking_contact_email')]

    def clean(self):
        self.email = self.email.strip().lower()
        super().clean()

    def __str__(self):
        return self.name


class BookingContactLocation(BandRecord):
    contact = models.ForeignKey(BookingContact, on_delete=models.CASCADE)
    location = models.ForeignKey(BookingLocation, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['location'], name='booking_one_contact_per_location')]


class Engagement(BandRecord):
    name = models.CharField(max_length=200)
    notes = models.TextField(blank=True, max_length=20000)
    venue = models.ForeignKey(BookingLocation, null=True, blank=True, on_delete=models.PROTECT)
    contact = models.ForeignKey(BookingContact, null=True, blank=True, on_delete=models.PROTECT)
    event_year = models.PositiveIntegerField(validators=[MinValueValidator(1900), MaxValueValidator(2200)])
    priority = models.PositiveSmallIntegerField(default=2, choices=[(1, 'Low'), (2, 'Normal'), (3, 'High')])
    event_date = models.DateField(null=True, blank=True)
    application_open_date = models.DateField(null=True, blank=True)
    application_url = models.URLField(max_length=1000, blank=True)
    verified_deadline = models.DateField(null=True, blank=True)
    deadline_source = models.URLField(max_length=1000, blank=True)
    deadline_excerpt = models.CharField(max_length=2000, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    prior_booking = models.BooleanField(default=False)
    response_status = models.CharField(max_length=20, default='unknown', choices=[
        ('unknown', 'Unknown'), ('responded', 'Previously responded'), ('no_reply', 'No reply recorded'), ('declined', 'Previously declined')])
    history_evidence = models.CharField(max_length=2000, blank=True)
    expected_fee = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    fee_evidence = models.CharField(max_length=1000, blank=True)

    def clean(self):
        super().clean()
        if self._state.adding and (not self.venue_id or not self.contact_id or not self.event_date):
            raise ValidationError('Choose a location, its booking contact, and an event date.')
        if self.venue_id and self.contact_id and not BookingContactLocation.objects.filter(
                group_id=self.group_id, location_id=self.venue_id, contact_id=self.contact_id).exists():
            raise ValidationError('Use the booking contact assigned to the location.')
        if (self.prior_booking or self.response_status != 'unknown') and not self.history_evidence.strip():
            raise ValidationError('Booking history and responsiveness need an evidence note.')
        if self.expected_fee is not None and not self.fee_evidence.strip():
            raise ValidationError('An expected fee needs a source or explanatory note.')
        if self.event_date and self.event_date.year != self.event_year:
            raise ValidationError({'event_date': 'The event date must belong to the selected event year.'})
        if (self.verified_deadline or self.application_open_date) and (not self.deadline_source or not self.deadline_excerpt.strip()):
            raise ValidationError('Published application dates need their source and an excerpt identifying this event cycle.')
        if self.application_open_date and self.verified_deadline and self.application_open_date > self.verified_deadline:
            raise ValidationError('Applications cannot open after the deadline.')

    def __str__(self):
        return self.name

    class Meta:
        abstract = True


class BookingOpportunity(Engagement):
    deleted_at = models.DateTimeField(null=True, editable=False)

    class Stage(models.TextChoices):
        DISCOVERED = 'discovered', 'Discovered'
        REVIEW = 'needs_review', 'Needs review'
        RESEARCHING = 'researching', 'Researching'
        QUALIFIED = 'qualified', 'Qualified'
        READY = 'ready_to_contact', 'Ready to contact'
        CONTACTED = 'contacted', 'Contacted externally'
        AWAITING = 'awaiting_reply', 'Awaiting reply'
        FOLLOW_UP = 'follow_up_due', 'Follow-up due'
        APPLIED = 'applied', 'Applied'
        CONSIDERATION = 'under_consideration', 'Under consideration'
        OFFERED = 'offered', 'Offered'
        CONFIRMED = 'confirmed', 'Confirmed'
        DECLINED = 'declined', 'Declined'
        NOT_SELECTED = 'not_selected', 'Not selected'
        CLOSED = 'closed', 'Closed'

    stage = models.CharField(max_length=30, choices=Stage.choices, default=Stage.REVIEW)

    class Meta:
        indexes = [models.Index(fields=['group', 'event_year', 'stage'])]


class BookingGig(Engagement):
    opportunity = models.OneToOneField(BookingOpportunity, null=True, blank=True,
        on_delete=models.PROTECT, related_name='gig')
    cancelled_at = models.DateTimeField(null=True, blank=True)

    @property
    def setlist_name(self):
        if not self.event_date:
            return self.venue.name if self.venue_id else self.name
        day = self.event_date
        return f'{self.venue.name if self.venue_id else self.name} - {day.month}/{day.day}/{day.year % 100:02d}'

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse('gig_detail', args=[self.pk])


class BookingIdentityAlias(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    identity = models.UUIDField()
    kind = models.CharField(max_length=20)
    value = models.CharField(max_length=1000)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'identity', 'kind', 'value'], name='booking_identity_alias')]
        indexes = [models.Index(fields=['group', 'kind', 'value'])]


class BookingSuppression(models.Model):
    class Kind(models.TextChoices):
        IDENTITY = 'identity', 'Record'
        EMAIL = 'email', 'Email address'
        DOMAIN = 'domain', 'Email or website domain'
        URL = 'url', 'Exact source URL'
        NAME_CITY = 'name_city', 'Name and city'

    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    value = models.CharField(max_length=1000)
    reason = models.CharField(max_length=1000)
    active = models.BooleanField(default=True)
    do_not_contact = models.BooleanField(default=False)
    created_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'kind', 'value'], name='booking_suppression_key')]


class BookingEvidence(BandRecord):
    record_identity = models.UUIDField()
    field_name = models.CharField(max_length=80)
    source_type = models.CharField(max_length=20)
    source_ref = models.CharField(max_length=1000)
    excerpt = models.TextField(max_length=2000, blank=True)
    content_hash = models.CharField(max_length=64)
    import_fields = models.JSONField(default=dict, blank=True)
    confidence = models.CharField(max_length=20, default='human_reviewed')
    event_year = models.PositiveIntegerField(null=True, blank=True)


class BookingManualOutreach(BandRecord):
    class Channel(models.TextChoices):
        FORM = 'form', 'Booking form'
        SOCIAL = 'social', 'Social media'
        PHONE = 'phone', 'Phone'
        OTHER = 'other', 'Other'

    location = models.ForeignKey(BookingLocation, null=True, on_delete=models.CASCADE)
    opportunity = models.ForeignKey(BookingOpportunity, null=True, on_delete=models.CASCADE)
    contact = models.ForeignKey(BookingContact, null=True, on_delete=models.SET_NULL)
    created_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    contacted_on = models.DateField()
    zone = models.CharField(max_length=100, default='UTC')
    channel = models.CharField(max_length=16, choices=Channel.choices)
    note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['-contacted_on', '-pk']
        constraints = [models.CheckConstraint(check=models.Q(location__isnull=False) |
            models.Q(opportunity__isnull=False), name='booking_manual_outreach_target')]


class BookingFollowUp(BandRecord):
    opportunity = models.ForeignKey(BookingOpportunity, on_delete=models.CASCADE)
    due_date = models.DateField()
    note = models.CharField(max_length=1000, blank=True)
    completed = models.BooleanField(default=False)


class BookingResearchRun(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    actor = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=24, choices=[*BookingJob.Kind.choices, ('lead_import', 'Lead import')])
    request_key = models.UUIDField(default=uuid.uuid4, unique=True)
    job = models.OneToOneField(BookingJob, null=True, blank=True, on_delete=models.PROTECT)
    scope = models.JSONField(default=dict)
    scope_hash = models.CharField(max_length=64)
    credential_generation = models.PositiveIntegerField(default=0)
    mailbox_hash = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=24, default='preview')
    checkpoint = models.JSONField(default=dict)
    processed = models.PositiveIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)


class BookingLead(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    submitted_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    text = models.TextField(max_length=4000)
    import_key = models.CharField(max_length=64, null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    processed_run = models.ForeignKey(BookingResearchRun, null=True, on_delete=models.SET_NULL)
    gmail_reference = models.OneToOneField('BookingConversationReference', null=True, blank=True, on_delete=models.CASCADE)

    class Meta:
        indexes = [models.Index(fields=['group', 'processed_at', 'id'])]
        constraints = [models.UniqueConstraint(fields=['group', 'import_key'], name='booking_lead_import_key')]


class BookingConversationReference(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    source_key = models.CharField(max_length=64)
    message_id = models.CharField(max_length=100, blank=True)
    thread_id = models.CharField(max_length=100, blank=True)
    subject = models.CharField(max_length=500, blank=True)
    excerpt = models.CharField(max_length=1000, blank=True)
    correspondents = models.JSONField(default=list)
    sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    purged = models.BooleanField(default=False)
    ai_analyzed = models.BooleanField(default=False)
    opportunity_scanned = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'source_key'], name='booking_message_key')]


class BookingCandidate(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    run = models.ForeignKey(BookingResearchRun, on_delete=models.PROTECT)
    source_key = models.CharField(max_length=64)
    source_type = models.CharField(max_length=20)
    source_ref = models.CharField(max_length=1000, blank=True)
    title = models.CharField(max_length=200)
    proposed = models.JSONField(default=dict)
    analysis = models.JSONField(default=dict)
    excerpt = models.TextField(max_length=2000, blank=True)
    content_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=20, default='pending')
    opportunity = models.ForeignKey(BookingOpportunity, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'source_key'], name='booking_candidate_key')]


class BookingResearchSchedule(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    actor = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    source_run = models.OneToOneField(BookingResearchRun, on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    next_due = models.DateTimeField()
    interval_days = models.PositiveIntegerField(default=7)


class BookingAISchedule(models.Model):
    group = models.OneToOneField('player.Group', on_delete=models.CASCADE)
    actor = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    enabled = models.BooleanField(default=False)
    interval_days = models.PositiveIntegerField(default=7)
    research_brief = models.TextField(max_length=1500, blank=True)
    next_due = models.DateTimeField(default=timezone.now)
    budget_usd = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    last_error = models.CharField(max_length=80, blank=True)


class BookingAICycle(models.Model):
    schedule = models.ForeignKey(BookingAISchedule, on_delete=models.CASCADE)
    budget_usd = models.DecimalField(max_digits=8, decimal_places=2)
    lead_budget_usd = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    target = models.PositiveSmallIntegerField()
    step = models.PositiveSmallIntegerField(default=0)
    current_run = models.ForeignKey(BookingResearchRun, null=True, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default='running')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['schedule'], condition=models.Q(status='running'),
            name='booking_one_active_ai_cycle')]


class BookingProviderCredential(models.Model):
    class Provider(models.TextChoices):
        OPENCAGE = 'opencage', 'OpenCage'

    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    provider = models.CharField(max_length=20, choices=Provider.choices)
    key_ciphertext = models.TextField(blank=True)
    daily_limit = models.PositiveIntegerField(default=0)
    generation = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'provider'], name='booking_group_provider')]


class BookingProviderGate(models.Model):
    provider = models.CharField(max_length=20, unique=True)
    last_started_at = models.DateTimeField(null=True)


class BookingProviderRequest(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    job = models.ForeignKey(BookingJob, on_delete=models.PROTECT)
    provider = models.CharField(max_length=20)
    created_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=64, default='started')

    class Meta:
        indexes = [models.Index(fields=['provider', 'created_at']), models.Index(fields=['group', 'provider', 'created_at'])]


class BookingArtistReference(NamedRecord):
    watchlist_group = models.CharField(max_length=120, blank=True)
    aliases = models.CharField(max_length=500, blank=True)
    base_or_region = models.CharField('Base or region', max_length=200, blank=True)
    fit = models.CharField('Fit / similarity', max_length=500, blank=True)
    schedule_url = models.URLField('Schedule URL', max_length=1000, blank=True)
    locations = models.ManyToManyField(BookingLocation, related_name='peers', blank=True)
    pending_lead_ids = models.JSONField(default=list, blank=True, editable=False)
    genres = models.CharField(max_length=300, blank=True)


class BookingArtistGig(NamedRecord):
    artist = models.ForeignKey(BookingArtistReference, on_delete=models.PROTECT)
    venue = models.ForeignKey(BookingLocation, null=True, blank=True, on_delete=models.PROTECT)
    event_date = models.DateField()
    source_excerpt = models.CharField(max_length=2000)

    def clean(self):
        super().clean()
        if not self.website or not self.source_excerpt.strip():
            raise ValidationError('A public artist gig needs its source URL and excerpt.')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'artist', 'name', 'event_date'], name='booking_artist_gig_key')]


class BookingEmailTemplate(BandRecord):
    name = models.CharField(max_length=200)
    category = models.CharField('Location type', max_length=30, choices=BookingLocation.Type.choices, default=BookingLocation.Type.VENUE)

    def __str__(self):
        return self.name


class BookingTemplateVersion(BandRecord):
    template = models.ForeignKey(BookingEmailTemplate, on_delete=models.PROTECT, related_name='versions')
    number = models.PositiveIntegerField()
    subject = models.CharField(max_length=300)
    body = models.TextField(max_length=12000)
    is_html = models.BooleanField(default=False)
    created_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['template', 'number'], name='booking_template_version')]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Template versions are immutable. Save a new version.')
        super().save(*args, **kwargs)


class BookingCampaign(BandRecord):
    delivery = models.CharField(max_length=8, choices=[('draft', 'Gmail drafts'), ('send', 'Send via Gmail')])
    name = models.CharField(max_length=200)
    created_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)

    def __str__(self):
        return self.name


class BookingDraft(BandRecord):
    opportunity = models.ForeignKey(BookingOpportunity, null=True, blank=True, on_delete=models.PROTECT)
    campaign = models.ForeignKey(BookingCampaign, null=True, blank=True, on_delete=models.PROTECT, related_name='drafts')
    location = models.ForeignKey(BookingLocation, null=True, blank=True, on_delete=models.PROTECT)
    contact = models.ForeignKey(BookingContact, on_delete=models.PROTECT)
    template_version = models.ForeignKey(BookingTemplateVersion, null=True, blank=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    to = models.EmailField()
    cc = models.JSONField(default=list, blank=True)
    bcc = models.JSONField(default=list, blank=True)
    subject = models.CharField(max_length=300)
    body = models.TextField(max_length=12000)
    is_html = models.BooleanField(default=False)
    # Human-reviewed substitution values/provenance, not an AI approval.
    context = models.JSONField(default=dict, blank=True)
    ai_suggestion = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=24, default='draft')
    reply_to = models.ForeignKey('BookingOutreachMessage', null=True, blank=True, on_delete=models.PROTECT,
        related_name='followup_drafts')

    class Meta:
        constraints = [
            models.CheckConstraint(name='booking_draft_target', check=(
                models.Q(opportunity__isnull=False, campaign__isnull=True, location__isnull=True)
                | models.Q(opportunity__isnull=True, campaign__isnull=False, location__isnull=False))),
            models.UniqueConstraint(fields=['campaign', 'location'], name='booking_campaign_location'),
        ]


class BookingGmailDraft(models.Model):
    """One export, optionally matched to a later manual send by Gmail metadata sync."""
    group = models.ForeignKey('player.Group', on_delete=models.PROTECT)
    draft = models.OneToOneField(BookingDraft, on_delete=models.PROTECT, related_name='gmail_export')
    job = models.OneToOneField(BookingJob, on_delete=models.PROTECT)
    mailbox = models.EmailField()
    content_hash = models.CharField(max_length=64)
    gmail_id = models.CharField(max_length=200, blank=True)
    gmail_thread_id = models.CharField(max_length=100, blank=True)
    sent_message_id = models.CharField(max_length=100, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'mailbox', 'sent_message_id'],
            condition=~models.Q(sent_message_id=''), name='booking_unique_manual_send')]


class BookingOutreachMessage(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.PROTECT)
    draft = models.OneToOneField(BookingDraft, on_delete=models.PROTECT, related_name='outreach')
    actor = models.ForeignKey('auth.User', null=True, on_delete=models.SET_NULL)
    job = models.OneToOneField(BookingJob, on_delete=models.PROTECT)
    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True)
    snapshot = models.JSONField()
    content_hash = models.CharField(max_length=64)
    raw = models.TextField()
    rfc_message_id = models.CharField(max_length=200, unique=True)
    mailbox = models.EmailField()
    credential_generation = models.PositiveIntegerField()
    status = models.CharField(max_length=24, default='approved')
    gmail_message_id = models.CharField(max_length=100, blank=True)
    gmail_thread_id = models.CharField(max_length=100, blank=True)
    error_code = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    started_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            immutable = ['group_id', 'draft_id', 'actor_id', 'job_id', 'idempotency_key', 'snapshot',
                'content_hash', 'raw', 'rfc_message_id', 'mailbox', 'credential_generation', 'expires_at']
            if any(getattr(old, field) != getattr(self, field) for field in immutable):
                raise ValidationError('Approved email content and identity are immutable.')
        super().save(*args, **kwargs)


class BookingMailRead(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    message = models.ForeignKey(BookingOutreachMessage, on_delete=models.PROTECT)
    job = models.OneToOneField(BookingJob, on_delete=models.PROTECT)
    retention_days = models.PositiveIntegerField(default=30)
    expires_at = models.DateTimeField()


class BookingReply(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    message = models.ForeignKey(BookingOutreachMessage, on_delete=models.PROTECT)
    reference = models.OneToOneField(BookingConversationReference, on_delete=models.PROTECT)


class BookingCalendarPublication(models.Model):
    group = models.ForeignKey('player.Group', on_delete=models.CASCADE)
    opportunity = models.ForeignKey(BookingOpportunity, on_delete=models.PROTECT, null=True)
    gig = models.ForeignKey(BookingGig, on_delete=models.PROTECT, null=True, related_name='publications')
    target = models.CharField(max_length=60)
    local_calendar = models.ForeignKey('calendar_integrations.BandmateLocalCalendar', null=True, on_delete=models.PROTECT)
    google_calendar = models.ForeignKey('calendar_integrations.ConnectedCalendar', null=True, on_delete=models.PROTECT)
    operation = models.ForeignKey('calendar_integrations.CalendarWriteOperation', on_delete=models.PROTECT)
    event_id = models.CharField(max_length=1024)
    linked = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['group', 'opportunity', 'target'], name='booking_calendar_publication'),
            models.UniqueConstraint(fields=['gig', 'target'], name='booking_gig_calendar'),
        ]


class BookingResource(BandRecord):
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=24, default='epk', choices=[('epk', 'EPK'),
        ('stage_plot', 'Stage plot'), ('rider', 'Technical rider'), ('video', 'Video'), ('other', 'Other link')])
    url = models.URLField(max_length=1000)
    notes = models.TextField(max_length=2000, blank=True)
    approved_for_outreach = models.BooleanField(default=False)

    def clean(self):
        super().clean()
        from urllib.parse import urlsplit
        try:
            url = urlsplit(self.url)
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                raise ValueError
        except ValueError:
            raise ValidationError({'url': 'Use an HTTP or HTTPS link without embedded credentials.'}) from None

    def __str__(self):
        return self.name


class BookingGigPlan(BandRecord):
    opportunity = models.OneToOneField(BookingOpportunity, on_delete=models.PROTECT)
    setlist = models.ForeignKey('player.Setlist', null=True, blank=True, on_delete=models.SET_NULL)
    notes = models.TextField(max_length=5000, blank=True)


class BookingRehearsal(BandRecord):
    opportunity = models.ForeignKey(BookingOpportunity, on_delete=models.PROTECT)
    setlist = models.ForeignKey('player.Setlist', null=True, blank=True, on_delete=models.SET_NULL)
    date = models.DateField()
    focus = models.TextField(max_length=2000)
    status = models.CharField(max_length=20, default='planned', choices=[
        ('planned', 'Planned'), ('complete', 'Complete'), ('cancelled', 'Cancelled')])
    creation_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
