import fcntl
from pathlib import Path
import signal
import threading
from time import monotonic

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from booking.services.jobs import process_batch


class Command(BaseCommand):
    help = 'Singleton Booking worker for approved connection checks and research.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Process one bounded batch and exit.')
        scope = parser.add_mutually_exclusive_group()
        scope.add_argument('--openai-only', action='store_true', help='Process OpenAI connection tests only.')
        scope.add_argument('--review-ai', action='store_true', help='Process OpenAI key tests and approved public research and AI searches.')
        parser.add_argument('--lock-file', default=str(Path(settings.BASE_DIR) / '.booking-worker.lock'))

    def handle(self, *args, **options):
        with open(options['lock_file'], 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CommandError('Another Booking worker holds the lock.') from exc
            scope = {'openai_only': options['openai_only'], 'review_ai': options['review_ai']}
            self.stdout.write(f'Booking jobs processed: {process_batch(**scope)}')
            if options['once']:
                return
            stopping = threading.Event()
            previous = {}
            next_automation_check = 0
            try:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    previous[sig] = signal.signal(sig, lambda *_: stopping.set())
                while not stopping.wait(1 if any(scope.values()) else 30):
                    if scope['review_ai'] and monotonic() >= next_automation_check:
                        from booking.services.automation import enqueue_automation_due
                        enqueue_automation_due()
                        next_automation_check = monotonic() + 5
                    process_batch(**scope)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
