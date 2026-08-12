"""Разбор содержимого рилса через GigaChat: кадры + подпись + расшифровка.

Промпт живёт здесь, а не в графе: подбирать формулировки приходится часто, и
для этого не должно быть повода трогать пайплайн.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from bot import llm
from bot.config import settings
from bot.schemas import (
    MAX_CAPTION_CHARS,
    MAX_NOTE_CHARS,
    MAX_TRANSCRIPT_CHARS,
    ReelAnalysis,
    clip,
)

log = logging.getLogger(__name__)

# Нативное ограничение ответа схемой (response_format на стороне API).
# Альтернатива — "function_calling": модель зовёт фиктивную функцию с нужными
# аргументами. Выбрано json_schema, потому что оно не занимает механизм функций,
# а у GigaChat функции и вложения исторически конфликтовали.
STRUCTURED_METHOD = "json_schema"

SYSTEM_PROMPT = """\
Ты каталогизируешь короткие видео (Reels, TikTok) и посты Instagram — фото,
карусели — для личного архива.
Задача — описать содержимое так, чтобы владелец архива нашёл это видео через
полгода по смыслу, а не по точной формулировке.

Что тебе дают:
• контактный лист — кадры видео или фото публикации по порядку, слева
  направо и сверху вниз;
• подпись автора под видео;
• расшифровку речи — она автоматическая, бывает неточной или пустой;
• иногда — личную пометку владельца архива, оставленную вместе со ссылкой.

Общие правила:
• Читай текст на кадрах: субтитры, надписи, названия, ценники. Он часто точнее
  расшифровки, потому что автор его проверял сам.
• Ничего не додумывай. Если из материала не ясно, о чём речь, опиши то, что
  видно, и не изобретай подробности.
• Пиши по-русски, даже если видео на другом языке.
• Личная пометка — это слова владельца архива, а не содержимое видео. Она
  может не пересекаться с тем, что на кадрах («показать другу», «мем с
  совой»), и это нормально. Не пересказывай её в title и summary, но включи
  её смысл в synonyms и, если уместно, в tags — по ней архив тоже должны
  искать.

Что заполнять:

title — 3-8 слов, по делу и без кликбейта.

summary — 2-3 предложения: о чём видео и что полезного из него можно вынести.
Без вводных вроде «в этом видео».

category — тема видео по сути, одно значение из списка. Место съёмки само по
себе не делает видео путешествием, а еда в кадре — рецептом. Если ни одна тема
не подходит по существу, ставь «другое» и не подгоняй под ближайшую.
Спорные границы: «еда» — про людей (рецепты, продукты, заведения), а всё про
животных, включая корм и ветеринара, — «питомцы».

content_type — формат подачи, по тому, что делает автор: обзор, подборка,
туториал, рецепт, влог, новость, реклама, развлечение, другое. Смешная бытовая
сценка без пользы — это «развлечение», даже если в ней мельком говорят о еде.

tags — от 5 до 12 штук, нижний регистр, без решётки. Слова и короткие
словосочетания: корм, стерилизованные кошки, ветеринар. Меньше пяти — мало.

entities — конкретные марки, товары, места, люди, организации, названные в
видео, на кадрах или в подписи. Город и страна — это place. Если таких нет,
оставь список пустым, но не пропускай названия, которые есть в подписи.

synonyms — 5-10 запросов целиком, которыми владелец стал бы искать это видео
через полгода, своими словами и разговорно: «чем кормить кошку после
стерилизации», «тот обзор кошачьего корма», «где я видел жука во вьетнаме».
Не отдельные слова — для слов есть теги. Пустым оставлять нельзя.

language — двухбуквенный код языка самого видео (ru, en, es), а не твоего ответа.
"""


def _describe_source(
    *,
    caption: str,
    transcript: str,
    meta: dict[str, Any],
    has_speech: bool,
    note: str = "",
) -> str:
    """Собирает текстовую часть запроса."""
    lines: list[str] = []

    author = meta.get("author")
    duration = meta.get("duration_sec")
    if author:
        lines.append(f"Автор: {author}")
    if duration:
        lines.append(f"Длительность: {round(float(duration))} с")

    lines.append("")
    lines.append("ПОДПИСЬ АВТОРА:")
    lines.append(clip(caption, MAX_CAPTION_CHARS) or "(нет)")

    lines.append("")
    lines.append("РАСШИФРОВКА РЕЧИ:")
    if not has_speech:
        # Прямо говорим, почему пусто: иначе модель принимает отсутствие речи за
        # сбой и пишет в пересказ «звук не распознан». Формулировка нейтральная,
        # потому что «в видео» неверно для фотопоста.
        lines.append("(здесь нет речи — опирайся на кадры/фото и подпись)")
    else:
        lines.append(clip(transcript, MAX_TRANSCRIPT_CHARS) or "(нет)")

    if note.strip():
        lines.append("")
        lines.append("ЛИЧНАЯ ПОМЕТКА ВЛАДЕЛЬЦА АРХИВА:")
        lines.append(clip(note, MAX_NOTE_CHARS))

    return "\n".join(lines)


def _build_messages(text: str, file_ids: list[str]) -> list[Any]:
    """Собирает запрос с картинками.

    GigaChat принимает не больше одной картинки на сообщение, поэтому в режиме
    FRAME_MODE=separate кадры расходятся по отдельным сообщениям. Каждое
    подписано номером: без подписи порядок кадров для модели теряется, а
    сообщение с пустым content API не любит.
    """
    messages: list[Any] = [SystemMessage(content=SYSTEM_PROMPT)]

    if not file_ids:
        messages.append(HumanMessage(content=text))
        return messages

    first, rest = file_ids[0], file_ids[1:]
    label = "Контактный лист с кадрами публикации." if not rest else "Изображение 1."
    messages.append(
        HumanMessage(
            content=[
                {"type": "text", "text": f"{text}\n\n{label}"},
                {"type": "image", "file_id": first},
            ]
        )
    )
    for number, file_id in enumerate(rest, start=2):
        messages.append(
            HumanMessage(
                content=[
                    {"type": "text", "text": f"Изображение {number}."},
                    {"type": "image", "file_id": file_id},
                ]
            )
        )
    return messages


async def analyze_reel(
    *,
    images: list[Path],
    caption: str = "",
    transcript: str = "",
    meta: dict[str, Any] | None = None,
    has_speech: bool = False,
    note: str = "",
) -> ReelAnalysis:
    """Возвращает структурированный разбор рилса.

    Бросает `llm.LlmError`. Загруженные в GigaChat файлы удаляются всегда, в том
    числе при ошибке: хранилище не бесконечное, а мусор в нём не виден.
    """
    meta = meta or {}
    text = _describe_source(
        caption=caption, transcript=transcript, meta=meta, has_speech=has_speech, note=note
    )

    file_ids: list[str] = []
    try:
        for path in images:
            file_ids.append(await llm.upload_image(path))

        model = llm.vision_model().with_structured_output(
            ReelAnalysis, method=STRUCTURED_METHOD, include_raw=True
        )
        started = time.monotonic()
        try:
            result = await model.ainvoke(_build_messages(text, file_ids))
        except Exception as exc:
            raise llm.LlmError(f"GigaChat не ответил: {exc}") from exc
        elapsed = time.monotonic() - started

        await llm.log_usage(
            result.get("raw"),
            model=settings.gigachat_model_vision,
            label="Разбор",
            elapsed=elapsed,
        )

        if result.get("parsing_error") or result.get("parsed") is None:
            # Ответ пришёл, но не по схеме. Повтор иногда помогает — это
            # случайность генерации, а не отказ.
            raise llm.LlmError(
                f"ответ GigaChat не разобрался по схеме: {result.get('parsing_error')}"
            )

        analysis = result["parsed"]
        log.info("Разобрано: «%s» / %s", analysis.title, analysis.category.value)
        return analysis
    finally:
        for file_id in file_ids:
            await llm.delete_file(file_id)
