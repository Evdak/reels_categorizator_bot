"""Скачивание рилса через yt-dlp: куки, прокси и тексты ошибок Instagram.

Instagram требует авторизацию и вешает rate-limit на аккаунт, чьи куки
используются — механика скачивания сама по себе живёт в `media/downloader.py`
и общая с TikTok, здесь только то, чем Instagram отличается.

Отдельно — разбор постов `/p/` (фото, карусель): в отличие от рилса, там
заранее не известно, видео там или картинки, поэтому для них есть свой,
двухшаговый путь — `probe_post` + `classify_post` + `download_post_media`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import yt_dlp

from bot.config import settings
from bot.media import downloader
from bot.media.downloader import DownloadError, PlatformConfig, ReelMedia
from bot.media.downloader import classify as _classify_generic
from bot.media.downloader import download as _download_generic

# Реэкспорт для обратной совместимости: на них ссылаются scripts/smoke_test.py
# и ingest.py.
__all__ = [
    "DownloadError",
    "PostMedia",
    "ReelMedia",
    "classify_post",
    "download",
    "download_post_media",
    "probe_post",
]

log = logging.getLogger(__name__)

# Столько же слайдов карусели, сколько GigaChat принимает картинок за один
# запрос на разбор (см. комментарий у _analysis_images в graphs/ingest.py).
MAX_SLIDES = 10


# Классификация ошибок yt-dlp по тексту: структурированных кодов он не даёт,
# а разные причины требуют разной реакции. Порядок важен — более конкретные
# признаки идут раньше общих.
_ERROR_PATTERNS: list[tuple[tuple[str, ...], str, bool]] = [
    (
        # yt-dlp сваливает две причины в одну строку: «rate-limit reached or
        # login required». Куки у нас примонтированы, поэтому доминирующая
        # причина — мёртвая сессия, а повторы против настоящего лимита его
        # только усугубят. Значит, не повторяем и просим обновить куки.
        ("requested content is not available",),
        "Instagram не отдал видео: либо сессия в cookies.txt истекла, либо\n"
        "аккаунт поймал ограничение по частоте запросов.\n"
        "Начни с нового экспорта куки (см. README), это частая причина.",
        False,
    ),
    (
        ("rate-limit reached", "please wait a few minutes", "429", "too many requests"),
        "Instagram просит подождать — слишком много запросов.\n"
        "Попробую ещё раз через несколько минут.",
        True,
    ),
    (
        ("login required", "you need to log in", "login_required", "requires authentication"),
        "Instagram требует вход — похоже, сессия в cookies.txt истекла.\n"
        "Нужен свежий экспорт куки (см. README).",
        False,
    ),
    (
        ("private", "this account is private"),
        "Аккаунт закрытый — из него скачать не получится.",
        False,
    ),
    (
        ("unable to download webpage", "timed out", "connection reset", "connection aborted",
         "temporary failure in name resolution", "proxy"),
        "Не смог дотянуться до Instagram — похоже, сеть.\nПопробую ещё раз.",
        True,
    ),
    (
        # 400 на извлечение метаданных Instagram отдаёт, когда такого рилса нет:
        # проверено на выдуманном shortcode при живой сессии. Это ошибка
        # клиента, повторять её три раза бессмысленно.
        ("not available", "unavailable", "removed",
         "sorry, this page isn't available", "404", "http error 400"),
        "По ссылке ничего нет — видео удалили или shortcode неверный.",
        False,
    ),
    (
        ("unsupported url", "is not a valid url"),
        "Не похоже на ссылку рилса — проверь, что скопировал целиком.",
        False,
    ),
]


def _config() -> PlatformConfig:
    return PlatformConfig(
        name="Instagram",
        # Куки обязательны: без сессии Instagram отдаёт логин-волл.
        # --cookies-from-browser в контейнере не работает (нет профиля браузера).
        cookies_path=settings.instagram_cookies_path,
        proxy=settings.instagram_proxy,
        error_patterns=_ERROR_PATTERNS,
        fallback_error="Instagram не отдал видео. Попробую ещё раз.",
    )


def _classify(message: str) -> DownloadError:
    return _classify_generic(message, _config())


async def download(url: str, out_dir: Path) -> ReelMedia:
    return await _download_generic(url, out_dir, _config())


# --------------------------------------------------------------------------- #
# Посты /p/: фото, карусель или (изредка) одиночное видео до эпохи Reels
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class PostMedia:
    """Результат скачивания фото/карусели: готовые jpeg по порядку слайдов."""

    images: list[Path]
    media_type: str  # "photo" | "carousel"
    caption: str
    author: str | None
    posted_at: date | None


def _probe_post_blocking(url: str) -> dict[str, Any]:
    cfg = _config()
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        # В отличие от _options() (видео-путь) здесь специально False: нужны
        # все слайды карусели, а не только первый.
        "noplaylist": False,
        "logger": downloader._Logger(),
    }
    cookiefile = downloader.cookiefile_for(cfg)
    if cookiefile is not None:
        opts["cookiefile"] = str(cookiefile)
    if cfg.proxy:
        opts["proxy"] = cfg.proxy

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
    if info is None:
        raise DownloadError("Instagram не отдал данные о посте. Попробую ещё раз.", retriable=True)
    return info


async def probe_post(url: str) -> dict[str, Any]:
    """Метаданные поста без скачивания — один лёгкий запрос к Instagram.

    Отдаёт сырой словарь yt-dlp (`process=False`): для карусели — с ключом
    `entries`, для одиночного поста — сам является тем единственным слайдом.
    Дальше в `classify_post`.
    """
    try:
        return await asyncio.to_thread(_probe_post_blocking, url)
    except DownloadError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        log.warning("yt-dlp (Instagram) не смог разобрать пост %s: %s", url, exc)
        raise _classify(str(exc)) from exc
    except Exception as exc:
        log.exception("Неожиданная ошибка при разборе поста %s", url)
        raise DownloadError("Сбой при разборе поста. Попробую ещё раз.", retriable=True) from exc


def classify_post(info: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Определяет состав поста по результату `probe_post`.

    Возвращает ('video'|'photo'|'carousel', слайды[:MAX_SLIDES]). 'video' —
    одиночный элемент с реальной видеодорожкой (пост, ещё не Reels, но по
    сути видео): для него дальше используется обычный `download()` с полным
    аудио/ASR-разбором, а не облегчённый фото-путь.
    """
    entries = info.get("entries")
    slides = list(entries) if entries is not None else [info]
    slides = slides[:MAX_SLIDES]
    if len(slides) == 1 and slides[0].get("formats"):
        return "video", slides
    return ("carousel" if len(slides) > 1 else "photo"), slides


def _post_date(timestamp: Any) -> date | None:
    """У постов `timestamp` — unix-время, а не `upload_date` (YYYYMMDD)."""
    if not isinstance(timestamp, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC).date()
    except (OverflowError, OSError, ValueError):
        return None


async def download_post_media(
    info: dict[str, Any], slides: list[dict[str, Any]], out_dir: Path
) -> PostMedia:
    """Тянет лучшую картинку каждого слайда напрямую с CDN Instagram.

    Ни разу не обращается к самому Instagram (только к CDN по уже известным
    подписанным ссылкам из `probe_post`) — это осознанно: у видео-слайдов
    формат отдаёт видео без звука (DASH, отдельная звуковая дорожка), и
    докачивать/сшивать её здесь незачем — по решению пользователя видео-слайды
    карусели разбираются как фото, одним постер-кадром из thumbnails.

    Один битый слайд не должен ронять весь пост — пропускаем его и идём дальше.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    images: list[Path] = []
    async with httpx.AsyncClient(
        timeout=20.0, proxy=settings.instagram_proxy or None
    ) as client:
        for index, entry in enumerate(slides):
            thumbs = entry.get("thumbnails") or []
            if not thumbs:
                continue
            headers = entry.get("http_headers") or info.get("http_headers") or {}
            try:
                response = await client.get(thumbs[-1]["url"], headers=headers)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                log.warning("Слайд %d не скачался: %s", index, exc)
                continue
            # Имя строго под шаблон build_contact_sheet ("frame_%03d.jpg") —
            # иначе склейка листа молча не находит файлы и разбор идёт по
            # каждому слайду отдельным сообщением (дороже и медленнее).
            path = out_dir / f"frame_{index:03d}.jpg"
            path.write_bytes(response.content)
            images.append(path)

    if not images:
        raise DownloadError("Не смог скачать ни одной картинки из поста.", retriable=True)

    log.info("Скачано (Instagram post) слайдов: %d из %d", len(images), len(slides))
    return PostMedia(
        images=images,
        media_type="carousel" if len(slides) > 1 else "photo",
        caption=(info.get("description") or "").strip(),
        author=info.get("uploader") or info.get("uploader_id"),
        posted_at=_post_date(info.get("timestamp")),
    )
