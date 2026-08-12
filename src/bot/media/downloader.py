"""Общая механика скачивания через yt-dlp — платформа передаётся конфигом.

Instagram и TikTok требуют разного (куки обязательны/опциональны, свои тексты
ошибок), но сам вызов yt-dlp, разбор его ответа и типизация исключений
одинаковы. Платформенные модули (`instagram.py`, `tiktok.py`) остаются тонкими
обёртками с собственными `_ERROR_PATTERNS` и настройками.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yt_dlp

from bot.config import settings

log = logging.getLogger(__name__)

# Оборванная загрузка не должна съесть диск, если по ссылке окажется не рилс,
# а часовой эфир. yt-dlp прерывает скачивание сам, не дожидаясь конца файла.
MAX_FILESIZE_BYTES = 150 * 1024 * 1024


class DownloadError(Exception):
    """Ошибка скачивания с текстом для пользователя и признаком повторяемости."""

    def __init__(self, message: str, *, retriable: bool = False) -> None:
        super().__init__(message)
        self.user_message = message
        self.retriable = retriable


@dataclass(slots=True)
class ReelMedia:
    video_path: Path
    caption: str
    author: str | None
    duration_sec: float | None
    posted_at: date | None
    # Ссылка после редиректов: для коротких ссылок «Поделиться» отличается от той,
    # что прислал пользователь.
    webpage_url: str | None


# needles/текст/retriable — та же форма, что раньше жила прямо в instagram.py.
ErrorPatterns = list[tuple[tuple[str, ...], str, bool]]


@dataclass(frozen=True, slots=True)
class PlatformConfig:
    """Всё, чем платформенный загрузчик отличается от другого."""

    name: str  # только для логов и имени рабочей копии куки
    cookies_path: Path | None  # None → скачиваем без авторизации
    proxy: str
    error_patterns: ErrorPatterns
    fallback_error: str  # неизвестная причина отказа yt-dlp


def classify(message: str, cfg: PlatformConfig) -> DownloadError:
    low = message.lower()
    for needles, text, retriable in cfg.error_patterns:
        if any(needle in low for needle in needles):
            return DownloadError(text, retriable=retriable)
    # Неизвестная причина: считаем повторяемой — очередь сделает ещё две попытки
    # и остановится сама, а в логе останется полный текст.
    return DownloadError(cfg.fallback_error, retriable=True)


class _Logger:
    """Перехватывает вывод yt-dlp в наш лог, чтобы он не сыпался в stdout."""

    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug]"):
            log.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        log.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        log.error("yt-dlp: %s", msg)


def _runtime_cookiefile(source: Path, *, name: str) -> Path | None:
    """Отдаёт yt-dlp рабочую копию куки вместо смонтированного файла.

    yt-dlp при закрытии перезаписывает cookiefile обновлёнными куками, а файл
    примонтирован read-only — и падал на OSError. Менять монтирование на rw
    было бы неправильно: контейнер тянет недоверенный контент из интернета и
    писать в хостовый файл с сессией ему незачем.

    Копия живёт в volume, поэтому обновлённые платформой куки переживают
    перезапуск. Свежий экспорт подхватывается по времени изменения. Имя
    рабочей копии параметризовано `name`: у Instagram и TikTok разные куки, и
    им нельзя делить один файл.
    """
    if not source.exists():
        log.warning("Файла куки нет: %s", source)
        return None

    runtime = settings.media_dir / f"cookies.{name}.runtime.txt"
    runtime.parent.mkdir(parents=True, exist_ok=True)
    if not runtime.exists() or source.stat().st_mtime > runtime.stat().st_mtime:
        shutil.copyfile(source, runtime)
        log.info("Куки скопированы в рабочую копию %s", runtime)
    return runtime


def cookiefile_for(cfg: PlatformConfig) -> Path | None:
    """Рабочая копия куки для конфига платформы, если куки вообще заданы."""
    if cfg.cookies_path is None:
        return None
    return _runtime_cookiefile(cfg.cookies_path, name=cfg.name)


def _options(out_dir: Path, cfg: PlatformConfig) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "outtmpl": str(out_dir / "video.%(ext)s"),
        # Рилсы/видео отдаются одним прогрессивным mp4, склейка потоков не нужна.
        "format": "mp4/best[ext=mp4]/best",
        "max_filesize": MAX_FILESIZE_BYTES,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
        "socket_timeout": 30,
        "logger": _Logger(),
    }

    cookiefile = cookiefile_for(cfg)
    if cookiefile is not None:
        opts["cookiefile"] = str(cookiefile)

    if cfg.proxy:
        opts["proxy"] = cfg.proxy

    return opts


def _parse_upload_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def _downloaded_path(info: dict[str, Any], out_dir: Path) -> Path | None:
    for entry in info.get("requested_downloads") or []:
        path = entry.get("filepath")
        if path and Path(path).exists():
            return Path(path)
    # Фолбэк, если структура info изменится: файл всё равно лежит в нашей папке.
    return next((p for p in sorted(out_dir.glob("video.*")) if p.stat().st_size > 0), None)


def _download_blocking(url: str, out_dir: Path, cfg: PlatformConfig) -> ReelMedia:
    with yt_dlp.YoutubeDL(_options(out_dir, cfg)) as ydl:
        info = ydl.extract_info(url, download=True)

    if info is None:
        raise DownloadError(f"{cfg.name}: сервис не отдал данные о видео. Попробую ещё раз.",
                             retriable=True)

    video_path = _downloaded_path(info, out_dir)
    if video_path is None:
        raise DownloadError(
            "Видео не скачалось — возможно, оно слишком большое для рилса.",
            retriable=False,
        )

    duration = info.get("duration")
    duration_sec = float(duration) if isinstance(duration, (int, float)) else None
    # Длительность проверяем после скачивания, а не до: предварительный запрос
    # метаданных — это второе обращение к платформе на то же видео, а лимит
    # часто висит на аккаунте/IP. От разросшегося файла защищает max_filesize.
    if duration_sec is not None and duration_sec > settings.max_video_duration_sec:
        video_path.unlink(missing_ok=True)
        raise DownloadError(
            f"Видео длиннее {settings.max_video_duration_sec // 60} минут — "
            "такое не разбираю.",
            retriable=False,
        )

    return ReelMedia(
        video_path=video_path,
        caption=(info.get("description") or "").strip(),
        author=info.get("uploader") or info.get("channel") or info.get("uploader_id"),
        duration_sec=duration_sec,
        posted_at=_parse_upload_date(info.get("upload_date")),
        webpage_url=info.get("webpage_url"),
    )


async def download(url: str, out_dir: Path, cfg: PlatformConfig) -> ReelMedia:
    """Скачивает видео в `out_dir`. Бросает DownloadError с внятным текстом."""
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        # yt-dlp синхронный: в отдельный поток, иначе на 10 секунд встанет
        # весь event loop воркера вместе с LISTEN-соединением.
        media = await asyncio.to_thread(_download_blocking, url, out_dir, cfg)
    except DownloadError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        log.warning("yt-dlp (%s) не смог скачать %s: %s", cfg.name, url, exc)
        raise classify(str(exc), cfg) from exc
    except Exception as exc:
        log.exception("Неожиданная ошибка при скачивании %s", url)
        raise DownloadError("Сбой при скачивании. Попробую ещё раз.", retriable=True) from exc

    log.info(
        "Скачано (%s) %s: %.1f МБ, %s c, автор %s",
        cfg.name,
        media.video_path.name,
        media.video_path.stat().st_size / 1024 / 1024,
        media.duration_sec,
        media.author,
    )
    return media
