"""Чекпоинтер LangGraph на Postgres: повтор задания продолжается с упавшего узла.

Зачем: скачивание рилса — это запрос к Instagram, а расшифровка — минута работы
процессора. Если задание упало на разборе кадров, повтор не должен качать видео
заново. LangGraph хранит состояние после каждого успешного узла, и вызов графа с
пустым входом на том же `thread_id` продолжает с места обрыва.

Драйвер здесь psycopg, а не asyncpg, как во всём остальном коде: чекпоинтер
написан авторами LangGraph под psycopg, и переписывать его протокол под asyncpg
ради единообразия — сотни строк чужой логики под свою ответственность.

Соединение одно, без пула: воркер обрабатывает задания строго последовательно
(Instagram нельзя долбить параллельно), второе соединение просто простаивало бы.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import psycopg

from bot.config import settings

log = logging.getLogger(__name__)

# Ошибки соединения чекпоинтера. Драйвер другой — иерархия исключений тоже
# другая, `asyncpg.PostgresError` их не поймает.
CONNECTION_ERRORS: tuple[type[BaseException], ...] = (psycopg.Error,)


def thread_id(job_id: int) -> str:
    """Ключ чекпоинта задания.

    Тот же формат пишется в `jobs.thread_id` (см. `jobs.claim_next`) — чтобы по
    записи в очереди было видно, какой чекпоинт ей принадлежит.
    """
    return f"job-{job_id}"


def config_for(job_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id(job_id)}}


@contextlib.asynccontextmanager
async def open_saver() -> AsyncIterator[Any]:
    """Открывает чекпоинтер и создаёт его таблицы, если их ещё нет.

    `setup()` идемпотентен (CREATE TABLE IF NOT EXISTS) и стоит одного запроса
    при старте воркера, поэтому отдельной миграцией схему чекпоинтера не ведём:
    её формат — внутреннее дело LangGraph, а не нашей БД.
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
        await saver.setup()
        log.info("Чекпоинтер LangGraph готов")
        yield saver


async def drop(saver: Any, job_id: int) -> None:
    """Убирает чекпоинты завершённого задания.

    Без этого таблицы чекпоинтера растут вечно: на каждый рилс приходится
    десяток снимков состояния с подписями и расшифровками внутри. Задание
    доработало — продолжать с него уже нечего.

    Не бросает: исход задания уже записан, и падать из-за неубранного снимка
    глупо. В худшем случае в таблице останется мусор, о нём будет warning.
    """
    try:
        await saver.adelete_thread(thread_id(job_id))
    except Exception as exc:
        log.warning("Чекпоинты задания %s остались в БД: %s", job_id, exc)
