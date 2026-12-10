"""
College Basketball Data (CBBD) API client and sport provider.

Connects to CFBD's sister API at https://api.collegebasketballdata.com using
Bearer token authentication (settings.CBBD_API_KEY) and normalizes teams,
games (including March Madness seeds/rounds/regions), lines, rankings, and
season stats into the shared BaseSportProvider contract.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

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


NCAA_ROUND_PATTERNS: List[Tuple[re.Pattern, int, str]] = [
    (re.compile(r"\bfirst four\b|\bplay[- ]?in\b", re.I), 1, "First Four"),
    (re.compile(r"\b1st round\b|\bfirst round\b|\bround of 64\b", re.I), 2, "Round of 64"),
    (re.compile(r"\b2nd round\b|\bsecond round\b|\bround of 32\b", re.I), 3, "Round of 32"),
    (re.compile(r"\bsweet 16\b|\bregional semifinal", re.I), 4, "Sweet 16"),
    (re.compile(r"\belite 8\b|\belite eight\b|\bregional final", re.I), 5, "Elite 8"),
    (re.compile(r"\bfinal four\b|\bnational semifinal", re.I), 6, "Final Four"),
    (re.compile(r"\bnational championship\b|\bchampionship game\b|\btitle game\b", re.I), 7, "Championship"),
]

NCAA_TITLE_PREFIX_RE = re.compile(r"ncaa\s+men'?s\s+basketball\s+championship", re.I)
NCAA_REGION_RE = re.compile(
    r"\b(East|West|South|Midwest)\s+Region(?:al)?\b|(?:^|[-–—]\s*)(East|West|South|Midwest)(?:\s*[-–—]|$)",
    re.I,
)


def parse_tournament_metadata(tournament: str, game_notes: str) -> Tuple[Optional[int], str, str]:
    """
    Extract (round_number, round_name, region) from CBBD tournament / gameNotes.

    Example gameNotes:
        "NCAA Men's Basketball Championship - East Region - 1st Round"
        -> (2, "Round of 64", "East")
    """
    notes = (game_notes or "").strip()
    round_num: Optional[int] = None
    round_name = ""
    region = ""

    if notes:
        for pattern, num, label in NCAA_ROUND_PATTERNS:
            if pattern.search(notes):
                round_num = num
                round_name = label
                break
        if round_num is None:
            cleaned = NCAA_TITLE_PREFIX_RE.sub("", notes).strip(" -–—")
            if cleaned and re.search(r"\bchampionship\b", cleaned, re.I):
                round_num = 7
                round_name = "Championship"
        region_match = NCAA_REGION_RE.search(notes)
        if region_match:
            region = (region_match.group(1) or region_match.group(2) or "").title()

    return round_num, round_name, region


def _parse_iso_datetime(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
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


def _cbb_regular_season_date_slices(season_year: int) -> List[Tuple[datetime, datetime]]:
    """
    Split a CBB season (Nov of year-1 through Apr of year) into monthly chunks
    so GET /games stays well below CBBD's 3,000-row response limit.
    """
    tz = timezone.get_current_timezone()
    boundaries = [
        date(season_year - 1, 11, 1),
        date(season_year - 1, 12, 1),
        date(season_year, 1, 1),
        date(season_year, 2, 1),
        date(season_year, 3, 1),
        date(season_year, 4, 15),
    ]
    slices: List[Tuple[datetime, datetime]] = []
    for idx in range(len(boundaries) - 1):
        start_d = boundaries[idx]
        end_d = boundaries[idx + 1] - timedelta(days=1)
        slices.append(
            (
                timezone.make_aware(datetime.combine(start_d, time.min), tz),
                timezone.make_aware(datetime.combine(end_d, time.max), tz),
            )
        )
    return slices


class CBBDAPIClient:
    """
    College Basketball Data API client (sister site to CFBD).
    Handles Bearer authentication, response caching, and JSON debug dumps.
    """

    BASE_URL = "https://api.collegebasketballdata.com"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or getattr(settings, "CBBD_API_KEY", "")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            }
        )
        self.timeout = 30
        self.data_dir = Path(settings.BASE_DIR) / "cbbd_data"
        self.data_dir.mkdir(exist_ok=True)

    def _save_json_response(self, endpoint: str, params: Dict[str, Any], data: Any) -> str:
        try:
            param_str = "_".join(f"{k}={v}" for k, v in sorted(params.items()))
            timestamp = datetime.now().strftime("%Y%m%d")
            filename = f"{endpoint}_{param_str}_{timestamp}.json"
            filename = re.sub(r"[^A-Za-z0-9._=-]+", "_", filename)[:180]
            filepath = self.data_dir / filename
            with open(filepath, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, default=str)
            return str(filepath)
        except Exception as exc:
            logger.error("Error saving CBBD JSON response: %s", exc)
            return ""

    def _make_request(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        if not self.api_key:
            logger.error("CBBD API key not configured (set CBBD_API_KEY)")
            return None

        url = f"{self.BASE_URL}{endpoint}"
        params = {k: v for k, v in (params or {}).items() if v is not None}

        try:
            logger.debug("Making CBBD API request to %s with params %s", endpoint, params)
            response = self.session.get(url, params=params, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
            self._save_json_response(endpoint.strip("/"), params, data)
            return data
        except requests.exceptions.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 401:
                logger.error("CBBD API authentication failed - check CBBD_API_KEY")
            elif status_code == 429:
                logger.warning("CBBD API rate limit hit")
            else:
                logger.error("CBBD API HTTP error: %s", exc)
            return None
        except requests.exceptions.RequestException as exc:
            logger.error("CBBD API request failed: %s", exc)
            return None
        except json.JSONDecodeError as exc:
            logger.error("CBBD API JSON decode error: %s", exc)
            return None

    def fetch_teams(self, season: Optional[int] = None, conference: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, Any] = {}
        if season is not None:
            params["season"] = season
        if conference:
            params["conference"] = conference

        cache_key = f"cbbd:teams:{season or 'all'}:{conference or 'all'}"
        cached = cache.get(cache_key)
        if cached:
            return cached

        data = self._make_request("/teams", params)
        if data:
            cache.set(cache_key, data, timeout=86400)
        return data

    def fetch_games(
        self,
        season: int,
        season_type: Optional[str] = None,
        tournament: Optional[str] = None,
        start_date_range: Optional[datetime] = None,
        end_date_range: Optional[datetime] = None,
        team: Optional[str] = None,
        conference: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, Any] = {"season": season}
        if season_type:
            params["seasonType"] = season_type
        if tournament:
            params["tournament"] = tournament
        if start_date_range:
            params["startDateRange"] = start_date_range.isoformat()
        if end_date_range:
            params["endDateRange"] = end_date_range.isoformat()
        if team:
            params["team"] = team
        if conference:
            params["conference"] = conference

        cache_key = (
            f"cbbd:games:{season}:{season_type or 'all'}:{tournament or 'all'}:"
            f"{params.get('startDateRange', 'none')}:{params.get('endDateRange', 'none')}"
        )
        cached = cache.get(cache_key)
        if cached:
            return cached

        data = self._make_request("/games", params)
        if data:
            cache.set(cache_key, data, timeout=3600)
        return data

    def fetch_lines(
        self,
        season: int,
        start_date_range: Optional[datetime] = None,
        end_date_range: Optional[datetime] = None,
        team: Optional[str] = None,
        conference: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, Any] = {"season": season}
        if start_date_range:
            params["startDateRange"] = start_date_range.isoformat()
        if end_date_range:
            params["endDateRange"] = end_date_range.isoformat()
        if team:
            params["team"] = team
        if conference:
            params["conference"] = conference

        cache_key = (
            f"cbbd:lines:{season}:{params.get('startDateRange', 'none')}:"
            f"{params.get('endDateRange', 'none')}:{team or 'all'}"
        )
        cached = cache.get(cache_key)
        if cached:
            return cached

        data = self._make_request("/lines", params)
        if data:
            cache.set(cache_key, data, timeout=3600)
        return data

    def fetch_rankings(
        self,
        season: int,
        season_type: Optional[str] = None,
        week: Optional[int] = None,
        poll_type: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, Any] = {"season": season}
        if season_type:
            params["seasonType"] = season_type
        if week is not None:
            params["week"] = week
        if poll_type:
            params["pollType"] = poll_type

        cache_key = f"cbbd:rankings:{season}:{season_type or 'all'}:{week or 'all'}:{poll_type or 'all'}"
        cached = cache.get(cache_key)
        if cached:
            return cached

        data = self._make_request("/rankings", params)
        if data:
            cache.set(cache_key, data, timeout=3600)
        return data

    def fetch_team_season_stats(
        self,
        season: int,
        season_type: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, Any] = {"season": season}
        if season_type:
            params["seasonType"] = season_type

        cache_key = f"cbbd:stats:team:{season}:{season_type or 'all'}"
        cached = cache.get(cache_key)
        if cached:
            return cached

        data = self._make_request("/stats/team/season", params)
        if data:
            cache.set(cache_key, data, timeout=3600)
        return data


_cbbd_client: Optional[CBBDAPIClient] = None


def get_cbbd_client() -> CBBDAPIClient:
    global _cbbd_client
    if _cbbd_client is None:
        _cbbd_client = CBBDAPIClient()
    return _cbbd_client


class CBBDProvider(BaseSportProvider):
    sport_slug = "cbb"
    provider_key = "cbbd"

    def __init__(self, client: Optional[CBBDAPIClient] = None):
        self._client = client

    @property
    def client(self) -> CBBDAPIClient:
        return self._client or get_cbbd_client()

    def is_configured(self) -> bool:
        return bool(self._client or getattr(settings, "CBBD_API_KEY", "") or getattr(self.client, "api_key", ""))

    def fetch_periods(self, season_year: int) -> List[NormalizedPeriod]:
        """
        CBBD does not expose a /calendar endpoint like CFBD.
        Generate weekly regular-season periods (Nov -> mid-March) plus NCAA
        Tournament round periods (derived from actual NCAA games when present,
        otherwise standard March Madness round placeholders).
        """
        tz = timezone.get_current_timezone()
        periods: List[NormalizedPeriod] = []

        # 1. Regular-season weekly periods (Monday -> Sunday from first Monday of Nov to mid-March)
        nov_1 = date(season_year - 1, 11, 1)
        first_monday = nov_1 - timedelta(days=nov_1.weekday())
        reg_end_cutoff = date(season_year, 3, 18)
        cursor = first_monday
        week_num = 1
        while cursor <= reg_end_cutoff:
            week_end = cursor + timedelta(days=6)
            periods.append(
                NormalizedPeriod(
                    number=week_num,
                    season_type="regular",
                    start_at=timezone.make_aware(datetime.combine(cursor, time.min), tz),
                    end_at=timezone.make_aware(datetime.combine(week_end, time.max), tz),
                    period_type="week",
                    name=f"Week {week_num}",
                    description="week",
                )
            )
            cursor += timedelta(days=7)
            week_num += 1

        # 2. NCAA Tournament round periods (try deriving exact timestamps from CBBD postseason games)
        ncaa_games: List[Dict[str, Any]] = []
        if self.is_configured():
            ncaa_games = self.client.fetch_games(
                season=season_year,
                season_type="postseason",
                tournament="NCAA",
            ) or []

        round_bounds: Dict[int, Tuple[str, datetime, datetime]] = {}
        for item in ncaa_games:
            kickoff = _parse_iso_datetime(item.get("startDate"))
            if not kickoff:
                continue
            r_num, r_name, _ = parse_tournament_metadata(
                item.get("tournament") or "",
                item.get("gameNotes") or "",
            )
            if r_num is None:
                continue
            local_date = timezone.localtime(kickoff, tz).date()
            start_dt = timezone.make_aware(datetime.combine(local_date, time.min), tz)
            end_dt = timezone.make_aware(datetime.combine(local_date, time.max), tz)
            if r_num not in round_bounds:
                round_bounds[r_num] = (r_name, start_dt, end_dt)
            else:
                prev_name, prev_start, prev_end = round_bounds[r_num]
                round_bounds[r_num] = (prev_name, min(prev_start, start_dt), max(prev_end, end_dt))

        if round_bounds:
            for r_num in sorted(round_bounds):
                r_name, start_dt, end_dt = round_bounds[r_num]
                periods.append(
                    NormalizedPeriod(
                        number=r_num,
                        season_type="postseason",
                        start_at=start_dt,
                        end_at=end_dt,
                        period_type="round",
                        name=r_name,
                        description="round",
                    )
                )
        else:
            # Standard March Madness round skeleton (dates refresh when postseason games sync)
            selection_sunday = date(season_year, 3, 15)
            # Align to nearest Sunday on/after March 12
            while selection_sunday.weekday() != 6:
                selection_sunday += timedelta(days=1)
            default_rounds = [
                (1, "First Four", 2, 3),
                (2, "Round of 64", 4, 5),
                (3, "Round of 32", 6, 7),
                (4, "Sweet 16", 11, 12),
                (5, "Elite 8", 13, 14),
                (6, "Final Four", 20, 20),
                (7, "Championship", 22, 22),
            ]
            for r_num, r_name, start_off, end_off in default_rounds:
                s_day = selection_sunday + timedelta(days=start_off)
                e_day = selection_sunday + timedelta(days=end_off)
                periods.append(
                    NormalizedPeriod(
                        number=r_num,
                        season_type="postseason",
                        start_at=timezone.make_aware(datetime.combine(s_day, time.min), tz),
                        end_at=timezone.make_aware(datetime.combine(e_day, time.max), tz),
                        period_type="round",
                        name=r_name,
                        description="round",
                    )
                )

        return periods

    def fetch_teams(self, season_year: int) -> List[NormalizedTeam]:
        teams_data = self.client.fetch_teams(season=season_year)
        if not teams_data:
            return []

        teams: List[NormalizedTeam] = []
        for item in teams_data:
            school = (item.get("school") or "").strip()
            if not school:
                continue

            team_id = item.get("id")
            source_id = item.get("sourceId")
            logos = item.get("logos") or []
            venue_name = item.get("currentVenue")
            location = None
            if venue_name:
                location = {
                    "name": venue_name,
                    "city": item.get("currentCity") or None,
                    "state": item.get("currentState") or None,
                }

            teams.append(
                NormalizedTeam(
                    name=school,
                    external_id=str(team_id) if team_id is not None else None,
                    cfbd_id=None,
                    espn_id=str(source_id) if source_id is not None else None,
                    nickname=item.get("mascot") or "",
                    abbreviation=item.get("abbreviation") or "",
                    conference=item.get("conference") or "",
                    division="",
                    classification="d1",
                    logo_url=logos[0] if logos else "",
                    primary_color=_normalize_color(item.get("primaryColor")),
                    alt_color=_normalize_color(item.get("secondaryColor")),
                    twitter="",
                    location=location,
                )
            )
        return teams

    def _normalize_game(self, item: Dict[str, Any], default_season_type: str) -> Optional[NormalizedGame]:
        kickoff = _parse_iso_datetime(item.get("startDate"))
        if not kickoff:
            return None
        home_team = item.get("homeTeam")
        away_team = item.get("awayTeam")
        if not home_team or not away_team:
            return None

        provider_id = item.get("id")
        source_id = item.get("sourceId")  # ESPN event ID
        tournament = (item.get("tournament") or "").strip()
        game_notes = (item.get("gameNotes") or "").strip()
        round_num, round_name, region = parse_tournament_metadata(tournament, game_notes)

        status = (item.get("status") or "").lower()
        is_final = status == "final"

        sport_data: Dict[str, Any] = {}
        if item.get("homePeriodPoints"):
            sport_data["home_period_points"] = item["homePeriodPoints"]
        if item.get("awayPeriodPoints"):
            sport_data["away_period_points"] = item["awayPeriodPoints"]
        if item.get("gameType"):
            sport_data["game_type"] = item["gameType"]

        return NormalizedGame(
            home_team_name=home_team,
            away_team_name=away_team,
            kickoff=kickoff,
            external_id=str(source_id) if source_id else (str(provider_id) if provider_id is not None else None),
            provider_id=str(provider_id) if provider_id is not None else None,
            season_type=item.get("seasonType") or default_season_type,
            period_number=round_num if (item.get("seasonType") == "postseason" and round_num) else None,
            neutral_site=bool(item.get("neutralSite", False)),
            conference_game=bool(item.get("conferenceGame", False)),
            attendance=item.get("attendance"),
            venue_name=item.get("venue") or "",
            venue_id=item.get("venueId"),
            home_score=item.get("homePoints"),
            away_score=item.get("awayPoints"),
            is_final=is_final,
            home_seed=item.get("homeSeed"),
            away_seed=item.get("awaySeed"),
            tournament=tournament,
            tournament_round=round_name,
            tournament_region=region,
            game_notes=game_notes,
            home_classification="d1",
            away_classification="d1",
            home_conference=item.get("homeConference") or "",
            away_conference=item.get("awayConference") or "",
            home_team_external_id=str(item["homeTeamId"]) if item.get("homeTeamId") is not None else None,
            away_team_external_id=str(item["awayTeamId"]) if item.get("awayTeamId") is not None else None,
            sport_data=sport_data,
        )

    def fetch_games(
        self,
        season_year: int,
        season_type: str = "regular",
        tournament: Optional[str] = None,
    ) -> List[NormalizedGame]:
        raw_games: List[Dict[str, Any]] = []

        if tournament or season_type == "postseason":
            chunk = self.client.fetch_games(
                season=season_year,
                season_type=season_type,
                tournament=tournament,
            )
            if chunk:
                raw_games.extend(chunk)
        else:
            # Chunk regular season by month so we stay below CBBD's 3,000-row limit
            for start_dt, end_dt in _cbb_regular_season_date_slices(season_year):
                chunk = self.client.fetch_games(
                    season=season_year,
                    season_type=season_type,
                    start_date_range=start_dt,
                    end_date_range=end_dt,
                )
                if chunk:
                    raw_games.extend(chunk)

        seen_ids = set()
        normalized: List[NormalizedGame] = []
        for item in raw_games:
            gid = item.get("id")
            if gid is not None:
                if gid in seen_ids:
                    continue
                seen_ids.add(gid)
            game = self._normalize_game(item, default_season_type=season_type)
            if game:
                normalized.append(game)
        return normalized

    def fetch_lines(
        self,
        season_year: int,
        period=None,
        season_type: str = "regular",
    ) -> List[NormalizedLine]:
        start_dt = period.start_at if period is not None else None
        end_dt = period.end_at if period is not None else None
        lines_data = self.client.fetch_lines(
            season=season_year,
            start_date_range=start_dt,
            end_date_range=end_dt,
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
                game_id = game_data.get("gameId")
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
        week_num = period.number if (period is not None and period.period_type == "week") else None
        rankings_data = self.client.fetch_rankings(
            season=season_year,
            season_type=season_type,
            week=week_num,
        )
        if not rankings_data:
            return []

        normalized: List[NormalizedRanking] = []
        for item in rankings_data:
            team_name = item.get("team")
            rank = item.get("ranking")
            poll_type = item.get("pollType") or "AP"
            if not team_name or rank is None:
                continue
            poll_label = "AP Top 25" if poll_type.lower() == "ap" else poll_type
            team_id = item.get("teamId")
            normalized.append(
                NormalizedRanking(
                    period_number=item.get("week"),
                    season_type=item.get("seasonType") or season_type,
                    poll=poll_label,
                    team_name=team_name,
                    rank=int(rank),
                    team_external_id=str(int(team_id)) if team_id is not None else None,
                    first_place_votes=int(item.get("firstPlaceVotes") or 0),
                    points=int(item.get("points") or 0),
                )
            )
        return normalized

    def fetch_team_stats(
        self,
        season_year: int,
        period=None,
    ) -> List[NormalizedTeamStat]:
        stats_data = self.client.fetch_team_season_stats(season=season_year)
        if not stats_data:
            return []

        normalized: List[NormalizedTeamStat] = []
        for entry in stats_data:
            team_name = entry.get("team")
            if not team_name:
                continue
            team_id = entry.get("teamId")
            team_ext = str(team_id) if team_id is not None else None

            # Flatten top-level numeric stats and nested teamStats metrics
            top_level_fields = ("games", "wins", "losses", "pace")
            for key in top_level_fields:
                val = entry.get(key)
                if isinstance(val, (int, float)):
                    normalized.append(
                        NormalizedTeamStat(
                            team_name=team_name,
                            stat_name=key,
                            value=float(val),
                            team_external_id=team_ext,
                        )
                    )

            team_stats = entry.get("teamStats")
            if isinstance(team_stats, dict):
                self._flatten_dict(team_name, team_ext, team_stats, "", normalized)

        return normalized

    def _flatten_dict(
        self,
        team_name: str,
        team_ext: Optional[str],
        data: Dict[str, Any],
        prefix: str,
        out: List[NormalizedTeamStat],
    ) -> None:
        for key, value in data.items():
            full_key = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                self._flatten_dict(team_name, team_ext, value, full_key, out)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                out.append(
                    NormalizedTeamStat(
                        team_name=team_name,
                        stat_name=full_key[:128],
                        value=float(value),
                        team_external_id=team_ext,
                    )
                )
