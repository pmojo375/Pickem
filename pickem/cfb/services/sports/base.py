"""
Abstract sport data provider interface and normalized data transfer objects.

Adding a new sport only requires implementing BaseSportProvider and registering
it in cfb.services.sports.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional


@dataclass
class NormalizedPeriod:
    number: int
    season_type: str
    start_at: datetime
    end_at: datetime
    period_type: str = "week"
    name: str = ""
    description: str = ""


@dataclass
class NormalizedTeam:
    name: str
    external_id: Optional[str] = None
    cfbd_id: Optional[int] = None
    espn_id: Optional[str] = None
    nickname: str = ""
    abbreviation: str = ""
    conference: str = ""
    division: str = ""
    classification: str = ""
    logo_url: str = ""
    primary_color: str = ""
    alt_color: str = ""
    twitter: str = ""
    location: Optional[Dict[str, Any]] = None


@dataclass
class NormalizedGame:
    home_team_name: str
    away_team_name: str
    kickoff: datetime
    external_id: Optional[str] = None  # ESPN event ID for live polling
    provider_id: Optional[str] = None  # Provider's native game ID
    season_type: str = "regular"
    period_number: Optional[int] = None
    neutral_site: bool = False
    conference_game: bool = False
    attendance: Optional[int] = None
    venue_name: str = ""
    venue_id: Optional[int] = None
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    is_final: bool = False
    home_seed: Optional[int] = None
    away_seed: Optional[int] = None
    tournament: str = ""
    tournament_round: str = ""
    tournament_region: str = ""
    bracket_slot: str = ""
    game_notes: str = ""
    home_classification: str = ""
    away_classification: str = ""
    home_conference: str = ""
    away_conference: str = ""
    home_team_external_id: Optional[str] = None
    away_team_external_id: Optional[str] = None
    sport_data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class NormalizedLine:
    home_team_name: str
    away_team_name: str
    home_spread: Decimal
    away_spread: Decimal
    home_spread_open: Decimal
    away_spread_open: Decimal
    provider: str = "Unknown"
    provider_game_id: Optional[str] = None
    over_under: Optional[Decimal] = None
    over_under_open: Optional[Decimal] = None


@dataclass
class NormalizedRanking:
    period_number: Optional[int]
    season_type: str
    poll: str
    team_name: str
    rank: int
    team_external_id: Optional[str] = None
    first_place_votes: int = 0
    points: int = 0


@dataclass
class NormalizedTeamStat:
    team_name: str
    stat_name: str
    value: float
    team_external_id: Optional[str] = None


class BaseSportProvider(ABC):
    """Contract implemented by each sport's external data provider."""

    sport_slug: str = ""
    provider_key: str = ""

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if the provider has credentials/configuration to fetch data."""

    @abstractmethod
    def fetch_periods(self, season_year: int) -> List[NormalizedPeriod]:
        """Fetch or derive scheduling periods (weeks, tournament rounds, etc.) for a season."""

    @abstractmethod
    def fetch_teams(self, season_year: int) -> List[NormalizedTeam]:
        """Fetch all relevant teams for a season."""

    @abstractmethod
    def fetch_games(
        self,
        season_year: int,
        season_type: str = "regular",
        tournament: Optional[str] = None,
    ) -> List[NormalizedGame]:
        """Fetch games for a season and season_type."""

    @abstractmethod
    def fetch_lines(
        self,
        season_year: int,
        period=None,
        season_type: str = "regular",
    ) -> List[NormalizedLine]:
        """Fetch betting spreads/lines for a period (or season)."""

    @abstractmethod
    def fetch_rankings(
        self,
        season_year: int,
        period=None,
        season_type: str = "regular",
    ) -> List[NormalizedRanking]:
        """Fetch poll rankings for a period (or entire season when period is None)."""

    @abstractmethod
    def fetch_team_stats(
        self,
        season_year: int,
        period=None,
    ) -> List[NormalizedTeamStat]:
        """Fetch cumulative team season statistics."""

    def should_include_game(self, game: NormalizedGame) -> bool:
        """Hook to filter out irrelevant games (e.g. non-FBS matchups in CFB)."""
        return True

    def should_create_missing_team(self, classification: str) -> bool:
        """Hook deciding whether an unseen team encountered in games should be auto-created."""
        return True
