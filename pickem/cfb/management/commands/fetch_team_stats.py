"""
Management command to fetch team season statistics from CFBD API for the current week.
This is a test command to verify the API response before implementing full integration.
"""
from django.core.management.base import BaseCommand, CommandError

from cfb.models import Season
from cfb.services.schedule import get_current_period
from cfb.services.sports import get_sport_provider


class Command(BaseCommand):
    help = 'Fetch team season statistics from the sport data provider'

    def add_arguments(self, parser):
        parser.add_argument(
            '--sport',
            type=str,
            default='cfb',
            help='Sport slug (default: cfb)',
        )
        parser.add_argument(
            '--week',
            type=int,
            help='Specific period/week number (optional, default: current period)',
        )
        parser.add_argument(
            '--season',
            type=int,
            help='Season year (optional, default: active season for sport)',
        )

    def handle(self, *args, **options):
        sport_slug = (options['sport'] or 'cfb').strip().lower()
        week = options.get('week')
        season_year = options.get('season')

        season = (
            Season.objects.filter(sport__slug=sport_slug, year=season_year).select_related('sport').first()
            if season_year
            else Season.get_active(sport=sport_slug)
        )
        if not season:
            raise CommandError(f'No season found for sport {sport_slug}. Please specify --season.')

        if week is None:
            current_period = get_current_period(season=season)
            if current_period:
                week = current_period.number
                self.stdout.write(
                    self.style.WARNING(
                        f'Using current period as end period: {current_period.display_name} of {season.year}'
                    )
                )

        provider = get_sport_provider(season.sport)
        stats_data = provider.fetch_team_stats(season.year, end_period=week)
        if not stats_data:
            raise CommandError(f'No team stats returned for {season.sport.name} {season.year}')

        self.stdout.write(
            self.style.SUCCESS(
                f'Successfully fetched {len(stats_data)} team stat records for {season.sport.name} {season.year}'
            )
        )
        self.stdout.write('\nSample record:')
        self.stdout.write(self.style.SUCCESS(str(stats_data[0])))

