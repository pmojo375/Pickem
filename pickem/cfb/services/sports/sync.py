"""
Generic, sport-agnostic data sync engine.

Works for any sport registered in cfb.services.sports (CFB via CFBD, CBB via
CBBD, and future sports) by persisting normalized provider payloads into
Period, Team, Game, GameSpread, Ranking, and TeamStat.
"""
from __future__ import annotations

import logging
from datetime import datetime, time
from typing import Any, Dict, Optional

from django.db import transaction
from django.utils import timezone

from cfb.models import (
    Game,
    GameSpread,
    Location,
    Period,
    Ranking,
    Season,
    Sport,
    Team,
    TeamStat,
)
from cfb.services.spreads import find_spread_match, reverse_spread_sides

from . import get_sport_provider
from .base import BaseSportProvider, NormalizedGame

logger = logging.getLogger(__name__)


def _resolve_period_for_game(
    season: Season,
    game_data: NormalizedGame,
    season_type: str,
) -> Optional[Period]:
    """
    Match a NormalizedGame to a Period by explicit period_number first, then by
    kickoff timestamp falling inside [start_at, end_at]. Creates a fallback
    Period when explicit period_number is given and no calendar entry exists.
    """
    if game_data.period_number is not None:
        period = Period.objects.filter(
            season=season,
            season_type=season_type,
            number=game_data.period_number,
        ).first()
        if period:
            return period

        tz = timezone.get_current_timezone()
        local_date = timezone.localtime(game_data.kickoff, tz).date()
        period_type = "round" if game_data.tournament_round else season.sport.period_unit
        period, _ = Period.objects.get_or_create(
            season=season,
            season_type=season_type,
            number=game_data.period_number,
            defaults={
                "start_at": timezone.make_aware(datetime.combine(local_date, time.min), tz),
                "end_at": timezone.make_aware(datetime.combine(local_date, time.max), tz),
                "period_type": period_type,
                "name": game_data.tournament_round or "",
                "description": game_data.tournament_round or period_type,
            },
        )
        return period

    # Timestamp containment lookup (primary path for date-based sports like CBB)
    period = (
        Period.objects.filter(
            season=season,
            season_type=season_type,
            start_at__lte=game_data.kickoff,
            end_at__gte=game_data.kickoff,
        )
        .order_by("start_at", "number")
        .first()
    )
    if period:
        return period

    # Fallback: match any season_type period covering kickoff
    return (
        Period.objects.filter(
            season=season,
            start_at__lte=game_data.kickoff,
            end_at__gte=game_data.kickoff,
        )
        .order_by("start_at", "number")
        .first()
    )


def sync_periods(season: Season, *, force: bool = False, provider: Optional[BaseSportProvider] = None) -> int:
    """Sync Period records (weeks, rounds, days, etc.) for a Season."""
    provider = provider or get_sport_provider(season.sport)
    periods_data = provider.fetch_periods(season.year)
    if not periods_data:
        logger.warning("No periods returned by %s for %s %s", provider.provider_key, season.sport.slug, season.year)
        return 0

    synced = 0
    for item in periods_data:
        Period.objects.update_or_create(
            season=season,
            season_type=item.season_type,
            number=item.number,
            defaults={
                "start_at": item.start_at,
                "end_at": item.end_at,
                "period_type": item.period_type,
                "name": item.name,
                "description": item.description or item.period_type,
            },
        )
        synced += 1

    logger.info("Synced %s periods for %s %s", synced, season.sport.slug, season.year)
    return synced


def sync_teams(season: Season, *, force: bool = False, provider: Optional[BaseSportProvider] = None) -> Dict[str, int]:
    """Sync Team records for a Season using the sport's registered provider."""
    if season.teams_pulled and not force:
        logger.info("Teams already pulled for %s %s, skipping", season.sport.slug, season.year)
        return {"created": 0, "updated": 0, "skipped": 1}

    provider = provider or get_sport_provider(season.sport)
    teams_data = provider.fetch_teams(season.year)
    if not teams_data:
        logger.error("No teams data returned by %s for %s %s", provider.provider_key, season.sport.slug, season.year)
        return {"created": 0, "updated": 0, "skipped": 0}

    created_count = 0
    updated_count = 0

    for item in teams_data:
        try:
            location_obj = None
            if item.location and item.location.get("name"):
                try:
                    loc = item.location
                    location_obj, _ = Location.objects.get_or_create(
                        name=loc.get("name"),
                        city=loc.get("city") or None,
                        state=loc.get("state") or None,
                        defaults={
                            "zip": loc.get("zip") or None,
                            "country_code": loc.get("country_code") or None,
                            "timezone": loc.get("timezone") or None,
                            "latitude": loc.get("latitude"),
                            "longitude": loc.get("longitude"),
                            "elevation": loc.get("elevation"),
                            "capacity": loc.get("capacity"),
                            "year_constructed": loc.get("year_constructed"),
                            "grass": loc.get("grass"),
                            "dome": loc.get("dome"),
                        },
                    )
                except Exception as exc:
                    logger.warning("Could not create location for %s: %s", item.name, exc)

            defaults: Dict[str, Any] = {
                "external_id": item.external_id,
                "nickname": item.nickname,
                "abbreviation": item.abbreviation,
                "conference": item.conference,
                "division": item.division,
                "classification": item.classification,
                "logo_url": item.logo_url,
                "primary_color": item.primary_color,
                "alt_color": item.alt_color,
                "twitter": item.twitter,
                "location": location_obj,
            }
            if item.cfbd_id is not None:
                defaults["cfbd_id"] = item.cfbd_id
            if item.espn_id:
                defaults["espn_id"] = item.espn_id

            _, created = Team.objects.update_or_create(
                season=season,
                name=item.name,
                defaults=defaults,
            )
            if created:
                created_count += 1
            else:
                updated_count += 1
        except Exception as exc:
            logger.error("Error processing team '%s': %s", item.name, exc)
            continue

    season.teams_pulled = True
    season.save(update_fields=["teams_pulled"])
    logger.info(
        "Teams sync complete for %s %s: %s created, %s updated",
        season.sport.slug,
        season.year,
        created_count,
        updated_count,
    )
    return {"created": created_count, "updated": updated_count}


def sync_games(
    season: Season,
    *,
    season_type: str = "regular",
    force: bool = False,
    tournament: Optional[str] = None,
    provider: Optional[BaseSportProvider] = None,
) -> Dict[str, int]:
    """Sync Game records for a Season using the sport's registered provider."""
    if season.games_pulled and not force and season_type == "regular" and not tournament:
        logger.info("Games already pulled for %s %s, skipping", season.sport.slug, season.year)
        return {"created": 0, "updated": 0, "skipped": 0}

    provider = provider or get_sport_provider(season.sport)

    if not season.teams_pulled:
        logger.warning("Teams not pulled for %s %s yet, pulling teams first", season.sport.slug, season.year)
        sync_teams(season, provider=provider)
        season.refresh_from_db()

    if not Period.objects.filter(season=season).exists():
        logger.warning("No periods found for %s %s, pulling periods first", season.sport.slug, season.year)
        sync_periods(season, force=True, provider=provider)

    games_data = provider.fetch_games(season.year, season_type=season_type, tournament=tournament)
    if not games_data:
        logger.warning(
            "No %s games returned by %s for %s %s",
            season_type,
            provider.provider_key,
            season.sport.slug,
            season.year,
        )
        return {"created": 0, "updated": 0, "skipped": 0}

    created_count = 0
    updated_count = 0
    skipped_count = 0

    teams_by_name = {team.name: team for team in season.teams.all()}
    teams_by_ext = {team.external_id: team for team in season.teams.all() if team.external_id}

    for item in games_data:
        try:
            home_team = (
                teams_by_name.get(item.home_team_name)
                or (teams_by_ext.get(item.home_team_external_id) if item.home_team_external_id else None)
            )
            away_team = (
                teams_by_name.get(item.away_team_name)
                or (teams_by_ext.get(item.away_team_external_id) if item.away_team_external_id else None)
            )

            if not home_team:
                if not provider.should_create_missing_team(item.home_classification):
                    skipped_count += 1
                    continue
                home_team, _ = Team.objects.get_or_create(
                    season=season,
                    name=item.home_team_name,
                    defaults={
                        "external_id": item.home_team_external_id,
                        "classification": item.home_classification,
                        "conference": item.home_conference,
                        "abbreviation": item.home_team_name[:4].upper(),
                    },
                )
                teams_by_name[home_team.name] = home_team
                if home_team.external_id:
                    teams_by_ext[home_team.external_id] = home_team

            if not away_team:
                if not provider.should_create_missing_team(item.away_classification):
                    skipped_count += 1
                    continue
                away_team, _ = Team.objects.get_or_create(
                    season=season,
                    name=item.away_team_name,
                    defaults={
                        "external_id": item.away_team_external_id,
                        "classification": item.away_classification,
                        "conference": item.away_conference,
                        "abbreviation": item.away_team_name[:4].upper(),
                    },
                )
                teams_by_name[away_team.name] = away_team
                if away_team.external_id:
                    teams_by_ext[away_team.external_id] = away_team

            # Hydrate classifications from stored teams before filtering
            if not item.home_classification:
                item.home_classification = home_team.classification
            if not item.away_classification:
                item.away_classification = away_team.classification

            if not provider.should_include_game(item):
                skipped_count += 1
                continue

            period = _resolve_period_for_game(season, item, item.season_type or season_type)

            with transaction.atomic():
                existing = None
                if item.provider_id:
                    existing = Game.objects.select_for_update().filter(
                        season=season, provider_id=item.provider_id
                    ).first()
                if not existing and item.external_id:
                    existing = Game.objects.select_for_update().filter(
                        season=season, external_id=item.external_id
                    ).first()

                if (
                    existing
                    and existing.home_team_id == away_team.pk
                    and existing.away_team_id == home_team.pk
                ):
                    logger.warning(
                        "%s reversed home/away for game %s; keeping stored teams and scores",
                        provider.provider_key,
                        existing.pk,
                    )
                    skipped_count += 1
                    continue

                defaults = {
                    "external_id": item.external_id,
                    "provider_id": item.provider_id,
                    "period": period,
                    "season_type": item.season_type or season_type,
                    "home_team": home_team,
                    "away_team": away_team,
                    "kickoff": item.kickoff,
                    "neutral_site": item.neutral_site,
                    "conference_game": item.conference_game,
                    "attendance": item.attendance,
                    "venue_name": item.venue_name,
                    "venue_id": item.venue_id,
                    "home_score": item.home_score,
                    "away_score": item.away_score,
                    "is_final": item.is_final,
                    "home_seed": item.home_seed,
                    "away_seed": item.away_seed,
                    "tournament": item.tournament,
                    "tournament_round": item.tournament_round,
                    "tournament_region": item.tournament_region,
                    "bracket_slot": item.bracket_slot,
                    "game_notes": item.game_notes[:255],
                }
                if item.sport_data:
                    merged = dict(existing.sport_data) if existing and existing.sport_data else {}
                    merged.update(item.sport_data)
                    defaults["sport_data"] = merged

                if existing:
                    for field_name, val in defaults.items():
                        setattr(existing, field_name, val)
                    existing.save()
                    updated_count += 1
                else:
                    Game.objects.create(season=season, **defaults)
                    created_count += 1

        except Exception as exc:
            logger.error("Error processing game data: %s", exc, exc_info=True)
            continue

    season.games_pulled = True
    season.save(update_fields=["games_pulled"])

    if season.sport.slug == "cbb" and (season_type == "postseason" or tournament):
        try:
            from cfb.services.pools.bracket import build_or_sync_bracket_for_season
            from cfb.services.pools.survivor import build_or_sync_survivor_days

            build_or_sync_bracket_for_season(season)
            build_or_sync_survivor_days(season)
        except Exception as exc:
            logger.warning("Post-sync bracket/survivor refresh failed for %s %s: %s", season.sport.slug, season.year, exc)

    logger.info(
        "Games sync complete for %s %s (%s): %s created, %s updated, %s skipped",
        season.sport.slug,
        season.year,
        season_type,
        created_count,
        updated_count,
        skipped_count,
    )
    return {"created": created_count, "updated": updated_count, "skipped": skipped_count}


def sync_spreads(
    season: Season,
    period: Period,
    *,
    season_type: Optional[str] = None,
    provider: Optional[BaseSportProvider] = None,
) -> Dict[str, int]:
    """Sync spreads for a Season/Period using the sport's registered provider."""
    provider = provider or get_sport_provider(season.sport)
    st = season_type or period.season_type
    lines_data = provider.fetch_lines(season.year, period=period, season_type=st)
    if not lines_data:
        logger.warning(
            "No lines returned by %s for %s %s %s",
            provider.provider_key,
            season.sport.slug,
            season.year,
            period.display_name,
        )
        return {"updated": 0, "not_found": 0}

    candidates = Game.objects.filter(season=season, period=period, season_type=st)
    updated = 0
    not_found = 0
    today = timezone.now().date()

    for line in lines_data:
        game = None
        reversed_sides = False

        if line.provider_game_id:
            game = candidates.filter(provider_id=line.provider_game_id).first()
            if not game:
                game = Game.objects.filter(season=season, provider_id=line.provider_game_id).first()
            if game and game.home_team.name.casefold() == line.away_team_name.casefold():
                reversed_sides = True

        if not game:
            game, reversed_sides = find_spread_match(candidates, line.home_team_name, line.away_team_name)

        if not game:
            not_found += 1
            continue

        spread_dict = {
            "home_spread": line.home_spread,
            "away_spread": line.away_spread,
            "home_spread_open": line.home_spread_open,
            "away_spread_open": line.away_spread_open,
        }
        if reversed_sides:
            reverse_spread_sides(spread_dict)

        home_spread = spread_dict["home_spread"]
        away_spread = spread_dict["away_spread"]
        home_spread_open = spread_dict["home_spread_open"]
        away_spread_open = spread_dict["away_spread_open"]

        if not GameSpread.objects.filter(game=game, timestamp__date=today).exists():
            GameSpread.objects.create(
                game=game,
                period=game.period,
                home_spread=home_spread,
                away_spread=away_spread,
                source=line.provider,
            )

        game.current_home_spread = home_spread
        game.current_away_spread = away_spread
        update_fields = ["current_home_spread", "current_away_spread"]

        if line.over_under is not None:
            game.current_over_under = line.over_under
            update_fields.append("current_over_under")

        if game.opening_home_spread is None:
            game.opening_home_spread = home_spread_open
            game.opening_away_spread = away_spread_open
            update_fields.extend(["opening_home_spread", "opening_away_spread"])
        if game.opening_over_under is None and line.over_under_open is not None:
            game.opening_over_under = line.over_under_open
            update_fields.append("opening_over_under")

        game.save(update_fields=update_fields)
        updated += 1

    logger.info(
        "Spreads sync complete for %s %s %s: %s updated, %s not found",
        season.sport.slug,
        season.year,
        period.display_name,
        updated,
        not_found,
    )
    return {"updated": updated, "not_found": not_found}


def sync_rankings(
    season: Season,
    *,
    period: Optional[Period] = None,
    season_type: str = "regular",
    provider: Optional[BaseSportProvider] = None,
) -> Dict[str, int]:
    """Sync Ranking rows for a Season (and optional Period)."""
    provider = provider or get_sport_provider(season.sport)
    rankings_data = provider.fetch_rankings(season.year, period=period, season_type=season_type)
    if not rankings_data:
        return {"created": 0, "updated": 0, "skipped": 0}

    created = 0
    updated = 0
    skipped = 0

    for item in rankings_data:
        team = None
        if item.team_external_id:
            team = Team.objects.filter(season=season, external_id=item.team_external_id).first()
        if not team:
            team = Team.objects.filter(season=season, name__iexact=item.team_name).first()
        if not team:
            logger.warning("Ranking team not found: %s (%s)", item.team_name, item.team_external_id)
            continue

        period_obj = period
        if item.period_number is not None:
            period_obj = Period.objects.filter(
                season=season,
                number=item.period_number,
                season_type=item.season_type or season_type,
            ).first()
        if not period_obj:
            continue

        existing = Ranking.objects.filter(
            season=season,
            period=period_obj,
            season_type=item.season_type or season_type,
            team=team,
            poll=item.poll,
        ).first()
        if existing:
            if (
                existing.rank == item.rank
                and existing.first_place_votes == item.first_place_votes
                and existing.points == item.points
            ):
                skipped += 1
                continue
            existing.rank = item.rank
            existing.first_place_votes = item.first_place_votes
            existing.points = item.points
            existing.save(update_fields=["rank", "first_place_votes", "points"])
            updated += 1
        else:
            Ranking.objects.create(
                season=season,
                period=period_obj,
                season_type=item.season_type or season_type,
                team=team,
                poll=item.poll,
                rank=item.rank,
                first_place_votes=item.first_place_votes,
                points=item.points,
            )
            created += 1

    return {"created": created, "updated": updated, "skipped": skipped}


def sync_team_stats(
    season: Season,
    *,
    period: Optional[Period] = None,
    provider: Optional[BaseSportProvider] = None,
) -> Dict[str, int]:
    """Sync TeamStat rows for a Season using bulk upsert."""
    provider = provider or get_sport_provider(season.sport)
    stats_data = provider.fetch_team_stats(season.year, period=period)
    if not stats_data:
        return {"created": 0, "updated": 0}

    all_teams = list(Team.objects.filter(season=season))
    teams_by_name = {t.name.lower().strip(): t for t in all_teams}
    teams_by_ext = {t.external_id: t for t in all_teams if t.external_id}

    existing_map = {
        (ts.team_id, ts.stat): ts
        for ts in TeamStat.objects.filter(season=season)
    }

    to_create = []
    to_update = []
    seen_new = set()

    for entry in stats_data:
        team = (
            (teams_by_ext.get(entry.team_external_id) if entry.team_external_id else None)
            or teams_by_name.get(entry.team_name.lower().strip())
        )
        if not team:
            continue

        key = (team.id, entry.stat_name)
        if key in existing_map:
            obj = existing_map[key]
            obj.value = entry.value
            to_update.append(obj)
        elif key not in seen_new:
            seen_new.add(key)
            to_create.append(
                TeamStat(
                    season=season,
                    team=team,
                    stat=entry.stat_name,
                    value=entry.value,
                )
            )

    with transaction.atomic():
        if to_create:
            TeamStat.objects.bulk_create(to_create, ignore_conflicts=True)
        if to_update:
            TeamStat.objects.bulk_update(to_update, ["value"], batch_size=1000)

    logger.info(
        "Team stats sync complete for %s %s: %s created, %s updated",
        season.sport.slug,
        season.year,
        len(to_create),
        len(to_update),
    )
    return {"created": len(to_create), "updated": len(to_update)}


def initialize_sport_season(
    sport_slug: str,
    season_year: int,
    *,
    force: bool = False,
    include_postseason: bool = False,
) -> Season:
    """Initialize a season for any sport: periods, teams, and games."""
    sport = Sport.get_default(sport_slug)
    season, _ = Season.objects.get_or_create(
        sport=sport,
        year=season_year,
        defaults={"name": f"{season_year} {sport.short_name} Season", "is_active": True},
    )
    provider = get_sport_provider(sport)
    sync_periods(season, force=force, provider=provider)
    sync_teams(season, force=force, provider=provider)
    season.refresh_from_db()
    sync_games(season, season_type="regular", force=force, provider=provider)
    if include_postseason or sport.slug == "cbb":
        sync_games(season, season_type="postseason", force=True, provider=provider)
    return season
