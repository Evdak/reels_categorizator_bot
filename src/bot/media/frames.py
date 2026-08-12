"""ffmpeg: кадры, контактный лист, звук, превью, детект тишины.

Всё через отдельные процессы и `asyncio.create_subprocess_exec` — блокировать
event loop воркера нечем.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

# Высота кадра для контактного листа. Рилс вертикальный (9:16), 960 по высоте
# даёт 540 по ширине — читаемо для vision-модели и далеко от лимита 15 МБ.
FRAME_HEIGHT = 960
# Ниже этого среднего уровня считаем, что речи нет и звук тратить на ASR не надо.
SILENCE_MEAN_DB = -45.0

_MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")


class MediaError(Exception):
    """ffmpeg не справился. Всегда повторяемо: файл на месте, дело в вызове."""


async def _run(*args: str) -> str:
    """Запускает процесс, возвращает stderr (ffmpeg пишет диагностику туда)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace").strip().splitlines()[-3:]
        raise MediaError(f"{args[0]} вернул {proc.returncode}: {' | '.join(tail)}")
    return stdout.decode(errors="replace") or stderr.decode(errors="replace")


async def probe(video: Path) -> dict[str, float | bool]:
    """Длительность и наличие звуковой дорожки одним запросом ffprobe."""
    raw = await _run(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type",
        "-of", "json", str(video),
    )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe отдал не JSON: {raw[:200]}") from exc

    duration = float(data.get("format", {}).get("duration") or 0.0)
    streams = data.get("streams") or []
    return {
        "duration_sec": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def _timestamps(duration: float, count: int) -> list[float]:
    """Точки съёма кадров, равномерно по середине интервалов.

    Не с нуля и не с конца: первый и последний кадры рилса — часто чёрный
    экран или титры, по ним модели нечего сказать.
    """
    if duration <= 0:
        return [0.0]
    step = duration / count
    return [round(step * (i + 0.5), 3) for i in range(count)]


async def extract_frames(video: Path, out_dir: Path, count: int, duration: float) -> list[Path]:
    """Снимает `count` кадров. Имена frame_000.jpg… — под tile-фильтр."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    for index, position in enumerate(_timestamps(duration, count)):
        path = out_dir / f"frame_{index:03d}.jpg"
        # -ss перед -i: перемотка по ключевым кадрам, на порядок быстрее точной.
        await _run(
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-ss", str(position), "-i", str(video),
            "-frames:v", "1",
            "-vf", f"scale=-2:{FRAME_HEIGHT}:flags=lanczos",
            "-q:v", "3", str(path),
        )
        if path.exists() and path.stat().st_size > 0:
            paths.append(path)

    if not paths:
        raise MediaError("Не удалось снять ни одного кадра")
    log.debug("Снято кадров: %d из %d", len(paths), count)
    return paths


async def build_contact_sheet(frames: list[Path], out_path: Path, columns: int = 3) -> Path:
    """Склеивает кадры в один jpeg сеткой.

    GigaChat принимает одну картинку на сообщение, поэтому шесть кадров идут
    единым листом: одна загрузка вместо шести и гарантированно в лимитах.
    """
    if not frames:
        raise MediaError("Нечего склеивать: кадров нет")

    rows = -(-len(frames) // columns)  # округление вверх
    pattern = str(frames[0].parent / "frame_%03d.jpg")

    await _run(
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
        "-framerate", "1", "-start_number", "0", "-i", pattern,
        # Кадров может оказаться меньше запрошенного — tile добьёт сетку
        # пустыми клетками, поэтому padding задаём явно.
        "-vf", f"tile={columns}x{rows}:padding=4:margin=4:color=black",
        "-frames:v", "1", "-q:v", "3", str(out_path),
    )

    size_mb = out_path.stat().st_size / 1024 / 1024
    log.debug("Контактный лист %dx%d, %.2f МБ", columns, rows, size_mb)
    return out_path


async def extract_audio(video: Path, out_path: Path) -> Path:
    """Достаёт дорожку в PCM 16 кГц моно — формат, который принимает ASR."""
    await _run(
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
        "-i", str(video), "-vn",
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(out_path),
    )
    return out_path


async def mean_volume_db(audio: Path) -> float:
    """Средний уровень звука. Тишина — это примерно -91 dB, речь — выше -30."""
    stderr = await _run(
        "ffmpeg", "-nostdin", "-loglevel", "info",
        "-i", str(audio), "-af", "volumedetect", "-f", "null", "-",
    )
    match = _MEAN_VOLUME_RE.search(stderr)
    if not match:
        # Не смогли измерить — считаем, что звук есть: лучше зря потратить
        # минуту ASR, чем молча выбросить речь из анализа.
        log.warning("volumedetect не вернул mean_volume, считаю что звук есть")
        return 0.0
    return float(match.group(1))


async def is_silent(audio: Path) -> bool:
    return await mean_volume_db(audio) < SILENCE_MEAN_DB


async def make_thumb(video: Path, out_path: Path, position: float = 1.0) -> Path:
    """Превью для карточки в Telegram. Единственный файл, который остаётся."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    await _run(
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
        "-ss", str(position), "-i", str(video),
        "-frames:v", "1", "-vf", "scale=-2:640:flags=lanczos",
        "-q:v", "4", str(out_path),
    )
    return out_path


async def make_image_thumb(image: Path, out_path: Path) -> Path:
    """Превью для карточки из готовой картинки (фотопост, карусель).

    То же самое, что make_thumb, но источник — уже jpeg, а не видео: нет
    временной позиции, которую можно перемотать (-ss).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    await _run(
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
        "-i", str(image),
        "-vf", "scale=-2:640:flags=lanczos",
        "-q:v", "4", str(out_path),
    )
    return out_path
