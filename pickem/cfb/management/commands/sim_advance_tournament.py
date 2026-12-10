"""
Advance an active March Madness tournament simulation by a day, live preview,
full round, or all the way through the National Championship.
"""
from django.core.management.base import BaseCommand, CommandError

from cfb.services.pools.simulation import (
    SimulationError,
    advance_tournament_simulation,
    get_simulation_status,
)


class Command(BaseCommand):
    help = (
        "Advance the active March Madness tournament simulation by play day(s), "
        "preview live in-progress games (--live), advance a whole round (--round), "
        "or print current standings (--status)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            default=None,
            help="Simulation year (auto-detected if only one simulation is active).",
        )
        parser.add_argument(
            "--steps",
            type=int,
            default=1,
            help="Number of tournament play days to finalize (default: 1).",
        )
        parser.add_argument(
            "--live",
            action="store_true",
            help="Put the current open day into simulated 2nd-half LIVE state (locks picks & populates /live/).",
        )
        parser.add_argument(
            "--round",
            action="store_true",
            dest="whole_round",
            help="Finalize all remaining play days in the current tournament round and reveal the next round.",
        )
        parser.add_argument(
            "--to-end",
            action="store_true",
            help="Simulate all remaining tournament days through the National Championship.",
        )
        parser.add_argument(
            "--status",
            action="store_true",
            help="Show current simulation progress and Bracket/Survivor standings without advancing.",
        )

    def _print_standings(self, standings):
        bracket_top = standings.get("bracket_top") or []
        if bracket_top:
            self.stdout.write("\n  Bracket Challenge Leaderboard:")
            for row in bracket_top:
                bonus = f" (+{row['upset_bonus']} upset)" if row["upset_bonus"] else ""
                self.stdout.write(
                    f"    #{row['rank']}  {row['name']:<26} "
                    f"{row['points']:>3} pts{bonus}  "
                    f"({row['correct']} correct, max {row['max_possible']})"
                )

        s_rows = standings.get("survivor_rows") or []
        if s_rows:
            self.stdout.write(
                f"\n  Survivor Leaderboard ({standings['survivor_alive']}/{standings['survivor_total']} alive):"
            )
            for row in s_rows:
                status = "ALIVE" if row["is_alive"] else f"OUT ({row['eliminated_on'] or 'eliminated'})"
                self.stdout.write(
                    f"    #{row['rank']}  {row['name']:<26} "
                    f"{row['days_survived']} survived  {row['strikes']} strikes  [{status}]"
                )

    def handle(self, *args, **options):
        year = options["year"]

        if options["status"]:
            try:
                status = get_simulation_status(year=year)
            except SimulationError as exc:
                raise CommandError(str(exc)) from exc

            self.stdout.write(
                self.style.SUCCESS(
                    f"\nMarch Madness {status['year']} Simulation Status "
                    f"({status['completed_days']}/{status['total_days']} days completed)"
                )
            )
            if status["is_complete"]:
                self.stdout.write("  State: COMPLETE (National Champion crowned)")
            else:
                cur = status["current_day"]
                mode = "LIVE IN PROGRESS" if status["current_day_live"] else "OPEN FOR PICKS"
                self.stdout.write(
                    f"  Current Day: Day {cur['day_index'] + 1} — {cur['round_name']} "
                    f"({len(cur['games'])} games) [{mode}]"
                )
            self._print_standings(status["standings"])
            return

        try:
            reports = advance_tournament_simulation(
                year=year,
                steps=options["steps"],
                live=options["live"],
                whole_round=options["whole_round"],
                to_end=options["to_end"],
            )
        except SimulationError as exc:
            raise CommandError(str(exc)) from exc

        for report in reports:
            day_num = report["day_index"] + 1
            if report["action"] == "live":
                self.stdout.write(
                    self.style.WARNING(
                        f"\nDay {day_num} ({report['round_name']}) is now LIVE ({report['games_updated']} games in 2H)!"
                    )
                )
                for g in report["live_games"][:8]:
                    hs = f"#{g['home_seed']} " if g["home_seed"] else ""
                    as_ = f"#{g['away_seed']} " if g["away_seed"] else ""
                    self.stdout.write(
                        f"  [{g['clock']}] {hs}{g['home']} {g['home_score']} - {as_}{g['away']} {g['away_score']}"
                    )
                if len(report["live_games"]) > 8:
                    self.stdout.write(f"  ... and {len(report['live_games']) - 8} more live games")
                self.stdout.write(
                    "\nCheck /live/ in your browser, then run 'python manage.py sim_advance_tournament' to finalize."
                )
                continue

            self.stdout.write(
                self.style.SUCCESS(
                    f"\nFinalized Day {day_num}: {report['round_name']} ({report['games_finalized']} games)"
                )
            )
            for res in report["results"]:
                ws = f"#{res['winner_seed']} " if res["winner_seed"] else ""
                ls = f"#{res['loser_seed']} " if res["loser_seed"] else ""
                tag = "  [UPSET]" if res["is_upset"] else ""
                self.stdout.write(
                    f"  {ws}{res['winner']} {res['winner_score']}, {ls}{res['loser']} {res['loser_score']}{tag}"
                )

            if report.get("revealed_round"):
                self.stdout.write(
                    self.style.SUCCESS(f"  -> Revealed next round: {report['revealed_round']}!")
                )

        last = reports[-1]
        self._print_standings(last["standings"])

        if last.get("is_complete"):
            self.stdout.write(
                self.style.SUCCESS(
                    "\nTournament complete! Run 'python manage.py sim_cleanup_tournament' when ready to clean up."
                )
            )
        elif last["action"] == "finalized" and last.get("next_day"):
            nxt = last["next_day"]
            self.stdout.write(
                f"\nNext open slate: Day {nxt['day_index'] + 1} — {nxt['round_name']} "
                f"({len(nxt['games'])} games). Make your Survivor pick, then run sim_advance_tournament."
            )
