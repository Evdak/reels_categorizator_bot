"""Запись в videos/analysis идёт не через Django ORM, а через уже
существующие асинхронные функции bot.db — то же самое SQL, что используют
бот и воркер, просто из третьего процесса (см. план: избегаем расхождения
семантики upsert/каскадов между ORM и asyncpg)."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods

from bot import db as bot_db
from catalog.models import Video


async def delete_video_by_id(request: HttpRequest, video_id: int) -> JsonResponse:
    await bot_db.init_pool()
    deleted = await bot_db.delete_video(video_id, request.tg_user_id)
    if deleted is None:
        return JsonResponse({"error": "not_found"}, status=404)

    thumb = deleted["thumb_path"]
    if thumb:
        with contextlib.suppress(OSError):
            Path(thumb).unlink(missing_ok=True)

    return JsonResponse({"id": deleted["id"], "deleted": True})


@require_http_methods(["PATCH"])
async def edit_note(request: HttpRequest, video_id: int) -> JsonResponse:
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid_json"}, status=400)

    note = (payload.get("note") or "").strip()
    if not note:
        return JsonResponse({"error": "note обязателен"}, status=400)

    # attach_note в bot.db не проверяет владельца (единственный текущий
    # вызывающий — ingest-граф — гарантирует это иначе). video_id здесь
    # приходит от недоверенного клиента Mini App, поэтому владельца
    # проверяем сами, до вызова attach_note.
    owned = await Video.objects.filter(id=video_id, tg_user_id=request.tg_user_id).aexists()
    if not owned:
        return JsonResponse({"error": "not_found"}, status=404)

    await bot_db.init_pool()
    await bot_db.attach_note(video_id, note)
    return JsonResponse({"id": video_id, "user_note": note})
