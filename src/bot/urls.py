"""Распознавание ссылок Instagram и TikTok.

Маршрутизация «ссылка или поисковый запрос» делается здесь регуляркой, а не
LLM-роутером: детерминированно, бесплатно и не ошибается.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Platform = Literal["instagram", "tiktok"]

# /reel/, /reels/, /p/ (обычный пост — фото, карусель или видео до Reels),
# плюс вариант с именем автора в пути: instagram.com/username/reel/SHORTCODE/.
# Группа kind различает reel/p — от неё зависит, идём ли мы по быстрому пути
# «это точно видео» или сперва спрашиваем состав поста (см. node_resolve).
_IG_REEL_RE = re.compile(
    r"""
    https?://(?:www\.)?instagram\.com/
    (?:[A-Za-z0-9_.]+/)?                 # необязательный username в пути
    (?P<kind>reels?|p)/
    (?P<shortcode>[A-Za-z0-9_-]{5,})
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Короткие ссылки «Поделиться»: shortcode отдаётся только после редиректа. У
# Instagram это отклоняется (см. is_short в node_resolve) — резолвинг стоил бы
# отдельного обращения к Instagram, который считает каждый запрос против
# лимита аккаунта. У TikTok, наоборот, такая ссылка — обычный результат шеринга
# из приложения, и её стоит разворачивать (см. tiktok.resolve_short_link).
_IG_SHARE_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/(?:share|reel/share)/[A-Za-z0-9_-]+",
    re.IGNORECASE,
)

# tiktok.com/@username/video/1234567890123456789 — только /video/, не /photo/:
# фотопосты-слайдшоу этот бот не разбирает, пусть остаются нераспознанной
# ссылкой и уходят в поиск, а не в очередь на скачивание.
_TIKTOK_RE = re.compile(
    r"""
    https?://(?:www\.|m\.)?tiktok\.com/
    @(?P<author>[A-Za-z0-9_.]{1,24})/
    video/
    (?P<shortcode>\d{6,25})
    """,
    re.VERBOSE | re.IGNORECASE,
)

# vm.tiktok.com/XXXX, vt.tiktok.com/XXXX — то, что обычно даёт кнопка
# «Поделиться» в самом приложении TikTok. shortcode/author узнаются только
# после редиректа.
_TIKTOK_SHORT_RE = re.compile(
    r"https?://(?:vm|vt)\.tiktok\.com/[A-Za-z0-9]+/?",
    re.IGNORECASE,
)

# Порядок важен: конкретные паттерны раньше общих на той же платформе не
# нужны здесь (шер и полная ссылка Instagram/TikTok взаимно исключающие), но
# сам список должен быть стабильным, чтобы «первая ссылка в тексте» была
# детерминированной.
_PATTERNS: list[tuple[Platform, re.Pattern[str], bool]] = [
    ("instagram", _IG_REEL_RE, False),
    ("instagram", _IG_SHARE_RE, True),
    ("tiktok", _TIKTOK_RE, False),
    ("tiktok", _TIKTOK_SHORT_RE, True),
]


@dataclass(frozen=True, slots=True)
class Link:
    """Распознанная в тексте ссылка на видео."""

    platform: Platform
    url: str  # ровно то, что совпало в тексте
    shortcode: str | None  # None для короткой ссылки — узнаётся после резолвинга
    author: str | None
    is_short: bool  # нужен резолвинг редиректа перед dedupe/download
    # Instagram /p/, а не /reel(s)/: заранее не известно, видео там, фото или
    # карусель — node_resolve пускает такую ссылку через отдельную проверку
    # состава поста, а не сразу в пайплайн «это видео». Для TikTok всегда False.
    is_post: bool = False


def _locate(text: str) -> tuple[Platform, re.Match[str], bool] | None:
    for platform, pattern, is_short in _PATTERNS:
        match = pattern.search(text)
        if match:
            return platform, match, is_short
    return None


def detect_link(text: str) -> Link | None:
    """Возвращает первую распознанную ссылку на рилс/видео из текста."""
    found = _locate(text)
    if found is None:
        return None
    platform, match, is_short = found
    groups = match.groupdict()
    return Link(
        platform=platform,
        url=match.group(0),
        shortcode=groups.get("shortcode"),
        author=groups.get("author"),
        is_short=is_short,
        is_post=groups.get("kind", "").lower() == "p",
    )


def extract_note(text: str) -> str | None:
    """Личная пометка рядом со ссылкой: «показать другу», «мем с совой».

    Ссылка в сообщении почти всегда идёт с хвостом, которого нет в самом
    совпадении регулярки — конечным «/» или «?igsh=...»/«?_t=...» из копипаста.
    Это часть URL, а не пометка, поэтому хвост до первого пробела или переноса
    строки съедаем вместе с совпадением, а не только его. Оставшееся — то,
    что человек дописал сам, на той же строке или следующей.
    """
    found = _locate(text)
    if found is None:
        return None
    _, match, _ = found
    start, end = match.span()
    while end < len(text) and not text[end].isspace():
        end += 1
    remainder = (text[:start] + text[end:]).strip()
    return remainder or None


def canonical_url(
    platform: Platform, shortcode: str, author: str | None = None, *, is_post: bool = False
) -> str:
    """Стабильная ссылка без мусора (трекинг-параметров, лишнего в пути).

    Нужна, чтобы `workdir()`/дедуп/скачивание всегда работали с одной и той же
    формой ссылки, независимо от того, как её вставил человек.

    `is_post` сохраняет исходный вариант пути (`/p/` вместо `/reel/`) для
    постов Instagram: шорткод у Instagram общий для обеих форм, но неизвестно,
    всегда ли `/reel/{shortcode}/` резолвится для фото/карусели, поэтому проще
    не гадать и вести себя так, как пришла ссылка.
    """
    if platform == "instagram":
        kind = "p" if is_post else "reel"
        return f"https://www.instagram.com/{kind}/{shortcode}/"
    # "@_" — рабочий плейсхолдер: TikTok резолвит видео по id, а не по имени
    # автора в пути, так что неизвестный/неточный username не мешает.
    return f"https://www.tiktok.com/@{author or '_'}/video/{shortcode}"
