"""Execute any scheduled transfers that are due.

Run this on a timer (cron, Task Scheduler, Celery beat, …). Each due transfer
is attempted once per invocation, then rescheduled (recurring) or deactivated
(one-off).

    python manage.py run_scheduled_transfers
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from bank.models import ScheduledTransfer
from bank.services import transfer_funds


class Command(BaseCommand):
    help = "Execute due scheduled transfers."

    def handle(self, *args, **options):
        today = timezone.now().date()
        due = ScheduledTransfer.objects.filter(active=True, next_run__lte=today)

        processed = 0
        for schedule in due:
            tx, error = transfer_funds(
                schedule.account,
                schedule.receiver_account_number,
                schedule.amount,
                description=f"Scheduled transfer to {schedule.receiver_account_number}",
            )
            if error:
                self.stdout.write(
                    self.style.WARNING(
                        f"Schedule #{schedule.pk} skipped: {error}"
                    )
                )
            else:
                processed += 1
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Schedule #{schedule.pk}: transferred ${schedule.amount} "
                        f"to {schedule.receiver_account_number}"
                    )
                )

            # Advance the schedule regardless of outcome so it doesn't get stuck.
            schedule.last_run = today
            if schedule.frequency == ScheduledTransfer.Frequency.ONCE:
                schedule.active = False
            else:
                schedule.next_run = schedule.next_occurrence(today)
            schedule.save(update_fields=["last_run", "active", "next_run"])

        self.stdout.write(
            self.style.SUCCESS(f"Done. {processed} transfer(s) executed.")
        )
