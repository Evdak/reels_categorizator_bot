"""Очередь заданий на Postgres.

Брокера нет намеренно: `SELECT ... FOR UPDATE SKIP LOCKED` даёт атомарный
захват задания без гонок, `LISTEN/NOTIFY` — мгновенный подхват вместо
поллинга, а сами задания durable и переживают перезапуск контейнера.
Redis имел бы смысл при десятках воркеров — здесь их один.
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg

from bot.config import settings
from bot.db import pool

log = logging.getLogger(__name__)

# Воркер ждёт сигнала на этом канале, бот его посылает после INSERT.
CHANNEL_NEW = "jobs_new"
# Воркер сообщает о смене этапа, бот редактирует сообщение в Telegram.
CHANNEL_PROGRESS = "job_progress"

# Человекочитаемые подписи этапов для прогресс-сообщения.
STAGE_LABELS: dict[str, str] = {
    "queued": "⏳ В очереди",
    "resolve": "🔗 Разбираю ссылку",
    "dedupe": "🔍 Проверяю, нет ли уже",
    "download": "⬇️ Качаю видео",
    "extract_media": "🎞 Достаю кадры и звук",
    "transcribe": "🎧 Слушаю речь",
    "build_sheet": "🖼 Собираю кадры",
    "analyze": "🧠 Разбираю содержимое",
    "persist": "💾 Сохраняю",
    "cleanup": "🧹 Убираю за собой",
}


async def enqueue(
    *, url: str, tg_user_id: int, tg_chat_id: int, note: str | None = None
) -> int:
    """Ставит задание и будит воркера. Возвращает id задания."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            job_id = await conn.fetchval(
                """
                INSERT INTO jobs (url, tg_user_id, tg_chat_id, stage, note)
                VALUES ($1, $2, $3, 'queued', $4)
                RETURNING id
                """,
                url, tg_user_id, tg_chat_id, note,
            )
            # pg_notify внутри транзакции доставляется только после COMMIT —
            # воркер не увидит задание, которого ещё нет.
            await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_NEW, str(job_id))
    return job_id


async def set_url(job_id: int, url: str) -> None:
    """Перезаписывает ссылку задания на каноничную после `node_resolve`.

    Обычно не нужно — shortcode находится прямо в исходной ссылке. Но у
    короткой ссылки TikTok (`vm.tiktok.com/...`) shortcode появляется только
    после резолвинга редиректа, а `worker.sweep_media`/`_discard_media`
    вычисляют имя папки задания по `jobs.url` — без этого обновления они не
    смогли бы найти папку ещё не резолвнутого в БД короткого TikTok-задания.
    """
    await pool().execute("UPDATE jobs SET url = $2 WHERE id = $1", job_id, url)


async def set_progress_message(job_id: int, message_id: int) -> None:
    """Запоминает, какое сообщение редактировать по мере прохождения этапов.

    Гонка: на быстром пути (дедупликация без скачивания) воркер успевает
    забрать и завершить задание раньше, чем бот допишет ответ и вызовет этот
    метод, — тогда `finish()` уже разослал CHANNEL_PROGRESS, а редактировать
    было нечего (progress_message_id ещё NULL), и сообщение осталось «В
    очереди» навсегда. Дублируем нотификацию здесь: раз message_id только что
    появился, стоит перерисовать по текущему состоянию задания, каким бы оно
    ни было к этому моменту.
    """
    async with pool().acquire() as conn:
        await conn.execute(
            "UPDATE jobs SET progress_message_id = $2 WHERE id = $1", job_id, message_id
        )
        await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_PROGRESS, str(job_id))


async def queue_position(job_id: int) -> int:
    """Сколько заданий (включая это) ждут обработки перед ним."""
    value = await pool().fetchval(
        """
        SELECT count(*) FROM jobs
        WHERE state IN ('queued', 'running')
          AND created_at <= (SELECT created_at FROM jobs WHERE id = $1)
        """,
        job_id,
    )
    return int(value or 1)


async def claim_next(*, test_jobs: bool = False) -> asyncpg.Record | None:
    """Атомарно забирает следующее задание.

    SKIP LOCKED пропускает строки, уже заблокированные другим воркером, — при
    `--scale worker=3` задания разойдутся без дублей и без ожидания на локах.

    Задания с отрицательным `tg_user_id` воркер не берёт: такие id принадлежат
    отладочным скриптам (`probe.py`, `smoke_test.py`), а ссылки в них
    синтетические. Проверено неприятным способом — запущенный воркер утащил
    задание дымового теста и сходил в Instagram за `reel/TestCode000/`. Instagram
    считает каждое обращение, и тратить лимит живого аккаунта на выдуманные
    shortcode нельзя. Тесты, которым нужен именно захват, передают `test_jobs`.
    """
    return await pool().fetchrow(
        """
        UPDATE jobs SET
            state      = 'running',
            claimed_at = now(),
            attempts   = attempts + 1,
            stage      = 'resolve',
            -- Ключ чекпоинта LangGraph. Формат тот же, что в
            -- `checkpointer.thread_id`; здесь он для того, чтобы по записи в
            -- очереди было видно, какой снимок состояния ей принадлежит.
            thread_id  = COALESCE(thread_id, 'job-' || id)
        WHERE id = (
            SELECT id FROM jobs
            WHERE state = 'queued'
              AND ($1 OR tg_user_id > 0)
            ORDER BY created_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING *
        """,
        test_jobs,
    )


async def set_stage(job_id: int, stage: str) -> None:
    """Отмечает этап и уведомляет бота, чтобы тот обновил сообщение."""
    async with pool().acquire() as conn:
        await conn.execute("UPDATE jobs SET stage = $2 WHERE id = $1", job_id, stage)
        await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_PROGRESS, str(job_id))


async def finish(job_id: int, *, video_id: int | None, stage: str = "done") -> None:
    async with pool().acquire() as conn:
        await conn.execute(
            """
            UPDATE jobs SET state = 'done', stage = $2, video_id = $3,
                            finished_at = now(), last_error = NULL
            WHERE id = $1
            """,
            job_id, stage, video_id,
        )
        await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_PROGRESS, str(job_id))


async def fail(job_id: int, error: str, *, retriable: bool) -> bool:
    """Помечает задание упавшим либо возвращает в очередь.

    Возвращает True, если задание будет повторено.
    """
    async with pool().acquire() as conn:
        attempts = await conn.fetchval("SELECT attempts FROM jobs WHERE id = $1", job_id)
        will_retry = retriable and (attempts or 0) < settings.max_job_attempts
        if will_retry:
            await conn.execute(
                """
                UPDATE jobs SET state = 'queued', stage = 'queued',
                                last_error = $2, claimed_at = NULL
                WHERE id = $1
                """,
                job_id, error[:2000],
            )
            # Не NOTIFY CHANNEL_NEW: мгновенный повтор упрётся в ту же ошибку.
            # Задание подхватит периодическая проверка воркера.
        else:
            await conn.execute(
                """
                UPDATE jobs SET state = 'failed', last_error = $2, finished_at = now()
                WHERE id = $1
                """,
                job_id, error[:2000],
            )
        await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_PROGRESS, str(job_id))
    return will_retry


_REQUEUE_FIELDS = """
    state       = 'queued',
    stage       = 'queued',
    -- Счётчик попыток сбрасываем: человек нажал кнопку осознанно, скорее всего
    -- устранив причину (обновил куки), и три прошлые неудачи к делу не относятся.
    attempts    = 0,
    last_error  = NULL,
    claimed_at  = NULL,
    finished_at = NULL
"""


async def requeue(job_id: int, tg_user_id: int) -> bool:
    """Возвращает упавшее задание в очередь — кнопка «Повторить» под сообщением.

    Проверка владельца в самом UPDATE, а не отдельным запросом: id задания
    приходит из callback_data, то есть от клиента, и доверять ему нельзя.
    """
    async with pool().acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchval(
                f"""
                UPDATE jobs SET {_REQUEUE_FIELDS}
                WHERE id = $1 AND tg_user_id = $2 AND state = 'failed'
                RETURNING id
                """,
                job_id, tg_user_id,
            )
            if updated is not None:
                await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_NEW, str(job_id))
    return updated is not None


async def requeue_failed(tg_user_id: int) -> int:
    """Возвращает в очередь все упавшие задания пользователя (команда /retry).

    Нужна, когда причина была общей: истекли куки или бот стоял — тогда упало
    сразу несколько ссылок, и искать их сообщения в переписке неудобно.
    """
    async with pool().acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                f"""
                UPDATE jobs SET {_REQUEUE_FIELDS}
                WHERE tg_user_id = $1 AND state = 'failed'
                RETURNING id
                """,
                tg_user_id,
            )
            for row in rows:
                await conn.execute("SELECT pg_notify($1, $2)", CHANNEL_NEW, str(row["id"]))
    return len(rows)


async def counts(tg_user_id: int) -> dict[str, int]:
    """Сколько заданий пользователя ждут обработки и сколько упало — для /stats."""
    row = await pool().fetchrow(
        """
        SELECT count(*) FILTER (WHERE state IN ('queued', 'running')) AS pending,
               count(*) FILTER (WHERE state = 'failed')              AS failed
        FROM jobs WHERE tg_user_id = $1
        """,
        tg_user_id,
    )
    return {"pending": int(row["pending"] or 0), "failed": int(row["failed"] or 0)}


async def requeue_stale() -> int:
    """Возвращает в очередь задания, зависшие в running после падения воркера.

    Без этого убитый посреди работы контейнер оставил бы задание навсегда в
    running: оно не в очереди, значит никто его не подхватит.
    """
    rows = await pool().fetch(
        """
        UPDATE jobs SET state = 'queued', stage = 'queued', claimed_at = NULL
        WHERE state = 'running'
          AND claimed_at < now() - ($1 || ' minutes')::interval
        RETURNING id
        """,
        str(settings.stale_job_minutes),
    )
    if rows:
        log.warning("Возвращено в очередь зависших заданий: %d", len(rows))
    return len(rows)


async def get_job(job_id: int) -> asyncpg.Record | None:
    return await pool().fetchrow("SELECT * FROM jobs WHERE id = $1", job_id)


def stage_label(job: dict[str, Any] | asyncpg.Record) -> str:
    """Текст прогресс-сообщения для текущего состояния задания."""
    state = job["state"]
    if state == "failed":
        return f"❌ Не получилось\n\n{job['last_error'] or 'неизвестная ошибка'}"
    if state == "queued" and (job["attempts"] or 0) > 0:
        return f"🔁 Повтор (попытка {job['attempts'] + 1})"
    return STAGE_LABELS.get(job["stage"] or "queued", "⏳ Работаю")
