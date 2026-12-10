"""
Populate a sandbox March Madness tournament season using last year's CBBD data
(or a realistic synthetic 64-team bracket) so Bracket Challenge, Survivor, and
Live Scoreboard can be tested round-by-round before going live.
"""
from django.core.management.base import BaseCommand, CommandError

from cfb.services.pools.simulation import (
    SimulationError,
    populate_tournament_simulation,
)


class Command(BaseCommand):
    help = (
        "Populate a sandbox March Madness tournament (defaults to the most recently completed "
        "CBBD season) with Bracket Challenge & Survivor pools ready for pre-tipoff picks."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            default=None,
            help=(
                "CBBD season end-year to simulate (e.g. 2026 for the 2025-26 tournament). "
                "Defaults to the most recently completed tournament year."
            ),
        )
        parser.add_argument(
            "--source",
            choices=["auto", "cbbd", "synthetic"],
            default="auto",
            help=(
                "Data source: 'cbbd' pulls real historical tournament games/spreads from CBBD; "
                "'synthetic' generates a complete 64-team tournament offline; "
                "'auto' uses CBBD when CBBD_API_KEY is configured."
            ),
        )
        parser.add_argument(
            "--league-id",
            type=int,
            default=None,
            help="Attach simulation pools to an existing League ID (default: create an isolated test league).",
        )
        parser.add_argument(
            "--username",
            type=str,
            default=None,
            help="Username to make owner of the test league (default: all active staff/superusers are added).",
        )
        parser.add_argument(
            "--bots",
            type=int,
            default=4,
            help="Number of simulated bot players to fill out brackets & Survivor picks (default: 4; 0 to disable).",
        )
        parser.add_argument(
            "--include-first-four",
            action="store_true",
            help="Start with First Four play-in games instead of Round of 64.",
        )
        parser.add_argument(
            "--ats",
            action="store_true",
            help="Enable Against-the-Spread (ATS) scoring on the test Bracket & Survivor pools.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Replace an existing simulation or CBB season for the target year.",
        )

    def handle(self, *args, **options):
        try:
            result = populate_tournament_simulation(
                year=options["year"],
                source=options["source"],
                league_id=options["league_id"],
                username=options["username"],
                bots=options["bots"],
                include_first_four=options["include_first_four"],
                ats=options["ats"],
                force=options["force"],
            )
        except SimulationError as exc:
            raise CommandError(str(exc)) from exc

        league = result["league"]
        b_pool = result["bracket_pool"]
        s_pool = result["survivor_pool"]
        ff = result["ff_pairings"]

        self.stdout.write(
            self.style.SUCCESS(
                f"\nMarch Madness {result['year']} simulation ready! (source={result['source']})"
            )
        )
        self.stdout.write(f"  Season:         {result['season']} (active)")
        self.stdout.write(f"  Test League:    {league.name} (id={league.pk})")
        self.stdout.write(f"  Bracket Pool:   {b_pool.name} (id={b_pool.pk})")
        self.stdout.write(f"  Survivor Pool:  {s_pool.name} (id={s_pool.pk})")
        self.stdout.write(f"  Bots Created:   {result['bots_created']}")
        self.stdout.write(
            f"  Schedule:       {result['total_days']} play days, {result['total_games']} games "
            f"(opening round: {result['opening_round']})"
        )
        self.stdout.write(
            f"  Final Four:     {ff['FF-1'][0]} vs {ff['FF-1'][1]}  |  {ff['FF-2'][0]} vs {ff['FF-2'][1]}"
        )
        self.stdout.write("\nOpen in your browser to make picks before tipoff:")
        self.stdout.write(f"  Bracket Picks:  /picks/?league_id={league.pk}&pool_id={b_pool.pk}")
        self.stdout.write(f"  Survivor Picks: /picks/?league_id={league.pk}&pool_id={s_pool.pk}")
        self.stdout.write(f"  Live Board:     /live/?league_id={league.pk}&pool_id={b_pool.pk}")
        self.stdout.write("\nNext step:")
        self.stdout.write("  Preview games live:   python manage.py sim_advance_tournament --live")
        self.stdout.write("  Finalize Day 1:       python manage.py sim_advance_tournament")
        self.stdout.write("  Revert & clean up:    python manage.py sim_cleanup_tournament")
