from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("cfb", "0035_slate_push_alerts"),
    ]

    operations = [
        # 1. Create Sport and Pool models
        migrations.CreateModel(
            name="Sport",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.SlugField(max_length=32, unique=True)),
                ("name", models.CharField(max_length=64)),
                ("short_name", models.CharField(max_length=16)),
                ("icon", models.CharField(default="fa-trophy", max_length=64)),
                (
                    "data_provider",
                    models.CharField(
                        default="cfbd",
                        help_text="Data provider key (e.g. 'cfbd', 'cbbd').",
                        max_length=32,
                    ),
                ),
                (
                    "espn_sport_path",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="ESPN API sport/league path (e.g. 'football/college-football').",
                        max_length=128,
                    ),
                ),
                (
                    "espn_groups",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Optional ESPN scoreboard groups parameter (e.g. '50' for D1 CBB).",
                        max_length=32,
                    ),
                ),
                (
                    "period_unit",
                    models.CharField(
                        default="week",
                        help_text="Default schedule period unit (e.g. 'week', 'round', 'day').",
                        max_length=32,
                    ),
                ),
                (
                    "game_period_unit",
                    models.CharField(
                        choices=[
                            ("quarter", "Quarter"),
                            ("half", "Half"),
                            ("period", "Period"),
                            ("inning", "Inning"),
                        ],
                        default="quarter",
                        max_length=16,
                    ),
                ),
                (
                    "regular_periods",
                    models.PositiveSmallIntegerField(
                        default=4,
                        help_text="Number of regulation periods in a game (4 for football, 2 for college basketball).",
                    ),
                ),
                ("is_active", models.BooleanField(default=True)),
            ],
            options={
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="Pool",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "pool_type",
                    models.CharField(
                        choices=[
                            ("pickem", "Pick'em"),
                            ("bracket", "Bracket Challenge"),
                            ("survivor", "Survivor"),
                        ],
                        default="pickem",
                        max_length=24,
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Display name for this pool (e.g. 'CFB Pick\\'em', 'March Madness Bracket').",
                        max_length=100,
                    ),
                ),
                ("is_active", models.BooleanField(default=True)),
                (
                    "season_opt_in_required",
                    models.BooleanField(
                        default=False,
                        help_text="Set when a new season starts for this pool's sport.",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "league",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="pools",
                        to="cfb.league",
                    ),
                ),
                (
                    "sport",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="pools",
                        to="cfb.sport",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
            },
        ),
        migrations.AddIndex(
            model_name="pool",
            index=models.Index(fields=["league", "is_active"], name="cfb_pool_league__258e93_idx"),
        ),
        migrations.AddIndex(
            model_name="pool",
            index=models.Index(fields=["sport", "pool_type"], name="cfb_pool_sport_i_c23ec3_idx"),
        ),

        # 2. Drop old unique constraint on WeeklyPickPush before field renames
        migrations.RemoveConstraint(
            model_name="weeklypickpush",
            name="unique_device_week_event",
        ),

        # 3. Drop indexes referencing week fields before renaming Week -> Period and week -> period
        migrations.RemoveIndex(
            model_name="week",
            name="cfb_week_season__cf0a50_idx",
        ),
        migrations.RemoveIndex(
            model_name="game",
            name="cfb_game_season__6dd8b3_idx",
        ),
        migrations.RemoveIndex(
            model_name="ranking",
            name="cfb_ranking_season__75741c_idx",
        ),
        migrations.RemoveIndex(
            model_name="memberweek",
            name="cfb_memberw_league__e3fde4_idx",
        ),
        migrations.RemoveIndex(
            model_name="memberweek",
            name="cfb_memberw_league__e412aa_idx",
        ),

        # 4. Rename Week -> Period and MemberWeek -> MemberPeriod
        migrations.RenameModel(
            old_name="Week",
            new_name="Period",
        ),
        migrations.RenameModel(
            old_name="MemberWeek",
            new_name="MemberPeriod",
        ),

        # 5. Rename week FK fields -> period (and season_end_week -> season_end_period)
        migrations.RenameField(
            model_name="game",
            old_name="week",
            new_name="period",
        ),
        migrations.RenameField(
            model_name="gamespread",
            old_name="week",
            new_name="period",
        ),
        migrations.RenameField(
            model_name="ranking",
            old_name="week",
            new_name="period",
        ),
        migrations.RenameField(
            model_name="leaguerules",
            old_name="season_end_week",
            new_name="season_end_period",
        ),
        migrations.RenameField(
            model_name="memberperiod",
            old_name="week",
            new_name="period",
        ),
        migrations.RenameField(
            model_name="weeklypickpush",
            old_name="week",
            new_name="period",
        ),

        # 6. Add generic Period fields (timestamps nullable until data backfill)
        migrations.AddField(
            model_name="period",
            name="period_type",
            field=models.CharField(
                choices=[
                    ("week", "Week"),
                    ("round", "Round"),
                    ("day", "Day"),
                    ("stage", "Stage"),
                ],
                default="week",
                help_text="Kind of period: week, round, day, or stage",
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="period",
            name="name",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Optional display name (e.g. 'Week 8', 'Round of 64', 'Sweet 16')",
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="period",
            name="description",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Describes whether this period is a 'week', 'round', or specific stage",
                max_length=255,
            ),
        ),
        migrations.AddField(
            model_name="period",
            name="start_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="period",
            name="end_at",
            field=models.DateTimeField(null=True, blank=True),
        ),

        # 7. Add nullable sport FK to Season (backfilled in 0037)
        migrations.AddField(
            model_name="season",
            name="sport",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="seasons",
                to="cfb.sport",
            ),
        ),

        # 8. Add nullable pool FK to pool-scoped models (backfilled in 0037)
        migrations.AddField(
            model_name="leaguerules",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="rules",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="leaguerules",
            name="pool_config",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Optional pool-type-specific settings (e.g. bracket scoring or survivor rules).",
            ),
        ),
        migrations.AddField(
            model_name="leaguegame",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pool_games",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="pick",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="picks",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="memberperiod",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="member_periods",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="memberseason",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="season_standings",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="memberseasonpayment",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="season_payments",
                to="cfb.pool",
            ),
        ),
        migrations.AddField(
            model_name="weeklypickpush",
            name="pool",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pick_pushes",
                to="cfb.pool",
            ),
        ),

        # 9. Add generic / tournament / multi-sport fields to Team and Game
        migrations.AddField(
            model_name="team",
            name="external_id",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text="Provider-specific team ID (CFBD, CBBD, etc.).",
                max_length=64,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="provider_id",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text="Data provider game ID (e.g. CBBD or CFBD game ID).",
                max_length=64,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="home_seed",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="game",
            name="away_seed",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="game",
            name="tournament",
            field=models.CharField(
                blank=True,
                db_index=True,
                default="",
                help_text="Tournament name/code (e.g. 'NCAA', 'NIT', 'CFP').",
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="tournament_round",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Round label (e.g. 'First Four', 'Round of 64', 'Sweet 16', 'Final Four').",
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="tournament_region",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Bracket region (e.g. 'East', 'West', 'South', 'Midwest').",
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="bracket_slot",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Optional slot key for bracket tree linkage.",
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="game_notes",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="game",
            name="period_label",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Formatted live period label (e.g. 'Q1', '1H', '2H', 'OT', 'Halftime').",
                max_length=24,
            ),
        ),
        migrations.AddField(
            model_name="game",
            name="sport_data",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Extensible sport-specific live state and metadata.",
            ),
        ),
    ]
