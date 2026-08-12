"""Печатает список моделей, реально доступных вашему ключу GigaChat.

Точные ID моделей документация не публикует, а угаданная строка даёт 404 уже
в рантайме. Запустите этот скрипт на Фазе 0 и перенесите ID в .env.

    docker compose run --rm worker python scripts/check_models.py
"""

from __future__ import annotations

import asyncio
import sys

from bot.config import settings


async def main() -> int:
    if not settings.gigachat_credentials:
        print("GIGACHAT_CREDENTIALS не заполнен в .env", file=sys.stderr)
        return 1

    from langchain_gigachat import GigaChat

    kwargs: dict[str, object] = {
        "credentials": settings.gigachat_credentials,
        "scope": settings.gigachat_scope,
        "verify_ssl_certs": settings.gigachat_verify_ssl,
    }
    if settings.gigachat_verify_ssl:
        # Без явного bundle httpx берёт certifi, а сертификата Минцифры там
        # нет — см. тот же приём в bot/llm.py.
        kwargs["ca_bundle_file"] = str(settings.gigachat_ca_bundle)

    client = GigaChat(**kwargs)

    models = await asyncio.to_thread(client.get_models)
    print("Доступные модели:")
    for model in models.data:
        print(f"  {model.id_}")

    print()
    print("Перенесите нужные ID в .env:")
    print("  GIGACHAT_MODEL_VISION=...      # анализ кадров, самая сильная")
    print("  GIGACHAT_MODEL_CHEAP=...       # расширение запроса и ранжирование")
    print("  GIGACHAT_MODEL_EMBEDDINGS=...  # только для Фазы 6")
    print()
    print("Проверьте отдельно, не появилась ли аудио-модель: сейчас расшифровка идёт")
    print("локальным whisper на CPU, и аудио-модальность GigaChat её бы разгрузила.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
