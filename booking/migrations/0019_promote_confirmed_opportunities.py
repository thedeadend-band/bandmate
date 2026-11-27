from django.db import migrations


def promote_confirmed(apps, schema_editor):
    Opportunity = apps.get_model('booking', 'BookingOpportunity')
    Gig = apps.get_model('booking', 'BookingGig')
    Publication = apps.get_model('booking', 'BookingCalendarPublication')
    Plan = apps.get_model('booking', 'BookingGigPlan')
    Setlist = apps.get_model('player', 'Setlist')
    db = schema_editor.connection.alias
    fields = [
        'group_id', 'name', 'notes', 'venue_id', 'contact_id', 'event_year', 'priority',
        'event_date', 'application_open_date', 'application_url', 'verified_deadline',
        'deadline_source', 'deadline_excerpt', 'last_verified_at', 'prior_booking',
        'response_status', 'history_evidence', 'expected_fee', 'fee_evidence',
    ]
    for source in Opportunity.objects.using(db).filter(stage='confirmed', is_archived=False).iterator():
        gig, _ = Gig.objects.using(db).get_or_create(opportunity_id=source.pk,
            defaults={name: getattr(source, name) for name in fields})
        Publication.objects.using(db).filter(group_id=source.group_id, opportunity_id=source.pk).update(gig_id=gig.pk)
        setlist_id = Plan.objects.using(db).filter(group_id=source.group_id, opportunity_id=source.pk).values_list('setlist_id', flat=True).first()
        if setlist_id:
            Setlist.objects.using(db).filter(pk=setlist_id, group_id=source.group_id, gig__isnull=True).update(gig_id=gig.pk)


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0018_alter_bookingcalendarpublication_opportunity_and_more'),
        ('player', '0025_setlist_gig_setlist_use_gig_name'),
    ]

    operations = [migrations.RunPython(promote_confirmed, migrations.RunPython.noop)]
