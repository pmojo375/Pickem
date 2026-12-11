from django.contrib import admin
from .models import (
    BracketEntry,
    BracketPick,
    BracketRules,
    BracketSlot,
    Game,
    GameSpread,
    League,
    LeagueAnnouncement,
    LeagueGame,
    LeagueInvite,
    LeagueMembership,
    LeagueRules,
    Location,
    MemberPeriod,
    MemberSeason,
    MemberSeasonPayment,
    Period,
    Pick,
    Pool,
    Ranking,
    Season,
    Sport,
    SurvivorDay,
    SurvivorEntry,
    SurvivorPick,
    SurvivorRules,
    Team,
    TeamStat,
    UserAnnouncementDismissal,
    UserProfile,
)


@admin.register(Sport)
class SportAdmin(admin.ModelAdmin):
    list_display = (
        "slug",
        "name",
        "short_name",
        "data_provider",
        "espn_sport_path",
        "period_unit",
        "game_period_unit",
        "regular_periods",
        "is_active",
    )
    list_filter = ("data_provider", "game_period_unit", "is_active")
    search_fields = ("slug", "name", "short_name", "espn_sport_path")


@admin.register(Pool)
class PoolAdmin(admin.ModelAdmin):
    list_display = ("display_name", "league", "sport", "pool_type", "is_active", "season_opt_in_required", "created_at")
    list_filter = ("sport", "pool_type", "is_active", "season_opt_in_required")
    search_fields = ("name", "league__name", "sport__name", "sport__short_name")
    autocomplete_fields = ("league", "sport")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Season)
class SeasonAdmin(admin.ModelAdmin):
    list_display = ("year", "sport", "name", "is_active", "teams_pulled", "games_pulled")
    list_filter = ("sport", "is_active", "teams_pulled", "games_pulled")
    search_fields = ("year", "name", "sport__name", "sport__slug")
    autocomplete_fields = ("sport",)


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):
    list_display = ("name", "abbreviation", "classification", "conference", "division", "season", "record_display")
    list_filter = ("season__sport", "season", "classification", "conference", "division")
    search_fields = ("name", "nickname", "abbreviation", "external_id", "cfbd_id", "espn_id", "twitter", "conference")

    def record_display(self, obj):
        """Display team record"""
        if obj.record_wins or obj.record_losses:
            return f"{obj.record_wins}-{obj.record_losses}"
        return "-"
    record_display.short_description = "Record"


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = (
        "game_display",
        "period",
        "season_type",
        "tournament",
        "kickoff",
        "current_spread_display",
        "score_display",
        "is_final",
    )
    list_filter = ("season__sport", "season", "period", "season_type", "tournament", "is_final", "neutral_site", "conference_game")
    search_fields = ("home_team__name", "away_team__name", "venue_name", "tournament", "tournament_round", "external_id", "provider_id")
    autocomplete_fields = ("home_team", "away_team", "period")
    readonly_fields = ("opening_spread_display", "current_spread_display")

    def game_display(self, obj):
        """Display game matchup"""
        return f"{obj.away_team.abbreviation or obj.away_team.name} @ {obj.home_team.abbreviation or obj.home_team.name}"
    game_display.short_description = "Game"

    def score_display(self, obj):
        """Display score"""
        if obj.away_score is not None and obj.home_score is not None:
            return f"{obj.away_score}-{obj.home_score}"
        return "-"
    score_display.short_description = "Score"

    def current_spread_display(self, obj):
        """Display current spread in a readable format"""
        if obj.current_home_spread is not None:
            return f"Home: {obj.current_home_spread:+.1f} / Away: {obj.current_away_spread:+.1f}"
        return "-"
    current_spread_display.short_description = "Current Spread"

    def opening_spread_display(self, obj):
        """Display opening spread in a readable format"""
        if obj.opening_home_spread is not None:
            return f"Home: {obj.opening_home_spread:+.1f} / Away: {obj.opening_away_spread:+.1f}"
        return "-"
    opening_spread_display.short_description = "Opening Spread"


@admin.register(GameSpread)
class GameSpreadAdmin(admin.ModelAdmin):
    list_display = ("game", "home_spread", "away_spread", "source", "timestamp")
    list_filter = ("source", "timestamp")
    search_fields = ("game__home_team__name", "game__away_team__name")
    autocomplete_fields = ("game", "period")
    readonly_fields = ("timestamp",)
    ordering = ("-timestamp",)


@admin.register(Pick)
class PickAdmin(admin.ModelAdmin):
    list_display = ("user", "pool", "league", "game", "picked_team", "is_key_pick", "is_correct", "created_at")
    list_filter = ("pool__sport", "pool", "league", "is_key_pick", "is_correct")
    search_fields = ("user__username", "picked_team__name", "league__name", "pool__name")
    autocomplete_fields = ("league", "pool", "game", "picked_team", "user")


@admin.register(League)
class LeagueAdmin(admin.ModelAdmin):
    list_display = ("name", "created_by", "is_active", "created_at", "member_count", "pool_count")
    list_filter = ("is_active", "season_opt_in_required", "created_at")
    search_fields = ("name", "description", "created_by__username")
    readonly_fields = ("created_at", "invite_version")
    exclude = ("join_password",)

    def member_count(self, obj):
        """Display the number of active members in the league"""
        return obj.memberships.filter(is_active=True).count()
    member_count.short_description = "Active Members"

    def pool_count(self, obj):
        return obj.pools.filter(is_active=True).count()
    pool_count.short_description = "Active Pools"


@admin.register(LeagueMembership)
class LeagueMembershipAdmin(admin.ModelAdmin):
    list_display = ("league", "user", "role", "is_active", "joined_at")
    list_filter = ("role", "is_active", "joined_at")
    search_fields = ("league__name", "user__username")
    autocomplete_fields = ("league", "user")
    readonly_fields = ("joined_at",)


@admin.register(LeagueInvite)
class LeagueInviteAdmin(admin.ModelAdmin):
    list_display = ("league", "email", "created_at", "expires_at", "accepted_at", "revoked_at")
    list_filter = ("league", "accepted_at", "revoked_at")
    search_fields = ("email", "league__name", "token")
    readonly_fields = ("token", "created_at", "accepted_at", "revoked_at")
    autocomplete_fields = ("league", "invited_by")


@admin.register(LeagueAnnouncement)
class LeagueAnnouncementAdmin(admin.ModelAdmin):
    list_display = ("title", "league", "kind", "level", "is_active", "starts_at", "ends_at", "created_at")
    list_filter = ("kind", "level", "is_active", "league")
    search_fields = ("title", "body", "league__name")
    autocomplete_fields = ("league", "created_by")
    readonly_fields = ("created_at", "updated_at")


@admin.register(UserAnnouncementDismissal)
class UserAnnouncementDismissalAdmin(admin.ModelAdmin):
    list_display = ("announcement", "user", "dismissed_at")
    list_filter = ("dismissed_at",)
    search_fields = ("announcement__title", "user__username")
    autocomplete_fields = ("announcement", "user")
    readonly_fields = ("dismissed_at",)


@admin.register(LeagueRules)
class LeagueRulesAdmin(admin.ModelAdmin):
    list_display = (
        "pool",
        "league",
        "season",
        "points_per_correct_pick",
        "key_pick_extra_points",
        "drop_weeks",
        "against_the_spread_enabled",
        "force_hooks",
        "tiebreaker",
        "spread_lock_weekday",
        "pickable_games_per_week",
        "key_picks_enabled",
        "pick_reminder_emails_enabled",
        "entry_fee",
        "updated_at",
    )
    list_filter = (
        "pool__sport",
        "pool",
        "league",
        "season",
        "key_picks_enabled",
        "pick_reminder_emails_enabled",
        "against_the_spread_enabled",
        "force_hooks",
        "tiebreaker",
    )
    search_fields = ("league__name", "pool__name", "season__year")
    autocomplete_fields = ("league", "pool", "season", "season_end_period")
    readonly_fields = ("created_at", "updated_at")

    fieldsets = (
        ("Pool, League & Season", {
            "fields": ("pool", "league", "season")
        }),
        ("Scoring Rules", {
            "fields": ("points_per_correct_pick", "key_pick_extra_points", "drop_weeks")
        }),
        ("Game Mode", {
            "fields": ("against_the_spread_enabled", "force_hooks", "tiebreaker")
        }),
        ("Game Selection Rules", {
            "fields": ("spread_lock_weekday", "pickable_games_per_week", "picks_per_week")
        }),
        ("Key Pick Rules", {
            "fields": ("key_picks_enabled", "number_of_key_picks")
        }),
        ("Notifications", {
            "fields": ("pick_reminder_emails_enabled",)
        }),
        ("Payout Structure", {
            "fields": (
                "entry_fee",
                "weekly_payout_percent",
                "season_payout_percent",
                "weekly_payout_structure",
                "season_payout_structure",
                "season_payout_last_percent",
                "season_end_period",
            ),
            "classes": ("collapse",)
        }),
        ("Pool Type Config", {
            "fields": ("pool_config",),
            "classes": ("collapse",)
        }),
        ("Timestamps", {
            "fields": ("created_at", "updated_at"),
            "classes": ("collapse",)
        }),
    )


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    list_display = ("name", "city", "state", "zip", "country_code", "timezone", "latitude", "longitude", "elevation", "capacity", "year_constructed", "grass", "dome")
    list_filter = ("city", "state", "country_code", "timezone", "grass", "dome")
    search_fields = ("name", "city", "state", "zip", "country_code", "timezone")


@admin.register(LeagueGame)
class LeagueGameAdmin(admin.ModelAdmin):
    list_display = ("pool", "league", "game", "locked_spread_display", "spread_locked_at", "is_active", "selected_at")
    list_filter = ("pool__sport", "pool", "league", "is_active", "spread_locked_at")
    search_fields = ("league__name", "pool__name", "game__home_team__name", "game__away_team__name")
    autocomplete_fields = ("league", "pool", "game")
    readonly_fields = ("selected_at", "spread_locked_at")
    actions = ["lock_spreads"]

    def locked_spread_display(self, obj):
        """Display locked spread in a readable format"""
        if obj.locked_home_spread is not None:
            return f"Home: {obj.locked_home_spread:+.1f} / Away: {obj.locked_away_spread:+.1f}"
        return "Not Locked"
    locked_spread_display.short_description = "Locked Spread"

    def lock_spreads(self, request, queryset):
        """Admin action to lock spreads for selected games"""
        locked_count = 0
        for league_game in queryset:
            if league_game.lock_spread():
                locked_count += 1
        self.message_user(request, f"Successfully locked spreads for {locked_count} game(s).")
    lock_spreads.short_description = "Lock current spreads for selected games"


@admin.register(Period)
class PeriodAdmin(admin.ModelAdmin):
    list_display = ("display_name", "season", "number", "period_type", "season_type", "description", "start_at", "end_at")
    list_filter = ("season__sport", "season", "period_type", "season_type")
    search_fields = ("season__year", "number", "name", "description")
    autocomplete_fields = ("season",)


@admin.register(Ranking)
class RankingAdmin(admin.ModelAdmin):
    list_display = ("season", "period", "team", "poll", "rank", "first_place_votes", "points")
    list_filter = ("season__sport", "season", "period", "poll")
    search_fields = ("season__year", "period__number", "team__name", "poll")
    autocomplete_fields = ("season", "period", "team")


@admin.register(MemberPeriod)
class MemberPeriodAdmin(admin.ModelAdmin):
    list_display = ("pool", "league", "period", "user", "picks_made", "correct", "incorrect", "ties", "correct_key", "points", "rank", "scored_at")
    list_filter = ("pool__sport", "pool", "league", "period__season", "scored_at")
    search_fields = ("league__name", "pool__name", "user__username", "period__season__year")
    autocomplete_fields = ("league", "pool", "period", "user")
    readonly_fields = ("scored_at",)

    fieldsets = (
        ("Member & Period", {
            "fields": ("pool", "league", "period", "user")
        }),
        ("Statistics", {
            "fields": ("picks_made", "correct", "incorrect", "ties", "correct_key", "points", "rank")
        }),
        ("Tiebreaker Data (Total Points Game)", {
            "fields": ("points_guess", "points_actual", "tiebreak_abs_diff"),
            "classes": ("collapse",)
        }),
        ("Timestamps", {
            "fields": ("scored_at",),
            "classes": ("collapse",)
        }),
    )


@admin.register(MemberSeason)
class MemberSeasonAdmin(admin.ModelAdmin):
    list_display = ("pool", "league", "season", "user", "through_week", "picks_made", "correct", "incorrect", "ties", "correct_key", "points", "points_dropped", "adjusted_points", "rank", "rank_with_drops", "updated_at")
    list_filter = ("pool__sport", "pool", "league", "season", "updated_at")
    search_fields = ("league__name", "pool__name", "season__year", "user__username")
    autocomplete_fields = ("league", "pool", "season", "user")
    readonly_fields = ("updated_at", "adjusted_points", "adjusted_correct", "adjusted_correct_key")

    def adjusted_points(self, obj):
        """Display adjusted points (full season - dropped periods)"""
        return obj.points - obj.points_dropped
    adjusted_points.short_description = "Adjusted Points"
    adjusted_points.admin_order_field = "points"

    def adjusted_correct(self, obj):
        """Display adjusted correct picks (full season - dropped periods)"""
        return obj.correct - obj.correct_dropped
    adjusted_correct.short_description = "Adjusted Correct"
    adjusted_correct.admin_order_field = "correct"

    def adjusted_correct_key(self, obj):
        """Display adjusted key picks correct (full season - dropped periods)"""
        return obj.correct_key - obj.correct_key_dropped
    adjusted_correct_key.short_description = "Adjusted Key Correct"
    adjusted_correct_key.admin_order_field = "correct_key"

    fieldsets = (
        ("Member & Season", {
            "fields": ("pool", "league", "season", "user")
        }),
        ("Full Season Statistics", {
            "fields": ("through_week", "picks_made", "correct", "incorrect", "ties", "correct_key", "points")
        }),
        ("Dropped Period Statistics", {
            "fields": ("picks_made_dropped", "correct_dropped", "incorrect_dropped", "ties_dropped", "correct_key_dropped", "points_dropped"),
            "description": "Statistics from the worst performing periods that were dropped from standings"
        }),
        ("Adjusted Statistics (For Rankings)", {
            "fields": ("adjusted_points", "adjusted_correct", "adjusted_correct_key"),
            "description": "Final statistics used for standings (Full Season - Dropped Periods)"
        }),
        ("Ranking", {
            "fields": ("rank", "rank_with_drops"),
            "description": "rank: full season ranking, rank_with_drops: ranking after dropping worst periods"
        }),
        ("Timestamps", {
            "fields": ("updated_at",),
            "classes": ("collapse",)
        }),
    )


@admin.register(MemberSeasonPayment)
class MemberSeasonPaymentAdmin(admin.ModelAdmin):
    list_display = ("pool", "league", "season", "user", "paid", "paid_receipt_dismissed")
    list_filter = ("paid", "paid_receipt_dismissed", "season__sport", "season", "pool", "league")
    search_fields = ("league__name", "pool__name", "user__username", "season__year")
    autocomplete_fields = ("league", "pool", "season", "user")


@admin.register(TeamStat)
class TeamStatAdmin(admin.ModelAdmin):
    list_display = ("season", "team", "stat", "value")
    list_filter = ("season__sport", "season", "stat")
    search_fields = ("team__name", "stat", "season__year")
    autocomplete_fields = ("season", "team")
    ordering = ("season", "team", "stat")


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "secondary_email")
    search_fields = ("user__username", "user__email", "secondary_email")
    autocomplete_fields = ("user",)


@admin.register(BracketRules)
class BracketRulesAdmin(admin.ModelAdmin):
    list_display = (
        "pool",
        "season",
        "against_the_spread_enabled",
        "upset_bonus_mode",
        "max_entries_per_user",
        "lock_at",
    )
    list_filter = ("season", "against_the_spread_enabled", "upset_bonus_mode")
    search_fields = ("pool__name", "league__name")
    autocomplete_fields = ("pool", "league", "season")


@admin.register(BracketSlot)
class BracketSlotAdmin(admin.ModelAdmin):
    list_display = ("season", "slot_code", "round_number", "region", "top_team", "bottom_team", "winner", "locked_top_spread")
    list_filter = ("season", "round_number", "region")
    search_fields = ("slot_code", "top_team__name", "bottom_team__name")
    autocomplete_fields = ("season", "next_slot", "top_team", "bottom_team", "game", "winner")


@admin.register(BracketEntry)
class BracketEntryAdmin(admin.ModelAdmin):
    list_display = ("display_name", "pool", "season", "user", "points", "upset_bonus_points", "bonus_team_points", "max_possible_points", "rank", "is_submitted")
    list_filter = ("season", "is_submitted", "pool")
    search_fields = ("name", "user__username", "pool__name")
    autocomplete_fields = ("pool", "league", "season", "user", "bonus_team")


@admin.register(BracketPick)
class BracketPickAdmin(admin.ModelAdmin):
    list_display = ("entry", "slot", "picked_team", "picked_seed", "is_correct", "is_eliminated", "points_awarded")
    list_filter = ("slot__round_number", "is_correct", "is_eliminated")
    search_fields = ("entry__name", "picked_team__name", "slot__slot_code")
    autocomplete_fields = ("entry", "slot", "picked_team")


@admin.register(SurvivorRules)
class SurvivorRulesAdmin(admin.ModelAdmin):
    list_display = (
        "pool",
        "season",
        "slate_mode",
        "slate_span_days",
        "strikes_allowed",
        "picks_per_day",
        "allow_elite_8_same_day_combo",
        "tiebreaker_seed_total",
        "tiebreaker_championship_pick",
        "against_the_spread_enabled",
    )
    list_filter = ("season", "slate_mode", "allow_elite_8_same_day_combo", "tiebreaker_seed_total", "tiebreaker_championship_pick", "against_the_spread_enabled")
    search_fields = ("pool__name", "league__name")
    autocomplete_fields = ("pool", "league", "season")


@admin.register(SurvivorDay)
class SurvivorDayAdmin(admin.ModelAdmin):
    list_display = ("season", "slate_kind", "span_days", "day_number", "play_date", "name", "tournament_round", "is_first_four", "is_elite_8_day_1", "is_elite_8_day_2")
    list_filter = ("season", "slate_kind", "span_days", "is_first_four", "is_elite_8_day_1", "is_elite_8_day_2")
    search_fields = ("name", "tournament_round")
    autocomplete_fields = ("season", "period")


@admin.register(SurvivorEntry)
class SurvivorEntryAdmin(admin.ModelAdmin):
    list_display = ("display_name", "pool", "season", "user", "is_alive", "strikes", "days_survived", "seed_total", "championship_tiebreak_team", "rank")
    list_filter = ("season", "is_alive", "pool")
    search_fields = ("name", "user__username", "pool__name")
    autocomplete_fields = ("pool", "league", "season", "user", "eliminated_on_day", "championship_tiebreak_team")


@admin.register(SurvivorPick)
class SurvivorPickAdmin(admin.ModelAdmin):
    list_display = ("entry", "day", "picked_team", "picked_seed", "covers_next_day", "is_correct")
    list_filter = ("covers_next_day", "is_correct", "day")
    search_fields = ("entry__name", "picked_team__name", "day__name")
    autocomplete_fields = ("entry", "day", "game", "picked_team")

