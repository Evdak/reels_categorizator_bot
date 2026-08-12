# Baseline-миграция, отражающая финальную (пост-005) схему videos/analysis,
# плюс RunSQL-блоки для того, что Django ORM не моделирует: расширения и
# text-search конфигурация russian_hs, generated-колонка search_tsv (её
# GIN-индекс), таблицы jobs/llm_usage (принадлежат боту/воркеру, Django их
# не читает и не пишет).
#
# На проде эта миграция применяется через `migrate catalog --fake` —
# схема там уже создана старым SQL-раннером (см. src/bot/db.py). `--fake`
# нужен вместо `--fake-initial`, потому что тот не умеет распознавать
# «CREATE TABLE jobs уже выполнялся» для RunSQL-операций (см. план).
# На чистой БД (например, для тестов) миграция создаёт всё с нуля —
# проверено вручную на одноразовом Postgres-контейнере.

import django.db.models.deletion
import django.db.models.functions.datetime
from django.db import migrations, models

# Копия преамбулы migrations/001_init.sql: расширения + словарь/конфигурация
# полнотекстового поиска для русского на hunspell (встроенный snowball не
# справляется с беглой гласной: 'кошка'/'кошек'). Словарь ru_ru.{affix,dict}
# доставляется образом (docker/postgres/Dockerfile) — на управляемом Postgres
# без него этот блок не сработает.
SEARCH_CONFIG_SQL = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS vector;

DO $$ BEGIN
    CREATE TEXT SEARCH DICTIONARY russian_hunspell (
        TEMPLATE  = ispell,
        DictFile  = ru_ru,
        AffFile   = ru_ru,
        StopWords = russian
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TEXT SEARCH CONFIGURATION russian_hs (COPY = russian);
    ALTER TEXT SEARCH CONFIGURATION russian_hs
        ALTER MAPPING FOR word, hword, hword_part
        WITH russian_hunspell, russian_stem;
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
"""

# Generated-колонка не декларируется в Django-модели Analysis (см.
# catalog/models.py) — вся работа с ней идёт через raw SQL в bot.db.search_fts.
SEARCH_TSV_SQL = """
ALTER TABLE analysis ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS
    (to_tsvector('russian_hs', coalesce(search_blob, ''))) STORED;
CREATE INDEX analysis_tsv_idx  ON analysis USING GIN (search_tsv);
CREATE INDEX analysis_trgm_idx ON analysis USING GIN (search_blob gin_trgm_ops);
"""

# Analysis.video объявлен с db_constraint=False (см. catalog/models.py) —
# Django эмулирует on_delete=CASCADE в Python, а не в СУБД, а
# bot.db.delete_video делает сырой DELETE FROM videos и полагается на
# каскад именно уровня БД. Имя совпадает с уже существующим на проде.
ANALYSIS_FK_SQL = """
ALTER TABLE analysis ADD CONSTRAINT analysis_video_id_fkey
    FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE;
"""

# jobs/llm_usage верны дословно migrations/001_init.sql и 002_llm_usage.sql —
# без моделей Django, эти таблицы принадлежат исключительно боту/воркеру.
JOBS_AND_USAGE_SQL = """
CREATE TABLE jobs (
    id                   BIGSERIAL PRIMARY KEY,
    url                  TEXT NOT NULL,
    tg_user_id           BIGINT NOT NULL,
    tg_chat_id           BIGINT NOT NULL,
    progress_message_id  BIGINT,
    state                TEXT NOT NULL DEFAULT 'queued'
                         CHECK (state IN ('queued', 'running', 'done', 'failed')),
    stage                TEXT,
    attempts             INT NOT NULL DEFAULT 0,
    last_error           TEXT,
    thread_id            TEXT,
    video_id             BIGINT REFERENCES videos(id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at           TIMESTAMPTZ,
    finished_at          TIMESTAMPTZ,
    note                 TEXT
);
CREATE INDEX jobs_queue_idx ON jobs (created_at) WHERE state = 'queued';
CREATE INDEX jobs_stale_idx ON jobs (claimed_at) WHERE state = 'running';

CREATE TABLE llm_usage (
    id             BIGSERIAL PRIMARY KEY,
    model          TEXT NOT NULL,
    label          TEXT NOT NULL,
    input_tokens   INT NOT NULL DEFAULT 0,
    output_tokens  INT NOT NULL DEFAULT 0,
    elapsed_sec    REAL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX llm_usage_created_idx ON llm_usage (created_at);
"""


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.RunSQL(sql=SEARCH_CONFIG_SQL, reverse_sql=migrations.RunSQL.noop),
        migrations.CreateModel(
            name="Video",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("shortcode", models.TextField()),
                ("url", models.TextField()),
                ("tg_user_id", models.BigIntegerField()),
                ("author", models.TextField(blank=True, null=True)),
                ("duration_sec", models.FloatField(blank=True, null=True)),
                ("posted_at", models.DateField(blank=True, null=True)),
                ("caption", models.TextField(blank=True, null=True)),
                ("transcript", models.TextField(blank=True, null=True)),
                ("thumb_path", models.TextField(blank=True, null=True)),
                ("asr_seconds", models.FloatField(default=0)),
                (
                    "status",
                    models.TextField(
                        choices=[("ok", "ok"), ("partial", "partial"), ("failed", "failed")],
                        default="partial",
                    ),
                ),
                (
                    "added_at",
                    models.DateTimeField(db_default=django.db.models.functions.datetime.Now()),
                ),
                (
                    "platform",
                    models.TextField(
                        choices=[("instagram", "instagram"), ("tiktok", "tiktok")],
                        default="instagram",
                    ),
                ),
                (
                    "media_type",
                    models.TextField(
                        choices=[
                            ("video", "video"),
                            ("photo", "photo"),
                            ("carousel", "carousel"),
                        ],
                        default="video",
                    ),
                ),
                ("user_note", models.TextField(blank=True, null=True)),
            ],
            options={"db_table": "videos"},
        ),
        migrations.CreateModel(
            name="Analysis",
            fields=[
                (
                    "video",
                    models.OneToOneField(
                        db_column="video_id",
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="analysis",
                        serialize=False,
                        to="catalog.video",
                    ),
                ),
                ("title", models.TextField(blank=True, null=True)),
                ("summary", models.TextField(blank=True, null=True)),
                ("category", models.TextField(blank=True, null=True)),
                ("content_type", models.TextField(blank=True, null=True)),
                ("tags", models.JSONField(default=list)),
                ("entities", models.JSONField(default=list)),
                ("synonyms", models.JSONField(default=list)),
                ("language", models.TextField(blank=True, null=True)),
                ("has_speech", models.BooleanField(null=True)),
                ("model", models.TextField(blank=True, null=True)),
                (
                    "analyzed_at",
                    models.DateTimeField(db_default=django.db.models.functions.datetime.Now()),
                ),
                ("search_blob", models.TextField(default="")),
            ],
            options={"db_table": "analysis"},
        ),
        migrations.RunSQL(sql=SEARCH_TSV_SQL, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(sql=ANALYSIS_FK_SQL, reverse_sql=migrations.RunSQL.noop),
        migrations.AddIndex(
            model_name="video",
            index=models.Index(
                fields=["tg_user_id", "-added_at"], name="videos_user_added_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="video",
            index=models.Index(
                condition=models.Q(("asr_seconds__gt", 0)),
                fields=["added_at"],
                name="videos_asr_month_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.UniqueConstraint(
                fields=("platform", "shortcode"), name="videos_platform_shortcode_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["ok", "partial", "failed"])),
                name="videos_status_check",
            ),
        ),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.CheckConstraint(
                condition=models.Q(("platform__in", ["instagram", "tiktok"])),
                name="videos_platform_check",
            ),
        ),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.CheckConstraint(
                condition=models.Q(("media_type__in", ["video", "photo", "carousel"])),
                name="videos_media_type_check",
            ),
        ),
        migrations.AddIndex(
            model_name="analysis",
            index=models.Index(fields=["category"], name="analysis_category_idx"),
        ),
        migrations.RunSQL(sql=JOBS_AND_USAGE_SQL, reverse_sql=migrations.RunSQL.noop),
    ]
