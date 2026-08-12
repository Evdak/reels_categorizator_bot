"""Хендлеры Telegram: команды, приём ссылок, поисковые запросы."""

from __future__ import annotations

import contextlib
import html
import json
import logging
import re
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot import db, jobs
from bot.graphs.search import search_graph
from bot.schemas import MAX_NOTE_CHARS, clip
from bot.urls import detect_link, extract_note

log = logging.getLogger(__name__)
router = Router()

HELP_TEXT = (
    "Присылай ссылку на рилс — разберу и запомню, о чём он.\n"
    "Следующей строкой можно добавить личную пометку — <i>показать другу</i> "
    "или <i>мем с совой</i> — она тоже попадёт в разбор и по ней тоже можно "
    "будет найти.\n"
    "Потом просто напиши, что ищешь: <i>найди видео про корм для кошек</i>.\n\n"
    "<b>Команды</b>\n"
    "/stats — сколько сохранено, по каким темам и сколько потрачено\n"
    "/list — последние добавленные (<code>/list 20</code> — больше)\n"
    "/cat &lt;тема&gt; — всё по теме, без темы — список тем\n"
    "/retry — вернуть в очередь то, что не получилось\n"
    "/delete &lt;id&gt; — удалить запись"
)

# Префикс callback_data кнопки «Повторить» под упавшим заданием.
RETRY_PREFIX = "retry:"

LIST_LIMIT_DEFAULT = 10
LIST_LIMIT_MAX = 50


def retry_keyboard(job_id: int) -> InlineKeyboardMarkup:
    """Кнопка под сообщением упавшего задания.

    Нужна ровно для того случая, который в проекте самый частый: истекли куки
    Instagram. Человек обновляет `cookies.txt` и возвращает задание в очередь
    одним нажатием, вместо поиска ссылки в переписке.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔁 Повторить", callback_data=f"{RETRY_PREFIX}{job_id}")]
        ]
    )


def _thousands(value: int) -> str:
    """12345 → «12 345»: шестизначный расход токенов иначе не прочитать."""
    return f"{value:,}".replace(",", " ")


@router.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    data = await db.stats(message.from_user.id)
    queue = await jobs.counts(message.from_user.id)

    if not data["total"] and not queue["pending"] and not queue["failed"]:
        await message.answer("Пока ничего не сохранено. Пришли ссылку на рилс.")
        return

    lines = [f"<b>Сохранено видео:</b> {data['total']}", ""]
    for category, count in data["by_category"]:
        lines.append(f"• {html.escape(category)} — {count}")

    notes: list[str] = []
    if data["partial"]:
        # Такие рилсы ищутся по подписи и речи, но без названия и темы.
        notes.append(
            f"⚠️ Разобрано не полностью: {data['partial']} — "
            "пришли ссылку ещё раз, чтобы разобрать заново"
        )
    if queue["pending"]:
        notes.append(f"⏳ В обработке: {queue['pending']}")
    if queue["failed"]:
        notes.append(f"❌ Не получилось: {queue['failed']} — вернуть в очередь: /retry")
    if notes:
        lines.append("")
        lines.extend(notes)

    # Расшифровка локальная — квоты нет, поэтому это метрика, а не остаток
    # лимита. Раньше здесь был лимит SaluteSpeech; после переезда на whisper
    # настройка исчезла, а обращение к ней осталось и роняло /stats.
    lines.append("")
    lines.append(
        f"<b>Распознано речи:</b> {data['asr_minutes_used']} мин за этот месяц"
    )

    # Единственный живой лимит проекта — токены GigaChat, и они обновляются раз
    # в месяц. Считаем по календарному месяцу, как в личном кабинете.
    usage = data["llm_month"]
    lines.append(
        f"<b>Токены GigaChat:</b> {_thousands(usage['input_tokens'])} вход / "
        f"{_thousands(usage['output_tokens'])} выход "
        f"за этот месяц ({usage['calls']} запросов)"
    )

    await message.answer("\n".join(lines))


@router.message(Command("list"))
async def cmd_list(message: Message, command: CommandObject) -> None:
    limit = LIST_LIMIT_DEFAULT
    if command.args and command.args.strip().isdigit():
        limit = max(1, min(LIST_LIMIT_MAX, int(command.args.strip())))

    rows = await db.recent_videos(message.from_user.id, limit=limit)
    if not rows:
        await message.answer("Список пуст. Пришли ссылку на рилс.")
        return

    lines = ["<b>Последние добавленные</b>", ""]
    for row in rows:
        title = row["title"] or "без описания"
        category = f" · {row['category']}" if row["category"] else ""
        # Метка у неразобранных: иначе непонятно, почему у записи нет названия.
        mark = " ⚠️" if row["status"] != "ok" else ""
        lines.append(
            f"<code>{row['id']}</code> <a href=\"{row['url']}\">"
            f"{html.escape(title)}</a>{html.escape(category)}{mark}"
        )
    lines.append("")
    lines.append("Удалить лишнее: <code>/delete id</code>")
    await message.answer("\n".join(lines), disable_web_page_preview=True)


def _normalize_category(text: str) -> str:
    """«Дом и ремонт» → «дом_и_ремонт»: в таксономии темы записаны так."""
    return re.sub(r"\s+", "_", text.strip().lower())


async def _resolve_category(tg_user_id: int, raw: str) -> str | list[str]:
    """Подбирает тему по тому, что написал человек.

    Точного совпадения требовать нельзя: темы в таксономии с подчёркиванием
    (`дом_и_ремонт`), а человек напишет «дом и ремонт» или просто «дом». При
    неоднозначности возвращаем список тем, чтобы показать его в ответе.
    """
    available = await db.user_categories(tg_user_id)
    wanted = _normalize_category(raw)
    if wanted in available:
        return wanted
    matches = [item for item in available if item.startswith(wanted) or wanted in item]
    return matches[0] if len(matches) == 1 else available


def _categories_hint(available: list[str]) -> str:
    if not available:
        return "Тем пока нет — коллекция пуста или рилсы ещё не разобраны."
    listed = ", ".join(f"<code>{html.escape(item)}</code>" for item in available)
    return f"Темы в коллекции: {listed}"


@router.message(Command("cat"))
async def cmd_category(message: Message, command: CommandObject) -> None:
    if not command.args:
        available = await db.user_categories(message.from_user.id)
        await message.answer(
            f"{_categories_hint(available)}\n\nНапример: <code>/cat питомцы</code>"
        )
        return

    resolved = await _resolve_category(message.from_user.id, command.args)
    if isinstance(resolved, list):
        await message.answer(
            f"Не нашёл тему «{html.escape(command.args.strip())}».\n"
            f"{_categories_hint(resolved)}"
        )
        return

    rows = await db.videos_by_category(message.from_user.id, resolved)
    lines = [f"<b>{html.escape(resolved)}</b>", ""]
    for row in rows:
        title = row["title"] or "без описания"
        lines.append(
            f"<code>{row['id']}</code> <a href=\"{row['url']}\">{html.escape(title)}</a>"
        )
    await message.answer("\n".join(lines), disable_web_page_preview=True)


@router.message(Command("delete"))
async def cmd_delete(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Укажи id: <code>/delete 42</code> (посмотреть — /list)")
        return

    deleted = await db.delete_video(int(command.args.strip()), message.from_user.id)
    if deleted is None:
        await message.answer("Записи с таким id у тебя нет. Посмотреть свои — /list")
        return

    # Превью лежит вне БД, и без этой уборки оно осталось бы в /data/thumbs
    # навсегда. Каталог примонтирован и боту, и воркеру.
    thumb = deleted["thumb_path"]
    if thumb:
        with contextlib.suppress(OSError):
            Path(thumb).unlink(missing_ok=True)

    title = deleted["title"] or "запись без описания"
    await message.answer(
        f"Удалил: {html.escape(title)}.\n"
        "Если пришлёшь ссылку снова — разберу заново."
    )


@router.message(Command("retry"))
async def cmd_retry(message: Message) -> None:
    """Возвращает в очередь всё, что упало.

    Причина обычно общая — истекли куки или бот стоял, — и упало сразу
    несколько ссылок. Искать их сообщения в переписке ради кнопки неудобно.
    """
    count = await jobs.requeue_failed(message.from_user.id)
    if not count:
        await message.answer("Нечего повторять — всё, что присылал, обработано.")
        return
    await message.answer(
        f"Вернул в очередь: {count}. Прогресс покажу в тех же сообщениях, "
        "где были ошибки."
    )


@router.callback_query(F.data.startswith(RETRY_PREFIX))
async def on_retry_click(callback: CallbackQuery) -> None:
    """Кнопка «Повторить» под упавшим заданием."""
    raw = (callback.data or "").removeprefix(RETRY_PREFIX)
    if not raw.isdigit():
        await callback.answer("Не понял, что повторять")
        return

    # Владельца проверяет сам UPDATE: id задания приходит от клиента.
    requeued = await jobs.requeue(int(raw), callback.from_user.id)
    await callback.answer("Вернул в очередь" if requeued else "Это задание уже не в ошибке")
    if requeued and callback.message is not None:
        # Сразу убираем кнопку, чтобы повторное нажатие не выглядело рабочим.
        # Дальше сообщение будет править воркер по мере прохождения этапов.
        with contextlib.suppress(TelegramBadRequest):
            await callback.message.edit_text("⏳ В очереди", reply_markup=None)


@router.message(F.text.func(lambda text: bool(text) and detect_link(text) is not None))
async def on_video_link(message: Message) -> None:
    """Ссылка на рилс (Instagram или TikTok): ставим в очередь, сразу отвечаем."""
    link = detect_link(message.text)
    assert link is not None  # гарантировано фильтром
    url = link.url
    note = clip(extract_note(message.text), MAX_NOTE_CHARS)

    job_id = await jobs.enqueue(
        url=url,
        tg_user_id=message.from_user.id,
        tg_chat_id=message.chat.id,
        note=note or None,
    )
    position = await jobs.queue_position(job_id)
    suffix = "" if position <= 1 else f", позиция {position}"
    text = f"⏳ В очереди{suffix}"
    if note:
        # Подтверждаем, что пометка распознана: иначе не видно, попала ли она
        # в задание, до самой карточки после разбора.
        text += f"\n📝 {html.escape(note)}"
    sent = await message.answer(text)
    # Запоминаем, какое сообщение редактировать по мере прохождения этапов.
    await jobs.set_progress_message(job_id, sent.message_id)


@router.message(F.text)
async def on_search_query(message: Message) -> None:
    """Любой прочий текст — поисковый запрос по коллекции."""
    query = message.text.strip()
    if query.startswith("/"):
        # Опечатка в команде: искать «/statz» по архиву бессмысленно, а запрос к
        # модели стоил бы денег.
        await message.answer("Не знаю такую команду. Что умею — /help")
        return

    if not await db.videos_count(message.from_user.id):
        await message.answer(
            "Коллекция пуста — сначала пришли пару ссылок на рилсы, потом смогу искать."
        )
        return

    # Поиск — это два обращения к модели, несколько секунд. Отвечаем сразу и
    # дописываем результат в то же сообщение, чтобы чат не выглядел зависшим.
    sent = await message.answer("🔍 Ищу…")
    try:
        state = await search_graph.ainvoke(
            {"query": query, "tg_user_id": message.from_user.id}
        )
        text = format_search_results(state)
    except Exception:
        # Поиск ничего не меняет в данных, поэтому падать здесь можно только
        # молча в лог: пользователю нужен ответ, а не трейсбек.
        log.exception("Поиск по запросу %r не удался", query)
        text = "Поиск сломался, я записал ошибку в лог. Попробуй ещё раз."

    await sent.edit_text(text, disable_web_page_preview=True)


def format_search_results(state: dict) -> str:
    """Выдача поиска одним сообщением."""
    results = state.get("results") or []
    if not results:
        return (
            "Ничего похожего не нашёл.\n"
            "Попробуй другими словами или посмотри, что есть: /list и /stats."
        )

    lines: list[str] = []
    for number, item in enumerate(results, start=1):
        title = html.escape(str(item["title"]))
        head = f"{number}. <a href=\"{item['url']}\">{title}</a>"
        if item.get("category"):
            head += f" · {html.escape(str(item['category']))}"
        lines.append(head)
        if item.get("reason"):
            lines.append(f"   <i>{html.escape(str(item['reason']))}</i>")
        lines.append(f"   <code>id {item['id']}</code>")

    notes: list[str] = []
    total = state.get("total_found") or len(results)
    if total > len(results):
        notes.append(f"Показал {len(results)} из {total} — уточни запрос, если нужно другое.")
    if state.get("source") == "full_index":
        # Честно: точных совпадений не было, отбор шёл по всей коллекции.
        notes.append("Точных совпадений по словам не нашлось — смотрел по всей коллекции.")
    elif state.get("source") == "fuzzy":
        notes.append("Точных совпадений мало — часть нашёл с поправкой на опечатки.")
    degraded = state.get("degraded") or []
    if "rerank" in degraded:
        # Иначе странный порядок выдачи выглядит как поломка поиска.
        notes.append("GigaChat не ответил — порядок по совпадению слов, без разбора смысла.")
    elif "expand" in degraded:
        notes.append("GigaChat не ответил — искал по словам из запроса, без синонимов.")

    if notes:
        lines.append("")
        lines.append("\n".join(html.escape(note) for note in notes))
    return "\n".join(lines)


def format_video_card(video: dict) -> str:
    """Итоговая карточка после разбора."""
    title = video.get("title") or "Без описания"
    # Иконка типа контента — только для нового (фото/карусель), видео как было.
    icon = {"photo": "📷 ", "carousel": "🎠 "}.get(video.get("media_type"), "")
    parts = [f"<b>{icon}{html.escape(title)}</b>"]

    meta: list[str] = []
    if video.get("category"):
        meta.append(html.escape(str(video["category"])))
    if video.get("content_type"):
        meta.append(html.escape(str(video["content_type"])))
    if meta:
        parts.append(" · ".join(meta))

    if video.get("summary"):
        parts.append("")
        parts.append(html.escape(str(video["summary"])))

    tags = video.get("tags")
    if tags:
        # tags приходит из JSONB — asyncpg отдаёт его строкой.
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except json.JSONDecodeError:
                tags = []
        if tags:
            parts.append("")
            # Пробел внутри тега рвёт хэштег в Telegram на два слова
            # («#снятие наличных» → тег «#снятие» и просто текст «наличных»);
            # склеиваем подчёркиванием только для показа — в БД и search_blob
            # тег остаётся с пробелом, чтобы оба слова были искать отдельно.
            parts.append(
                " ".join(f"#{html.escape(str(tag).replace(' ', '_'))}" for tag in tags[:10])
            )

    if video.get("user_note"):
        parts.append("")
        # blockquote expandable — сворачиваемая цитата Telegram: длинная
        # пометка не растягивает карточку, а короткая разворачивается сама.
        note = html.escape(str(video["user_note"]))
        parts.append(f"<blockquote expandable>📝 {note}</blockquote>")

    if video.get("status") == "partial":
        # Честно говорим, что разобрано не всё: искать рилс можно по подписи и
        # речи, а название и категорию добавит повторная отправка ссылки.
        parts.append("")
        parts.append(
            "⚠️ Содержимое разобрать не удалось — сохранил подпись и речь. "
            "Пришли ссылку ещё раз, чтобы попробовать снова."
        )

    platform_label = {"instagram": "Открыть в Instagram", "tiktok": "Открыть в TikTok"}.get(
        video.get("platform"), "Открыть"
    )
    parts.append("")
    parts.append(f"<a href=\"{video['url']}\">{platform_label}</a>")
    parts.append(f"<code>id {video['id']}</code>")
    return "\n".join(parts)
