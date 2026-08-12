"""Общая сериализация Video(+Analysis) в JSON — используется и обычными
ORM-эндпоинтами каталога, и обоими поисковыми эндпоинтами, чтобы карточка в
Mini App выглядела одинаково независимо от источника результата."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from catalog.models import Video


def thumb_url(thumb_path: str | None) -> str | None:
    if not thumb_path:
        return None
    return f"/thumbs/{Path(thumb_path).name}"


def video_card(video: Video) -> dict[str, Any]:
    analysis = getattr(video, "analysis", None)
    return {
        "id": video.id,
        "url": video.url,
        "platform": video.platform,
        "media_type": video.media_type,
        "status": video.status,
        "author": video.author,
        "added_at": video.added_at.isoformat(),
        "user_note": video.user_note,
        "thumb_url": thumb_url(video.thumb_path),
        "title": analysis.title if analysis else None,
        "summary": analysis.summary if analysis else None,
        "category": analysis.category if analysis else None,
        "content_type": analysis.content_type if analysis else None,
        "tags": (analysis.tags if analysis else []) or [],
    }


def search_hit_card(item: dict[str, Any]) -> dict[str, Any]:
    """Кандидат из bot.db.search_fts/search_fuzzy или из search_graph — уже
    словарь (asyncpg.Record/dict), не Django-модель, поэтому отдельный путь.

    asyncpg не декодирует jsonb сам: tags из db.search_fts/search_fuzzy
    приходит строкой (та же ситуация, что решает bot.graphs.search._candidate
    для AI-поиска) — здесь та же нормализация нужна и для обычного поиска.
    """
    tags = item.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except json.JSONDecodeError:
            tags = []
    return {
        "id": item["id"],
        "url": item["url"],
        "status": item.get("status"),
        "title": item.get("title") or "Без описания",
        "summary": item.get("summary"),
        "category": item.get("category"),
        "content_type": item.get("content_type"),
        "tags": tags,
        "reason": item.get("reason"),
        "score": item.get("score"),
    }
