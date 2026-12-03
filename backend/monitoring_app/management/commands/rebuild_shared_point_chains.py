import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from monitoring_app.models import SharedPointChain
from monitoring_app.shared_points import broadcast_chains_changed, rebuild_shared_point_chains
from monitoring_app.signals import bump_suspicious_location_patterns_epoch


class Command(BaseCommand):
    help = "Пересчитать цепочки «одна точка у разных людей в один день» за период."

    def add_arguments(self, parser):
        parser.add_argument("--date-from", required=True, help="Первый день, ГГГГ-ММ-ДД.")
        parser.add_argument("--date-to", help="Последний день, ГГГГ-ММ-ДД. По умолчанию сегодня.")

    def handle(self, *args, **options):
        try:
            date_from = datetime.date.fromisoformat(options["date_from"])
            date_to = (
                datetime.date.fromisoformat(options["date_to"])
                if options.get("date_to")
                else timezone.localdate()
            )
        except ValueError as exc:
            raise CommandError(f"Неверная дата: {exc}") from exc
        if date_to < date_from:
            raise CommandError("--date-to раньше --date-from.")
        changed = []
        day = date_from
        while day <= date_to:
            if rebuild_shared_point_chains(day):
                changed.append(day)
            day += datetime.timedelta(days=1)
        if changed:
            bump_suspicious_location_patterns_epoch()
            broadcast_chains_changed(changed)
        chains = SharedPointChain.objects.filter(date_at__range=(date_from, date_to))
        self.stdout.write(
            f"Изменено дней: {len(changed)}. Цепочек: {chains.count()}, "
            f"по очереди: {chains.filter(sequential=True).count()}."
        )
