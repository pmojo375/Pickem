"""
Revert and clean up all database records and state created by a March Madness
tournament simulation, leaving existing production leagues/seasons untouched.
"""
from django.core.management.base import BaseCommand, CommandError

from cfb.services.pools.simulation import (
    SimulationError,
    cleanup_tournament_simulation,
    list_active_simulations,
)


class Command(BaseCommand):
    help = (
        "Revert and delete all test seasons, games, teams, pools, sandbox leagues, "
        "and bot users created by sim_populate_tournament."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            default=None,
            help="Simulation year to clean up (auto-detected if only one simulation is active).",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            dest="clean_all",
            help="Clean up all active tournament simulations.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview what would be deleted/restored without modifying the database.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        clean_all = options["clean_all"]
        year = options["year"]

        years_to_clean = []
        if clean_all:
            sims = list_active_simulations()
            if not sims:
                self.stdout.write("No active tournament simulations found.")
                return
            years_to_clean = [int(s["year"]) for s in sims]
        else:
            years_to_clean = [year]

        for y in years_to_clean:
            try:
                summary = cleanup_tournament_simulation(year=y, dry_run=dry_run)
            except SimulationError as exc:
                raise CommandError(str(exc)) from exc

            prefix = "[DRY RUN] Would clean up" if dry_run else "Cleaned up"
            self.stdout.write(
                self.style.SUCCESS(f"\n{prefix} March Madness {summary['year']} simulation:")
            )
            self.stdout.write(f"  Pools deleted:       {summary['pools_deleted']}")
            self.stdout.write(f"  Test league deleted: {summary['leagues_deleted']}")
            self.stdout.write(f"  Bot users deleted:   {summary['bots_deleted']}")
            self.stdout.write(f"  Seasons deleted:     {summary['seasons_deleted']}")
            self.stdout.write(f"  Teams deleted:       {summary['teams_deleted']}")
            self.stdout.write(f"  Games deleted:       {summary['games_deleted']}")
            if summary["restored_cbb_season"]:
                self.stdout.write(f"  Restored CBB season: {summary['restored_cbb_season']}")
            self.stdout.write(f"  State file:          {summary['state_file']}")
