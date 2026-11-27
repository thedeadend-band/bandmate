from django.core.management.base import BaseCommand
from booking.services.research_jobs import enqueue_due


class Command(BaseCommand):
    help = 'Enqueue scheduled Booking AI searches and purge expired email excerpts.'

    def handle(self, *args, **options):
        self.stdout.write(f'Automated Booking search jobs queued: {enqueue_due()}.')
