"""LangGraph-пайплайн разбора рилса.

    resolve → dedupe → download → extract_media → [transcribe] → build_sheet
            → analyze → persist → cleanup

Расшифровка — условный узел: без звуковой дорожки или на тишине он пропускается.

Ни один узел после `download` не роняет задание из-за своей неудачи: скачивание
стоит запроса к Instagram, который считает каждое обращение, и терять его из-за
молчащей расшифровки или недоступного GigaChat неправильно. Такой рилс
сохраняется со статусом `partial` и остаётся находимым по подписи и речи, а при
повторной отправке ссылки разбирается заново (`dedupe` пропускает только `ok`).
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, StateGraph

from bot import db, jobs
from bot.analysis import analyze_reel
from bot.config import settings
from bot.llm import LlmError
from bot.media import asr, frames, instagram, tiktok
from bot.media.downloader import DownloadError
from bot.schemas import ReelAnalysis, build_search_blob
from bot.urls import canonical_url, detect_link

log = logging.getLogger(__name__)

# Модули, а не их .download напрямую: scripts/smoke_test.py подменяет
# instagram.download на заглушку в рантайме (`ingest.instagram.download = ...`),
# и резолвиться это должно на каждый вызов, а не один раз при импорте.
_DOWNLOAD_MODULES = {"instagram": instagram, "tiktok": tiktok}


def workdir(platform: str, shortcode: str) -> Path:
    """Папка под временные файлы одного видео.

    Путь детерминированный: повторная попытка подберёт ту же папку и начнёт с
    чистого листа, а не оставит рядом второй набор кадров. Платформа —
    префиксом, а не вложенной папкой: `sweep_media` в worker.py проходит
    `media_dir` одним уровнем и должен видеть готовое имя папки целиком.
    """
    return settings.media_dir / f"{platform}_{shortcode}"


def discard_workdir(platform: str, shortcode: str) -> None:
    """Удаляет временные файлы. Безопасно вызывать повторно и после сбоя."""
    shutil.rmtree(workdir(platform, shortcode), ignore_errors=True)


class IngestState(TypedDict, total=False):
    # Вход
    job_id: int
    url: str
    tg_user_id: int
    # Личная пометка, оставленная вместе со ссылкой («показать другу»).
    note: str
    # Не удалять кадры и лист в конце: нужно для отладки через scripts/probe.py.
    keep_media: bool

    # Заполняется по ходу
    platform: str
    shortcode: str
    # Instagram /p/ (в отличие от /reel(s)/): состав неизвестен заранее,
    # node_download сперва спрашивает probe_post/classify_post. Для остальных
    # ссылок отсутствует — читается через .get(..., False).
    ig_post: bool
    # "video" (обычный путь, звук+ASR) | "photo" | "carousel" (готовые кадры,
    # extract_media/transcribe пропускаются, см. route_after_download).
    media_type: str
    video_path: str
    audio_path: str
    frames: list[str]
    sheet_path: str
    thumb_path: str
    caption: str
    meta: dict[str, Any]
    transcript: str
    has_speech: bool
    asr_seconds: float
    analysis: dict[str, Any]

    # Результат
    video_id: int
    existing_id: int
    error: str


class IngestError(Exception):
    """Ошибка пайплайна с текстом, который не стыдно показать пользователю.

    `retriable` отделяет «попробуй ещё раз» (сеть, rate-limit) от
    «повторять бессмысленно» (приватный аккаунт, битая ссылка).
    """

    def __init__(self, message: str, *, retriable: bool = False) -> None:
        super().__init__(message)
        self.user_message = message
        self.retriable = retriable


async def node_resolve(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "resolve")
    link = detect_link(state["url"])

    if link is None:
        raise IngestError("Не похоже на ссылку рилса — проверь, что скопировал целиком.")

    if link.platform == "instagram" and link.is_short:
        # Короткая ссылка «Поделиться» не содержит shortcode — резолвинг стоил
        # бы отдельного запроса к Instagram, а он считает каждое обращение
        # против лимита аккаунта. Проще попросить полную ссылку.
        raise IngestError(
            "Короткие ссылки «Поделиться» пока не поддерживаются.\n"
            "Открой рилс в Instagram и скопируй ссылку из адресной строки.",
            retriable=False,
        )

    if link.platform == "tiktok" and link.is_short:
        # У TikTok, наоборот, короткая ссылка — обычный итог шеринга из
        # приложения, и её стоит разворачивать: это лёгкий GET за редиректом,
        # а не скачивание видео.
        try:
            resolved_url = await tiktok.resolve_short_link(link.url)
        except DownloadError as exc:
            raise IngestError(exc.user_message, retriable=exc.retriable) from exc
        link = detect_link(resolved_url)
        if link is None or link.shortcode is None:
            raise IngestError("По ссылке ничего нет — видео удалили или ссылка не рабочая.")

    if link.shortcode is None:
        raise IngestError("Не похоже на ссылку рилса — проверь, что скопировал целиком.")

    canonical = canonical_url(link.platform, link.shortcode, link.author, is_post=link.is_post)
    # sweep_media/_discard_media в worker.py считают имя рабочей папки по
    # jobs.url — без этого короткая ссылка TikTok осталась бы в БД
    # неразрешённой, и они не смогли бы найти папку задания.
    await jobs.set_url(state["job_id"], canonical)
    return {
        **state,
        "platform": link.platform,
        "shortcode": link.shortcode,
        "url": canonical,
        "ig_post": link.platform == "instagram" and link.is_post,
    }


async def node_dedupe(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "dedupe")
    platform = state.get("platform", "instagram")
    existing = await db.find_video(platform, state["shortcode"])
    # Разобранное видео не качаем и не анализируем повторно. Недоразобранное
    # (status != 'ok') прогоняем заново — прошлый раз мог упасть на полпути.
    if existing is not None and existing["status"] == "ok":
        return {**state, "existing_id": existing["id"]}
    return state


def route_after_dedupe(state: IngestState) -> Literal["download", "already_saved"]:
    return "already_saved" if state.get("existing_id") else "download"


async def node_already_saved(state: IngestState) -> IngestState:
    """Дубль: сразу отдаём существующую запись, не тратя запрос и токены."""
    note = state.get("note")
    if note:
        # Этот путь не заходит в node_persist — без явной дозаписи пометка от
        # повторной отправки ссылки терялась бы молча.
        await db.attach_note(state["existing_id"], note)
    return {**state, "video_id": state["existing_id"]}


async def node_download(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "download")
    platform = state.get("platform", "instagram")
    shortcode = state["shortcode"]

    # Чистим папку до скачивания: прошлая попытка могла оборваться на середине,
    # и её кадры попали бы в контактный лист этой.
    discard_workdir(platform, shortcode)
    target = workdir(platform, shortcode)

    if platform == "instagram" and state.get("ig_post"):
        # /p/: заранее не известно, видео там, фото или карусель — сперва
        # лёгкий запрос метаданных, а не сразу скачивание.
        try:
            info = await instagram.probe_post(state["url"])
            kind, slides = instagram.classify_post(info)
        except DownloadError as exc:
            discard_workdir(platform, shortcode)
            raise IngestError(exc.user_message, retriable=exc.retriable) from exc

        if kind != "video":
            try:
                post = await instagram.download_post_media(info, slides, target)
            except DownloadError as exc:
                discard_workdir(platform, shortcode)
                raise IngestError(exc.user_message, retriable=exc.retriable) from exc
            thumb = await frames.make_image_thumb(
                post.images[0], settings.thumbs_dir / f"{platform}_{shortcode}.jpg"
            )
            return {
                **state,
                "media_type": post.media_type,
                # Кадры уже готовы — extract_media/transcribe дальше не идём,
                # см. route_after_download.
                "frames": [str(path) for path in post.images],
                "thumb_path": str(thumb),
                "caption": post.caption,
                "meta": {
                    "author": post.author,
                    "duration_sec": None,
                    "posted_at": post.posted_at,
                },
            }
        # kind == "video": одиночный видео-пост (до эпохи Reels). Дальше —
        # обычный путь ниже, второй вызов yt-dlp сам скачает видео со звуком.

    try:
        media = await _DOWNLOAD_MODULES[platform].download(state["url"], target)
    except DownloadError as exc:
        discard_workdir(platform, shortcode)
        raise IngestError(exc.user_message, retriable=exc.retriable) from exc

    return {
        **state,
        "media_type": "video",
        "video_path": str(media.video_path),
        "caption": media.caption,
        "meta": {
            "author": media.author,
            "duration_sec": media.duration_sec,
            "posted_at": media.posted_at,
        },
    }


def route_after_download(state: IngestState) -> Literal["extract_media", "build_sheet"]:
    """Фото/карусель приходят с уже готовыми кадрами — извлекать не из чего."""
    return "build_sheet" if state.get("media_type") in ("photo", "carousel") else "extract_media"


async def node_extract_media(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "extract_media")
    platform = state.get("platform", "instagram")
    video = Path(state["video_path"])
    target = workdir(platform, state["shortcode"])

    try:
        info = await frames.probe(video)
        duration = float(info["duration_sec"]) or (state.get("meta") or {}).get("duration_sec") or 0
        frame_paths = await frames.extract_frames(
            video, target, settings.frame_count, float(duration)
        )
        thumb = await frames.make_thumb(
            video,
            settings.thumbs_dir / f"{platform}_{state['shortcode']}.jpg",
            position=min(1.0, duration / 4),
        )

        # Дорожки может не быть вовсе (беззвучный рилс) — тогда и файл создавать
        # незачем, ffmpeg на такое ругается.
        audio_path = ""
        has_sound = False
        if info["has_audio"]:
            audio = await frames.extract_audio(video, target / "audio.wav")
            has_sound = not await frames.is_silent(audio)
            audio_path = str(audio)
            if not has_sound:
                log.info("%s: дорожка есть, но тишина — расшифровку пропускаю", state["shortcode"])
    except frames.MediaError as exc:
        log.warning("%s: ffmpeg не справился: %s", state["shortcode"], exc)
        raise IngestError(
            "Не смог разобрать видео на кадры. Попробую ещё раз.", retriable=True
        ) from exc

    meta = {**(state.get("meta") or {}), "duration_sec": duration or None}
    return {
        **state,
        "meta": meta,
        "frames": [str(path) for path in frame_paths],
        "audio_path": audio_path,
        "thumb_path": str(thumb),
        "has_speech": has_sound,
    }


def route_after_extract(state: IngestState) -> Literal["transcribe", "build_sheet"]:
    return "transcribe" if state.get("audio_path") and state.get("has_speech") else "build_sheet"


async def node_transcribe(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "transcribe")
    duration = float((state.get("meta") or {}).get("duration_sec") or 0.0)

    try:
        result = await asr.get_transcriber().transcribe(Path(state["audio_path"]), duration)
    except asr.AsrError as exc:
        # Не роняем задание: без транскрипта анализ построится на кадрах и
        # подписи. Терять видео целиком из-за молчащей расшифровки — хуже.
        log.warning("%s: расшифровка не удалась: %s", state["shortcode"], exc)
        return {**state, "transcript": "", "has_speech": False, "asr_seconds": 0.0}

    return {
        **state,
        "transcript": result.text,
        "has_speech": result.has_speech,
        "asr_seconds": result.seconds,
        "meta": {**(state.get("meta") or {}), "language": result.language},
    }


async def node_build_sheet(state: IngestState) -> IngestState:
    """Склеивает кадры в один лист — GigaChat берёт одну картинку на сообщение."""
    if settings.frame_mode == "separate":
        # Режим для мелкого текста на кадрах: отдаём кадры по одному, лимит
        # GigaChat — 10 картинок на запрос, шести хватает.
        return state

    await jobs.set_stage(state["job_id"], "build_sheet")
    frame_paths = [Path(path) for path in state.get("frames") or []]
    if not frame_paths:
        return state

    try:
        sheet = await frames.build_contact_sheet(
            frame_paths,
            workdir(state.get("platform", "instagram"), state["shortcode"]) / "sheet.jpg",
        )
    except frames.MediaError as exc:
        # Лист — не единственный путь: на Фазе 3 анализ сможет пойти по кадрам.
        log.warning("%s: контактный лист не собрался: %s", state["shortcode"], exc)
        return state

    return {**state, "sheet_path": str(sheet)}


def _analysis_images(state: IngestState) -> list[Path]:
    """Что показать модели: контактный лист либо кадры по одному."""
    sheet = state.get("sheet_path")
    if sheet:
        return [Path(sheet)]
    # Лист не собрался или FRAME_MODE=separate. Лимит GigaChat — 10 картинок на
    # запрос, кадров у нас шесть, но обрезаем на всякий случай.
    return [Path(path) for path in (state.get("frames") or [])][:10]


async def node_analyze(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "analyze")
    images = _analysis_images(state)

    try:
        result = await analyze_reel(
            images=images,
            caption=state.get("caption") or "",
            transcript=state.get("transcript") or "",
            meta=state.get("meta") or {},
            has_speech=bool(state.get("has_speech")),
            note=state.get("note") or "",
        )
    except LlmError as exc:
        # Дальше идём без разбора: рилс сохранится как partial, останется
        # находимым по подписи и речи и переразберётся при повторной отправке.
        log.warning("%s: разбор не удался: %s", state["shortcode"], exc)
        return {**state, "analysis": {}}

    # В состоянии держим dict, а не объект: состояние уезжает в чекпоинтер
    # Postgres, и всё в нём должно сериализоваться без сюрпризов.
    return {**state, "analysis": result.model_dump(mode="json")}


async def node_cleanup(state: IngestState) -> IngestState:
    """Удаляет видео, звук и кадры. Превью лежит отдельно и остаётся."""
    platform = state.get("platform", "instagram")
    if state.get("keep_media"):
        log.info("Файлы оставлены для отладки: %s", workdir(platform, state["shortcode"]))
        return state
    discard_workdir(platform, state["shortcode"])
    return state


async def node_persist(state: IngestState) -> IngestState:
    await jobs.set_stage(state["job_id"], "persist")
    raw_analysis = state.get("analysis") or {}
    analysis = ReelAnalysis.model_validate(raw_analysis) if raw_analysis else None

    video_id = await db.upsert_video(
        shortcode=state["shortcode"],
        url=state["url"],
        tg_user_id=state["tg_user_id"],
        platform=state.get("platform", "instagram"),
        media_type=state.get("media_type", "video"),
        author=(state.get("meta") or {}).get("author"),
        duration_sec=(state.get("meta") or {}).get("duration_sec"),
        posted_at=(state.get("meta") or {}).get("posted_at"),
        caption=state.get("caption"),
        transcript=state.get("transcript"),
        thumb_path=state.get("thumb_path"),
        asr_seconds=state.get("asr_seconds", 0.0),
        # 'ok' только когда анализ действительно есть, иначе 'partial':
        # так /stats честно показывает, что разобрано не всё.
        status="ok" if analysis else "partial",
        user_note=state.get("note") or None,
    )

    # Строку в analysis пишем даже без разбора: в search_blob попадут подпись и
    # расшифровка, и рилс будет находиться поиском, пусть без названия и
    # категории. Иначе он выпал бы из поиска полностью.
    await db.save_analysis(
        video_id,
        title=analysis.title if analysis else None,
        summary=analysis.summary if analysis else None,
        category=analysis.category.value if analysis else None,
        content_type=analysis.content_type if analysis else None,
        tags=analysis.tags if analysis else [],
        entities=[e.model_dump() for e in analysis.entities] if analysis else [],
        synonyms=analysis.synonyms if analysis else [],
        # Язык от whisper точнее: он слышал звук, а модель судит по тексту.
        # Но на беззвучном рилсе whisper молчит — тогда берём мнение модели,
        # а если и оно пустое (бывает), пишем NULL, а не пустую строку.
        language=(state.get("meta") or {}).get("language")
        or (analysis.language if analysis else "")
        or None,
        has_speech=bool(state.get("has_speech")),
        model=settings.gigachat_model_vision if analysis else None,
        search_blob=build_search_blob(
            analysis,
            caption=state.get("caption"),
            transcript=state.get("transcript"),
            author=(state.get("meta") or {}).get("author"),
            user_note=state.get("note"),
        ),
    )
    return {**state, "video_id": video_id}


def build_graph(checkpointer: Any = None) -> Any:
    """Собирает граф. `checkpointer` — снимки состояния между узлами.

    Воркер передаёт чекпоинтер Postgres, чтобы повтор упавшего задания
    продолжался с упавшего узла (см. `bot.checkpointer`). Отладочным скриптам он
    не нужен: там прогон одноразовый, а лишние таблицы только мешают.
    """
    graph = StateGraph(IngestState)

    graph.add_node("resolve", node_resolve)
    graph.add_node("dedupe", node_dedupe)
    graph.add_node("already_saved", node_already_saved)
    graph.add_node("download", node_download)
    graph.add_node("extract_media", node_extract_media)
    graph.add_node("transcribe", node_transcribe)
    graph.add_node("build_sheet", node_build_sheet)
    graph.add_node("analyze", node_analyze)
    graph.add_node("persist", node_persist)
    graph.add_node("cleanup", node_cleanup)

    graph.set_entry_point("resolve")
    graph.add_edge("resolve", "dedupe")
    graph.add_conditional_edges(
        "dedupe",
        route_after_dedupe,
        {"already_saved": "already_saved", "download": "download"},
    )
    graph.add_edge("already_saved", END)

    graph.add_conditional_edges(
        "download",
        route_after_download,
        {"extract_media": "extract_media", "build_sheet": "build_sheet"},
    )
    graph.add_conditional_edges(
        "extract_media",
        route_after_extract,
        {"transcribe": "transcribe", "build_sheet": "build_sheet"},
    )
    graph.add_edge("transcribe", "build_sheet")
    graph.add_edge("build_sheet", "analyze")
    graph.add_edge("analyze", "persist")
    graph.add_edge("persist", "cleanup")
    graph.add_edge("cleanup", END)

    return graph.compile(checkpointer=checkpointer)


# Граф без чекпоинтера — для probe.py и дымового теста. Воркер собирает свой.
ingest_graph = build_graph()
