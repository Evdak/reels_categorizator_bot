"""Клиенты GigaChat: vision для разбора кадров, дешёвая текстовая для поиска.

Единственное место, где создаются модели. Клиент живёт в процессе: внутри он
держит access_token и обновляет его сам, а создавать его на каждый рилс значит
каждый раз ходить за токеном.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from bot import db
from bot.config import settings

log = logging.getLogger(__name__)

# GigaChat не принимает изображения больше 15 МБ (запрос целиком — до 80 МБ).
MAX_IMAGE_BYTES = 15 * 1024 * 1024


class LlmError(Exception):
    """Обращение к GigaChat не удалось.

    `retriable=False` для того, что не изменится от повтора: кончились токены,
    неверный ключ, картинка больше лимита.
    """

    def __init__(self, message: str, *, retriable: bool = True) -> None:
        super().__init__(message)
        self.user_message = message
        self.retriable = retriable


_models: dict[str, Any] = {}


def _build(model_name: str) -> Any:
    from langchain_gigachat import GigaChat

    if not settings.gigachat_credentials:
        raise LlmError(
            "GIGACHAT_CREDENTIALS не заполнен — разбирать содержимое нечем.",
            retriable=False,
        )

    kwargs: dict[str, Any] = {
        "credentials": settings.gigachat_credentials,
        "scope": settings.gigachat_scope,
        "model": model_name,
        "verify_ssl_certs": settings.gigachat_verify_ssl,
        "timeout": settings.gigachat_timeout_sec,
        # Разбор — задача на извлечение фактов, а не на сочинение. Низкая
        # температура заметно снижает шанс выдуманных деталей.
        "temperature": 0.1,
        # Проверка на «нежелательный контент» иногда срабатывает на безобидных
        # рилсах и обрезает ответ. Нам нужен разбор, а не модерация.
        "profanity_check": False,
    }
    if settings.gigachat_verify_ssl:
        # Без явного bundle httpx берёт certifi, а сертификата Минцифры там нет:
        # `update-ca-certificates` в образе кладёт его в системный
        # /etc/ssl/certs/ca-certificates.crt, до которого certifi не имеет
        # отношения. Так что при verify=true путь надо указать руками, иначе
        # получим SSLCertVerificationError на ровном месте.
        kwargs["ca_bundle_file"] = str(settings.gigachat_ca_bundle)

    log.info("Создаю клиент GigaChat, модель %s", model_name)
    return GigaChat(**kwargs)


def _get(model_name: str) -> Any:
    if model_name not in _models:
        _models[model_name] = _build(model_name)
    return _models[model_name]


def vision_model() -> Any:
    """Сильная модель: разбор кадров. Один запрос на рилс."""
    return _get(settings.gigachat_model_vision)


def cheap_model() -> Any:
    """Дешёвая модель: расширение поискового запроса и ранжирование (Фаза 4)."""
    return _get(settings.gigachat_model_cheap)


async def log_usage(raw: Any, *, model: str, label: str, elapsed: float) -> None:
    """Пишет расход токенов в лог и в БД.

    Стоимость запросов иначе не видна вообще: заметить, что разбор рилса или
    поиск стали стоить втрое больше, надо до счёта, а не по нему. В БД — чтобы
    /stats показывал расход за месяц: квота GigaChat обновляется раз в месяц.
    """
    usage = getattr(raw, "usage_metadata", None) or {}
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    log.info(
        "%s через %s: %.1f с, токенов вход %s / выход %s",
        label,
        model,
        elapsed,
        input_tokens or "?",
        output_tokens or "?",
    )
    # Нулевой расход не пишем: значит, модель не вернула usage_metadata (так
    # ведут себя подменённые модели в тестах), и запись была бы ложной.
    if input_tokens or output_tokens:
        await db.log_llm_usage(
            model=model,
            label=label,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            elapsed_sec=elapsed,
        )


async def upload_image(path: Path) -> str:
    """Загружает картинку в хранилище GigaChat, возвращает file_id.

    Картинка прикладывается к сообщению по id, а не байтами — так устроен API.
    Файл висит в хранилище до удаления, поэтому вызывающий обязан вызвать
    `delete_file` (см. `analysis.analyze_reel`).
    """
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise LlmError(
            f"Картинка {path.name} — {size / 1024 / 1024:.1f} МБ, "
            f"лимит GigaChat {MAX_IMAGE_BYTES // 1024 // 1024} МБ.",
            retriable=False,
        )

    try:
        uploaded = await vision_model().aupload_file(
            # Кортеж, а не открытый файл: имя и content-type нужны серверу, а по
            # расширению он их не угадывает.
            (path.name, path.read_bytes(), "image/jpeg"),
            purpose="general",
        )
    except LlmError:
        raise
    except Exception as exc:
        raise LlmError(f"не удалось загрузить кадры в GigaChat: {exc}") from exc

    log.debug("Загружен файл %s (%s, %.0f КБ)", uploaded.id_, path.name, size / 1024)
    return uploaded.id_


async def delete_file(file_id: str) -> None:
    """Убирает файл из хранилища GigaChat.

    Не бросает: разбор уже получен, и падать из-за неубранного файла глупо.
    В худшем случае в хранилище останется мусор — о нём будет warning.
    """
    try:
        await vision_model().adelete_file(file_id)
    except Exception as exc:
        log.warning("Файл %s остался в хранилище GigaChat: %s", file_id, exc)
