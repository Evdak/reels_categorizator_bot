"""Проверка Telegram WebApp initData (HMAC по BOT_TOKEN), см.
https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app

Секретный ключ и сама проверка — то же, что использует любой Mini App:
    secret_key = HMAC_SHA256(key=b"WebAppData", msg=BOT_TOKEN)
    hash       = HMAC_SHA256(key=secret_key,    msg=data_check_string)

Нет отдельной системы логинов: initData валидируется на каждый запрос к
/api/*, `tg_user_id` из неё — та же партиция данных, что использует бот
(`videos.tg_user_id`). CSRF-защита не нужна: аутентификация идёт явным
заголовком, а не cookie, и CsrfViewMiddleware в проекте не подключён.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from django.conf import settings
from django.http import JsonResponse

INIT_DATA_MAX_AGE_SEC = 24 * 3600


def validate_init_data(init_data: str, bot_token: str) -> int | None:
    """Возвращает tg_user_id при валидной, свежей initData — иначе None."""
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        return None
    if time.time() - auth_date > INIT_DATA_MAX_AGE_SEC:
        return None

    try:
        user = json.loads(pairs.get("user", "{}"))
    except json.JSONDecodeError:
        return None
    user_id = user.get("id")
    return user_id if isinstance(user_id, int) else None


def telegram_auth_middleware(get_response):
    """Только для /api/*: остальные пути (Mini App HTML, статика) открыты.

    Middleware-фабрика, не класс: с class-based __call__ Django иногда путает
    sync/async при построении ASGI-цепочки (TypeError на `await HttpResponse`).
    `async_capable`/`sync_capable` выставлены явно на самой функции-фабрике —
    только так их видит `django.core.handlers.base.load_middleware`, а не
    полагаемся на автоопределение по возвращаемой корутине.
    """

    async def middleware(request):
        if request.path.startswith("/api/"):
            header = request.headers.get("Authorization", "")
            init_data = header[4:] if header.startswith("tma ") else ""
            tg_user_id = validate_init_data(init_data, settings.BOT_TOKEN) if init_data else None
            if tg_user_id is None:
                return JsonResponse({"error": "unauthorized"}, status=401)
            request.tg_user_id = tg_user_id
        return await get_response(request)

    return middleware


telegram_auth_middleware.async_capable = True
telegram_auth_middleware.sync_capable = False
