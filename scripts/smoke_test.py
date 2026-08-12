"""Дымовой тест: очередь, дедупликация, русский стемминг, медиапайплайн.

Проверяет то, на что опирается вся архитектура, и чистит за собой. Instagram не
дёргает: узлы графа вызываются напрямую, а ffmpeg проверяется на синтетическом
видео. Живой рилс — это scripts/probe.py.

    docker compose run --rm worker python scripts/smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, StateGraph

from bot import checkpointer, db, jobs, worker
from bot.config import settings
from bot.graphs import ingest, search
from bot.graphs.ingest import (
    IngestError,
    node_dedupe,
    node_persist,
    node_resolve,
    route_after_dedupe,
    route_after_extract,
)
from bot.handlers import (
    RETRY_PREFIX,
    _normalize_category,
    _resolve_category,
    _thousands,
    format_search_results,
    retry_keyboard,
)
from bot.llm import LlmError
from bot.media import asr, frames, instagram
from bot.schemas import (
    ReelAnalysis,
    RerankHit,
    RerankResult,
    SearchQuery,
    build_search_blob,
)

TEST_USER = -999  # отрицательный id: с реальными пользователями не столкнётся
# Чекпоинт учебного графа: id заведомо не совпадёт с настоящим заданием.
TOY_JOB = -12345
# Метка расхода токенов, по которой уборка отличает свои записи от настоящих:
# таблица llm_usage общая, пользователя в ней нет (квота выдана на ключ).
USAGE_LABEL = "smoke-test"
OK = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"

failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {OK if condition else FAIL} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(name)


async def cleanup() -> None:
    await db.pool().execute("DELETE FROM jobs WHERE tg_user_id = $1", TEST_USER)
    await db.pool().execute("DELETE FROM videos WHERE tg_user_id = $1", TEST_USER)
    # Расход токенов считается по всей установке, поэтому свои записи убираем:
    # иначе /stats показал бы придуманные тестом токены.
    await db.pool().execute("DELETE FROM llm_usage WHERE label = $1", USAGE_LABEL)
    shutil.rmtree(settings.media_dir / "smoke", ignore_errors=True)
    shutil.rmtree(settings.media_dir / "smoke_post", ignore_errors=True)
    for name in ("SweepAbandoned", "instagram_SweepActive", "SweepFresh"):
        shutil.rmtree(settings.media_dir / name, ignore_errors=True)


async def test_queue() -> None:
    print("\n[1] Очередь: постановка, захват, SKIP LOCKED")

    ids = [
        await jobs.enqueue(
            url=f"https://www.instagram.com/reel/TestCode{i:03d}/",
            tg_user_id=TEST_USER,
            tg_chat_id=TEST_USER,
        )
        for i in range(3)
    ]
    check("три задания поставлены", len(set(ids)) == 3, f"id={ids}")

    position = await jobs.queue_position(ids[2])
    check("позиция в очереди считается", position >= 3, f"позиция={position}")

    # test_jobs=True: воркер по умолчанию отрицательные id не берёт (см. jobs.py).
    first = await jobs.claim_next(test_jobs=True)
    check("задание захвачено", first is not None and first["id"] == ids[0], "FIFO")
    check("состояние стало running", first is not None and first["state"] == "running")
    check("attempts инкрементирован", first is not None and first["attempts"] == 1)
    # Ключ чекпоинта проставляется при захвате: иначе связь задания со снимком
    # состояния пришлось бы угадывать глазами по логам.
    check(
        "ключ чекпоинта записан при захвате",
        first is not None and first["thread_id"] == checkpointer.thread_id(first["id"]),
        f"{first['thread_id'] if first else ''}",
    )

    # Ключевое свойство: повторный захват отдаёт следующее, а не то же самое.
    second = await jobs.claim_next(test_jobs=True)
    check(
        "повторный захват отдаёт другое задание",
        second is not None and second["id"] == ids[1],
        "SKIP LOCKED работает",
    )

    # Живой воркер не должен трогать синтетические задания: он сходил бы в
    # Instagram за выдуманным shortcode и потратил лимит аккаунта. Проверено
    # неприятным способом — именно так и случилось при запущенном воркере.
    stolen = await jobs.claim_next()
    check(
        "воркер не берёт отладочные задания",
        stolen is None or stolen["tg_user_id"] > 0,
        f"захвачено {stolen['id'] if stolen else '— ничего —'}",
    )
    if stolen is not None:
        # Задание живого пользователя нам не принадлежит — вернём в очередь.
        await db.pool().execute(
            """
            UPDATE jobs SET state = 'queued', stage = 'queued', claimed_at = NULL,
                            attempts = attempts - 1
            WHERE id = $1
            """,
            stolen["id"],
        )

    await jobs.finish(ids[0], video_id=None)
    job = await jobs.get_job(ids[0])
    check("finish переводит в done", job is not None and job["state"] == "done")


async def test_retry_and_stale() -> None:
    print("\n[2] Ретраи и возврат зависших заданий")

    job_id = await jobs.enqueue(
        url="https://www.instagram.com/reel/RetryTest01/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )
    await jobs.claim_next(test_jobs=True)  # захватываем, чтобы attempts стал 1

    will_retry = await jobs.fail(job_id, "сетевая ошибка", retriable=True)
    job = await jobs.get_job(job_id)
    check("retriable-ошибка возвращает в очередь", will_retry and job["state"] == "queued")

    await jobs.fail(job_id, "приватный аккаунт", retriable=False)
    job = await jobs.get_job(job_id)
    check("не-retriable сразу помечает failed", job["state"] == "failed")
    check("текст ошибки сохранён", job["last_error"] == "приватный аккаунт")

    # Имитируем падение воркера: задание висит в running с давним claimed_at.
    await db.pool().execute(
        """
        UPDATE jobs SET state = 'running', claimed_at = now() - interval '1 hour'
        WHERE id = $1
        """,
        job_id,
    )
    returned = await jobs.requeue_stale()
    job = await jobs.get_job(job_id)
    check(
        "зависшее задание возвращено в очередь",
        returned >= 1 and job["state"] == "queued",
        f"возвращено={returned}",
    )


async def test_graph() -> None:
    """Узлы вызываются напрямую: полный граф пошёл бы качать видео из Instagram."""
    print("\n[3] Узлы ingest: разбор ссылки, сохранение, дедупликация")

    job_id = await jobs.enqueue(
        url="https://www.instagram.com/reel/GraphTest01/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )
    base = {"job_id": job_id, "tg_user_id": TEST_USER}

    state = await node_resolve({**base, "url": "https://www.instagram.com/reel/GraphTest01/?igsh=1"})
    check("shortcode извлечён из ссылки с параметрами", state.get("shortcode") == "GraphTest01")
    check(
        "ссылка приведена к каноничной",
        state["url"] == "https://www.instagram.com/reel/GraphTest01/",
        state["url"],
    )

    state = await node_dedupe(state)
    check("новая ссылка не считается дублем", not state.get("existing_id"))
    check("маршрут ведёт на скачивание", route_after_dedupe(state) == "download")

    state = await node_persist(state)
    check("видео сохранено", bool(state.get("video_id")), f"id={state.get('video_id')}")

    video = await db.get_video(state["video_id"])
    check(
        "без разбора статус partial",
        video["status"] == "partial",
        "рилс сохранён, но не разобран",
    )

    # Дубль обнаруживается только для полностью разобранных записей.
    await db.pool().execute("UPDATE videos SET status = 'ok' WHERE id = $1", state["video_id"])
    again = await node_dedupe({**base, "url": state["url"], "shortcode": "GraphTest01"})
    check(
        "повторная ссылка распознана как дубль",
        again.get("existing_id") == state["video_id"],
        "Instagram не дёргается второй раз",
    )
    check("маршрут ведёт в обход скачивания", route_after_dedupe(again) == "already_saved")

    # Мусорная ссылка должна давать понятную ошибку, а не трейсбек.
    try:
        await node_resolve({**base, "url": "https://www.instagram.com/"})
        check("мусорная ссылка отклонена", False, "исключения не было")
    except IngestError as exc:
        check("мусорная ссылка отклонена понятным текстом", True, exc.user_message[:40])
    except Exception as exc:  # noqa: BLE001
        check("мусорная ссылка отклонена понятным текстом", False, f"неожиданно: {exc!r}")


async def _image_size(path: Path) -> tuple[int, int]:
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await process.communicate()
    width, height = stdout.decode().strip().split("x")[:2]
    return int(width), int(height)


async def _make_test_video(path: Path, *, seconds: int, audio: str | None) -> None:
    """Синтетическое вертикальное видео: проверяем ffmpeg, не трогая Instagram."""
    args = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc=size=540x960:rate=25:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"{audio}:duration={seconds}", "-c:a", "aac", "-shortest"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", str(seconds), str(path)]

    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"не собрать тестовое видео: {stderr.decode()[-300:]}")


async def test_media() -> None:
    print("\n[5] Медиапайплайн: ffmpeg на синтетическом видео")

    work = settings.media_dir / "smoke"
    work.mkdir(parents=True, exist_ok=True)

    loud = work / "loud.mp4"
    await _make_test_video(loud, seconds=6, audio="sine=frequency=440")

    info = await frames.probe(loud)
    check("ffprobe читает длительность", 5.5 < float(info["duration_sec"]) < 6.5,
          f"{info['duration_sec']:.2f} с")
    check("дорожка со звуком найдена", info["has_audio"] is True)

    frame_paths = await frames.extract_frames(loud, work, 6, float(info["duration_sec"]))
    check("снято 6 кадров", len(frame_paths) == 6, f"{len(frame_paths)}")
    check("кадры не пустые", all(p.stat().st_size > 1000 for p in frame_paths))

    sheet = await frames.build_contact_sheet(frame_paths, work / "sheet.jpg")
    size_mb = sheet.stat().st_size / 1024 / 1024
    # Лимит GigaChat на картинку — 15 МБ; лист должен быть далеко от него.
    check("контактный лист собран и влезает в лимит", size_mb < 15, f"{size_mb:.2f} МБ")

    width, height = await _image_size(sheet)
    frame_width, frame_height = await _image_size(frame_paths[0])
    # 6 кадров вертикального видео → сетка 3×2, иначе tile собрал не то.
    check(
        "лист — сетка 3×2",
        width > frame_width * 2.5 and height > frame_height * 1.5,
        f"{width}×{height} из кадров {frame_width}×{frame_height}",
    )

    audio = await frames.extract_audio(loud, work / "audio.wav")
    check("звук извлечён в PCM", audio.exists() and audio.stat().st_size > 32000,
          f"{audio.stat().st_size // 1024} КБ")
    level = await frames.mean_volume_db(audio)
    check("синусоида не принята за тишину", not await frames.is_silent(audio),
          f"mean_volume={level:.1f} dB")

    silent = work / "silent.mp4"
    await _make_test_video(silent, seconds=4, audio="anullsrc=r=16000:cl=mono")
    silent_audio = await frames.extract_audio(silent, work / "silent.wav")
    check("тишина распознана — минуты ASR не тратятся", await frames.is_silent(silent_audio),
          f"mean_volume={await frames.mean_volume_db(silent_audio):.1f} dB")

    mute = work / "mute.mp4"
    await _make_test_video(mute, seconds=3, audio=None)
    mute_info = await frames.probe(mute)
    check("видео без дорожки: has_audio=False", mute_info["has_audio"] is False)

    # Маршрутизация после extract_media должна пропускать расшифровку.
    check("без звука маршрут минует transcribe",
          route_after_extract({"audio_path": "", "has_speech": False}) == "build_sheet")
    check("на тишине маршрут минует transcribe",
          route_after_extract({"audio_path": "/x.wav", "has_speech": False}) == "build_sheet")
    check("со речью маршрут ведёт на transcribe",
          route_after_extract({"audio_path": "/x.wav", "has_speech": True}) == "transcribe")


async def test_asr() -> None:
    """Модель должна грузиться из образа и не выдумывать слова на не-речи."""
    print("\n[7] Распознавание речи (локальный whisper)")

    baked = settings.whisper_model_dir / settings.whisper_model / "model.bin"
    check(
        "модель запечена в образ",
        baked.exists(),
        f"{baked.stat().st_size // 1024 // 1024} МБ" if baked.exists()
        else f"нет {baked} — будет попытка скачать",
    )

    work = settings.media_dir / "smoke"
    work.mkdir(parents=True, exist_ok=True)
    tone = work / "tone.mp4"
    await _make_test_video(tone, seconds=5, audio="sine=frequency=440")
    audio = await frames.extract_audio(tone, work / "tone.wav")

    try:
        result = await asr.get_transcriber().transcribe(audio, 5.0)
    except asr.AsrError as exc:
        check("модель загрузилась и отработала", False, str(exc)[:80])
        return

    check("модель загрузилась и отработала", True, f"за {result.elapsed_sec:.1f} с")
    # Любимая болезнь whisper — выдумывать фразы на музыке и тишине. VAD должен
    # отсечь синусоиду до модели, иначе мусор попадёт в поисковый индекс.
    check(
        "на чистом тоне текста не выдумано (VAD работает)",
        not result.has_speech,
        f"получено: {result.text[:60]!r}" if result.text else "пусто",
    )


def test_download_errors() -> None:
    """Разные причины отказа Instagram требуют разной реакции очереди."""
    print("\n[6] Классификация ошибок скачивания")

    cases = [
        ("ERROR: [Instagram] Requested content is not available, rate-limit reached", False),
        ("ERROR: You need to log in to access this content", False),
        ("ERROR: [Instagram] This account is private", False),
        ("ERROR: Unable to download webpage: The read operation timed out", True),
        ("ERROR: Sorry, this page isn't available.", False),
        # Проверено на живой сессии: так Instagram отвечает на несуществующий рилс.
        ("ERROR: [Instagram] Cxx: Video info extraction failed: HTTP Error 400", False),
        ("ERROR: что-то совершенно новое", True),
    ]
    for message, expect_retriable in cases:
        error = instagram._classify(message)
        check(
            f"«{message[7:47]}…» → повтор={expect_retriable}",
            error.retriable == expect_retriable,
            error.user_message.splitlines()[0][:50],
        )


async def test_russian_search() -> None:
    """Главная проверка выбора Postgres: словарная морфология русского."""
    print("\n[4] Русский полнотекстовый поиск (словарь hunspell)")

    video_id = await db.upsert_video(
        shortcode="SearchTest1",
        url="https://www.instagram.com/reel/SearchTest1/",
        tg_user_id=TEST_USER,
        status="ok",
    )
    await db.pool().execute(
        """
        INSERT INTO analysis (video_id, title, category, search_blob)
        VALUES ($1, 'Лучшие корма для кошек', 'питомцы',
                'Лучшие корма для кошек обзор сухой корм питомцы еда для котов')
        ON CONFLICT (video_id) DO UPDATE SET search_blob = EXCLUDED.search_blob
        """,
        video_id,
    )

    async def found(query: str) -> bool:
        row = await db.pool().fetchrow(
            """
            SELECT 1 FROM analysis
            WHERE video_id = $1
              AND search_tsv @@ websearch_to_tsquery('russian_hs', $2)
            """,
            video_id, query,
        )
        return row is not None

    # Разные словоформы должны находиться — это и есть словарная лемматизация.
    check("«корм для кошек» находится", await found("корм для кошек"))
    # Именно этот случай snowball не берёт: беглая гласная в «кошка»/«кошек».
    check("«кошка» находит «кошек» (беглая гласная)", await found("кошка"))
    check("«кошками» находит «кошек»", await found("кошками"))
    check("«кормов» находит «корма»", await found("кормов"))
    check("«еда для котов» находится (синонимы от модели)", await found("еда для котов"))
    check("несвязанный запрос не находится", not await found("шины для автомобиля"))

    # pg_trgm — фолбэк на опечатки, где стеммер уже не помогает.
    similarity = await db.pool().fetchval(
        "SELECT similarity(search_blob, $1) FROM analysis WHERE video_id = $2",
        "корм для кошэк", video_id,
    )
    check(
        "опечатка ловится через pg_trgm",
        similarity is not None and similarity > 0.05,
        f"similarity={similarity:.3f}",
    )


def _sample_analysis(**overrides: object) -> ReelAnalysis:
    data: dict = {
        "title": "Обзор корма для стерилизованных кошек",
        "summary": "Автор сравнивает два корма и советует первый.",
        "category": "питомцы",
        "content_type": "обзор",
        "tags": ["корм", "кошки", "стерилизация"],
        "entities": [{"name": "Royal Canin", "type": "brand"}],
        "synonyms": ["чем кормить кошку после стерилизации", "еда для котов"],
        "language": "ru",
    }
    data.update(overrides)
    return ReelAnalysis.model_validate(data)


async def test_analysis() -> None:
    """Разбор содержимого без обращения к GigaChat: схема, нормализация, запись."""
    print("\n[8] Разбор содержимого: схема и сохранение")

    schema = ReelAnalysis.model_json_schema()
    # Регрессия: поле со значением по умолчанию не попадает в "required", и
    # GigaChat при strict-схеме такое поле молча опускает. Проверено на живом
    # рилсе — entities и synonyms приходили пустыми именно из-за этого.
    missing = set(schema["properties"]) - set(schema.get("required", []))
    check("все поля схемы обязательны", not missing, f"необязательные: {missing}")

    tidy = _sample_analysis(tags=["#Корм", "корм", "  Кошки  ", "кошки"])
    check(
        "теги приведены к единому виду и без дублей",
        tidy.tags == ["корм", "кошки"],
        f"{tidy.tags}",
    )

    check("«русский» не превращается в код «ру»",
          _sample_analysis(language="русский").language == "")
    check("«RU» приводится к «ru»", _sample_analysis(language="RU").language == "ru")

    analysis = _sample_analysis()
    blob = build_search_blob(
        analysis,
        caption="Сравнил Royal Canin и Purina One #корм",
        transcript="Ветеринар советует первый вариант.",
        author="nomad eyes",
    )
    for fragment in ("Обзор корма", "еда для котов", "Royal Canin", "Ветеринар", "nomad eyes"):
        check(f"в search_blob попал «{fragment}»", fragment in blob)

    without = build_search_blob(None, caption="Подпись рилса", transcript="Речь из видео")
    check(
        "без разбора блоб собирается из подписи и речи",
        "Подпись рилса" in without and "Речь из видео" in without,
        "рилс останется находимым",
    )

    # Путь графа: узел кладёт в состояние dict, persist собирает объект обратно.
    restored = ReelAnalysis.model_validate(analysis.model_dump(mode="json"))
    check("разбор переживает сериализацию состояния", restored == analysis)

    video_id = await db.upsert_video(
        shortcode="AnalysisTest1",
        url="https://www.instagram.com/reel/AnalysisTest1/",
        tg_user_id=TEST_USER,
        status="ok",
    )
    await db.save_analysis(
        video_id,
        title=analysis.title,
        summary=analysis.summary,
        category=analysis.category.value,
        content_type=analysis.content_type,
        tags=analysis.tags,
        entities=[e.model_dump() for e in analysis.entities],
        synonyms=analysis.synonyms,
        language=analysis.language,
        has_speech=True,
        model="GigaChat-test",
        search_blob=blob,
    )
    row = await db.get_analysis(video_id)
    check("разбор записан в БД", row is not None and row["title"] == analysis.title)
    check(
        "JSONB читается как список",
        row is not None and json.loads(row["tags"]) == analysis.tags,
        f"{row['tags'] if row else ''}",
    )
    check(
        "tsvector посчитан по search_blob",
        row is not None and row["search_tsv"] is not None and len(row["search_tsv"]) > 0,
    )

    # Сценарий из задачи целиком: формулировка запроса не встречается ни в
    # подписи, ни в названии — находится только через синонимы от модели.
    hit = await db.pool().fetchrow(
        """
        SELECT 1 FROM analysis
        WHERE video_id = $1 AND search_tsv @@ websearch_to_tsquery('russian_hs', $2)
        """,
        video_id, "корм для кошек",
    )
    check("«корм для кошек» находит запись, собранную из разбора", hit is not None)

    # Повторный разбор перезаписывает старый, а не падает на конфликте.
    await db.save_analysis(
        video_id,
        title="Переразобрано", summary=None, category="другое", content_type="другое",
        tags=[], entities=[], synonyms=[], language="ru", has_speech=False,
        model="GigaChat-test", search_blob="переразобрано",
    )
    row = await db.get_analysis(video_id)
    check("повторный разбор перезаписывает запись", row["title"] == "Переразобрано")

    # Отказ GigaChat не должен стоить нам скачанного рилса: запрос к Instagram
    # уже потрачен, и терять его из-за недоступной модели неправильно. Разбор
    # подменяем падающим — сети для этой проверки не нужно.
    job_id = await jobs.enqueue(
        url="https://www.instagram.com/reel/DegradeTest/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )

    async def _boom(**_kwargs: object) -> ReelAnalysis:
        raise LlmError("проверка деградации")

    original = ingest.analyze_reel
    ingest.analyze_reel = _boom  # type: ignore[assignment]
    try:
        degraded = await ingest.node_analyze(
            {"job_id": job_id, "shortcode": "DegradeTest", "sheet_path": ""}
        )
    finally:
        ingest.analyze_reel = original  # type: ignore[assignment]

    check(
        "отказ GigaChat не роняет пайплайн",
        degraded.get("analysis") == {},
        "рилс сохранится как partial",
    )


async def _seed_collection() -> dict[str, int]:
    """Две записи разных тем: на них проверяется отбор кандидатов.

    Записи предыдущих проверок удаляются: поиск смотрит на всю коллекцию
    пользователя, и «Лучшие корма для кошек» из проверки морфологии сбивал бы
    подсчёты кандидатов.
    """
    await db.pool().execute("DELETE FROM videos WHERE tg_user_id = $1", TEST_USER)
    seeded: dict[str, int] = {}
    fixtures = [
        (
            "SearchCats1", "Лучшие корма для кошек", "питомцы", "обзор",
            "Лучшие корма для кошек обзор сухой корм питомцы еда для котов "
            "стерилизованные кошки ветеринар Royal Canin",
        ),
        (
            "SearchTyres", "Как выбрать зимние шины", "авто", "обзор",
            "Как выбрать зимние шины обзор шипы липучка резина зима Nokian",
        ),
    ]
    for shortcode, title, category, content_type, blob in fixtures:
        video_id = await db.upsert_video(
            shortcode=shortcode,
            url=f"https://www.instagram.com/reel/{shortcode}/",
            tg_user_id=TEST_USER,
            status="ok",
        )
        await db.save_analysis(
            video_id,
            title=title, summary=f"{title} — коротко о главном.",
            category=category, content_type=content_type,
            tags=["обзор"], entities=[], synonyms=[], language="ru",
            has_speech=True, model="GigaChat-test", search_blob=blob,
        )
        seeded[shortcode] = video_id
    return seeded


async def test_search() -> None:
    """Поиск без обращения к GigaChat: SQL-этапы, маршруты и резервный путь."""
    print("\n[9] Поиск: отбор кандидатов и работа без модели")

    ids = await _seed_collection()
    cats, tyres = ids["SearchCats1"], ids["SearchTyres"]

    check(
        "ключевые слова соединяются через or",
        search._tsquery(["корм", "еда для кошек"]) == "корм or еда для кошек",
        search._tsquery(["корм", "еда для кошек"]),
    )

    # Без модели запрос разбирается локально: служебные слова должны отвалиться,
    # иначе поиск по слову «видео» выдаёт всю коллекцию.
    fallback = search._fallback_keywords("найди мне видео про корм для кошек")
    check(
        "служебные слова выброшены из запроса",
        "видео" not in fallback and "найди" not in fallback and "корм" in fallback,
        f"{fallback}",
    )
    check(
        "запрос из одних служебных слов не даёт пустой tsquery",
        bool(search._fallback_keywords("где то видео")),
        f"{search._fallback_keywords('где то видео')}",
    )

    # Минус — это отрицание в websearch_to_tsquery: «-корм» выбросил бы из
    # выдачи именно то, что ищут.
    tidy = SearchQuery.model_validate(
        {"keywords": ["-корм", "\"кошки\"", "корм", " Питание "], "category": "питомцы"}
    )
    check("минус и кавычки вычищены из ключевых слов",
          tidy.keywords == ["корм", "кошки", "питание"], f"{tidy.keywords}")

    rows = await db.search_fts(TEST_USER, "корм or кошка")
    found = [row["id"] for row in rows]
    check("«корм or кошка» находит корм и не находит шины",
          found == [cats], f"{found}")

    # Категория поднимает, а не фильтрует: оба видео — «обзор», и порядок должен
    # решаться темой запроса, а не датой добавления.
    neutral = [row["id"] for row in await db.search_fts(TEST_USER, "обзор")]
    boosted = [row["id"] for row in await db.search_fts(TEST_USER, "обзор", category="питомцы")]
    check("без темы первым идёт свежее видео", neutral[0] == tyres, f"{neutral}")
    check("тема запроса поднимает своё видео", boosted[0] == cats, f"{boosted}")
    check("тема не выбрасывает чужие видео из выдачи", tyres in boosted, f"{boosted}")

    fuzzy = await db.search_fuzzy(TEST_USER, ["кошэк"], threshold=search.FUZZY_THRESHOLD)
    check(
        "опечатка «кошэк» находит запись через word_similarity",
        [row["id"] for row in fuzzy] == [cats],
        f"score={fuzzy[0]['score']:.2f}" if fuzzy else "не нашлось",
    )
    check(
        "нечёткий поиск не тянет всё подряд",
        not await db.search_fuzzy(TEST_USER, ["велосипед"], threshold=search.FUZZY_THRESHOLD),
    )

    index = await db.collection_index(TEST_USER)
    check("компактный индекс коллекции собирается", len(index) == 2, f"{len(index)} записей")

    # Маршруты: мало кандидатов → добор, ноль → вся коллекция.
    check("много кандидатов идут сразу на ранжирование",
          search.route_after_fts({"candidates": [{}] * search.MIN_CANDIDATES}) == "rerank")
    check("мало кандидатов уходят в нечёткий добор",
          search.route_after_fts({"candidates": []}) == "fuzzy")
    check("ноль кандидатов уходит в фолбэк по коллекции",
          search.route_after_fuzzy({"candidates": []}) == "full_index")
    check("пустая коллекция не тратит запрос к модели",
          search.route_after_index({"candidates": []}) == "__end__")

    # Главное свойство: без GigaChat поиск обязан отвечать, а не падать.
    # Подменяем фабрику модели, а не сеть: сети в дымовом тесте быть не должно.
    def _boom() -> object:
        raise LlmError("проверка деградации поиска")

    # expand зовёт cheap_model, rerank — vision_model (см. search.py: Lite не
    # держит нюансы ранжирования по смыслу) — подменяем обе фабрики.
    original_cheap = search.llm.cheap_model
    original_vision = search.llm.vision_model
    search.llm.cheap_model = _boom  # type: ignore[assignment]
    search.llm.vision_model = _boom  # type: ignore[assignment]
    try:
        state = await search.search_graph.ainvoke(
            {"query": "найди видео про корм для кошек", "tg_user_id": TEST_USER}
        )
    finally:
        search.llm.cheap_model = original_cheap  # type: ignore[assignment]
        search.llm.vision_model = original_vision  # type: ignore[assignment]

    check("без модели запрос всё равно разобран", "корм" in (state.get("keywords") or []),
          f"{state.get('keywords')}")
    check("без модели выдача не пустая",
          [item["id"] for item in state.get("results") or []] == [cats],
          f"{[item['id'] for item in state.get('results') or []]}")
    check("оба отказа отмечены в состоянии",
          state.get("degraded") == ["expand", "rerank"], f"{state.get('degraded')}")

    text = format_search_results(state)
    check("в сообщение попала ссылка на найденное", "SearchCats1" in text)
    check("про отказ модели сказано вслух", "GigaChat не ответил" in text, "порядок по словам")

    # Оценки модели вне шкалы приводятся к 0-10, иначе порог MIN_SCORE бессмыслен.
    check("оценка 95 приводится к 10",
          RerankHit.model_validate({"id": 1, "score": 95, "reason": "x"}).score == 10)

    def _model_returning(hits: list[dict]) -> object:
        """Заглушка модели ранжирования с заранее заданным ответом."""
        class _Model:
            def with_structured_output(self, *_a: object, **_k: object) -> object:
                return self

            async def ainvoke(self, _messages: object) -> dict:
                return {
                    "parsed": RerankResult.model_validate({"hits": hits}),
                    "parsing_error": None,
                }

        return lambda: _Model()

    candidate = {"id": cats, "title": "Корм", "url": "u", "summary": "",
                 "tags": [], "status": "ok", "via": "fts"}

    async def _rerank_with(hits: list[dict]) -> dict:
        search.llm.vision_model = _model_returning(hits)  # type: ignore[assignment]
        try:
            return await search.node_rerank({"query": "корм", "candidates": [candidate]})
        finally:
            search.llm.vision_model = original_vision  # type: ignore[assignment]

    # Ранжирование не должно доверять id, которых ему не давали.
    ranked = await _rerank_with(
        [{"id": 424242, "score": 9, "reason": "выдуманный id"},
         {"id": cats, "score": 9, "reason": "тот самый корм"}]
    )
    check(
        "выдуманный моделью id отброшен",
        [item["id"] for item in ranked["results"]] == [cats],
        f"{[item['id'] for item in ranked['results']]}",
    )

    # Регрессия, найденная на живом запросе «как приготовить борщ»: борща в
    # коллекции нет, нечёткий добор принёс пасту по слову «рецепт», модель честно
    # вернула пустой список — а выдача показала пасту и соврала про отказ модели.
    nothing = await _rerank_with([])
    check("пустой ответ модели даёт пустую выдачу", nothing["results"] == [])
    check("пустой ответ модели не считается отказом", not nothing.get("degraded"))

    # Низкая оценка — тоже «не подходит», порог должен её отсекать.
    weak = await _rerank_with([{"id": cats, "score": search.MIN_SCORE - 1, "reason": "мимо"}])
    check("оценка ниже порога в выдачу не попадает", weak["results"] == [])

    text = format_search_results({"results": [], "source": "full_index"})
    check("пустая выдача объясняется человеку", "Ничего похожего" in text)


async def test_checkpoints() -> None:
    """Продолжение с упавшего узла: на этом держится весь смысл повторов."""
    print("\n[10] Чекпоинтер: повтор продолжает, а не начинает заново")

    calls = {"first": 0, "second": 0}
    armed = {"value": True}

    class Toy(TypedDict, total=False):
        seen: list[str]

    async def first(state: Toy) -> Toy:
        calls["first"] += 1
        return {**state, "seen": [*(state.get("seen") or []), "first"]}

    async def second(state: Toy) -> Toy:
        calls["second"] += 1
        if armed["value"]:
            armed["value"] = False
            raise RuntimeError("падаю нарочно")
        return {**state, "seen": [*(state.get("seen") or []), "second"]}

    toy = StateGraph(Toy)
    toy.add_node("first", first)
    toy.add_node("second", second)
    toy.set_entry_point("first")
    toy.add_edge("first", "second")
    toy.add_edge("second", END)

    async with checkpointer.open_saver() as saver:
        graph = toy.compile(checkpointer=saver)
        config = checkpointer.config_for(TOY_JOB)

        try:
            await graph.ainvoke({}, config=config)
        except RuntimeError:
            pass
        snapshot = await graph.aget_state(config)
        check(
            "чекпоинт указывает на упавший узел",
            snapshot.next == ("second",),
            f"next={snapshot.next}",
        )

        # Вход None — «продолжай с чекпоинта». Ключевое свойство: узел, который
        # уже отработал, второй раз не выполняется.
        result = await graph.ainvoke(None, config=config)
        check("успешный узел не выполнился повторно", calls["first"] == 1, f"{calls}")
        check("упавший узел выполнился заново", calls["second"] == 2, f"{calls}")
        check("состояние доехало целым", result["seen"] == ["first", "second"], f"{result}")

        await checkpointer.drop(saver, TOY_JOB)
        check("чекпоинты завершённого задания удалены",
              not (await graph.aget_state(config)).values)

        # Тот же механизм на настоящем графе разбора: сеть подменена отказом,
        # значит `download` упадёт — и точкой продолжения должен стать именно он,
        # а не начало пайплайна (иначе повтор снова сходил бы в Instagram).
        job_id = await jobs.enqueue(
            url="https://www.instagram.com/reel/ResumeTest1/?igsh=x",
            tg_user_id=TEST_USER,
            tg_chat_id=TEST_USER,
        )
        real_graph = ingest.build_graph(saver)
        config = checkpointer.config_for(job_id)

        async def _no_network(*_a: object, **_k: object) -> object:
            raise instagram.DownloadError("сеть недоступна", retriable=True)

        original = ingest.instagram.download
        ingest.instagram.download = _no_network  # type: ignore[assignment]
        try:
            await real_graph.ainvoke(
                {"job_id": job_id, "url": "https://www.instagram.com/reel/ResumeTest1/?igsh=x",
                 "tg_user_id": TEST_USER},
                config=config,
            )
            check("сбой скачивания дошёл до воркера", False, "исключения не было")
        except IngestError:
            check("сбой скачивания дошёл до воркера", True)
        finally:
            ingest.instagram.download = original  # type: ignore[assignment]

        snapshot = await real_graph.aget_state(config)
        check("повтор продолжится со скачивания", snapshot.next == ("download",),
              f"next={snapshot.next}")
        check("разбор ссылки в чекпоинте сохранён",
              snapshot.values.get("shortcode") == "ResumeTest1",
              f"{snapshot.values.get('shortcode')}")
        await checkpointer.drop(saver, job_id)


async def test_worker_resume() -> None:
    """Повтор задания целиком через воркер: скачанное видео не качается заново.

    Ради этой проверки Instagram и GigaChat подменены, а видео синтетическое:
    смысл в том, какие узлы выполнятся во второй раз, а не в содержимом рилса.
    """
    print("\n[11] Воркер: повтор не тратит запрос к Instagram")

    shortcode = "WorkerResume"
    job_id = await jobs.enqueue(
        url=f"https://www.instagram.com/reel/{shortcode}/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )

    source = settings.media_dir / "smoke" / "resume.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    await _make_test_video(source, seconds=3, audio=None)

    downloads = {"count": 0}

    async def _fake_download(url: str, out_dir: Path) -> instagram.ReelMedia:
        downloads["count"] += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / "video.mp4"
        shutil.copyfile(source, target)
        return instagram.ReelMedia(
            video_path=target, caption="подпись рилса", author="tester",
            duration_sec=3.0, posted_at=None, webpage_url=url,
        )

    # Падаем один раз сразу после скачивания — это тот самый случай, ради
    # которого чекпоинтер и нужен: запрос к Instagram уже потрачен.
    flaky = {"armed": True}
    real_probe = ingest.frames.probe

    async def _flaky_probe(path: Path) -> dict:
        if flaky["armed"]:
            flaky["armed"] = False
            raise ingest.frames.MediaError("ffmpeg споткнулся (нарочно)")
        return await real_probe(path)

    async def _fake_analyze(**_kwargs: object) -> ReelAnalysis:
        return _sample_analysis()

    work = ingest.workdir("instagram", shortcode)
    originals = (ingest.instagram.download, ingest.frames.probe, ingest.analyze_reel)
    ingest.instagram.download = _fake_download  # type: ignore[assignment]
    ingest.frames.probe = _flaky_probe  # type: ignore[assignment]
    ingest.analyze_reel = _fake_analyze  # type: ignore[assignment]
    try:
        async with checkpointer.open_saver() as saver:
            graph = ingest.build_graph(saver)

            await worker.process_job(await jobs.get_job(job_id), graph=graph, saver=saver)
            job = await jobs.get_job(job_id)
            check("сбой после скачивания вернул задание в очередь",
                  job["state"] == "queued", f"{job['state']}: {job['last_error']}")
            check("скачивание случилось один раз", downloads["count"] == 1)
            check("скачанное видео осталось для повтора",
                  (work / "video.mp4").exists(), f"{work}")

            await worker.process_job(await jobs.get_job(job_id), graph=graph, saver=saver)
            job = await jobs.get_job(job_id)
            check("повтор довёл задание до конца", job["state"] == "done",
                  f"{job['state']}: {job['last_error']}")
            check("Instagram второй раз не дёргался", downloads["count"] == 1,
                  f"вызовов download: {downloads['count']}")

            video = await db.get_video(job["video_id"])
            check("рилс сохранён с разбором",
                  video is not None and video["status"] == "ok" and bool(video["title"]),
                  f"{video['status'] if video else '—'}")
            check("временные файлы убраны после успеха", not work.exists())
            snapshot = await graph.aget_state(checkpointer.config_for(job_id))
            check("чекпоинты завершённого задания не копятся", not snapshot.values)
    finally:
        ingest.instagram.download, ingest.frames.probe, ingest.analyze_reel = originals  # type: ignore[assignment]
        shutil.rmtree(work, ignore_errors=True)
        (settings.thumbs_dir / f"instagram_{shortcode}.jpg").unlink(missing_ok=True)


async def test_post_media() -> None:
    """Фотопост/карусель Instagram (/p/): без видео, кадры — готовые CDN-картинки.

    Instagram не дёргаем: probe_post/classify_post/download_post_media
    подменены, реальный код — только ffmpeg на синтетических jpeg (то же
    решение, что и в test_media для видео).
    """
    print("\n[12] Пост Instagram: карусель без видеодорожки")

    work = settings.media_dir / "smoke_post"
    work.mkdir(parents=True, exist_ok=True)
    slide_paths: list[Path] = []
    for index, color in enumerate(("red", "blue")):
        path = work / f"src_{index}.jpg"
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x240",
            "-frames:v", "1", str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        await process.communicate()
        slide_paths.append(path)

    shortcode = "PostTest01"
    url = f"https://www.instagram.com/p/{shortcode}/"
    job_id = await jobs.enqueue(url=url, tg_user_id=TEST_USER, tg_chat_id=TEST_USER)

    state = await node_resolve({"job_id": job_id, "tg_user_id": TEST_USER, "url": url})
    check("ссылка /p/ распознана как пост", state.get("ig_post") is True)
    check("каноничная ссылка сохраняет /p/, а не /reel/", state["url"] == url, state["url"])

    async def _fake_probe(_url: str) -> dict:
        return {}

    def _fake_classify(_info: dict) -> tuple[str, list[dict]]:
        return "carousel", [{"id": "a"}, {"id": "b"}]

    async def _fake_download_post(
        _info: dict, _slides: list[dict], out_dir: Path
    ) -> instagram.PostMedia:
        out_dir.mkdir(parents=True, exist_ok=True)
        images = []
        for index, src in enumerate(slide_paths):
            dst = out_dir / f"frame_{index:03d}.jpg"
            shutil.copyfile(src, dst)
            images.append(dst)
        return instagram.PostMedia(
            images=images, media_type="carousel",
            caption="подпись карусели", author="tester", posted_at=None,
        )

    originals = (
        ingest.instagram.probe_post,
        ingest.instagram.classify_post,
        ingest.instagram.download_post_media,
    )
    ingest.instagram.probe_post = _fake_probe  # type: ignore[assignment]
    ingest.instagram.classify_post = _fake_classify  # type: ignore[assignment]
    ingest.instagram.download_post_media = _fake_download_post  # type: ignore[assignment]
    try:
        state = await ingest.node_download(state)
    finally:
        (
            ingest.instagram.probe_post,
            ingest.instagram.classify_post,
            ingest.instagram.download_post_media,
        ) = originals  # type: ignore[assignment]

    check("тип определён как карусель", state.get("media_type") == "carousel")
    check("видео не скачивалось", "video_path" not in state)
    check("кадры карусели готовы (2 шт.)", len(state.get("frames") or []) == 2,
          f"{state.get('frames')}")
    check(
        "превью карточки создано",
        bool(state.get("thumb_path")) and Path(state["thumb_path"]).exists(),
    )
    check(
        "маршрут после скачивания ведёт сразу на сборку листа, минуя extract_media",
        ingest.route_after_download(state) == "build_sheet",
    )

    state = await node_persist(state)
    video = await db.get_video(state["video_id"])
    check(
        "тип публикации записан в БД",
        video is not None and video["media_type"] == "carousel",
        f"{video['media_type'] if video else '—'}",
    )
    check(
        "длительность не задана для карусели",
        video is not None and video["duration_sec"] is None,
    )

    (settings.thumbs_dir / f"instagram_{shortcode}.jpg").unlink(missing_ok=True)
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(ingest.workdir("instagram", shortcode), ignore_errors=True)


async def test_media_sweep() -> None:
    """Уборка брошенных папок: файлы после сбоя остаются нарочно, но не навсегда."""
    print("\n[13] Уборка временных файлов")

    old = time.time() - worker.MEDIA_TTL_SEC - 60
    job_id = await jobs.enqueue(
        url="https://www.instagram.com/reel/SweepActive/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )
    # Имя папки должно совпасть с тем, что sweep_media вычисляет из jobs.url
    # (f"{platform}_{shortcode}") — иначе тест проверяет не то поведение.
    for name in ("SweepAbandoned", "instagram_SweepActive", "SweepFresh"):
        path = settings.media_dir / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "video.mp4").write_bytes(b"x")
        if name != "SweepFresh":
            os.utime(path, (old, old))

    await worker.sweep_media()

    check("брошенная папка убрана", not (settings.media_dir / "SweepAbandoned").exists())
    check(
        "папку задания в очереди не трогаем",
        (settings.media_dir / "instagram_SweepActive").exists(),
        "иначе повтор потеряет скачанное видео",
    )
    check("свежую папку не трогаем", (settings.media_dir / "SweepFresh").exists())

    await jobs.finish(job_id, video_id=None)
    for name in ("instagram_SweepActive", "SweepFresh"):
        shutil.rmtree(settings.media_dir / name, ignore_errors=True)


async def test_commands() -> None:
    """Команды бота: повторы, темы, удаление, расход токенов."""
    print("\n[14] Команды: /retry, /cat, /delete, /stats")

    job_id = await jobs.enqueue(
        url="https://www.instagram.com/reel/RequeueTest/",
        tg_user_id=TEST_USER,
        tg_chat_id=TEST_USER,
    )
    await jobs.claim_next(test_jobs=True)
    await jobs.fail(job_id, "истекли куки", retriable=False)

    # id задания приходит из callback_data, то есть от клиента: чужое задание
    # кнопкой вернуть в очередь нельзя.
    check("чужое задание кнопкой не повторить",
          not await jobs.requeue(job_id, TEST_USER - 1))
    check("своё упавшее задание возвращается в очередь",
          await jobs.requeue(job_id, TEST_USER))
    job = await jobs.get_job(job_id)
    check("счётчик попыток сброшен", job["attempts"] == 0 and job["state"] == "queued",
          f"attempts={job['attempts']}, state={job['state']}")
    check("текст прошлой ошибки убран", job["last_error"] is None)
    check("задание не в ошибке повторно не ставится",
          not await jobs.requeue(job_id, TEST_USER))

    counts = await jobs.counts(TEST_USER)
    check("очередь пользователя посчитана", counts["pending"] >= 1, f"{counts}")

    await jobs.fail(job_id, "снова куки", retriable=False)
    check("/retry возвращает все упавшие", await jobs.requeue_failed(TEST_USER) == 1)

    # Кнопка и разбор нажатия должны договориться о формате callback_data.
    button = retry_keyboard(job_id).inline_keyboard[0][0]
    check(
        "кнопка «Повторить» несёт разбираемый id",
        button.callback_data.removeprefix(RETRY_PREFIX) == str(job_id),
        f"{button.callback_data}",
    )

    # Темы в таксономии с подчёркиванием, человек пишет пробелами и сокращённо.
    check("«Дом и ремонт» приводится к теме таксономии",
          _normalize_category("  Дом и Ремонт ") == "дом_и_ремонт")

    ids = await _seed_collection()
    check("темы коллекции собираются",
          await db.user_categories(TEST_USER) == ["авто", "питомцы"],
          f"{await db.user_categories(TEST_USER)}")
    check("тема по началу слова находится",
          await _resolve_category(TEST_USER, "питом") == "питомцы")
    check("неизвестная тема отвечает списком доступных",
          isinstance(await _resolve_category(TEST_USER, "борщ"), list))

    deleted = await db.delete_video(ids["SearchTyres"], TEST_USER)
    check("удаление возвращает удалённое", deleted is not None
          and deleted["title"] == "Как выбрать зимние шины", f"{deleted}")
    check("повторное удаление ничего не находит",
          await db.delete_video(ids["SearchTyres"], TEST_USER) is None)
    check("чужую запись удалить нельзя",
          await db.delete_video(ids["SearchCats1"], TEST_USER - 1) is None)

    # Расход токенов: единственный живой лимит проекта, обновляется раз в месяц.
    before = (await db.llm_usage_month())["input_tokens"]
    await db.log_llm_usage(
        model="GigaChat-test", label=USAGE_LABEL,
        input_tokens=120, output_tokens=45, elapsed_sec=1.5,
    )
    after = await db.llm_usage_month()
    check("расход токенов записан", after["input_tokens"] == before + 120,
          f"{before} → {after['input_tokens']}")

    stats = await db.stats(TEST_USER)
    check("в /stats попал расход за месяц", stats["llm_month"]["calls"] >= 1)
    check("в /stats попали неразобранные", "partial" in stats, f"{sorted(stats)}")
    check("шестизначный расход читается", _thousands(1234567) == "1 234 567")


async def main() -> int:
    await db.init_pool()
    await db.apply_migrations()
    await cleanup()
    try:
        await test_queue()
        await test_retry_and_stale()
        await test_graph()
        await test_russian_search()
        await test_media()
        await test_asr()
        await test_analysis()
        await test_search()
        await test_checkpoints()
        await test_worker_resume()
        await test_post_media()
        await test_media_sweep()
        await test_commands()
        test_download_errors()
    finally:
        await cleanup()
        await db.close_pool()

    print()
    if failures:
        print(f"{FAIL} Провалено проверок: {len(failures)}")
        for name in failures:
            print(f"    • {name}")
        return 1
    print(f"{OK} Все проверки прошли")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
