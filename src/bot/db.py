"""Пул соединений, раннер миграций и доступ к данным."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import asyncpg

from bot.config import settings

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

# Произвольная константа: сериализует применение миграций между контейнерами.
MIGRATION_LOCK_ID = 987654321

_pool: asyncpg.Pool | None = None


async def init_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(
            settings.database_url,
            min_size=1,
            max_size=5,
            command_timeout=30,
        )
    return _pool


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("init_pool() не вызван")
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


# --------------------------------------------------------------------------- #
# Миграции
# --------------------------------------------------------------------------- #

async def apply_migrations() -> None:
    """Применяет неприменённые .sql из migrations/ по возрастанию имени.

    Каждый файл идёт в своей транзакции, а advisory-блокировка не даёт двум
    контейнерам (bot и worker стартуют одновременно) применить одно и то же.
    """
    async with pool().acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename    TEXT PRIMARY KEY,
                applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        # Обычная блокировка таблицы не годится: файлы применяются в отдельных
        # транзакциях, а advisory-lock держится на всё время сессии.
        await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_ID)
        try:
            applied = {
                row["filename"]
                for row in await conn.fetch("SELECT filename FROM schema_migrations")
            }
            files = sorted(MIGRATIONS_DIR.glob("*.sql"))
            if not files:
                log.warning("Каталог миграций пуст: %s", MIGRATIONS_DIR)
            for path in files:
                if path.name in applied:
                    continue
                log.info("Применяю миграцию %s", path.name)
                sql = path.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations (filename) VALUES ($1)", path.name
                    )
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_ID)


# --------------------------------------------------------------------------- #
# videos
# --------------------------------------------------------------------------- #

async def find_video(platform: str, shortcode: str) -> asyncpg.Record | None:
    return await pool().fetchrow(
        """
        SELECT v.*, a.title, a.summary, a.category, a.tags
        FROM videos v
        LEFT JOIN analysis a ON a.video_id = v.id
        WHERE v.platform = $1 AND v.shortcode = $2
        """,
        platform, shortcode,
    )


async def get_video(video_id: int) -> asyncpg.Record | None:
    return await pool().fetchrow(
        """
        SELECT v.*, a.title, a.summary, a.category, a.content_type, a.tags
        FROM videos v
        LEFT JOIN analysis a ON a.video_id = v.id
        WHERE v.id = $1
        """,
        video_id,
    )


async def upsert_video(
    *,
    shortcode: str,
    url: str,
    tg_user_id: int,
    platform: str = "instagram",
    media_type: str = "video",
    author: str | None = None,
    duration_sec: float | None = None,
    posted_at: Any = None,
    caption: str | None = None,
    transcript: str | None = None,
    thumb_path: str | None = None,
    asr_seconds: float = 0.0,
    status: str = "partial",
    user_note: str | None = None,
) -> int:
    """Создаёт или обновляет запись по (platform, shortcode), возвращает id.

    ON CONFLICT, а не «проверить и вставить»: между проверкой и вставкой могло
    прилететь второе задание с той же ссылкой.
    """
    return await pool().fetchval(
        """
        INSERT INTO videos (shortcode, url, tg_user_id, platform, media_type,
                            author, duration_sec, posted_at, caption, transcript,
                            thumb_path, asr_seconds, status, user_note)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
        ON CONFLICT (platform, shortcode) DO UPDATE SET
            media_type   = EXCLUDED.media_type,
            author       = COALESCE(EXCLUDED.author, videos.author),
            duration_sec = COALESCE(EXCLUDED.duration_sec, videos.duration_sec),
            posted_at    = COALESCE(EXCLUDED.posted_at, videos.posted_at),
            caption      = COALESCE(EXCLUDED.caption, videos.caption),
            transcript   = COALESCE(EXCLUDED.transcript, videos.transcript),
            thumb_path   = COALESCE(EXCLUDED.thumb_path, videos.thumb_path),
            asr_seconds  = GREATEST(EXCLUDED.asr_seconds, videos.asr_seconds),
            status       = EXCLUDED.status,
            -- Повторная отправка ссылки без пометки не должна стирать ту, что
            -- сохранили в прошлый раз.
            user_note    = COALESCE(EXCLUDED.user_note, videos.user_note)
        RETURNING id
        """,
        shortcode, url, tg_user_id, platform, media_type, author, duration_sec,
        posted_at, caption, transcript, thumb_path, asr_seconds, status, user_note,
    )


async def save_analysis(
    video_id: int,
    *,
    title: str | None,
    summary: str | None,
    category: str | None,
    content_type: str | None,
    tags: list[str],
    entities: list[dict[str, Any]],
    synonyms: list[str],
    language: str | None,
    has_speech: bool,
    model: str | None,
    search_blob: str,
) -> None:
    """Пишет результат разбора. Повторный разбор перезаписывает старый.

    JSONB-поля идут через json.dumps: asyncpg не превращает list в jsonb сам.
    `search_tsv` не указан намеренно — это генерируемая колонка, Postgres
    пересчитает её из search_blob.
    """
    await pool().execute(
        """
        INSERT INTO analysis (video_id, title, summary, category, content_type,
                              tags, entities, synonyms, language, has_speech,
                              model, search_blob)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8::jsonb, $9, $10, $11, $12)
        ON CONFLICT (video_id) DO UPDATE SET
            title        = EXCLUDED.title,
            summary      = EXCLUDED.summary,
            category     = EXCLUDED.category,
            content_type = EXCLUDED.content_type,
            tags         = EXCLUDED.tags,
            entities     = EXCLUDED.entities,
            synonyms     = EXCLUDED.synonyms,
            language     = EXCLUDED.language,
            has_speech   = EXCLUDED.has_speech,
            model        = EXCLUDED.model,
            search_blob  = EXCLUDED.search_blob,
            analyzed_at  = now()
        """,
        video_id, title, summary, category, content_type,
        json.dumps(tags, ensure_ascii=False),
        json.dumps(entities, ensure_ascii=False),
        json.dumps(synonyms, ensure_ascii=False),
        language, has_speech, model, search_blob,
    )


async def attach_note(video_id: int, note: str) -> None:
    """Дозаписывает пометку к уже разобранному видео — путь дедупликации.

    Дубль не идёт через `save_analysis` (полный переразбор ни к чему), а
    пометку терять нельзя: дописываем её в `user_note` и в `search_blob`,
    чтобы видео находилось по ней так же, как только что разобранное.
    `position(...) = 0` — не дублировать блob, если ту же ссылку с той же
    пометкой прислали второй раз.
    """
    async with pool().acquire() as conn:
        await conn.execute("UPDATE videos SET user_note = $2 WHERE id = $1", video_id, note)
        await conn.execute(
            """
            UPDATE analysis SET search_blob = search_blob || E'\n' || $2
            WHERE video_id = $1 AND position($2 in search_blob) = 0
            """,
            video_id, note,
        )


async def get_analysis(video_id: int) -> asyncpg.Record | None:
    return await pool().fetchrow("SELECT * FROM analysis WHERE video_id = $1", video_id)


async def delete_video(video_id: int, tg_user_id: int) -> asyncpg.Record | None:
    """Удаляет запись и возвращает удалённое — либо None, если её не было.

    RETURNING, а не «сначала прочитать, потом удалить»: название нужно, чтобы
    ответить «удалил такой-то рилс», а лишний запрос за ним ни к чему. Строка в
    analysis уедет по ON DELETE CASCADE.
    """
    return await pool().fetchrow(
        """
        DELETE FROM videos
        WHERE id = $1 AND tg_user_id = $2
        RETURNING id, shortcode, thumb_path,
                  (SELECT title FROM analysis WHERE video_id = videos.id) AS title
        """,
        video_id, tg_user_id,
    )


async def recent_videos(tg_user_id: int, limit: int = 10) -> list[asyncpg.Record]:
    return await pool().fetch(
        """
        SELECT v.id, v.url, v.added_at, v.status,
               a.title, a.category
        FROM videos v
        LEFT JOIN analysis a ON a.video_id = v.id
        WHERE v.tg_user_id = $1
        ORDER BY v.added_at DESC
        LIMIT $2
        """,
        tg_user_id, limit,
    )


async def videos_count(tg_user_id: int) -> int:
    """Есть ли что искать. Отдельно от `stats`: та считает ещё и расход токенов,
    а на каждый поисковый запрос это лишняя работа."""
    return int(await pool().fetchval(
        "SELECT count(*) FROM videos WHERE tg_user_id = $1", tg_user_id
    ) or 0)


async def user_categories(tg_user_id: int) -> list[str]:
    """Темы, которые реально есть в коллекции — для подсказки в /cat."""
    rows = await pool().fetch(
        """
        SELECT DISTINCT a.category
        FROM videos v JOIN analysis a ON a.video_id = v.id
        WHERE v.tg_user_id = $1 AND a.category IS NOT NULL
        ORDER BY a.category
        """,
        tg_user_id,
    )
    return [row["category"] for row in rows]


async def videos_by_category(
    tg_user_id: int, category: str, limit: int = 20
) -> list[asyncpg.Record]:
    return await pool().fetch(
        """
        SELECT v.id, v.url, a.title, a.category
        FROM videos v
        JOIN analysis a ON a.video_id = v.id
        WHERE v.tg_user_id = $1 AND a.category = $2
        ORDER BY v.added_at DESC
        LIMIT $3
        """,
        tg_user_id, category, limit,
    )


# --------------------------------------------------------------------------- #
# Поиск
# --------------------------------------------------------------------------- #

# Что отдаём как кандидата на ранжирование. Пересказ и теги нужны модели, чтобы
# судить не по одному названию; url и статус — чтобы собрать карточку.
_CANDIDATE_COLUMNS = """
    v.id, v.url, v.status, a.title, a.summary, a.category, a.content_type, a.tags
"""


async def search_fts(
    tg_user_id: int,
    tsquery: str,
    *,
    category: str | None = None,
    limit: int = 30,
) -> list[asyncpg.Record]:
    """Полнотекстовый отбор кандидатов по словарной морфологии русского.

    `websearch_to_tsquery`, а не `to_tsquery`: он не бросает исключение на любом
    входе (`to_tsquery` падает на «корм &» и на голом знаке препинания), а
    поисковый запрос приходит от человека и от модели — там бывает что угодно.

    Категория не фильтрует, а поднимает в выдаче. Фильтр отсекал бы верные
    попадания на спорных границах таксономии: обзор кошачьего корма модель на
    Фазе 3 могла отнести и к «еде», и к «питомцам», а запрос «корм для кошек»
    даёт категорию «питомцы» — и запись выпала бы из выдачи целиком.
    """
    return await pool().fetch(
        f"""
        SELECT {_CANDIDATE_COLUMNS},
               ts_rank(a.search_tsv, q.query)
                 * CASE WHEN $3::text IS NOT NULL AND a.category = $3 THEN 1.5 ELSE 1 END
               AS score
        FROM videos v
        JOIN analysis a ON a.video_id = v.id,
             websearch_to_tsquery('russian_hs', $2) AS q(query)
        WHERE v.tg_user_id = $1
          AND a.search_tsv @@ q.query
        ORDER BY score DESC, v.added_at DESC
        LIMIT $4
        """,
        tg_user_id, tsquery, category, limit,
    )


async def search_fuzzy(
    tg_user_id: int,
    keywords: list[str],
    *,
    threshold: float = 0.45,
    limit: int = 15,
) -> list[asyncpg.Record]:
    """Нечёткий добор по опечаткам и латинице в названиях.

    `word_similarity`, а не `similarity`: второй сравнивает строки целиком, и
    короткий запрос против длинного search_blob даёт мизерное значение (замерено
    на Фазе 1: 0.05 для точного совпадения по смыслу). `word_similarity` ищет
    лучший подходящий участок текста, поэтому порог осмысленный.

    Индекс здесь не работает — считается максимум по массиву слов, это
    последовательный проход по записям пользователя. Для личной коллекции в
    тысячи строк это единицы миллисекунд, и добор случается редко: только когда
    полнотекстовый поиск почти ничего не нашёл.
    """
    if not keywords:
        return []
    return await pool().fetch(
        f"""
        WITH scored AS (
            SELECT {_CANDIDATE_COLUMNS}, v.added_at,
                   (SELECT max(word_similarity(word, a.search_blob))
                      FROM unnest($2::text[]) AS word) AS score
            FROM videos v
            JOIN analysis a ON a.video_id = v.id
            WHERE v.tg_user_id = $1
        )
        SELECT id, url, status, title, summary, category, content_type, tags, score
        FROM scored
        WHERE score >= $3
        ORDER BY score DESC, added_at DESC
        LIMIT $4
        """,
        tg_user_id, keywords, threshold, limit,
    )


async def collection_index(tg_user_id: int, limit: int = 200) -> list[asyncpg.Record]:
    """Вся коллекция компактно — фолбэк, когда не нашлось ничего.

    Пересказ не берём: на двух сотнях записей он не влез бы в запрос к модели, а
    названия, темы и теги для отбора «что вообще похоже» достаточно.
    """
    return await pool().fetch(
        """
        SELECT v.id, v.url, v.status, a.title, NULL::text AS summary,
               a.category, a.content_type, a.tags, 0.0 AS score
        FROM videos v
        JOIN analysis a ON a.video_id = v.id
        WHERE v.tg_user_id = $1
        ORDER BY v.added_at DESC
        LIMIT $2
        """,
        tg_user_id, limit,
    )


async def log_llm_usage(
    *, model: str, label: str, input_tokens: int, output_tokens: int, elapsed_sec: float
) -> None:
    """Записывает расход токенов GigaChat.

    Не бросает ни при каких обстоятельствах: учёт расхода — вспомогательная
    вещь, и ронять из-за него разбор рилса или поиск нельзя. Если пул не поднят
    (отладочный скрипт), тоже просто промолчим.
    """
    try:
        await pool().execute(
            """
            INSERT INTO llm_usage (model, label, input_tokens, output_tokens, elapsed_sec)
            VALUES ($1, $2, $3, $4, $5)
            """,
            model, label, input_tokens, output_tokens, elapsed_sec,
        )
    except Exception as exc:
        log.warning("Расход токенов не записан: %s", exc)


async def llm_usage_month() -> dict[str, int]:
    """Расход токенов с начала календарного месяца.

    Месяц, а не «за 30 дней»: квота GigaChat обновляется раз в месяц, и полезно
    видеть тот же период, что показывает личный кабинет.
    """
    row = await pool().fetchrow(
        """
        SELECT COALESCE(sum(input_tokens), 0)  AS input_tokens,
               COALESCE(sum(output_tokens), 0) AS output_tokens,
               count(*)                        AS calls
        FROM llm_usage
        WHERE created_at >= date_trunc('month', now())
        """
    )
    return {
        "input_tokens": int(row["input_tokens"]),
        "output_tokens": int(row["output_tokens"]),
        "calls": int(row["calls"]),
    }


async def stats(tg_user_id: int) -> dict[str, Any]:
    """Сводка для /stats: коллекция, расшифровка и расход токенов за месяц."""
    counts = await pool().fetchrow(
        """
        SELECT count(*)                                        AS total,
               count(*) FILTER (WHERE status = 'partial')       AS partial
        FROM videos WHERE tg_user_id = $1
        """,
        tg_user_id,
    )
    total = counts["total"]
    by_category = await pool().fetch(
        """
        SELECT COALESCE(a.category, 'не разобрано') AS category, count(*) AS n
        FROM videos v
        LEFT JOIN analysis a ON a.video_id = v.id
        WHERE v.tg_user_id = $1
        GROUP BY 1
        ORDER BY n DESC
        """,
        tg_user_id,
    )
    # Расшифровка локальная, квоты нет — это метрика: видно, сколько звука за
    # месяц прошло через whisper.
    asr_seconds = await pool().fetchval(
        """
        SELECT COALESCE(sum(asr_seconds), 0)
        FROM videos
        WHERE tg_user_id = $1
          AND added_at >= date_trunc('month', now())
        """,
        tg_user_id,
    )
    return {
        "total": total or 0,
        # Рилсы, которые модель разобрать не смогла: ищутся по подписи и речи, но
        # без названия и темы. Повторная отправка ссылки разбирает заново.
        "partial": int(counts["partial"] or 0),
        "by_category": [(r["category"], r["n"]) for r in by_category],
        "asr_minutes_used": round((asr_seconds or 0) / 60, 1),
        "llm_month": await llm_usage_month(),
    }


