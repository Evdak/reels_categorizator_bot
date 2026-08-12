"""Прогон ingest-графа по одной ссылке без Telegram — основной инструмент отладки.

Печатает подпись, транскрипт, метаданные и путь к контактному листу; файлы не
удаляет, чтобы лист можно было посмотреть глазами.

    docker compose run --rm worker python scripts/probe.py https://www.instagram.com/reel/XXX/

Флаги:
    --keep-record   не удалять запись из БД после прогона
    --force         прогнать заново, даже если рилс уже разобран
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from bot import db, jobs
from bot.config import settings
from bot.graphs.ingest import IngestError, ingest_graph
from bot.urls import detect_link

PROBE_USER = -998  # отрицательный id: с реальными пользователями не столкнётся
OK = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


def section(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


def preview(text: str | None, limit: int = 600) -> str:
    if not text:
        return "— пусто —"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + f"… (всего {len(text)} симв.)"


async def run(url: str, *, keep_record: bool, force: bool) -> int:
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    await db.init_pool()
    await db.apply_migrations()

    link = detect_link(url)
    if force and link is not None and link.shortcode is not None:
        # Иначе dedupe закоротит граф и мы ничего не проверим.
        existing = await db.find_video(link.platform, link.shortcode)
        if existing:
            # Владельца берём из самой записи: рилс мог быть сохранён не probe,
            # а живым пользователем, и delete_video проверяет tg_user_id.
            await db.delete_video(existing["id"], existing["tg_user_id"])
            print(f"Прошлая запись {link.shortcode} удалена (--force)")

    # Задание нужно настоящее: узлы пишут в него этап через set_stage.
    job_id = await jobs.enqueue(url=url, tg_user_id=PROBE_USER, tg_chat_id=PROBE_USER)

    try:
        state = await ingest_graph.ainvoke(
            {
                "job_id": job_id,
                "url": url,
                "tg_user_id": PROBE_USER,
                "keep_media": True,
            }
        )
    except IngestError as exc:
        print(f"\n{FAIL} Пайплайн остановился: {exc.user_message}")
        print(f"   повторяемая ошибка: {exc.retriable}")
        return 1
    finally:
        await db.pool().execute("DELETE FROM jobs WHERE id = $1", job_id)

    if state.get("existing_id"):
        print(f"\n{OK} Рилс уже разобран (video {state['existing_id']}). "
              "Запустите с --force, чтобы прогнать заново.")
        return 0

    meta = state.get("meta") or {}
    section("Метаданные")
    print(f"  платформа:   {state.get('platform')}")
    print(f"  тип:         {state.get('media_type')}")
    print(f"  shortcode:   {state.get('shortcode')}")
    print(f"  автор:       {meta.get('author')}")
    print(f"  длительность:{meta.get('duration_sec')} с")
    print(f"  дата:        {meta.get('posted_at')}")

    section("Подпись")
    print(f"  {preview(state.get('caption'))}")

    section("Речь")
    print(f"  распознана:  {state.get('has_speech')}")
    print(f"  секунд ASR:  {state.get('asr_seconds', 0)}")
    print(f"  транскрипт:  {preview(state.get('transcript'))}")

    section("Файлы")
    frame_paths = state.get("frames") or []
    print(f"  кадров:      {len(frame_paths)}")
    sheet = state.get("sheet_path")
    if sheet and Path(sheet).exists():
        size_mb = Path(sheet).stat().st_size / 1024 / 1024
        print(f"  лист:        {sheet} ({size_mb:.2f} МБ)")
        print("               посмотрите его глазами: читается ли текст на кадрах")
    else:
        print(f"  лист:        — нет — (FRAME_MODE={settings.frame_mode})")
    print(f"  превью:      {state.get('thumb_path')}")

    section("Разбор содержимого")
    analysis = state.get("analysis") or {}
    if not analysis:
        print(f"  {FAIL} не удался — смотрите warning в логе выше")
    else:
        print(f"  название:    {analysis['title']}")
        print(f"  категория:   {analysis['category']} / {analysis['content_type']}")
        print(f"  язык:        {analysis['language']}")
        print(f"  пересказ:    {preview(analysis['summary'], 400)}")
        print(f"  теги:        {', '.join(analysis['tags'])}")
        entities = ", ".join(
            f"{e['name']} ({e['type']})" for e in analysis.get("entities") or []
        )
        print(f"  объекты:     {entities or '— нет —'}")
        print(f"  синонимы:    {', '.join(analysis.get('synonyms') or []) or '— нет —'}")

    section("Запись в БД")
    video_id = state.get("video_id")
    video = await db.get_video(video_id) if video_id else None
    if video:
        print(f"  id={video['id']} status={video['status']} asr_seconds={video['asr_seconds']}")
        row = await db.get_analysis(video["id"])
        if row:
            # Главная проверка Фазы 4: по этим леммам поиск и будет работать.
            blob = row["search_blob"]
            lexemes = await db.pool().fetchval(
                "SELECT array_length(tsvector_to_array(to_tsvector('russian_hs', $1)), 1)",
                blob,
            )
            print(f"  search_blob: {len(blob)} симв., уникальных лемм {lexemes}")
    if video and not keep_record:
        await db.delete_video(video["id"], PROBE_USER)
        print("  запись удалена (--keep-record, чтобы оставить)")

    print(f"\n{OK} Готово")
    return 0


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}

    if not args:
        print(__doc__)
        return 2

    link = detect_link(args[0])
    url = link.url if link else args[0]
    return asyncio.run(
        run(url, keep_record="--keep-record" in flags, force="--force" in flags)
    )


if __name__ == "__main__":
    sys.exit(main())
