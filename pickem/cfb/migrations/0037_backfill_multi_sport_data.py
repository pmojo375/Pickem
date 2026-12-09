from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.db import migrations


EASTERN_TZ = ZoneInfo("America/New_York")


def backfill_multi_sport(apps, schema_editor):
    Sport = apps.get_model("cfb", "Sport")
    Pool = apps.get_model("cfb", "Pool")
    League = apps.get_model("cfb", "League")
    Season = apps.get_model("cfb", "Season")
    Period = apps.get_model("cfb", "Period")
    Team = apps.get_model("cfb", "Team")
    Game = apps.get_model("cfb", "Game")
    LeagueRules = apps.get_model("cfb", "LeagueRules")
    LeagueGame = apps.get_model("cfb", "LeagueGame")
    Pick = apps.get_model("cfb", "Pick")
    MemberPeriod = apps.get_model("cfb", "MemberPeriod")
    MemberSeason = apps.get_model("cfb", "MemberSeason")
    MemberSeasonPayment = apps.get_model("cfb", "MemberSeasonPayment")
    WeeklyPickPush = apps.get_model("cfb", "WeeklyPickPush")

    # 1. Seed default sports (College Football + Men's College Basketball)
    cfb_sport, _ = Sport.objects.get_or_create(
        slug="cfb",
        defaults={
            "name": "College Football",
            "short_name": "CFB",
            "icon": "fa-football",
            "data_provider": "cfbd",
            "espn_sport_path": "football/college-football",
            "espn_groups": "",
            "period_unit": "week",
            "game_period_unit": "quarter",
            "regular_periods": 4,
            "is_active": True,
        },
    )
    Sport.objects.get_or_create(
        slug="cbb",
        defaults={
            "name": "Men's College Basketball",
            "short_name": "CBB",
            "icon": "fa-basketball",
            "data_provider": "cbbd",
            "espn_sport_path": "basketball/mens-college-basketball",
            "espn_groups": "50",
            "period_unit": "week",
            "game_period_unit": "half",
            "regular_periods": 2,
            "is_active": True,
        },
    )

    # 2. Backfill Season.sport -> CFB
    Season.objects.filter(sport__isnull=True).update(sport=cfb_sport)

    # 3. Backfill Period timestamps & metadata from start_date / end_date
    for period in Period.objects.all():
        start_dt = datetime.combine(period.start_date, time.min, tzinfo=EASTERN_TZ)
        end_dt = datetime.combine(period.end_date, time.max, tzinfo=EASTERN_TZ)
        period.start_at = start_dt
        period.end_at = end_dt
        period.period_type = "week"
        if not period.description:
            period.description = "week"
        period.save(update_fields=["start_at", "end_at", "period_type", "description"])

    # 4. Backfill Team.external_id from cfbd_id and Game.provider_id from external_id
    for team in Team.objects.filter(cfbd_id__isnull=False, external_id__isnull=True):
        team.external_id = str(team.cfbd_id)
        team.save(update_fields=["external_id"])

    for game in Game.objects.filter(external_id__isnull=False, provider_id__isnull=True):
        game.provider_id = game.external_id
        game.save(update_fields=["provider_id"])

    # 5. Create default CFB Pick'em Pool for every existing League
    pool_by_league = {}
    for league in League.objects.all():
        pool = Pool.objects.filter(league=league, sport=cfb_sport, pool_type="pickem").first()
        if not pool:
            pool = Pool.objects.create(
                league=league,
                sport=cfb_sport,
                pool_type="pickem",
                name="CFB Pick'em",
                is_active=league.is_active,
                season_opt_in_required=league.season_opt_in_required,
            )
        pool_by_league[league.pk] = pool

    # 6. Backfill pool FK on all pool-scoped models
    for model in (
        LeagueRules,
        LeagueGame,
        Pick,
        MemberPeriod,
        MemberSeason,
        MemberSeasonPayment,
        WeeklyPickPush,
    ):
        for league_id, pool in pool_by_league.items():
            model.objects.filter(league_id=league_id, pool__isnull=True).update(pool=pool)


def reverse_backfill(apps, schema_editor):
    Period = apps.get_model("cfb", "Period")
    for period in Period.objects.filter(start_at__isnull=False, end_at__isnull=False):
        period.start_date = period.start_at.astimezone(EASTERN_TZ).date()
        period.end_date = period.end_at.astimezone(EASTERN_TZ).date()
        period.save(update_fields=["start_date", "end_date"])


class Migration(migrations.Migration):

    dependencies = [
        ("cfb", "0036_multi_sport_schema"),
    ]

    operations = [
        migrations.RunPython(backfill_multi_sport, reverse_backfill),
    ]
