"""LangGraph-пайплайн поиска по коллекции.

    expand → fts → [fuzzy] → [full_index] → rerank → format

Два обращения к модели: разобрать запрос (дешёвая) и отсортировать кандидатов
(сильная — GigaChat-2-Lite не удерживает нюансы вроде «сущность из запроса
упомянута, но не главная тема видео», см. RERANK_PROMPT). Отбор кандидатов
делает Postgres — тащить в модель всю коллекцию и дорого, и незачем.

Поиск не имеет права ответить ошибкой. Отказ GigaChat на любом из двух шагов
переводит пайплайн на резервный путь: запрос разбирается вручную, порядок
берётся из ранга Postgres. Выдача становится хуже, но она есть — а «сервис
недоступен» на запрос «где там было про Китай» бесполезен.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Literal, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph

from bot import db, llm
from bot.analysis import STRUCTURED_METHOD
from bot.config import settings
from bot.schemas import (
    ANY_CATEGORY,
    Category,
    RerankResult,
    SearchQuery,
    clip,
)

log = logging.getLogger(__name__)

# Сколько кандидатов считаем достаточным, чтобы не добирать нечётким поиском.
MIN_CANDIDATES = 5
FTS_LIMIT = 30
FUZZY_LIMIT = 15
# Порог word_similarity. 0.45 подобран так, чтобы «кошэк» ловилось, а случайное
# совпадение трёх букв — нет.
FUZZY_THRESHOLD = 0.45
INDEX_LIMIT = 200
# Сколько кандидатов уходит в модель. Тридцать записей с пересказами — это уже
# около 3000 токенов на запрос, а дальше растёт только цена, не качество.
RERANK_LIMIT = 20
# Пересказ кандидата в промпте: два предложения помещаются, лишнее не нужно.
CANDIDATE_SUMMARY_CHARS = 200
# Строка «почему подходит» в карточке.
REASON_CHARS = 90
# Ниже этой оценки видео в выдачу не попадает.
MIN_SCORE = 4
MAX_RESULTS = 5

# Перечень тем идёт в промпт текстом, хотя он уже есть в JSON Schema как enum.
# Схема ограничивает декодирование, но моделью как инструкция не читается (Фаза 3),
# и без списка в промпте выбор темы был по сути случайным: на «корм для кошек»
# GigaChat-2 уверенно отвечал «красота». Собирается из Category, чтобы таксономия
# не разошлась с базой.
CATEGORY_LIST = ", ".join(f"«{item.value}»" for item in Category)

EXPAND_PROMPT = f"""\
Ты готовишь поисковый запрос к личному архиву коротких видео.

Тебе дают фразу, которой человек описывает видео по памяти. Верни слова, по
которым это видео стоит искать, и тему запроса.

Правила:
• keywords — от 3 до 10 слов и коротких словосочетаний в именительном падеже.
  Включи слова из запроса (кроме служебных вроде «найди», «видео», «про») и
  добавь синонимы и близкие по смыслу: «корм» → «питание», «еда для кошек».
• Морфологию не разворачивай: падежи и числа поиск сводит сам. «кошек» и
  «кошками» — одно и то же слово, дважды писать не нужно.
• Ничего не выдумывай сверх темы запроса. Не добавляй марки и названия, которых
  в запросе нет: они сузят поиск до случайного видео.
• category — тема запроса одним значением из списка: {CATEGORY_LIST} или «любая».
  Ставь «любая», если тема не очевидна из запроса: ошибочная тема хуже, чем её
  отсутствие. Подгонять под ближайшую не нужно.
• Пиши по-русски, даже если запрос на другом языке.
"""

RERANK_PROMPT = """\
Ты выбираешь из списка видео те, что отвечают на запрос владельца архива.

Правила:
• Оценивай по смыслу запроса, а не по совпадению слов. Видео про выбор шин не
  подходит на запрос про корм, даже если в обоих есть слово «обзор».
• Если в запросе названа конкретная сущность — место, бренд, человек
  («видео про Вьетнам», «что там было у X») — достаточно, что она реально
  фигурирует в видео, необязательно как главная тема. «Новые правила
  торговли криптовалютой во Вьетнаме» — подходящий ответ на «видео про
  Вьетнам», хотя по сути видео про финансы, а Вьетнам — место действия.
• Оценка от 0 до 10: 8-10 — это именно то, что искали; 5-7 — по теме, но не
  точно (в том числе когда сущность из запроса упомянута, но не центральна);
  0-4 — не подходит.
• Не подходящие видео в ответ не включай вовсе. Пустой список — нормальный
  ответ, если в списке нет ничего по теме. Не подтягивай ближайшее только чтобы
  что-нибудь вернуть.
• id бери из списка как есть, не придумывай новые.
• reason — до 10 слов, по-русски, чем именно видео отвечает на запрос. Не
  пересказывай название целиком.
• Первым ставь самое подходящее.
"""

# Служебные слова запроса. Postgres отбрасывает предлоги и союзы сам, но
# «найди», «видео» и «покажи» для него полноценные слова: по ним поиск начал бы
# выдавать всё, где модель написала «в видео автор показывает».
QUERY_STOPWORDS = frozenset(
    """
    найди найти найдите поищи ищи покажи показать посмотреть где какой какая какое
    какие который которое что чего это этот эта эти тот та то там был была было были
    мне мой моя мои про рилс рилсы видео ролик ролики штука вообще ещё еще типа
    """.split()
)


class SearchState(TypedDict, total=False):
    # Вход
    query: str
    tg_user_id: int

    # Заполняется по ходу
    keywords: list[str]
    category: str
    candidates: list[dict[str, Any]]
    # Каким путём набраны кандидаты: fts | fuzzy | full_index. Влияет на текст
    # ответа — «нашёл по словам» и «точных совпадений нет» это разные ситуации.
    source: str
    # Этапы, прошедшие без модели: expand и/или rerank. Список, а не флаг:
    # отказ на расширении и отказ на ранжировании портят выдачу по-разному, и
    # пользователю про них надо сказать разное.
    degraded: list[str]

    # Результат
    results: list[dict[str, Any]]
    # Сколько всего подошло: в чат идут не все, а первые MAX_RESULTS.
    total_found: int


def _fallback_keywords(query: str) -> list[str]:
    """Ключевые слова без модели: выкидываем служебные слова и короткие."""
    words = re.findall(r"[\w-]+", query.lower())
    keywords: list[str] = []
    for word in words:
        if len(word) > 2 and word not in QUERY_STOPWORDS and word not in keywords:
            keywords.append(word)
    # Ничего не осталось (запрос вроде «где то видео») — ищем по исходным словам,
    # пустой tsquery не найдёт вообще ничего.
    return keywords[:10] or [w for w in words if len(w) > 2][:10]


async def node_expand(state: SearchState) -> SearchState:
    """Превращает фразу человека в набор слов и тему."""
    query = state["query"]
    parsed: SearchQuery | None = None

    try:
        model = llm.cheap_model().with_structured_output(
            SearchQuery, method=STRUCTURED_METHOD, include_raw=True
        )
        started = time.monotonic()
        result = await model.ainvoke(
            [SystemMessage(content=EXPAND_PROMPT), HumanMessage(content=query)]
        )
        await llm.log_usage(
            result.get("raw"),
            model=settings.gigachat_model_cheap,
            label="Разбор запроса",
            elapsed=time.monotonic() - started,
        )
        parsed = result.get("parsed")
        if parsed is None:
            log.warning("Запрос не разобрался по схеме: %s", result.get("parsing_error"))
    except Exception as exc:  # noqa: BLE001 — любой отказ модели переводит на резервный путь
        log.warning("Расширение запроса не удалось (%s), беру слова из запроса", exc)

    if parsed is None or not parsed.keywords:
        return {
            **state,
            "keywords": _fallback_keywords(query),
            "category": ANY_CATEGORY,
            "degraded": ["expand"],
        }

    log.info(
        "Запрос «%s» → %s, тема %s",
        query, parsed.keywords, parsed.category.value,
    )
    return {**state, "keywords": parsed.keywords, "category": parsed.category.value}


def _tsquery(keywords: list[str]) -> str:
    """Собирает выражение для websearch_to_tsquery.

    Слова соединяются через `or`: требовать все сразу (поведение по умолчанию)
    значит не найти ничего, стоит модели добавить одно лишнее слово. Внутри
    словосочетания пробел остаётся `and`, то есть «еда для кошек or корм» — это
    «(еда и кошек) или корм», что и нужно.
    """
    return " or ".join(keywords)


def _candidate(row: Any, *, via: str) -> dict[str, Any]:
    """Строка из БД → кандидат. JSONB asyncpg отдаёт строкой, разбираем здесь.

    `via` — каким этапом кандидат найден. Нужен для честной оговорки в ответе:
    «нашёл с поправкой на опечатки» уместно только если такая запись реально
    попала в выдачу, а нечёткий добор запускается и просто на бедном совпадении.
    """
    tags = row["tags"]
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except json.JSONDecodeError:
            tags = []
    return {
        "id": row["id"],
        "url": row["url"],
        "status": row["status"],
        "title": row["title"],
        "summary": row["summary"],
        "category": row["category"],
        "content_type": row["content_type"],
        "tags": tags or [],
        "score": float(row["score"] or 0.0),
        "via": via,
    }


async def node_fts(state: SearchState) -> SearchState:
    keywords = state.get("keywords") or []
    category = state.get("category") or ANY_CATEGORY
    rows = await db.search_fts(
        state["tg_user_id"],
        _tsquery(keywords),
        category=None if category == ANY_CATEGORY else category,
        limit=FTS_LIMIT,
    )
    log.info("Полнотекстовый поиск: %s кандидатов", len(rows))
    return {
        **state,
        "candidates": [_candidate(row, via="fts") for row in rows],
        "source": "fts",
    }


def route_after_fts(state: SearchState) -> Literal["fuzzy", "rerank"]:
    return "rerank" if len(state.get("candidates") or []) >= MIN_CANDIDATES else "fuzzy"


async def node_fuzzy(state: SearchState) -> SearchState:
    """Добирает кандидатов по опечаткам — точные совпадения уже не помогли."""
    rows = await db.search_fuzzy(
        state["tg_user_id"],
        state.get("keywords") or [],
        threshold=FUZZY_THRESHOLD,
        limit=FUZZY_LIMIT,
    )
    candidates = list(state.get("candidates") or [])
    known = {item["id"] for item in candidates}
    added = [_candidate(row, via="fuzzy") for row in rows if row["id"] not in known]
    log.info("Нечёткий добор: +%s кандидатов", len(added))

    return {**state, "candidates": candidates + added}


def route_after_fuzzy(state: SearchState) -> Literal["full_index", "rerank"]:
    return "rerank" if state.get("candidates") else "full_index"


async def node_full_index(state: SearchState) -> SearchState:
    """Ноль кандидатов: отдаём модели всю коллекцию компактным списком.

    Дешёвый и надёжный фолбэк — поиск не отвечает пустотой из-за того, что
    человек сформулировал не теми словами, какими описано видео.
    """
    rows = await db.collection_index(state["tg_user_id"], limit=INDEX_LIMIT)
    log.info("Фолбэк по всей коллекции: %s записей", len(rows))
    return {
        **state,
        "candidates": [_candidate(row, via="full_index") for row in rows],
        "source": "full_index",
    }


def route_after_index(state: SearchState) -> Literal["rerank", "__end__"]:
    # Коллекция пуста — ранжировать нечего, а запрос к модели был бы платой за
    # заведомо пустой ответ.
    return "rerank" if state.get("candidates") else END


def _describe_candidates(candidates: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in candidates:
        head = f"id {item['id']}: {item['title'] or 'без названия'}"
        meta = " / ".join(filter(None, [item.get("category"), item.get("content_type")]))
        if meta:
            head += f" [{meta}]"
        lines.append(head)
        summary = clip(item.get("summary"), CANDIDATE_SUMMARY_CHARS)
        if summary:
            lines.append(f"  {summary}")
        if item.get("tags"):
            lines.append(f"  теги: {', '.join(item['tags'][:8])}")
    return "\n".join(lines)


async def node_rerank(state: SearchState) -> SearchState:
    """Модель выбирает из кандидатов подходящие и объясняет выбор."""
    candidates = (state.get("candidates") or [])[:RERANK_LIMIT]
    by_id = {item["id"]: item for item in candidates}

    text = (
        f"ЗАПРОС: {state['query']}\n\n"
        f"ВИДЕО В АРХИВЕ:\n{_describe_candidates(candidates)}"
    )

    hits: list[Any] = []
    # Пустой ответ модели и отказ модели — разные вещи, и путать их нельзя:
    # проверено на живом запросе «как приготовить борщ». Борща в коллекции нет,
    # нечёткий добор принёс пасту (совпало слово «рецепт»), модель честно вернула
    # пустой список — а выдача показала пасту и соврала, что GigaChat не ответил.
    answered = False
    try:
        # Сильная модель, не cheap_model(): ранжирование по смыслу — как раз
        # тот нюанс, который GigaChat-2-Lite игнорировал (см. докстринг файла).
        model = llm.vision_model().with_structured_output(
            RerankResult, method=STRUCTURED_METHOD, include_raw=True
        )
        started = time.monotonic()
        result = await model.ainvoke(
            [SystemMessage(content=RERANK_PROMPT), HumanMessage(content=text)]
        )
        await llm.log_usage(
            result.get("raw"),
            model=settings.gigachat_model_vision,
            label=f"Ранжирование {len(candidates)} кандидатов",
            elapsed=time.monotonic() - started,
        )
        parsed = result.get("parsed")
        if parsed is None:
            log.warning("Ранжирование не разобралось по схеме: %s", result.get("parsing_error"))
        else:
            answered = True
            hits = parsed.hits
    except Exception as exc:  # noqa: BLE001 — без ранжирования отдаём порядок Postgres
        log.warning("Ранжирование не удалось (%s), отдаю порядок Postgres", exc)

    if not answered:
        # Резервный путь: порядок из Postgres с оговоркой в ответе. Кандидаты
        # фолбэка по всей коллекции отбирались без отношения к запросу — их
        # отдавать нельзя, там «ничего не нашёл» и есть правда.
        empty = state.get("source") == "full_index"
        return {
            **state,
            "results": [] if empty else candidates,
            "degraded": [*(state.get("degraded") or []), "rerank"],
        }

    results: list[dict[str, Any]] = []
    for hit in hits:
        # id модель иногда выдумывает — сверяем со списком, который ей дали.
        item = by_id.get(hit.id)
        if item is None:
            log.warning("Ранжирование вернуло неизвестный id %s", hit.id)
            continue
        if hit.score < MIN_SCORE:
            continue
        results.append({**item, "score": hit.score, "reason": hit.reason.strip()})

    log.info("Ранжирование: %s из %s кандидатов подошли", len(results), len(candidates))
    return {**state, "results": results}


async def node_format(state: SearchState) -> SearchState:
    """Оставляет только то, что уйдёт в чат, и считает, сколько подошло всего."""
    results = state.get("results") or []
    # Пять карточек — предел читаемого сообщения в Telegram.
    shown = results[:MAX_RESULTS]

    source = state.get("source", "fts")
    if source != "full_index" and any(item.get("via") == "fuzzy" for item in shown):
        # Про опечатки говорим только если запись, найденная нечётко, реально
        # попала в выдачу: сам этап запускается и просто на бедном совпадении.
        source = "fuzzy"

    return {
        **state,
        "source": source,
        "results": [
            {
                "id": item["id"],
                "url": item["url"],
                "title": item.get("title") or "Без описания",
                "category": item.get("category"),
                # «До 10 слов» модель соблюдает через раз и иногда пересказывает
                # половину пересказа — в карточке это лишняя строка на три ряда.
                "reason": clip(item.get("reason"), REASON_CHARS),
                "status": item.get("status"),
            }
            for item in shown
        ],
        "total_found": len(results),
    }


def build_graph() -> Any:
    graph = StateGraph(SearchState)

    graph.add_node("expand", node_expand)
    graph.add_node("fts", node_fts)
    graph.add_node("fuzzy", node_fuzzy)
    graph.add_node("full_index", node_full_index)
    graph.add_node("rerank", node_rerank)
    graph.add_node("format", node_format)

    graph.set_entry_point("expand")
    graph.add_edge("expand", "fts")
    graph.add_conditional_edges(
        "fts", route_after_fts, {"fuzzy": "fuzzy", "rerank": "rerank"}
    )
    graph.add_conditional_edges(
        "fuzzy", route_after_fuzzy, {"full_index": "full_index", "rerank": "rerank"}
    )
    graph.add_conditional_edges(
        "full_index", route_after_index, {"rerank": "rerank", END: END}
    )
    graph.add_edge("rerank", "format")
    graph.add_edge("format", END)

    return graph.compile()


search_graph = build_graph()
