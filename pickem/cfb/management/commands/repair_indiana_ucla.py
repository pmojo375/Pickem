from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F

from cfb.models import Game
from cfb.services.records import update_team_records
from cfb.services.scoring import update_member_week_for_game


class Command(BaseCommand):
    help = "Repair the confirmed 2026 Big Ten final and its team-relative betting lines."

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            game = Game.objects.select_for_update().get(
                season__year=2026, external_id="401869534", is_final=True,
            )
        except (Game.DoesNotExist, Game.MultipleObjectsReturned) as exc:
            raise CommandError("Expected one final game with event ID 401869534") from exc

        teams = (game.home_team.name, game.away_team.name)
        if set(teams) != {"Indiana", "UCLA"} or {game.home_score, game.away_score} != {21, 31}:
            raise CommandError("Unexpected teams or final score. Inspect this game before repairing it.")

        if teams[0] == "UCLA":
            game.home_team_id, game.away_team_id = game.away_team_id, game.home_team_id
            game.opening_home_spread, game.opening_away_spread = game.opening_away_spread, game.opening_home_spread
            game.current_home_spread, game.current_away_spread = game.current_away_spread, game.current_home_spread
            game.spreads.update(home_spread=F("away_spread"), away_spread=F("home_spread"))
            game.league_selections.update(
                locked_home_spread=F("locked_away_spread"), locked_away_spread=F("locked_home_spread"),
            )

        game.home_score, game.away_score = 31, 21
        game.neutral_site = True
        game.possession = ""
        game.save(update_fields=[
            "home_team", "away_team", "home_score", "away_score", "neutral_site", "possession",
            "opening_home_spread", "opening_away_spread", "current_home_spread", "current_away_spread",
        ])
        update_member_week_for_game(game)
        update_team_records(2026)
        self.stdout.write(self.style.SUCCESS("Final: UCLA 21 at Indiana 31 (neutral site). Records recalculated."))
