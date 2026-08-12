"""Django ORM отражает существующие таблицы videos/analysis, которые
продолжают писать bot и worker через asyncpg (src/bot/db.py) — Django здесь
только читает через ORM; запись идёт через переиспользованные функции db.py
(см. catalog/mutations.py), чтобы не разойтись в семантике upsert/каскадов.

`search_tsv` (generated tsvector-колонка с кастомной конфигурацией
russian_hs) сюда намеренно не включена: Django ничего не знает о ней и не
пытается ей управлять, вся работа с ней — raw SQL в bot.db.search_fts.
"""

from __future__ import annotations

from django.db import models
from django.db.models.functions import Now

STATUS_CHOICES = [("ok", "ok"), ("partial", "partial"), ("failed", "failed")]
PLATFORM_CHOICES = [("instagram", "instagram"), ("tiktok", "tiktok")]
MEDIA_TYPE_CHOICES = [("video", "video"), ("photo", "photo"), ("carousel", "carousel")]


class Video(models.Model):
    id = models.BigAutoField(primary_key=True)
    shortcode = models.TextField()
    url = models.TextField()
    tg_user_id = models.BigIntegerField()
    author = models.TextField(null=True, blank=True)
    duration_sec = models.FloatField(null=True, blank=True)
    posted_at = models.DateField(null=True, blank=True)
    caption = models.TextField(null=True, blank=True)
    transcript = models.TextField(null=True, blank=True)
    thumb_path = models.TextField(null=True, blank=True)
    asr_seconds = models.FloatField(default=0)
    status = models.TextField(choices=STATUS_CHOICES, default="partial")
    added_at = models.DateTimeField(db_default=Now())
    platform = models.TextField(choices=PLATFORM_CHOICES, default="instagram")
    media_type = models.TextField(choices=MEDIA_TYPE_CHOICES, default="video")
    user_note = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "videos"
        constraints = [
            models.UniqueConstraint(
                fields=["platform", "shortcode"], name="videos_platform_shortcode_key"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["ok", "partial", "failed"]),
                name="videos_status_check",
            ),
            models.CheckConstraint(
                condition=models.Q(platform__in=["instagram", "tiktok"]),
                name="videos_platform_check",
            ),
            models.CheckConstraint(
                condition=models.Q(media_type__in=["video", "photo", "carousel"]),
                name="videos_media_type_check",
            ),
        ]
        indexes = [
            models.Index(fields=["tg_user_id", "-added_at"], name="videos_user_added_idx"),
            models.Index(
                fields=["added_at"],
                name="videos_asr_month_idx",
                condition=models.Q(asr_seconds__gt=0),
            ),
        ]

    def __str__(self) -> str:
        return f"{self.platform}:{self.shortcode}"


class Analysis(models.Model):
    # db_constraint=False: Django эмулирует on_delete=CASCADE в Python (через
    # сигналы), а не через ON DELETE CASCADE в самой БД — а bot.db.delete_video
    # делает сырой `DELETE FROM videos ...` и полагается именно на каскад
    # уровня СУБД. Реальный FK с ON DELETE CASCADE создаётся отдельным RunSQL
    # в миграции (совпадает по имени с уже существующим на проде —
    # analysis_video_id_fkey).
    video = models.OneToOneField(
        Video, primary_key=True, db_column="video_id", on_delete=models.CASCADE,
        related_name="analysis", db_constraint=False,
    )
    title = models.TextField(null=True, blank=True)
    summary = models.TextField(null=True, blank=True)
    category = models.TextField(null=True, blank=True)
    content_type = models.TextField(null=True, blank=True)
    tags = models.JSONField(default=list)
    entities = models.JSONField(default=list)
    synonyms = models.JSONField(default=list)
    language = models.TextField(null=True, blank=True)
    has_speech = models.BooleanField(null=True)
    model = models.TextField(null=True, blank=True)
    analyzed_at = models.DateTimeField(db_default=Now())
    search_blob = models.TextField(default="")

    class Meta:
        db_table = "analysis"
        indexes = [models.Index(fields=["category"], name="analysis_category_idx")]

    def __str__(self) -> str:
        return self.title or f"analysis:{self.video_id}"
