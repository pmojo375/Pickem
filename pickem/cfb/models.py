import secrets
from datetime import date, datetime, time, timedelta

from django.db import models
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core import signing
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone


LEAGUE_INVITE_SALT = "cfb.league.invite"
LEAGUE_OPT_IN_SALT = "cfb.league.opt-in"
JOIN_PASSWORD_MIN_LENGTH = 4
PERSONAL_INVITE_EXPIRY_DAYS = 30
PERSONAL_INVITE_TOKEN_BYTES = 32


DEFAULT_SPORTS = {
    "cfb": {
        "name": "College Football",
        "short_name": "CFB",
        "icon": "fa-football",
        "data_provider": "cfbd",
        "espn_sport_path": "football/college-football",
        "espn_groups": "",
        "period_unit": "week",
        "game_period_unit": "quarter",
        "regular_periods": 4,
    },
    "cbb": {
        "name": "Men's College Basketball",
        "short_name": "CBB",
        "icon": "fa-basketball",
        "data_provider": "cbbd",
        "espn_sport_path": "basketball/mens-college-basketball",
        "espn_groups": "50",
        "period_unit": "week",
        "game_period_unit": "half",
        "regular_periods": 2,
    },
}


def _date_to_period_start(value: date) -> datetime:
    dt = datetime.combine(value, time.min)
    return timezone.make_aware(dt, timezone.get_current_timezone())


def _date_to_period_end(value: date) -> datetime:
    dt = datetime.combine(value, time.max)
    return timezone.make_aware(dt, timezone.get_current_timezone())


class Sport(models.Model):
    """Supported sport definition (e.g. College Football, Men's College Basketball)."""

    GAME_PERIOD_QUARTER = "quarter"
    GAME_PERIOD_HALF = "half"
    GAME_PERIOD_PERIOD = "period"
    GAME_PERIOD_INNING = "inning"
    GAME_PERIOD_CHOICES = [
        (GAME_PERIOD_QUARTER, "Quarter"),
        (GAME_PERIOD_HALF, "Half"),
        (GAME_PERIOD_PERIOD, "Period"),
        (GAME_PERIOD_INNING, "Inning"),
    ]

    slug = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=64)
    short_name = models.CharField(max_length=16)
    icon = models.CharField(max_length=64, default="fa-trophy")
    data_provider = models.CharField(
        max_length=32,
        default="cfbd",
        help_text="Data provider key (e.g. 'cfbd', 'cbbd').",
    )
    espn_sport_path = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="ESPN API sport/league path (e.g. 'football/college-football').",
    )
    espn_groups = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Optional ESPN scoreboard groups parameter (e.g. '50' for D1 CBB).",
    )
    period_unit = models.CharField(
        max_length=32,
        default="week",
        help_text="Default schedule period unit (e.g. 'week', 'round', 'day').",
    )
    game_period_unit = models.CharField(
        max_length=16,
        choices=GAME_PERIOD_CHOICES,
        default=GAME_PERIOD_QUARTER,
    )
    regular_periods = models.PositiveSmallIntegerField(
        default=4,
        help_text="Number of regulation periods in a game (4 for football, 2 for college basketball).",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def is_football(self) -> bool:
        return self.slug in ("cfb", "nfl") or self.espn_sport_path.startswith("football/")

    def format_game_period(self, period_number: int | None, status_name: str = "") -> str:
        if (status_name or "").upper() == "STATUS_HALFTIME":
            return "Halftime"
        if period_number is None or period_number <= 0:
            return ""
        if period_number <= self.regular_periods:
            if self.game_period_unit == self.GAME_PERIOD_QUARTER:
                return f"Q{period_number}"
            if self.game_period_unit == self.GAME_PERIOD_HALF:
                return f"{period_number}H"
            if self.game_period_unit == self.GAME_PERIOD_INNING:
                return f"Inn {period_number}"
            return f"P{period_number}"
        ot_num = period_number - self.regular_periods
        return "OT" if ot_num == 1 else f"{ot_num}OT"

    @classmethod
    def get_default(cls, slug: str = "cfb") -> "Sport":
        defaults = DEFAULT_SPORTS.get(
            slug,
            {
                "name": slug.upper(),
                "short_name": slug.upper(),
                "icon": "fa-trophy",
                "data_provider": slug,
                "espn_sport_path": "",
                "espn_groups": "",
                "period_unit": "week",
                "game_period_unit": cls.GAME_PERIOD_QUARTER,
                "regular_periods": 4,
            },
        )
        sport, _ = cls.objects.get_or_create(slug=slug, defaults=defaults)
        return sport


class League(models.Model):
    """A group of people who can play together across one or more sport pools."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="created_leagues")
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    join_password = models.CharField(
        max_length=128,
        help_text="Hashed password required to join this league.",
    )
    invite_version = models.PositiveIntegerField(default=1)
    season_opt_in_required = models.BooleanField(
        default=False,
        help_text="Set when a new season starts. Owner must open the league for the year before members can opt in.",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name

    def clean(self):
        # Ensure unique league name (case-insensitive)
        if League.objects.filter(name__iexact=self.name).exclude(pk=self.pk).exists():
            raise ValidationError({"name": "A league with this name already exists."})

    def set_join_password(self, raw_password: str) -> None:
        self.join_password = make_password(raw_password)

    def check_join_password(self, raw_password: str) -> bool:
        if not raw_password or not self.join_password:
            return False
        return check_password(raw_password, self.join_password)

    def get_invite_token(self) -> str:
        return signing.dumps(
            {"l": self.pk, "v": self.invite_version},
            salt=LEAGUE_INVITE_SALT,
        )

    def get_invite_path(self) -> str:
        return reverse("league_invite", kwargs={"token": self.get_invite_token()})

    def rotate_invite(self) -> None:
        self.invite_version += 1

    def get_default_pool(
        self,
        sport: Sport | str | None = None,
        pool_type: str | None = None,
        *,
        create: bool = True,
    ) -> "Pool | None":
        """Return the matching pool for this league, creating a default Pick'em pool if requested."""
        qs = self.pools.select_related("sport")
        if sport is not None:
            if isinstance(sport, str):
                qs = qs.filter(sport__slug=sport)
            else:
                qs = qs.filter(sport=sport)
        if pool_type is not None:
            qs = qs.filter(pool_type=pool_type)

        pool = qs.filter(is_active=True).first() or qs.first()
        if pool or not create:
            return pool

        if isinstance(sport, Sport):
            sport_obj = sport
        elif isinstance(sport, str):
            sport_obj = Sport.get_default(sport)
        else:
            sport_obj = Sport.get_default("cfb")

        resolved_type = pool_type or Pool.POOL_TYPE_PICKEM
        return Pool.objects.create(
            league=self,
            sport=sport_obj,
            pool_type=resolved_type,
        )

    def save(self, *args, **kwargs):
        if not self.join_password:
            from django.utils.crypto import get_random_string
            self.set_join_password(get_random_string(20))
        super().save(*args, **kwargs)

    @classmethod
    def from_invite_token(cls, token: str):
        try:
            data = signing.loads(token, salt=LEAGUE_INVITE_SALT)
        except signing.BadSignature:
            return None
        league_id = data.get("l")
        version = data.get("v")
        if not isinstance(league_id, int) or not isinstance(version, int):
            return None
        return cls.objects.filter(
            pk=league_id,
            invite_version=version,
            is_active=True,
        ).first()


class Pool(models.Model):
    """A specific game/contest (e.g. CFB Pick'em, March Madness Bracket, Survivor) owned by a League."""

    POOL_TYPE_PICKEM = "pickem"
    POOL_TYPE_BRACKET = "bracket"
    POOL_TYPE_SURVIVOR = "survivor"
    POOL_TYPE_CHOICES = [
        (POOL_TYPE_PICKEM, "Pick'em"),
        (POOL_TYPE_BRACKET, "Bracket Challenge"),
        (POOL_TYPE_SURVIVOR, "Survivor"),
    ]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="pools")
    sport = models.ForeignKey(Sport, on_delete=models.PROTECT, related_name="pools")
    pool_type = models.CharField(
        max_length=24,
        choices=POOL_TYPE_CHOICES,
        default=POOL_TYPE_PICKEM,
    )
    name = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Display name for this pool (e.g. 'CFB Pick\\'em', 'March Madness Bracket').",
    )
    is_active = models.BooleanField(default=True)
    season_opt_in_required = models.BooleanField(
        default=False,
        help_text="Set when a new season starts for this pool's sport.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["league", "is_active"]),
            models.Index(fields=["sport", "pool_type"]),
        ]

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        return f"{self.sport.short_name} {self.get_pool_type_display()}"

    def __str__(self) -> str:
        return f"{self.league.name} — {self.display_name}"

    def save(self, *args, **kwargs):
        if self.sport_id is None:
            self.sport = Sport.get_default("cfb")
        if not self.name:
            self.name = f"{self.sport.short_name} {self.get_pool_type_display()}"
        super().save(*args, **kwargs)


class LeagueInvite(models.Model):
    """Recipient-specific league invitation sent by email."""

    league = models.ForeignKey(
        League,
        on_delete=models.CASCADE,
        related_name="personal_invites",
    )
    email = models.EmailField()
    token = models.CharField(max_length=64, unique=True, db_index=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_league_invites",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["league", "email"]),
        ]
        verbose_name = "League Invite"
        verbose_name_plural = "League Invites"

    def __str__(self) -> str:
        return f"Invite {self.email} to {self.league.name}"

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_accepted(self) -> bool:
        return self.accepted_at is not None

    @property
    def is_pending(self) -> bool:
        return not self.is_revoked and not self.is_expired and not self.is_accepted

    def get_path(self) -> str:
        return reverse("personal_invite", kwargs={"token": self.token})

    def revoke(self) -> None:
        if not self.revoked_at:
            self.revoked_at = timezone.now()
            self.save(update_fields=["revoked_at"])

    @classmethod
    def generate_token(cls) -> str:
        return secrets.token_urlsafe(PERSONAL_INVITE_TOKEN_BYTES)

    @classmethod
    def create_for_email(cls, league, email: str, invited_by=None, expires_in_days=None):
        """Create a new personal invite, revoking any pending invite for the same email."""
        normalized = email.strip().lower()
        expires_in_days = expires_in_days or PERSONAL_INVITE_EXPIRY_DAYS
        now = timezone.now()

        cls.objects.filter(
            league=league,
            email__iexact=normalized,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
        ).update(revoked_at=now)

        return cls.objects.create(
            league=league,
            email=normalized,
            token=cls.generate_token(),
            invited_by=invited_by,
            expires_at=now + timedelta(days=expires_in_days),
        )


def _sync_pool_and_league(instance, *, sport=None) -> None:
    """Keep pool and league FKs in sync on pool-scoped models."""
    if instance.pool_id is not None:
        if instance.league_id is None or instance.league_id != instance.pool.league_id:
            instance.league_id = instance.pool.league_id
    elif instance.league_id is not None:
        pool = instance.league.get_default_pool(sport=sport, create=True)
        instance.pool = pool


class LeagueRules(models.Model):
    """
    Season-specific rules for a league pool.
    Each pool can have different rules for different seasons.
    """
    WEEKDAY_CHOICES = [
        (0, "Monday"),
        (1, "Tuesday"),
        (2, "Wednesday"),
        (3, "Thursday"),
        (4, "Friday"),
        (5, "Saturday"),
        (6, "Sunday"),
    ]

    TIEBREAKER_CHOICES = [
        (0, "None"),
        (1, "Correct Key Picks (if enabled)"),
        (2, "Total Points"),
        (3, "Correct Picks"),
    ]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="rules")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="rules")
    season = models.ForeignKey('Season', on_delete=models.CASCADE, related_name="league_rules")

    # Scoring Rules
    points_per_correct_pick = models.IntegerField(default=1, help_text="Points awarded for each correct pick")
    key_pick_extra_points = models.IntegerField(default=1, help_text="Extra points for correct key picks")
    drop_weeks = models.IntegerField(default=0, help_text="Number of periods/weeks to drop from the season")

    # Game Mode
    against_the_spread_enabled = models.BooleanField(
        default=True,
        help_text="Allow users to pick against the spread"
    )

    force_hooks = models.BooleanField(
        default=False,
        help_text="Force users to pick with hooks"
    )

    tiebreaker = models.IntegerField(
        choices=TIEBREAKER_CHOICES,
        default=0,
        help_text="Tiebreaker rule"
    )

    # Game Selection Rules
    spread_lock_weekday = models.IntegerField(
        choices=WEEKDAY_CHOICES,
        default=2,  # Wednesday
        help_text="Day of the week when spreads lock in place if against the spread is enabled"
    )
    pickable_games_per_week = models.IntegerField(
        default=10,
        help_text="Maximum number of games available for picking each period"
    )
    picks_per_week = models.IntegerField(
        default=0,
        help_text="Number of picks required per period (0 = must pick all available games)"
    )

    # Key Pick Rules
    key_picks_enabled = models.BooleanField(
        default=True,
        help_text="Allow users to designate key picks for bonus points"
    )
    number_of_key_picks = models.IntegerField(
        default=1,
        help_text="Number of key picks allowed per period"
    )

    # Notifications
    pick_reminder_emails_enabled = models.BooleanField(
        default=False,
        help_text="Email members who have not finished their picks before the period's first start time",
    )

    # Payout Structure
    entry_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text="Entry fee for the pool"
    )
    weekly_payout_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text="Percentage of total pool allocated to period winners"
    )
    season_payout_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text="Percentage of total pool allocated to season winners"
    )
    weekly_payout_structure = models.JSONField(
        default=dict,
        blank=True,
        help_text="JSON structure defining percentage payout for each period position (e.g., {'1': 50, '2': 30, '3': 20})"
    )
    season_payout_structure = models.JSONField(
        default=dict,
        blank=True,
        help_text="JSON structure defining percentage payout for each season position (e.g., {'1': 60, '2': 30, '3': 10})"
    )
    season_payout_last_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text=(
            "Optional: Percentage of season payout for most incorrect picks "
            "(drop periods applied; missed games do not count as incorrect)"
        ),
    )
    season_end_period = models.ForeignKey(
        'Period',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        help_text="When this period's slate is final (or its end time has passed), the pool season is final and prize money can show on standings",
    )

    # Extensible pool-type-specific settings (e.g. bracket round point values, survivor strikes)
    pool_config = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional pool-type-specific settings (e.g. bracket scoring or survivor rules).",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "season")
        ordering = ["-season__year"]
        verbose_name_plural = "League Rules"
        verbose_name = "League Rule"

    def __init__(self, *args, **kwargs):
        if "season_end_week" in kwargs and "season_end_period" not in kwargs:
            kwargs["season_end_period"] = kwargs.pop("season_end_week")
        if "season_end_week_id" in kwargs and "season_end_period_id" not in kwargs:
            kwargs["season_end_period_id"] = kwargs.pop("season_end_week_id")
        super().__init__(*args, **kwargs)

    @property
    def season_end_week(self):
        return self.season_end_period

    @season_end_week.setter
    def season_end_week(self, value):
        self.season_end_period = value

    @property
    def season_end_week_id(self):
        return self.season_end_period_id

    @season_end_week_id.setter
    def season_end_week_id(self, value):
        self.season_end_period_id = value

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.pool} - {self.season.year} Rules"


class LeagueMembership(models.Model):
    ROLE_CHOICES = [
        ("owner", "Owner"),
        ("admin", "Admin"),
        ("member", "Member"),
    ]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="league_memberships")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="member")
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive members cannot make picks and are excluded from standings.",
    )
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("league", "user")
        ordering = ["-joined_at"]

        verbose_name = "League Membership"
        verbose_name_plural = "League Memberships"

    def __str__(self) -> str:
        status = "active" if self.is_active else "inactive"
        return f"{self.user.username} in {self.league.name} ({self.role}, {status})"

    def get_opt_in_token(self, season_year: int) -> str:
        return signing.dumps(
            {"l": self.league_id, "u": self.user_id, "y": season_year},
            salt=LEAGUE_OPT_IN_SALT,
        )

    @classmethod
    def from_opt_in_token(cls, token: str, season_year: int):
        try:
            data = signing.loads(token, salt=LEAGUE_OPT_IN_SALT)
        except signing.BadSignature:
            return None
        league_id = data.get("l")
        user_id = data.get("u")
        year = data.get("y")
        if not isinstance(league_id, int) or not isinstance(user_id, int) or year != season_year:
            return None
        return cls.objects.filter(league_id=league_id, user_id=user_id).select_related(
            "league", "user"
        ).first()


class Season(models.Model):
    sport = models.ForeignKey(Sport, on_delete=models.PROTECT, related_name="seasons")
    year = models.PositiveIntegerField()
    name = models.CharField(max_length=64, blank=True)
    is_active = models.BooleanField(default=False)

    # One-time data pull flags for provider API
    teams_pulled = models.BooleanField(default=False, help_text="Teams data pulled from provider for this season")
    games_pulled = models.BooleanField(default=False, help_text="Games data pulled from provider for this season")

    class Meta:
        ordering = ["-year", "sport"]
        unique_together = ("sport", "year")
        indexes = [
            models.Index(fields=["sport", "is_active"]),
        ]

    def save(self, *args, **kwargs):
        if self.sport_id is None:
            self.sport = Sport.get_default("cfb")
        super().save(*args, **kwargs)

    @classmethod
    def get_active(cls, sport: Sport | str | None = None) -> "Season | None":
        qs = cls.objects.select_related("sport").filter(is_active=True)
        if sport is not None:
            if isinstance(sport, str):
                return qs.filter(sport__slug=sport).first()
            return qs.filter(sport=sport).first()
        # Backwards-compatible default when no sport is specified: prefer CFB if active
        return qs.filter(sport__slug="cfb").first() or qs.first()

    def __str__(self) -> str:
        return self.name or str(self.year)


class Location(models.Model):
    """Geographic location data for venues and teams"""
    name = models.CharField(max_length=128, blank=True, null=True, help_text="Venue or location name")
    city = models.CharField(max_length=64, blank=True, null=True)
    state = models.CharField(max_length=64, blank=True, null=True)
    zip = models.CharField(max_length=16, blank=True, null=True)
    country_code = models.CharField(max_length=8, blank=True, null=True)
    timezone = models.CharField(max_length=64, blank=True, null=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    elevation = models.FloatField(null=True, blank=True, help_text="Elevation in feet")
    capacity = models.IntegerField(null=True, blank=True, help_text="Venue capacity")
    year_constructed = models.IntegerField(null=True, blank=True)
    grass = models.BooleanField(null=True, blank=True, help_text="True if grass, False if turf")
    dome = models.BooleanField(null=True, blank=True, help_text="True if dome/indoor")

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name or f"{self.city}, {self.state}"


class Team(models.Model):
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="teams")
    # Store school/team name in `name` (e.g., "Michigan State", "Duke")
    name = models.CharField(max_length=128)
    nickname = models.CharField(max_length=128, blank=True)  # mascot, e.g., "Spartans"
    abbreviation = models.CharField(max_length=16, blank=True)
    conference = models.CharField(max_length=64, blank=True, null=True)
    division = models.CharField(max_length=64, blank=True, null=True)  # Conference division (can be null)
    classification = models.CharField(max_length=16, blank=True)  # fbs, fcs, d1, etc.
    logo_url = models.URLField(blank=True, null=True)

    # API IDs
    external_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text="Provider-specific team ID (CFBD, CBBD, etc.).",
    )
    cfbd_id = models.IntegerField(null=True, blank=True, db_index=True)
    espn_id = models.CharField(max_length=32, null=True, blank=True, db_index=True)

    # Colors
    primary_color = models.CharField(max_length=7, blank=True, null=True)
    alt_color = models.CharField(max_length=7, blank=True, null=True)

    # Social & Web
    twitter = models.CharField(max_length=32, blank=True, null=True)

    # Location & Venue - use Location model
    location = models.ForeignKey(Location, on_delete=models.SET_NULL, null=True, blank=True, related_name="teams")

    # Record tracking
    record_wins = models.PositiveIntegerField(default=0)
    record_losses = models.PositiveIntegerField(default=0)
    ats_wins = models.PositiveIntegerField(default=0)
    ats_losses = models.PositiveIntegerField(default=0)
    ats_pushes = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("season", "name")
        ordering = ["name"]

    @property
    def sport(self) -> Sport:
        return self.season.sport

    def save(self, *args, **kwargs):
        if self.cfbd_id is not None and not self.external_id:
            self.external_id = str(self.cfbd_id)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} ({self.season.year})"


class Period(models.Model):
    """Generic scheduling period within a season (e.g. a football week, March Madness round, or survivor day)."""

    PERIOD_TYPE_WEEK = "week"
    PERIOD_TYPE_ROUND = "round"
    PERIOD_TYPE_DAY = "day"
    PERIOD_TYPE_STAGE = "stage"
    PERIOD_TYPE_CHOICES = [
        (PERIOD_TYPE_WEEK, "Week"),
        (PERIOD_TYPE_ROUND, "Round"),
        (PERIOD_TYPE_DAY, "Day"),
        (PERIOD_TYPE_STAGE, "Stage"),
    ]

    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="periods")
    number = models.PositiveIntegerField(help_text="Numeric index of the period (e.g. week or round number)")
    season_type = models.CharField(max_length=32, default="regular", help_text="regular, postseason, tournament, etc.")
    period_type = models.CharField(
        max_length=32,
        choices=PERIOD_TYPE_CHOICES,
        default=PERIOD_TYPE_WEEK,
        help_text="Kind of period: week, round, day, or stage",
    )
    name = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Optional display name (e.g. 'Week 8', 'Round of 64', 'Sweet 16')",
    )
    description = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Describes whether this period is a 'week', 'round', or specific stage",
    )
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()

    class Meta:
        ordering = ["season", "start_at", "number"]
        unique_together = ("season", "number", "season_type")
        indexes = [
            models.Index(fields=["season", "number", "season_type"]),
            models.Index(fields=["season", "start_at", "end_at"]),
        ]

    def __init__(self, *args, **kwargs):
        # Accept legacy start_date / end_date kwargs cleanly during transition
        legacy_start = kwargs.pop("start_date", None)
        legacy_end = kwargs.pop("end_date", None)
        if legacy_start is not None and "start_at" not in kwargs:
            kwargs["start_at"] = (
                legacy_start if isinstance(legacy_start, datetime) else _date_to_period_start(legacy_start)
            )
        if legacy_end is not None and "end_at" not in kwargs:
            kwargs["end_at"] = (
                legacy_end if isinstance(legacy_end, datetime) else _date_to_period_end(legacy_end)
            )
        super().__init__(*args, **kwargs)

    @property
    def start_date(self) -> date | None:
        if not self.start_at:
            return None
        return timezone.localtime(self.start_at).date()

    @start_date.setter
    def start_date(self, value: date) -> None:
        self.start_at = value if isinstance(value, datetime) else _date_to_period_start(value)

    @property
    def end_date(self) -> date | None:
        if not self.end_at:
            return None
        return timezone.localtime(self.end_at).date()

    @end_date.setter
    def end_date(self, value: date) -> None:
        self.end_at = value if isinstance(value, datetime) else _date_to_period_end(value)

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        return f"{self.get_period_type_display()} {self.number}"

    def save(self, *args, **kwargs):
        if not self.description:
            self.description = self.period_type
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.display_name} - {self.season.year}"


# Backwards-compatible Python alias
Week = Period


class Game(models.Model):
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="games")
    external_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text="ESPN event ID used for live score polling.",
    )
    provider_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text="Data provider game ID (e.g. CBBD or CFBD game ID).",
    )
    period = models.ForeignKey(Period, on_delete=models.CASCADE, related_name="games", null=True, blank=True)
    season_type = models.CharField(max_length=32, blank=True, default="regular", help_text="regular, postseason, etc.")
    home_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="home_games")
    away_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="away_games")
    kickoff = models.DateTimeField()

    # Game metadata
    neutral_site = models.BooleanField(default=False)
    conference_game = models.BooleanField(default=False)
    attendance = models.IntegerField(null=True, blank=True)
    venue_name = models.CharField(max_length=128, blank=True)
    venue_id = models.IntegerField(null=True, blank=True)

    # Tournament / bracket metadata (for March Madness, CFP, etc.)
    home_seed = models.PositiveSmallIntegerField(null=True, blank=True)
    away_seed = models.PositiveSmallIntegerField(null=True, blank=True)
    tournament = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Tournament name/code (e.g. 'NCAA', 'NIT', 'CFP').",
    )
    tournament_round = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Round label (e.g. 'First Four', 'Round of 64', 'Sweet 16', 'Final Four').",
    )
    tournament_region = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Bracket region (e.g. 'East', 'West', 'South', 'Midwest').",
    )
    bracket_slot = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Optional slot key for bracket tree linkage.",
    )
    game_notes = models.CharField(max_length=255, blank=True, default="")

    # Odds snapshots
    opening_home_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    opening_away_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    opening_over_under = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    current_home_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    current_away_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    current_over_under = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)

    # Live status fields
    home_score = models.PositiveIntegerField(null=True, blank=True)
    away_score = models.PositiveIntegerField(null=True, blank=True)
    quarter = models.PositiveIntegerField(null=True, blank=True, help_text="Current in-game period number (quarter/half/OT)")
    period_label = models.CharField(
        max_length=24,
        blank=True,
        default="",
        help_text="Formatted live period label (e.g. 'Q1', '1H', '2H', 'OT', 'Halftime').",
    )
    clock = models.CharField(max_length=16, blank=True)
    # Football-specific live fields (also mirrored/extensible via sport_data)
    possession = models.CharField(max_length=4, blank=True, default="")
    down_distance_text = models.CharField(max_length=32, blank=True, default="")
    ball_on = models.CharField(max_length=32, blank=True, default="")
    sport_data = models.JSONField(
        default=dict,
        blank=True,
        help_text="Extensible sport-specific live state and metadata.",
    )
    is_final = models.BooleanField(default=False)

    class Meta:
        ordering = ["kickoff"]
        indexes = [
            models.Index(fields=["season", "period"]),
        ]

    def __init__(self, *args, **kwargs):
        if "week" in kwargs and "period" not in kwargs:
            kwargs["period"] = kwargs.pop("week")
        if "week_id" in kwargs and "period_id" not in kwargs:
            kwargs["period_id"] = kwargs.pop("week_id")
        if "start_time" in kwargs and "kickoff" not in kwargs:
            kwargs["kickoff"] = kwargs.pop("start_time")
        super().__init__(*args, **kwargs)

    @property
    def week(self):
        return self.period

    @week.setter
    def week(self, value):
        self.period = value

    @property
    def week_id(self):
        return self.period_id

    @week_id.setter
    def week_id(self, value):
        self.period_id = value

    @property
    def start_time(self):
        return self.kickoff

    @start_time.setter
    def start_time(self, value):
        self.kickoff = value

    @property
    def sport(self) -> Sport:
        return self.season.sport

    @property
    def display_period(self) -> str:
        if self.period_label:
            return self.period_label
        if self.quarter is not None:
            if self.season_id:
                return self.season.sport.format_game_period(self.quarter)
            return f"Q{self.quarter}"
        return ""

    def __str__(self) -> str:
        period_str = f"{self.period.display_name} - " if self.period else ""
        return f"{period_str}{self.away_team} at {self.home_team}"

    def has_started(self):
        """Check if the game has started (start time has passed)"""
        return timezone.now() >= self.kickoff


class GameSpread(models.Model):
    """Historical spread data for a game, allows tracking spread changes over time"""
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="spreads")
    period = models.ForeignKey(Period, on_delete=models.CASCADE, related_name="spreads", null=True, blank=True)
    home_spread = models.DecimalField(max_digits=5, decimal_places=2)
    away_spread = models.DecimalField(max_digits=5, decimal_places=2)
    timestamp = models.DateTimeField(auto_now_add=True)
    source = models.CharField(max_length=64, blank=True)  # e.g., bookmaker name

    class Meta:
        ordering = ["-timestamp"]
        indexes = [
            models.Index(fields=["game", "-timestamp"]),
        ]
        verbose_name = "Game Spread"
        verbose_name_plural = "Game Spreads"

    def __init__(self, *args, **kwargs):
        if "week" in kwargs and "period" not in kwargs:
            kwargs["period"] = kwargs.pop("week")
        if "week_id" in kwargs and "period_id" not in kwargs:
            kwargs["period_id"] = kwargs.pop("week_id")
        super().__init__(*args, **kwargs)

    @property
    def week(self):
        return self.period

    @week.setter
    def week(self, value):
        self.period = value

    def __str__(self) -> str:
        return f"{self.game} - {self.home_spread}/{self.away_spread} at {self.timestamp}"


class Ranking(models.Model):
    """Poll rankings for teams by period"""
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="rankings")
    period = models.ForeignKey(Period, on_delete=models.CASCADE, related_name="rankings", null=True, blank=True)
    season_type = models.CharField(max_length=32, default="regular", help_text="regular, postseason, etc.")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="rankings")
    poll = models.CharField(max_length=64, help_text="Poll name (e.g., AP Top 25, Coaches Poll)")
    rank = models.PositiveIntegerField()
    first_place_votes = models.PositiveIntegerField(default=0)
    points = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["season", "period", "poll", "rank"]
        unique_together = ("season", "period", "season_type", "team", "poll")
        indexes = [
            models.Index(fields=["season", "period", "poll"]),
            models.Index(fields=["team", "season"]),
        ]

    def __init__(self, *args, **kwargs):
        if "week" in kwargs and "period" not in kwargs:
            kwargs["period"] = kwargs.pop("week")
        if "week_id" in kwargs and "period_id" not in kwargs:
            kwargs["period_id"] = kwargs.pop("week_id")
        super().__init__(*args, **kwargs)

    @property
    def week(self):
        return self.period

    @week.setter
    def week(self, value):
        self.period = value

    def __str__(self) -> str:
        period_str = self.period.display_name if self.period else "Season"
        return f"{self.team.name} - #{self.rank} {self.poll} ({period_str}, {self.season.year})"


class LeagueGame(models.Model):
    """
    Represents a game selected for a specific pool's slate.
    Each pool can select different games and lock spreads at different times.
    """
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="league_games")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="pool_games")
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="league_selections")

    # Pool-specific locked spread (frozen when this pool locks the game)
    locked_home_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    locked_away_spread = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    spread_locked_at = models.DateTimeField(null=True, blank=True)

    is_total_points_game = models.BooleanField(default=False)

    # When this game was added to the pool
    selected_at = models.DateTimeField(auto_now_add=True)

    # Pool-specific settings for this game
    is_active = models.BooleanField(default=True)  # Can be disabled without deleting

    class Meta:
        unique_together = ("pool", "game")
        ordering = ["game__kickoff"]
        indexes = [
            models.Index(fields=["league", "game"]),
            models.Index(fields=["pool", "game"]),
        ]
        verbose_name = "League Game"
        verbose_name_plural = "League Games"

    def save(self, *args, **kwargs):
        sport = self.game.season.sport if self.game_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.pool}: {self.game}"

    def lock_spread(self):
        """Lock the current spread for this pool's game"""
        if self.game.current_home_spread is not None:
            self.locked_home_spread = self.game.current_home_spread
            self.locked_away_spread = self.game.current_away_spread
            self.spread_locked_at = timezone.now()
            self.save(update_fields=["locked_home_spread", "locked_away_spread", "spread_locked_at"])
            return True
        return False


class Pick(models.Model):
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="picks")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="picks")
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="picks")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="picks")
    picked_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="picks")
    is_key_pick = models.BooleanField(default=False)
    is_correct = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_total_points_game = models.BooleanField(default=False)
    points_guess = models.IntegerField(null=True, blank=True)

    class Meta:
        unique_together = ("pool", "game", "user")  # One pick per user per game per pool
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["league", "user"]),
            models.Index(fields=["league", "game"]),
            models.Index(fields=["pool", "user"]),
            models.Index(fields=["pool", "game"]),
        ]

    def save(self, *args, **kwargs):
        sport = self.game.season.sport if self.game_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.user} -> {self.picked_team} in {self.pool} ({self.game})"


class MemberPeriod(models.Model):
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="member_periods")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="member_periods")
    period = models.ForeignKey(Period, on_delete=models.CASCADE, related_name="member_periods")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="member_periods")

    picks_made = models.PositiveIntegerField(default=0)
    correct = models.PositiveIntegerField(default=0)
    incorrect = models.PositiveIntegerField(default=0)
    ties = models.PositiveIntegerField(default=0)
    correct_key = models.PositiveIntegerField(default=0)
    points = models.IntegerField(default=0)

    # Optional total-points tiebreak cache (if you use it)
    points_guess = models.IntegerField(null=True, blank=True)
    points_actual = models.IntegerField(null=True, blank=True)
    tiebreak_abs_diff = models.IntegerField(null=True, blank=True)

    rank = models.PositiveIntegerField(null=True, blank=True)  # snapshot rank for the period
    scored_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "period", "user")
        indexes = [
            models.Index(fields=["league", "period"]),
            models.Index(fields=["league", "points"]),
            models.Index(fields=["pool", "period"]),
            models.Index(fields=["pool", "points"]),
        ]

    def __init__(self, *args, **kwargs):
        if "week" in kwargs and "period" not in kwargs:
            kwargs["period"] = kwargs.pop("week")
        if "week_id" in kwargs and "period_id" not in kwargs:
            kwargs["period_id"] = kwargs.pop("week_id")
        super().__init__(*args, **kwargs)

    @property
    def week(self):
        return self.period

    @week.setter
    def week(self, value):
        self.period = value

    @property
    def week_id(self):
        return self.period_id

    @week_id.setter
    def week_id(self, value):
        self.period_id = value

    def save(self, *args, **kwargs):
        sport = self.period.season.sport if self.period_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)


# Backwards-compatible Python alias
MemberWeek = MemberPeriod


class MemberSeason(models.Model):
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="season_standings")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="season_standings")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="season_standings")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="season_standings")

    through_week = models.PositiveIntegerField(default=0)
    picks_made = models.PositiveIntegerField(default=0)
    correct = models.PositiveIntegerField(default=0)
    incorrect = models.PositiveIntegerField(default=0)
    ties = models.PositiveIntegerField(default=0)
    correct_key = models.PositiveIntegerField(default=0)
    points = models.IntegerField(default=0)
    points_dropped = models.IntegerField(default=0)

    picks_made_dropped = models.PositiveIntegerField(default=0)
    correct_dropped = models.PositiveIntegerField(default=0)
    incorrect_dropped = models.PositiveIntegerField(default=0)
    ties_dropped = models.PositiveIntegerField(default=0)
    correct_key_dropped = models.PositiveIntegerField(default=0)

    rank = models.PositiveIntegerField(null=True, blank=True)
    rank_with_drops = models.PositiveIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def display_rank(self, league_rules, show_full_standings=False):
        if not show_full_standings and league_rules and league_rules.drop_weeks > 0:
            return self.rank_with_drops or self.rank
        return self.rank

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    class Meta:
        unique_together = ("pool", "season", "user")
        indexes = [
            models.Index(fields=["league", "season"]),
            models.Index(fields=["league", "points"]),
            models.Index(fields=["pool", "season"]),
            models.Index(fields=["pool", "points"]),
        ]


class MemberSeasonPayment(models.Model):
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="season_payments")
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="season_payments")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="member_payments")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="season_payments")
    paid = models.BooleanField(
        default=False,
        help_text="Whether this member has paid the season entry fee.",
    )
    paid_receipt_dismissed = models.BooleanField(
        default=False,
        help_text="Whether the user dismissed the 'entry fee received' home alert for this season.",
    )

    class Meta:
        unique_together = ("pool", "season", "user")
        verbose_name = "Member Season Payment"
        verbose_name_plural = "Member Season Payments"

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        status = "paid" if self.paid else "unpaid"
        return f"{self.user.username} in {self.pool} {self.season.year} ({status})"


class TeamStat(models.Model):
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="team_stats")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="team_stats")
    stat = models.CharField(max_length=128)
    value = models.FloatField()

    class Meta:
        unique_together = ("season", "team", "stat")
        indexes = [models.Index(fields=["season", "team"]), models.Index(fields=["season", "stat"])]

    def __str__(self) -> str:
        return f"{self.team.name} - {self.stat}: {self.value}"


class LeagueAnnouncement(models.Model):
    """League-manager message shown to active members (site-wide can come later)."""

    KIND_ONE_TIME = "one_time"
    KIND_PERSISTENT = "persistent"
    KIND_CHOICES = [
        (KIND_ONE_TIME, "One-time"),
        (KIND_PERSISTENT, "Persistent"),
    ]
    LEVEL_INFO = "info"
    LEVEL_SUCCESS = "success"
    LEVEL_WARNING = "warning"
    LEVEL_ERROR = "error"
    LEVEL_CHOICES = [
        (LEVEL_INFO, "Info"),
        (LEVEL_SUCCESS, "Success"),
        (LEVEL_WARNING, "Warning"),
        (LEVEL_ERROR, "Error"),
    ]

    league = models.ForeignKey(
        League,
        on_delete=models.CASCADE,
        related_name="announcements",
    )
    title = models.CharField(max_length=200)
    body = models.TextField()
    level = models.CharField(max_length=16, choices=LEVEL_CHOICES, default=LEVEL_INFO)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_ONE_TIME)
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Optional. If set, hidden until this time.",
    )
    ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Optional. If set, hidden after this time.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_league_announcements",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["league", "is_active"]),
        ]
        verbose_name = "League Announcement"
        verbose_name_plural = "League Announcements"

    def __str__(self) -> str:
        return f"{self.league.name}: {self.title}"

    def is_visible_now(self, now=None) -> bool:
        if not self.is_active:
            return False
        now = now or timezone.now()
        if self.starts_at and now < self.starts_at:
            return False
        if self.ends_at and now >= self.ends_at:
            return False
        return True


class UserAnnouncementDismissal(models.Model):
    """Per-user dismiss record for one-time league announcements."""

    announcement = models.ForeignKey(
        LeagueAnnouncement,
        on_delete=models.CASCADE,
        related_name="dismissals",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="announcement_dismissals",
    )
    dismissed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("announcement", "user")
        ordering = ["-dismissed_at"]
        verbose_name = "Announcement Dismissal"
        verbose_name_plural = "Announcement Dismissals"

    def __str__(self) -> str:
        return f"{self.user.username} dismissed {self.announcement_id}"


class UserProfile(models.Model):
    """Per-user settings that don't belong on Django's auth User."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    secondary_email = models.EmailField(
        blank=True,
        default="",
        help_text="Optional. Reminders, invites, and opt-in emails are also sent here.",
    )

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"

    def __str__(self) -> str:
        return f"Profile for {self.user.username}"


def user_notification_emails(user) -> list[str]:
    """Primary account email plus optional secondary, de-duplicated."""
    emails: list[str] = []
    seen: set[str] = set()

    def add(raw: str | None) -> None:
        email = (raw or "").strip()
        if not email:
            return
        key = email.lower()
        if key in seen:
            return
        seen.add(key)
        emails.append(email)

    add(getattr(user, "email", None))
    try:
        add(user.profile.secondary_email)
    except UserProfile.DoesNotExist:
        pass
    return emails


class PushSubscription(models.Model):
    """One browser installation that opted in to pick alerts."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    endpoint = models.URLField(max_length=2048, unique=True)
    p256dh = models.CharField(max_length=100)
    auth = models.CharField(max_length=32)
    remind_day = models.BooleanField(default=False)
    remind_hours = models.BooleanField(default=False)


class WeeklyPickPush(models.Model):
    """A pending notification, committed together with the manager's selections."""
    subscription = models.ForeignKey(PushSubscription, on_delete=models.CASCADE)
    league = models.ForeignKey(League, on_delete=models.CASCADE)
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="pick_pushes")
    period = models.ForeignKey(Period, on_delete=models.CASCADE)
    event = models.CharField(max_length=48, default="published")
    payload = models.JSONField(default=dict)
    expires_at = models.DateTimeField(null=True)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True, null=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["pool", "period", "subscription", "event"],
                name="unique_device_pool_period_event",
            )
        ]

    def __init__(self, *args, **kwargs):
        if "week" in kwargs and "period" not in kwargs:
            kwargs["period"] = kwargs.pop("week")
        if "week_id" in kwargs and "period_id" not in kwargs:
            kwargs["period_id"] = kwargs.pop("week_id")
        super().__init__(*args, **kwargs)

    @property
    def week(self):
        return self.period

    @week.setter
    def week(self, value):
        self.period = value

    @property
    def week_id(self):
        return self.period_id

    @week_id.setter
    def week_id(self, value):
        self.period_id = value

    def save(self, *args, **kwargs):
        sport = self.period.season.sport if self.period_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)


# ============================================================================
# March Madness Bracket Challenge Models
# ============================================================================


def _default_payout_places():
    return [{"place": 1, "pct": 100}]


class BracketRules(models.Model):
    """Per-pool, per-season configuration for a March Madness Bracket Challenge."""

    UPSET_NONE = "none"
    UPSET_FLAT = "flat"
    UPSET_SEED_DIFF = "seed_diff"
    UPSET_BONUS_CHOICES = [
        (UPSET_NONE, "Off"),
        (UPSET_FLAT, "Flat Bonus per Upset"),
        (UPSET_SEED_DIFF, "Seed Difference Bonus (Winner Seed - Loser Seed)"),
    ]

    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="bracket_rules")
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="bracket_rules")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="bracket_rules")

    # Points per round (classic 1-2-4-8-16-32 defaults)
    points_round_64 = models.PositiveIntegerField(default=1)
    points_round_32 = models.PositiveIntegerField(default=2)
    points_sweet_16 = models.PositiveIntegerField(default=4)
    points_elite_8 = models.PositiveIntegerField(default=8)
    points_final_four = models.PositiveIntegerField(default=16)
    points_championship = models.PositiveIntegerField(default=32)

    # Against the Spread (ATS) scoring option
    against_the_spread_enabled = models.BooleanField(
        default=False,
        help_text="Score bracket picks against locked round spreads (falls back to straight-up if no line is posted).",
    )
    force_hooks = models.BooleanField(
        default=False,
        help_text="Convert whole-number spreads to half-point hooks to eliminate pushes.",
    )

    # Upset bonus scoring
    upset_bonus_mode = models.CharField(
        max_length=16,
        choices=UPSET_BONUS_CHOICES,
        default=UPSET_NONE,
    )
    upset_bonus_points = models.PositiveIntegerField(
        default=0,
        help_text="Flat bonus points per upset (when mode is Flat Bonus).",
    )
    upset_seed_multiplier = models.PositiveIntegerField(
        default=1,
        help_text="Multiplier for (winner_seed - loser_seed) when mode is Seed Difference Bonus.",
    )
    bonus_team_enabled = models.BooleanField(
        default=False,
        help_text="Allow each bracket to select one Bonus Team before lock; each win by that team awards its seed value in bonus points.",
    )

    # Tiebreaker & entries
    tiebreaker_enabled = models.BooleanField(
        default=True,
        help_text="Use Championship game combined total points guess as primary tiebreaker.",
    )
    max_entries_per_user = models.PositiveSmallIntegerField(
        default=1,
        help_text="Maximum number of brackets each member can submit.",
    )
    lock_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Optional manual lock timestamp. Defaults to earliest Round of 64 tipoff.",
    )

    # Entry fee & payouts
    entry_fee = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    payout_places = models.JSONField(default=_default_payout_places, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "season")
        verbose_name = "Bracket Rules"
        verbose_name_plural = "Bracket Rules"

    def points_for_round(self, round_number: int) -> int:
        mapping = {
            1: self.points_round_64,
            2: self.points_round_32,
            3: self.points_sweet_16,
            4: self.points_elite_8,
            5: self.points_final_four,
            6: self.points_championship,
        }
        return int(mapping.get(round_number, 0))

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Bracket Rules: {self.pool} ({self.season.year})"


class BracketSlot(models.Model):
    """One of the 63 matchup slots in a season's NCAA Tournament bracket tree."""

    ROUND_LABELS = {
        1: "Round of 64",
        2: "Round of 32",
        3: "Sweet 16",
        4: "Elite 8",
        5: "Final Four",
        6: "Championship",
    }

    SIDE_TOP = "top"
    SIDE_BOTTOM = "bottom"
    SIDE_CHOICES = [
        ("", "None"),
        (SIDE_TOP, "Top"),
        (SIDE_BOTTOM, "Bottom"),
    ]

    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="bracket_slots")
    slot_code = models.CharField(max_length=24, help_text="Stable code e.g. E-R64-1, FF-1, CHAMP")
    round_number = models.PositiveSmallIntegerField(help_text="1=R64, 2=R32, 3=S16, 4=E8, 5=F4, 6=Champ")
    region = models.CharField(max_length=32, blank=True, default="")
    slot_order = models.PositiveSmallIntegerField(default=1)

    next_slot = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feeder_slots",
    )
    next_slot_side = models.CharField(max_length=8, choices=SIDE_CHOICES, blank=True, default="")

    top_team = models.ForeignKey(
        Team, on_delete=models.SET_NULL, null=True, blank=True, related_name="bracket_top_slots"
    )
    top_seed = models.PositiveSmallIntegerField(null=True, blank=True)
    bottom_team = models.ForeignKey(
        Team, on_delete=models.SET_NULL, null=True, blank=True, related_name="bracket_bottom_slots"
    )
    bottom_seed = models.PositiveSmallIntegerField(null=True, blank=True)

    game = models.OneToOneField(
        Game,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bracket_slot_obj",
    )
    locked_top_spread = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Locked spread from top_team perspective (negative = top_team favored).",
    )
    winner = models.ForeignKey(
        Team, on_delete=models.SET_NULL, null=True, blank=True, related_name="bracket_won_slots"
    )

    class Meta:
        unique_together = ("season", "slot_code")
        ordering = ["round_number", "region", "slot_order"]
        indexes = [
            models.Index(fields=["season", "round_number"]),
        ]

    @property
    def round_name(self) -> str:
        return self.ROUND_LABELS.get(self.round_number, f"Round {self.round_number}")

    def __str__(self) -> str:
        return f"{self.season.year} {self.slot_code} ({self.round_name})"


class BracketEntry(models.Model):
    """A member's filled-out bracket for a Bracket Challenge pool."""

    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="bracket_entries")
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="bracket_entries")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="bracket_entries")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bracket_entries")

    entry_number = models.PositiveSmallIntegerField(default=1)
    name = models.CharField(max_length=100, blank=True, default="")
    championship_total_points_guess = models.PositiveIntegerField(null=True, blank=True)
    bonus_team = models.ForeignKey(
        Team,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bracket_bonus_entries",
        help_text="Selected Bonus Team whose tournament wins award its seed value in bonus points.",
    )
    bonus_team_seed = models.PositiveSmallIntegerField(null=True, blank=True)
    is_submitted = models.BooleanField(default=False)
    submitted_at = models.DateTimeField(null=True, blank=True)

    # Cached scoring summary
    points = models.IntegerField(default=0)
    base_points = models.IntegerField(default=0)
    upset_bonus_points = models.IntegerField(default=0)
    bonus_team_points = models.IntegerField(default=0)
    max_possible_points = models.IntegerField(default=0)
    correct_picks = models.PositiveIntegerField(default=0)
    incorrect_picks = models.PositiveIntegerField(default=0)
    round_points = models.JSONField(default=dict, blank=True)
    tiebreak_diff = models.IntegerField(null=True, blank=True)
    rank = models.PositiveIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "season", "user", "entry_number")
        ordering = ["-points", "tiebreak_diff", "-max_possible_points", "submitted_at", "id"]
        indexes = [
            models.Index(fields=["pool", "season", "points"]),
        ]

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        return f"{self.user.username} #{self.entry_number}"

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        if not self.name and self.user_id:
            self.name = f"{self.user.username}'s Bracket #{self.entry_number}"
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.display_name} ({self.pool})"


class BracketPick(models.Model):
    """A single slot pick inside a BracketEntry."""

    entry = models.ForeignKey(BracketEntry, on_delete=models.CASCADE, related_name="picks")
    slot = models.ForeignKey(BracketSlot, on_delete=models.CASCADE, related_name="picks")
    picked_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="bracket_picks")
    picked_seed = models.PositiveSmallIntegerField(null=True, blank=True)

    is_correct = models.BooleanField(null=True, blank=True)
    is_eliminated = models.BooleanField(default=False)
    base_points_awarded = models.IntegerField(default=0)
    upset_bonus_awarded = models.IntegerField(default=0)
    points_awarded = models.IntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("entry", "slot")
        indexes = [
            models.Index(fields=["entry", "slot"]),
        ]

    def __str__(self) -> str:
        return f"{self.entry.display_name}: {self.slot.slot_code} -> {self.picked_team.name}"


# ============================================================================
# March Madness Daily Survivor Pool Models
# ============================================================================


class SurvivorRules(models.Model):
    """Per-pool, per-season configuration for a Survivor pool (March Madness daily or multi-sport regular season)."""

    SLATE_MODE_TOURNAMENT_DAILY = "tournament_daily"
    SLATE_MODE_PERIOD = "period"
    SLATE_MODE_MULTI_DAY = "multi_day"
    SLATE_MODE_CHOICES = [
        (SLATE_MODE_TOURNAMENT_DAILY, "Tournament Daily (March Madness)"),
        (SLATE_MODE_PERIOD, "Per Period / Week (Regular Season)"),
        (SLATE_MODE_MULTI_DAY, "Custom Multi-Day Window (Regular Season)"),
    ]

    TB_ORDER_NATTY_THEN_SEED = "natty_then_seed"
    TB_ORDER_SEED_THEN_NATTY = "seed_then_natty"
    TB_ORDER_CHOICES = [
        (TB_ORDER_NATTY_THEN_SEED, "Championship Pick, then Seed Total"),
        (TB_ORDER_SEED_THEN_NATTY, "Seed Total, then Championship Pick"),
    ]

    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="survivor_rules")
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="survivor_rules")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="survivor_rules")

    slate_mode = models.CharField(
        max_length=24,
        choices=SLATE_MODE_CHOICES,
        default=SLATE_MODE_TOURNAMENT_DAILY,
        help_text="How survivor slates are grouped: daily March Madness tournament, weekly/period, or custom multi-day windows.",
    )
    slate_span_days = models.PositiveSmallIntegerField(
        default=1,
        help_text="Number of days per slate when slate_mode is Custom Multi-Day Window (e.g. 3 for 3-day slates).",
    )
    max_entries_per_user = models.PositiveSmallIntegerField(default=1)
    strikes_allowed = models.PositiveSmallIntegerField(
        default=1,
        help_text="Number of losses before elimination (1 = classic single elimination).",
    )
    picks_per_day = models.PositiveSmallIntegerField(
        default=1,
        help_text="Standard number of teams required each slate/day.",
    )
    allow_elite_8_same_day_combo = models.BooleanField(
        default=True,
        help_text="Allow picking 2 teams on Elite 8 Day 1 to cover both Elite 8 days (March Madness daily mode).",
    )
    include_first_four = models.BooleanField(
        default=False,
        help_text="Require picks during First Four play-in days (March Madness daily mode).",
    )
    prevent_team_reuse = models.BooleanField(
        default=True,
        help_text="Once a team is picked in an entry, it cannot be picked again for the rest of the season/tournament.",
    )
    against_the_spread_enabled = models.BooleanField(
        default=False,
        help_text="Grade survivor picks against the spread (falls back to straight-up if no line is posted).",
    )
    force_hooks = models.BooleanField(
        default=False,
        help_text="Convert whole-number spreads to half-point hooks to prevent pushes.",
    )
    require_pick_before_day_start = models.BooleanField(
        default=False,
        help_text="Lock all picks for a slate at the slate's first kickoff/tipoff (otherwise each game locks individually).",
    )
    auto_eliminate_missed_day = models.BooleanField(
        default=True,
        help_text="Count a missed slate with no valid pick as a strike once all games on that slate have started.",
    )
    tiebreaker_seed_total = models.BooleanField(
        default=True,
        help_text="Break survivor ties using the sum of seeds of winning picks (higher seed total wins).",
    )
    tiebreaker_championship_pick = models.BooleanField(
        default=False,
        help_text="Break survivor ties by picking the National Championship winner once the Championship matchup is set.",
    )
    tiebreaker_order = models.CharField(
        max_length=24,
        choices=TB_ORDER_CHOICES,
        default=TB_ORDER_NATTY_THEN_SEED,
        help_text="Tiebreaker priority when both Seed Total and Championship Pick tiebreakers are enabled.",
    )

    entry_fee = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    payout_places = models.JSONField(default=_default_payout_places, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "season")
        verbose_name = "Survivor Rules"
        verbose_name_plural = "Survivor Rules"

    @property
    def target_slate_kind(self) -> str:
        if self.slate_mode == self.SLATE_MODE_PERIOD:
            return SurvivorDay.SLATE_KIND_PERIOD
        if self.slate_mode == self.SLATE_MODE_MULTI_DAY:
            return SurvivorDay.SLATE_KIND_MULTI_DAY
        return SurvivorDay.SLATE_KIND_TOURNAMENT_DAY

    @property
    def target_span_days(self) -> int:
        if self.slate_mode == self.SLATE_MODE_MULTI_DAY:
            return max(1, int(self.slate_span_days or 1))
        return 1

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Survivor Rules: {self.pool} ({self.season.year})"


class SurvivorDay(models.Model):
    """
    A Survivor slate window in a Season:
    - March Madness daily tournament play date ('tournament_day', span_days=1)
    - Regular-season weekly/round Period ('period', span_days=1)
    - Custom multi-day window e.g. 3-day slate ('multi_day', span_days=3)
    """

    SLATE_KIND_TOURNAMENT_DAY = "tournament_day"
    SLATE_KIND_PERIOD = "period"
    SLATE_KIND_MULTI_DAY = "multi_day"
    SLATE_KIND_CHOICES = [
        (SLATE_KIND_TOURNAMENT_DAY, "Tournament Day"),
        (SLATE_KIND_PERIOD, "Period / Week"),
        (SLATE_KIND_MULTI_DAY, "Multi-Day Window"),
    ]

    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="survivor_days")
    slate_kind = models.CharField(
        max_length=20,
        choices=SLATE_KIND_CHOICES,
        default=SLATE_KIND_TOURNAMENT_DAY,
    )
    span_days = models.PositiveSmallIntegerField(
        default=1,
        help_text="Window span in days (isolates different multi-day pool configurations within the same season).",
    )
    period = models.ForeignKey(
        Period,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="survivor_slates",
        help_text="Linked Period when slate_kind is 'period'.",
    )
    day_number = models.PositiveSmallIntegerField(default=1)
    play_date = models.DateField(help_text="Start date (ET) of this survivor slate.")
    start_at = models.DateTimeField(null=True, blank=True)
    end_at = models.DateTimeField(null=True, blank=True)
    name = models.CharField(max_length=80)
    tournament_round = models.CharField(max_length=64, blank=True, default="")
    is_first_four = models.BooleanField(default=False)
    is_elite_8_day_1 = models.BooleanField(default=False)
    is_elite_8_day_2 = models.BooleanField(default=False)
    first_tipoff = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("season", "slate_kind", "span_days", "play_date")
        ordering = ["play_date", "day_number"]
        indexes = [
            models.Index(fields=["season", "slate_kind", "span_days", "play_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.season.year} {self.name} ({self.play_date})"


# Semantic alias for multi-sport regular-season & tournament slates
SurvivorSlate = SurvivorDay


class SurvivorEntry(models.Model):
    """A member's entry in a March Madness Survivor pool."""

    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="survivor_entries")
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="survivor_entries")
    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="survivor_entries")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="survivor_entries")

    entry_number = models.PositiveSmallIntegerField(default=1)
    name = models.CharField(max_length=100, blank=True, default="")

    is_alive = models.BooleanField(default=True)
    strikes = models.PositiveSmallIntegerField(default=0)
    eliminated_on_day = models.ForeignKey(
        SurvivorDay,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="eliminated_entries",
    )
    days_survived = models.PositiveSmallIntegerField(default=0)
    highest_seed_picked = models.PositiveSmallIntegerField(default=0)
    seed_total = models.PositiveIntegerField(
        default=0,
        help_text="Sum of seeds of winning picks across the tournament.",
    )
    championship_tiebreak_team = models.ForeignKey(
        Team,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="survivor_natty_tiebreak_entries",
        help_text="Selected National Championship winner for Survivor tiebreaker.",
    )
    championship_tiebreak_correct = models.BooleanField(
        null=True,
        blank=True,
        help_text="Whether the entry's Championship tiebreaker pick won the National Championship.",
    )
    rank = models.PositiveIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pool", "season", "user", "entry_number")
        ordering = ["-is_alive", "-days_survived", "strikes", "-seed_total", "-highest_seed_picked", "id"]
        indexes = [
            models.Index(fields=["pool", "season", "is_alive"]),
        ]

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        return f"{self.user.username} #{self.entry_number}"

    def save(self, *args, **kwargs):
        sport = self.season.sport if self.season_id else None
        _sync_pool_and_league(self, sport=sport)
        if not self.name and self.user_id:
            self.name = f"{self.user.username}'s Survivor #{self.entry_number}"
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        status = "Alive" if self.is_alive else "Eliminated"
        return f"{self.display_name} ({status})"


class SurvivorPick(models.Model):
    """A daily team pick inside a SurvivorEntry (supports 2-team Elite 8 Day 1 combo)."""

    entry = models.ForeignKey(SurvivorEntry, on_delete=models.CASCADE, related_name="picks")
    day = models.ForeignKey(SurvivorDay, on_delete=models.CASCADE, related_name="picks")
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="survivor_picks")
    picked_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="survivor_picks")
    picked_seed = models.PositiveSmallIntegerField(null=True, blank=True)
    covers_next_day = models.BooleanField(
        default=False,
        help_text="True for a second Elite 8 Day 1 pick that also satisfies Elite 8 Day 2.",
    )
    is_correct = models.BooleanField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("entry", "day", "picked_team")
        ordering = ["day__play_date", "covers_next_day", "created_at"]
        indexes = [
            models.Index(fields=["entry", "day"]),
            models.Index(fields=["game"]),
        ]

    def __str__(self) -> str:
        suffix = " (covers next day)" if self.covers_next_day else ""
        return f"{self.entry.display_name}: {self.day.name} -> {self.picked_team.name}{suffix}"

