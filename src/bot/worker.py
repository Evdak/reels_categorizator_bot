"""Сервис `worker`: фоновая обработка заданий из очереди.

Ждёт сигнала на канале LISTEN, забирает задание через SKIP LOCKED и прогоняет
через LangGraph-пайплайн. Периодический тик подстраховывает на случай
пропущенного сигнала, возвращает в очередь зависшие задания и подчищает
временные файлы.

Граф собирается с чекпоинтером Postgres: упавшее задание продолжается с упавшего
узла, а не качает видео из Instagram заново (см. `bot.checkpointer`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
from typing import Any

import asyncpg

from bot import checkpointer, db, jobs
from bot.config import settings
from bot.graphs.ingest import IngestError, build_graph, discard_workdir
from bot.urls import detect_link

log = logging.getLogger(__name__)

# Подстраховка: если NOTIFY потерялся (обрыв соединения в момент вставки),
# задание всё равно будет подхвачено в пределах этого интервала.
IDLE_TICK_SEC = 30

# Через сколько удалять папку рилса, за которой никто не придёт (см. sweep_media).
MEDIA_TTL_SEC = 6 * 3600


def _discard_media(url: str) -> None:
    """Убирает скачанное видео и кадры, когда задание закрыто окончательно.

    После неудачи, за которой будет повтор, файлы намеренно остаются: повтор
    продолжится с упавшего узла и рассчитывает найти mp4 на месте. Мусор от
    заданий, за которыми повтор так и не пришёл, убирает `sweep_media`.

    Короткая ссылка TikTok, упавшая до `node_resolve` (например, сама
    резолвнуться не смогла), здесь не даст shortcode — но и папки для неё
    ещё не существует, так что убирать нечего.
    """
    link = detect_link(url)
    if link is not None and link.shortcode is not None:
        discard_workdir(link.platform, link.shortcode)


async def process_job(job: asyncpg.Record, *, graph: Any, saver: Any) -> None:
    """Прогоняет одно задание через граф и записывает исход."""
    job_id = job["id"]
    config = checkpointer.config_for(job_id)
    log.info("Задание %s: %s (попытка %s)", job_id, job["url"], job["attempts"])

    snapshot = await graph.aget_state(config)
    payload: dict[str, Any] | None
    if snapshot.next:
        # Вход None означает «возьми состояние из чекпоинта»: узлы, которые уже
        # отработали, повторно не выполняются.
        log.info("Задание %s: продолжаю с узла %s", job_id, ", ".join(snapshot.next))
        payload = None
    elif snapshot.values:
        # Граф дошёл до конца, а исход записать не удалось (упал сам `finish`
        # или воркера убили между графом и записью). Заново прогонять нечего.
        log.info("Задание %s: граф уже завершён, записываю исход", job_id)
        await _record_success(job_id, dict(snapshot.values), saver=saver)
        return
    else:
        payload = {
            "job_id": job_id,
            "url": job["url"],
            "tg_user_id": job["tg_user_id"],
            "note": job["note"] or "",
        }

    try:
        result = await graph.ainvoke(payload, config=config)
    except IngestError as exc:
        await _record_failure(job, exc.user_message, retriable=exc.retriable, saver=saver)
        return
    except Exception:
        # Неожиданная ошибка: пользователю — общий текст, в лог — трейсбек.
        log.exception("Задание %s упало неожиданно", job_id)
        await _record_failure(
            job, "Внутренняя ошибка при обработке. Попробую ещё раз.",
            retriable=True, saver=saver,
        )
        return

    await _record_success(job_id, result, saver=saver)


async def _record_success(job_id: int, result: dict[str, Any], *, saver: Any) -> None:
    if result.get("existing_id"):
        await jobs.finish(job_id, video_id=result["existing_id"], stage="duplicate")
        log.info("Задание %s: уже сохранено ранее (video %s)", job_id, result["existing_id"])
    else:
        await jobs.finish(job_id, video_id=result.get("video_id"))
        log.info("Задание %s готово (video %s)", job_id, result.get("video_id"))
    await checkpointer.drop(saver, job_id)


async def _record_failure(
    job: asyncpg.Record, message: str, *, retriable: bool, saver: Any
) -> None:
    """Пишет неудачу и решает, что делать с временными файлами и чекпоинтом.

    Пока задание будет повторено — не трогаем ни файлы, ни снимки состояния:
    именно из них повтор продолжит с упавшего узла. Когда попытки исчерпаны,
    убираем и то и другое: продолжать больше нечего, а кнопка «Повторить»
    начинает с чистого листа — это важно для случая с истёкшими куки, где
    продолжать со старого состояния было бы неправильно.
    """
    job_id = job["id"]
    retry = await jobs.fail(job_id, message, retriable=retriable)
    log.warning("Задание %s: %s (повтор: %s)", job_id, message, retry)
    if not retry:
        _discard_media(job["url"])
        await checkpointer.drop(saver, job_id)


async def drain_queue(*, graph: Any, saver: Any) -> None:
    """Обрабатывает задания, пока очередь не опустеет.

    Строго последовательно: Instagram считает каждый запрос и вешает
    rate-limit на аккаунт, чьи куки используются.
    """
    while True:
        job = await jobs.claim_next()
        if job is None:
            return
        await process_job(job, graph=graph, saver=saver)
        # Пауза между обращениями к Instagram — не долбить подряд.
        await asyncio.sleep(settings.download_sleep_sec)


async def sweep_media() -> None:
    """Удаляет папки рилсов, за которыми больше никто не придёт.

    Файлы после неудачи остаются нарочно — ради продолжения с упавшего узла. Но
    если повтор так и не случился (воркера убили, задание удалили из очереди
    руками), папка с видео осталась бы в volume навсегда. Папки заданий, которые
    ещё ждут своей очереди или выполняются, не трогаем ни при каком возрасте.
    """
    if not settings.media_dir.exists():
        return

    rows = await db.pool().fetch(
        "SELECT url FROM jobs WHERE state IN ('queued', 'running')"
    )
    active: set[str] = set()
    for row in rows:
        link = detect_link(row["url"])
        if link is not None and link.shortcode is not None:
            active.add(f"{link.platform}_{link.shortcode}")

    now = time.time()
    removed = 0
    for path in settings.media_dir.iterdir():
        # В media_dir лежит ещё рабочая копия куки — это файл, а не папка.
        if not path.is_dir() or path.name in active:
            continue
        if now - path.stat().st_mtime < MEDIA_TTL_SEC:
            continue
        shutil.rmtree(path, ignore_errors=True)
        removed += 1

    if removed:
        log.info("Убрано брошенных папок с медиа: %d", removed)


async def run() -> None:
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    await db.init_pool()
    await db.apply_migrations()

    wake = asyncio.Event()
    log.info("Воркер запущен, слушаю канал %s", jobs.CHANNEL_NEW)

    while True:
        conn: asyncpg.Connection | None = None
        try:
            conn = await asyncpg.connect(settings.database_url)

            def on_notify(_c: object, _pid: int, _channel: str, _payload: str) -> None:
                wake.set()

            await conn.add_listener(jobs.CHANNEL_NEW, on_notify)

            # Чекпоинтер открывается здесь же, а не один раз при старте: у него
            # своё соединение, и при обрыве связи с БД пересоздавать нужно оба.
            async with checkpointer.open_saver() as saver:
                graph = build_graph(saver)

                while True:
                    # Сбрасываем флаг ДО разгрузки очереди, а не после: иначе
                    # сигнал, пришедший во время обработки, был бы стёрт этим
                    # clear() и следующее задание ждало бы истечения таймаута.
                    wake.clear()

                    # При старте в очереди могли остаться задания с прошлого
                    # запуска, о которых NOTIFY уже не придёт.
                    await jobs.requeue_stale()
                    await sweep_media()
                    await drain_queue(graph=graph, saver=saver)

                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), timeout=IDLE_TICK_SEC)

        except (asyncpg.PostgresError, OSError, *checkpointer.CONNECTION_ERRORS) as exc:
            log.warning("Соединение с БД потеряно (%s), переподключаюсь", exc)
            await asyncio.sleep(3)
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.close()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
