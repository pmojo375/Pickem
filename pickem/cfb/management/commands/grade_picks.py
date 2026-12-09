"""
Management command to grade all picks for games that are marked as final.

Looks at all games marked is_final=True and grades their picks according to league rules.
This is useful for ensuring all finished games have their picks properly scored.
"""
import logging
from django.core.management.base import BaseCommand, CommandError
from cfb.models import Game, Period, Season
from cfb.services.scoring import update_member_week_for_game

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Grade all picks for games that are marked as final'

    def add_arguments(self, parser):
        parser.add_argument(
            '--season',
            type=int,
            help='Season year to grade picks for (optional - grades all if not specified)',
        )
        parser.add_argument(
            '--sport',
            type=str,
            default='cfb',
            help='Sport slug when filtering by --season (default: cfb)',
        )
        parser.add_argument(
            '--week',
            type=int,
            help='Specific period/week number to grade (requires --season)',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Regrade even when picks already have is_correct set (e.g. after locked-spread changes)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be graded without making changes',
        )

    def handle(self, *args, **options):
        season_year = options.get('season')
        sport_slug = (options.get('sport') or 'cfb').strip().lower()
        week_num = options.get('week')
        force = options['force']
        dry_run = options['dry_run']

        # Build query
        games_query = Game.objects.filter(is_final=True)

        if season_year:
            try:
                season = Season.objects.get(sport__slug=sport_slug, year=season_year)
                games_query = games_query.filter(season=season)
                self.stdout.write(self.style.SUCCESS(f'Grading picks for {sport_slug} season {season_year}'))
            except Season.DoesNotExist:
                raise CommandError(f'Season {sport_slug} {season_year} does not exist')

            if week_num:
                try:
                    week = Period.objects.get(
                        season=season,
                        number=week_num,
                        season_type='regular',
                    )
                    games_query = games_query.filter(period=week)
                    self.stdout.write(self.style.SUCCESS(f'Grading picks for {week.display_name}'))
                except Period.DoesNotExist:
                    raise CommandError(f'Period {week_num} does not exist for season {sport_slug} {season_year}')
        else:
            self.stdout.write(self.style.SUCCESS('Grading picks for all final games'))

        if force:
            self.stdout.write(self.style.WARNING('Force mode: regrading already-graded picks'))

        final_games = games_query.select_related('home_team', 'away_team', 'period')
        game_count = final_games.count()

        if not game_count:
            self.stdout.write(self.style.WARNING('No final games found to grade'))
            return

        self.stdout.write(f'\nFound {game_count} final games to process\n')

        graded_count = 0
        skipped_count = 0
        error_count = 0

        for game in final_games:
            game_str = f'{game.away_team.name} @ {game.home_team.name}'
            try:
                pick_qs = game.picks.all()
                if not force:
                    pick_qs = pick_qs.filter(is_correct__isnull=True)
                pick_count = pick_qs.count()

                if pick_count == 0 and not force:
                    skipped_count += 1
                    continue

                # With --force, still skip games that have no picks at all
                if force and not game.picks.exists():
                    skipped_count += 1
                    continue

                if dry_run:
                    label = 'regrade' if force else 'grade'
                    self.stdout.write(
                        self.style.WARNING(
                            f'[DRY RUN] Would {label} picks for {game_str} '
                            f'({game.picks.count()} total picks)'
                        )
                    )
                    graded_count += 1
                    continue

                result = update_member_week_for_game(game)
                graded_count += result
                self.stdout.write(
                    self.style.SUCCESS(f'Graded {result} pick updates for {game_str}')
                )

            except Exception as e:
                self.stdout.write(
                    self.style.ERROR(f'Error grading picks for {game_str}: {str(e)}')
                )
                error_count += 1
                continue

        self.stdout.write(
            self.style.SUCCESS(
                f'\n=== Summary ===\n'
                f'Pick/member updates: {graded_count}\n'
                f'Games skipped: {skipped_count}\n'
                f'Errors: {error_count}'
            )
        )

        if dry_run:
            self.stdout.write(
                self.style.WARNING('\n[DRY RUN MODE] - No picks were graded')
            )
