"""Скачивание TikTok-видео через yt-dlp и резолвинг коротких ссылок.

В отличие от Instagram, публичное видео TikTok обычно отдаётся yt-dlp без
авторизации — куки нужны только на возрастные ограничения и часть
регионально закрытого контента, поэтому здесь они опциональны (см.
`settings.tiktok_cookies_path`, по умолчанию не задан).
"""

from __future__ import annotations

from pathlib import Path

import httpx

from bot.config import settings
from bot.media.downloader import DownloadError, PlatformConfig, ReelMedia
from bot.media.downloader import classify as _classify_generic
from bot.media.downloader import download as _download_generic

__all__ = ["DownloadError", "ReelMedia", "download", "resolve_short_link"]


_ERROR_PATTERNS: list[tuple[tuple[str, ...], str, bool]] = [
    (
        # Проверено на живом сервере: TikTok блокирует датацентровые IP
        # целиком, не по аккаунту/сессии — куки тут не помогут, повторы тоже
        # (адрес не поменяется), нужен прокси.
        ("ip address is blocked", "blocked from accessing"),
        "TikTok заблокировал IP этого сервера — обычная история для\n"
        "датацентров. Нужен прокси: задай TIKTOK_PROXY в .env (см. README).",
        False,
    ),
    (
        ("captcha", "verify to continue", "verification required"),
        "TikTok просит пройти проверку (капча) — с этим IP такое бывает.\n"
        "Попробую ещё раз позже; если не поможет, нужны куки (см. README).",
        True,
    ),
    (
        ("private", "this account is private"),
        "Аккаунт закрытый — из него скачать не получится.",
        False,
    ),
    (
        ("login required", "you need to log in", "login_required", "requires authentication",
         "age-restricted"),
        "TikTok требует вход — похоже, видео возрастное или регионально\n"
        "ограниченное. Нужны куки (см. README, раздел «Куки TikTok»).",
        False,
    ),
    (
        ("rate-limit reached", "please wait a few minutes", "429", "too many requests"),
        "TikTok просит подождать — слишком много запросов.\n"
        "Попробую ещё раз через несколько минут.",
        True,
    ),
    (
        ("unable to download webpage", "timed out", "connection reset", "connection aborted",
         "temporary failure in name resolution", "proxy"),
        "Не смог дотянуться до TikTok — похоже, сеть.\nПопробую ещё раз.",
        True,
    ),
    (
        ("no video formats found",),
        "Похоже, это фотопост TikTok, а не видео — такое не разбираю.",
        False,
    ),
    (
        ("not available", "unavailable", "removed", "sorry, this page isn't available",
         "404", "http error 400"),
        "По ссылке ничего нет — видео удалили или ссылка неверная.",
        False,
    ),
    (
        ("unsupported url", "is not a valid url"),
        "Не похоже на ссылку TikTok — проверь, что скопировал целиком.",
        False,
    ),
]


def _config() -> PlatformConfig:
    return PlatformConfig(
        name="TikTok",
        cookies_path=settings.tiktok_cookies_path,
        proxy=settings.tiktok_proxy,
        error_patterns=_ERROR_PATTERNS,
        fallback_error="TikTok не отдал видео. Попробую ещё раз.",
    )


def _classify(message: str) -> DownloadError:
    return _classify_generic(message, _config())


async def download(url: str, out_dir: Path) -> ReelMedia:
    return await _download_generic(url, out_dir, _config())


async def resolve_short_link(url: str) -> str:
    """Разворачивает короткую ссылку (vm.tiktok.com/vt.tiktok.com) до полной.

    GET, а не HEAD: часть edge-узлов TikTok на HEAD отвечает не так, как на
    настоящий переход по ссылке. Тело ответа (страница-заглушка) не нужно —
    интересен только итоговый `response.url` после редиректов.
    """
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=10.0,
            proxy=settings.tiktok_proxy or None,
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        raise DownloadError(
            "Не смог развернуть короткую ссылку TikTok — похоже, сеть.\nПопробую ещё раз.",
            retriable=True,
        ) from exc
    return str(response.url)
