"""
College Football Data (CFBD) sport provider.

Wraps the existing CFBDAPIClient and normalizes its payloads into the shared
BaseSportProvider contract.
"""
from __future__ import annotations

import logging
from datetime import datetime, time
from decimal import Decimal
from typing import List, Optional

from django.conf import settings
from django.utils import timezone

from cfb.services.cfbd_api import CFBDAPIClient, get_cfbd_client

from .base import (
    BaseSportProvider,
    NormalizedGame,
    NormalizedLine,
    NormalizedPeriod,
    NormalizedRanking,
    NormalizedTeam,
    NormalizedTeamStat,
)

logger = logging.getLogger(__name__)


def _parse_iso_datetime(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _normalize_color(value: Optional[str]) -> str:
    color = (value or "").strip()
    if not color or color in ("#null", "null"):
        return ""
    if not color.startswith("#"):
        color = f"#{color}"
    return color[:7]


class CFBDProvider(BaseSportProvider):
    sport_slug = "cfb"
    provider_key = "cfbd"

    def __init__(self, client: Optional[CFBDAPIClient] = None):
        self._client = client

    @property
    def client(self) -> CFBDAPIClient:
        return self._client or get_cfbd_client()

    def is_configured(self) -> bool:
        return bool(self._client or getattr(settings, "CFBD_API_KEY", "") or getattr(self.client, "api_key", ""))

    def should_include_game(self, game: NormalizedGame) -> bool:
        return game.home_classification == "fbs" or game.away_classification == "fbs"

    def should_create_missing_team(self, classification: str) -> bool:
        return classification in ("fbs", "fcs")

    def fetch_periods(self, season_year: int) -> List[NormalizedPeriod]:
        calendar_data = self.client.fetch_calendar(season_year)
        if not calendar_data:
            return []

        tz = timezone.get_current_timezone()
        periods: List[NormalizedPeriod] = []
        for item in calendar_data:
            try:
                start_dt = _parse_iso_datetime(item.get("startDate"))
                end_dt = _parse_iso_datetime(item.get("endDate"))
                if not start_dt or not end_dt:
                    continue
                # Preserve existing date-boundary behavior in local Eastern time
                start_at = timezone.make_aware(datetime.combine(start_dt.date(), time.min), tz)
                end_at = timezone.make_aware(datetime.combine(end_dt.date(), time.max), tz)
                week_num = int(item["week"])
                season_type = item.get("seasonType") or "regular"
                periods.append(
                    NormalizedPeriod(
                        number=week_num,
                        season_type=season_type,
                        start_at=start_at,
                        end_at=end_at,
                        period_type="week",
                        name="",
                        description="week",
                    )
                )
            except (KeyError, ValueError, TypeError) as exc:
                logger.warning("Skipping invalid CFBD calendar entry %s: %s", item, exc)
                continue
        return periods

    def fetch_teams(self, season_year: int) -> List[NormalizedTeam]:
        teams_data = self.client.fetch_teams(season_year)
        if not teams_data:
            return []

        teams: List[NormalizedTeam] = []
        for item in teams_data:
            school = (item.get("school") or "").strip()
            if not school:
                continue
            classification = (item.get("classification") or "").strip()
            if classification not in ("fbs", "fcs"):
                continue

            cfbd_id = item.get("id")
            logos = item.get("logos") or []
            location_data = item.get("location")
            location = None
            if isinstance(location_data, dict) and location_data.get("name"):
                location = {
                    "name": location_data.get("name"),
                    "city": location_data.get("city") or None,
                    "state": location_data.get("state") or None,
                    "zip": location_data.get("zip") or None,
                    "country_code": location_data.get("countryCode") or None,
                    "timezone": location_data.get("timezone") or None,
                    "latitude": location_data.get("latitude"),
                    "longitude": location_data.get("longitude"),
                    "elevation": location_data.get("elevation"),
                    "capacity": location_data.get("capacity"),
                    "year_constructed": location_data.get("constructionYear"),
                    "grass": location_data.get("grass"),
                    "dome": location_data.get("dome"),
                }

            teams.append(
                NormalizedTeam(
                    name=school,
                    external_id=str(cfbd_id) if cfbd_id is not None else None,
                    cfbd_id=cfbd_id,
                    espn_id=str(cfbd_id) if cfbd_id is not None else None,
                    nickname=item.get("mascot") or "",
                    abbreviation=item.get("abbreviation") or "",
                    conference=item.get("conference") or "",
                    division=item.get("division") or "",
                    classification=classification,
                    logo_url=logos[0] if logos else "",
                    primary_color=_normalize_color(item.get("color")),
                    alt_color=_normalize_color(item.get("alternateColor")),
                    twitter=item.get("twitter") or "",
                    location=location,
                )
            )
        return teams

    def fetch_games(
        self,
        season_year: int,
        season_type: str = "regular",
        tournament: Optional[str] = None,
    ) -> List[NormalizedGame]:
        games_data = self.client.fetch_all_season_games(season_year, season_type=season_type)
        if not games_data:
            return []

        games: List[NormalizedGame] = []
        for item in games_data:
            kickoff = _parse_iso_datetime(item.get("startDate"))
            if not kickoff:
                continue
            home_team = item.get("homeTeam")
            away_team = item.get("awayTeam")
            if not home_team or not away_team:
                continue

            game_id = item.get("id")
            game_id_str = str(game_id) if game_id is not None else None
            games.append(
                NormalizedGame(
                    home_team_name=home_team,
                    away_team_name=away_team,
                    kickoff=kickoff,
                    external_id=game_id_str,
                    provider_id=game_id_str,
                    season_type=item.get("seasonType") or season_type,
                    period_number=item.get("week"),
                    neutral_site=bool(item.get("neutralSite", False)),
                    conference_game=bool(item.get("conferenceGame", False)),
                    attendance=item.get("attendance"),
                    venue_name=item.get("venue") or "",
                    venue_id=item.get("venueId"),
                    home_score=item.get("homePoints"),
                    away_score=item.get("awayPoints"),
                    is_final=bool(item.get("completed", False)),
                    game_notes=item.get("notes") or "",
                    home_classification=(item.get("homeClassification") or "").strip(),
                    away_classification=(item.get("awayClassification") or "").strip(),
                    home_conference=item.get("homeConference") or "",
                    away_conference=item.get("awayConference") or "",
                )
            )
        return games

    def fetch_lines(
        self,
        season_year: int,
        period=None,
        season_type: str = "regular",
    ) -> List[NormalizedLine]:
        week_num = period.number if period is not None else None
        lines_data = self.client.fetch_lines(
            year=season_year,
            week=week_num,
            season_type=season_type,
        )
        if not lines_data:
            return []

        normalized: List[NormalizedLine] = []
        for game_data in lines_data:
            home_team = game_data.get("homeTeam")
            away_team = game_data.get("awayTeam")
            lines = game_data.get("lines") or []
            if not home_team or not away_team or not lines:
                continue

            for line in lines:
                spread = line.get("spread")
                if spread is None:
                    continue
                home_spread = Decimal(str(spread))
                away_spread = -home_spread
                spread_open = line.get("spreadOpen")
                if spread_open is not None:
                    home_spread_open = Decimal(str(spread_open))
                    away_spread_open = -home_spread_open
                else:
                    home_spread_open = home_spread
                    away_spread_open = away_spread

                ou = line.get("overUnder")
                ou_open = line.get("overUnderOpen")
                game_id = game_data.get("id")
                normalized.append(
                    NormalizedLine(
                        home_team_name=home_team,
                        away_team_name=away_team,
                        home_spread=home_spread,
                        away_spread=away_spread,
                        home_spread_open=home_spread_open,
                        away_spread_open=away_spread_open,
                        provider=line.get("provider") or "Unknown",
                        provider_game_id=str(game_id) if game_id is not None else None,
                        over_under=Decimal(str(ou)) if ou is not None else None,
                        over_under_open=Decimal(str(ou_open)) if ou_open is not None else None,
                    )
                )
                break
        return normalized

    def fetch_rankings(
        self,
        season_year: int,
        period=None,
        season_type: str = "regular",
    ) -> List[NormalizedRanking]:
        week_num = period.number if period is not None else None
        rankings_data = self.client.fetch_rankings(
            year=season_year,
            week=week_num,
            season_type=season_type,
        )
        if not rankings_data:
            return []

        normalized: List[NormalizedRanking] = []
        for week_data in rankings_data:
            week_number = week_data.get("week")
            for poll_data in week_data.get("polls") or []:
                poll_name = poll_data.get("poll")
                if not poll_name:
                    continue
                for rank_data in poll_data.get("ranks") or []:
                    school = rank_data.get("school")
                    rank = rank_data.get("rank")
                    if not school or rank is None:
                        continue
                    team_id = rank_data.get("teamId")
                    normalized.append(
                        NormalizedRanking(
                            period_number=week_number,
                            season_type=season_type,
                            poll=poll_name,
                            team_name=school,
                            rank=int(rank),
                            team_external_id=str(team_id) if team_id is not None else None,
                            first_place_votes=int(rank_data.get("firstPlaceVotes") or 0),
                            points=int(rank_data.get("points") or 0),
                        )
                    )
        return normalized

    def fetch_team_stats(
        self,
        season_year: int,
        period=None,
    ) -> List[NormalizedTeamStat]:
        end_week = period.number if period is not None else 1
        last_completed_week = max(0, end_week - 1)
        params = {
            "year": season_year,
            "startWeek": 0,
            "endWeek": last_completed_week,
        }
        data = self.client._make_request("/stats/season", params)
        if not data:
            return []

        normalized: List[NormalizedTeamStat] = []
        for entry in data:
            team_name = entry.get("team")
            stat_name = entry.get("statName")
            stat_value = entry.get("statValue")
            if not team_name or not stat_name or stat_value is None:
                continue
            try:
                val = float(stat_value)
            except (TypeError, ValueError):
                continue
            normalized.append(
                NormalizedTeamStat(
                    team_name=team_name,
                    stat_name=stat_name,
                    value=val,
                )
            )
        return normalized
