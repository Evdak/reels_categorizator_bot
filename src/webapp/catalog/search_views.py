"""Два раздельных поисковых эндпоинта — как две кнопки в Mini App:

- /api/search/plain/ — без LLM, bot.db.search_fts + bot.db.search_fuzzy,
  тот же движок, что у полнотекстового поиска бота, но без expand/rerank.
- /api/search/ai/    — переиспользует целиком bot.graphs.search.search_graph
  (expand → fts → fuzzy → full_index → rerank → format), включая обращения
  к GigaChat — то же самое, что видит пользователь в чате бота.
"""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from bot import db as bot_db
from bot.graphs.search import _fallback_keywords, search_graph
from catalog.serialization import search_hit_card

PLAIN_FTS_LIMIT = 30
PLAIN_FUZZY_LIMIT = 15
PLAIN_MIN_CANDIDATES = 5


@require_GET
async def search_plain(request: HttpRequest) -> JsonResponse:
    query = (request.GET.get("q") or "").strip()
    if not query:
        return JsonResponse({"error": "q обязателен"}, status=400)
    category = request.GET.get("category") or None

    await bot_db.init_pool()
    tsquery = " or ".join(_fallback_keywords(query)) or query
    rows = await bot_db.search_fts(
        request.tg_user_id, tsquery, category=category, limit=PLAIN_FTS_LIMIT
    )

    source = "fts"
    if len(rows) < PLAIN_MIN_CANDIDATES:
        fuzzy_rows = await bot_db.search_fuzzy(
            request.tg_user_id, _fallback_keywords(query), limit=PLAIN_FUZZY_LIMIT
        )
        known = {row["id"] for row in rows}
        extra = [row for row in fuzzy_rows if row["id"] not in known]
        if extra:
            source = "fuzzy"
        rows = list(rows) + extra

    return JsonResponse(
        {"source": source, "results": [search_hit_card(row) for row in rows]}
    )


@require_GET
async def search_ai(request: HttpRequest) -> JsonResponse:
    query = (request.GET.get("q") or "").strip()
    if not query:
        return JsonResponse({"error": "q обязателен"}, status=400)

    await bot_db.init_pool()
    state = await search_graph.ainvoke({"query": query, "tg_user_id": request.tg_user_id})

    return JsonResponse(
        {
            "source": state.get("source"),
            "degraded": state.get("degraded") or [],
            "total_found": state.get("total_found", 0),
            "results": [search_hit_card(item) for item in state.get("results") or []],
        }
    )
