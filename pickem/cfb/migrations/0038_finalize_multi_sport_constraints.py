from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("cfb", "0037_backfill_multi_sport_data"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # 1. Tighten Season.sport to non-null & make (sport, year) unique
        migrations.AlterField(
            model_name="season",
            name="year",
            field=models.PositiveIntegerField(),
        ),
        migrations.AlterField(
            model_name="season",
            name="sport",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="seasons",
                to="cfb.sport",
            ),
        ),
        migrations.AlterField(
            model_name="season",
            name="teams_pulled",
            field=models.BooleanField(default=False, help_text="Teams data pulled from provider for this season"),
        ),
        migrations.AlterField(
            model_name="season",
            name="games_pulled",
            field=models.BooleanField(default=False, help_text="Games data pulled from provider for this season"),
        ),
        migrations.AlterModelOptions(
            name="season",
            options={"ordering": ["-year", "sport"]},
        ),
        migrations.AlterUniqueTogether(
            name="season",
            unique_together={("sport", "year")},
        ),
        migrations.AddIndex(
            model_name="season",
            index=models.Index(fields=["sport", "is_active"], name="cfb_season_sport_i_140da3_idx"),
        ),

        # 2. Tighten Period timestamps, drop start_date / end_date, update Meta & indexes
        migrations.AlterField(
            model_name="period",
            name="season",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="periods",
                to="cfb.season",
            ),
        ),
        migrations.AlterField(
            model_name="period",
            name="number",
            field=models.PositiveIntegerField(help_text="Numeric index of the period (e.g. week or round number)"),
        ),
        migrations.AlterField(
            model_name="period",
            name="season_type",
            field=models.CharField(default="regular", help_text="regular, postseason, tournament, etc.", max_length=32),
        ),
        migrations.AlterField(
            model_name="period",
            name="start_at",
            field=models.DateTimeField(),
        ),
        migrations.AlterField(
            model_name="period",
            name="end_at",
            field=models.DateTimeField(),
        ),
        migrations.RemoveField(
            model_name="period",
            name="start_date",
        ),
        migrations.RemoveField(
            model_name="period",
            name="end_date",
        ),
        migrations.AlterModelOptions(
            name="period",
            options={"ordering": ["season", "start_at", "number"]},
        ),
        migrations.AddIndex(
            model_name="period",
            index=models.Index(fields=["season", "number", "season_type"], name="cfb_period_season__b362b1_idx"),
        ),
        migrations.AddIndex(
            model_name="period",
            index=models.Index(fields=["season", "start_at", "end_at"], name="cfb_period_season__9183b7_idx"),
        ),

        # 3. Update Game, GameSpread, Ranking metadata & indexes
        migrations.AlterField(
            model_name="game",
            name="external_id",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text="ESPN event ID used for live score polling.",
                max_length=64,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="game",
            name="quarter",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Current in-game period number (quarter/half/OT)",
                null=True,
            ),
        ),
        migrations.AddIndex(
            model_name="game",
            index=models.Index(fields=["season", "period"], name="cfb_game_season__f088bb_idx"),
        ),
        migrations.AlterModelOptions(
            name="ranking",
            options={"ordering": ["season", "period", "poll", "rank"]},
        ),
        migrations.AlterUniqueTogether(
            name="ranking",
            unique_together={("season", "period", "season_type", "team", "poll")},
        ),
        migrations.AddIndex(
            model_name="ranking",
            index=models.Index(fields=["season", "period", "poll"], name="cfb_ranking_season__7f5a42_idx"),
        ),

        # 4. Tighten pool FKs to non-null & update unique constraints/indexes to pool scope
        migrations.AlterField(
            model_name="leaguerules",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="rules",
                to="cfb.pool",
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="drop_weeks",
            field=models.IntegerField(default=0, help_text="Number of periods/weeks to drop from the season"),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="pickable_games_per_week",
            field=models.IntegerField(default=10, help_text="Maximum number of games available for picking each period"),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="picks_per_week",
            field=models.IntegerField(default=0, help_text="Number of picks required per period (0 = must pick all available games)"),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="number_of_key_picks",
            field=models.IntegerField(default=1, help_text="Number of key picks allowed per period"),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="pick_reminder_emails_enabled",
            field=models.BooleanField(
                default=False,
                help_text="Email members who have not finished their picks before the period's first start time",
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="entry_fee",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                default=0.0,
                help_text="Entry fee for the pool",
                max_digits=10,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="weekly_payout_percent",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                default=0.0,
                help_text="Percentage of total pool allocated to period winners",
                max_digits=5,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="weekly_payout_structure",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="JSON structure defining percentage payout for each period position (e.g., {'1': 50, '2': 30, '3': 20})",
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="season_payout_last_percent",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                default=0.0,
                help_text="Optional: Percentage of season payout for most incorrect picks (drop periods applied; missed games do not count as incorrect)",
                max_digits=5,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="leaguerules",
            name="season_end_period",
            field=models.ForeignKey(
                blank=True,
                help_text="When this period's slate is final (or its end time has passed), the pool season is final and prize money can show on standings",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="cfb.period",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="leaguerules",
            unique_together={("pool", "season")},
        ),

        migrations.AlterField(
            model_name="leaguegame",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pool_games",
                to="cfb.pool",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="leaguegame",
            unique_together={("pool", "game")},
        ),
        migrations.AddIndex(
            model_name="leaguegame",
            index=models.Index(fields=["pool", "game"], name="cfb_leagueg_pool_id_ac7632_idx"),
        ),

        migrations.AlterField(
            model_name="pick",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="picks",
                to="cfb.pool",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="pick",
            unique_together={("pool", "game", "user")},
        ),
        migrations.AddIndex(
            model_name="pick",
            index=models.Index(fields=["pool", "user"], name="cfb_pick_pool_id_192a12_idx"),
        ),
        migrations.AddIndex(
            model_name="pick",
            index=models.Index(fields=["pool", "game"], name="cfb_pick_pool_id_caf4f5_idx"),
        ),

        migrations.AlterField(
            model_name="memberperiod",
            name="league",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="member_periods",
                to="cfb.league",
            ),
        ),
        migrations.AlterField(
            model_name="memberperiod",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="member_periods",
                to="cfb.pool",
            ),
        ),
        migrations.AlterField(
            model_name="memberperiod",
            name="period",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="member_periods",
                to="cfb.period",
            ),
        ),
        migrations.AlterField(
            model_name="memberperiod",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="member_periods",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterUniqueTogether(
            name="memberperiod",
            unique_together={("pool", "period", "user")},
        ),
        migrations.AddIndex(
            model_name="memberperiod",
            index=models.Index(fields=["league", "period"], name="cfb_memberp_league__30cb54_idx"),
        ),
        migrations.AddIndex(
            model_name="memberperiod",
            index=models.Index(fields=["league", "points"], name="cfb_memberp_league__9c6f49_idx"),
        ),
        migrations.AddIndex(
            model_name="memberperiod",
            index=models.Index(fields=["pool", "period"], name="cfb_memberp_pool_id_a6c37a_idx"),
        ),
        migrations.AddIndex(
            model_name="memberperiod",
            index=models.Index(fields=["pool", "points"], name="cfb_memberp_pool_id_0cfff6_idx"),
        ),

        migrations.AlterField(
            model_name="memberseason",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="season_standings",
                to="cfb.pool",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="memberseason",
            unique_together={("pool", "season", "user")},
        ),
        migrations.AddIndex(
            model_name="memberseason",
            index=models.Index(fields=["pool", "season"], name="cfb_members_pool_id_214542_idx"),
        ),
        migrations.AddIndex(
            model_name="memberseason",
            index=models.Index(fields=["pool", "points"], name="cfb_members_pool_id_850ab7_idx"),
        ),

        migrations.AlterField(
            model_name="memberseasonpayment",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="season_payments",
                to="cfb.pool",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="memberseasonpayment",
            unique_together={("pool", "season", "user")},
        ),

        migrations.AlterField(
            model_name="weeklypickpush",
            name="pool",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pick_pushes",
                to="cfb.pool",
            ),
        ),
        migrations.AddConstraint(
            model_name="weeklypickpush",
            constraint=models.UniqueConstraint(
                fields=("pool", "period", "subscription", "event"),
                name="unique_device_pool_period_event",
            ),
        ),
    ]
