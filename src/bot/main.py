"""Сервис `bot`: принимает сообщения Telegram и обновляет прогресс заданий.

Тяжёлую работу не делает — только ставит задания в очередь и редактирует
сообщения по сигналам от воркера.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import asyncpg
from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputMediaPhoto, TelegramObject

from bot import db, jobs
from bot.config import settings
from bot.handlers import format_video_card, retry_keyboard, router

log = logging.getLogger(__name__)

# Лимит подписи к фото у Telegram — 1024 символа против 4096 у обычного
# текста. Точный подсчёт без HTML-тегов не считаем: если карточка близка к
# границе, проще отдать её текстом целиком, чем резать HTML-разметку по
# символам и получить необрезанный тег на выходе.
CAPTION_LIMIT = 1024


class AccessMiddleware(BaseMiddleware):
    """Пускает только разрешённых пользователей (если список задан)."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is not None and not settings.is_user_allowed(user.id):
            log.warning("Отклонён пользователь %s", user.id)
            return None
        return await handler(event, data)


async def render_progress(bot: Bot, job_id: int) -> None:
    """Перерисовывает прогресс-сообщение по текущему состоянию задания."""
    job = await jobs.get_job(job_id)
    if job is None or job["progress_message_id"] is None:
        return

    video: asyncpg.Record | None = None
    if job["state"] == "done" and job["video_id"]:
        video = await db.get_video(job["video_id"])
        text = format_video_card(dict(video)) if video else "✅ Готово"
    else:
        text = jobs.stage_label(job)

    # Кнопка только под окончательной неудачей: пока идут автоматические
    # повторы, нажимать нечего — задание и так вернётся в очередь.
    markup = retry_keyboard(job["id"]) if job["state"] == "failed" else None

    thumb_path = video["thumb_path"] if video else None
    if thumb_path and len(text) <= CAPTION_LIMIT and Path(thumb_path).exists():
        # Карточка с превью: наглядно видно, тот ли рилс сохранился, не
        # открывая ссылку.
        try:
            await bot.edit_message_media(
                chat_id=job["tg_chat_id"],
                message_id=job["progress_message_id"],
                media=InputMediaPhoto(
                    media=FSInputFile(thumb_path),
                    caption=text,
                ),
                reply_markup=markup,
            )
            return
        except TelegramBadRequest as exc:
            if "is not modified" in str(exc):
                return
            log.warning("Не удалось прикрепить превью к заданию %s: %s", job_id, exc)
            # Падаем в обычный текст ниже — лучше без превью, чем без ответа.

    try:
        await bot.edit_message_text(
            text=text,
            chat_id=job["tg_chat_id"],
            message_id=job["progress_message_id"],
            disable_web_page_preview=True,
            reply_markup=markup,
        )
    except TelegramBadRequest as exc:
        # "message is not modified" — этап сменился, а подпись та же. Не ошибка.
        if "is not modified" not in str(exc):
            log.warning("Не удалось обновить сообщение задания %s: %s", job_id, exc)


async def progress_listener(bot: Bot, stop: asyncio.Event) -> None:
    """Слушает канал прогресса на отдельном соединении.

    Отдельное соединение, а не из пула: asyncpg держит LISTEN на весь срок
    жизни соединения, и занимать им слот пула на часы неправильно.
    """
    while not stop.is_set():
        conn: asyncpg.Connection | None = None
        try:
            conn = await asyncpg.connect(settings.database_url)

            def on_notify(_c: object, _pid: int, _channel: str, payload: str) -> None:
                # Колбэк синхронный, поэтому работу отдаём в задачу.
                task = asyncio.create_task(render_progress(bot, int(payload)))
                _background.add(task)
                task.add_done_callback(_background.discard)

            await conn.add_listener(jobs.CHANNEL_PROGRESS, on_notify)
            log.info("Слушаю канал прогресса %s", jobs.CHANNEL_PROGRESS)
            await stop.wait()
        except (asyncpg.PostgresError, OSError) as exc:
            log.warning("Соединение слушателя потеряно (%s), переподключаюсь", exc)
            await asyncio.sleep(3)
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.close()


# Держим ссылки на фоновые задачи: без этого сборщик мусора может убить
# задачу до её завершения.
_background: set[asyncio.Task[Any]] = set()


async def main() -> None:
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    await db.init_pool()
    await db.apply_migrations()

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(AccessMiddleware())
    dispatcher.include_router(router)

    stop = asyncio.Event()
    listener = asyncio.create_task(progress_listener(bot, stop))

    log.info("Бот запущен")
    try:
        # Кроме сообщений и нажатий кнопок ничего не нужно — не тянем лишние
        # апдейты. callback_query добавлен ради кнопки «Повторить».
        await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        stop.set()
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
        await bot.session.close()
        await db.close_pool()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
