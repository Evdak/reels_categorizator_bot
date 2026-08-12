"""Расшифровка речи.

`Transcriber` — намеренно интерфейс: реализация меняется, граф не трогается.
Это уже пригодилось — план строился на облачном SaluteSpeech, но с 15.07.2026
сервис не подключает новых клиентов, и реализация переехала на локальный
faster-whisper. Узел `transcribe` при этом не изменился.

faster-whisper — это ctranslate2, без torch: на CPU работает приемлемо, что
важно, потому что GPU нет ни в Docker на macOS (нет проброса Metal), ни на
дешёвом VPS.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from bot.config import settings

log = logging.getLogger(__name__)

# Пауза длиннее — почти всегда смена темы, а не заминка в речи. По ней делим
# транскрипт на абзацы: так текст читаемее в отладке и в промпте.
PARAGRAPH_GAP_SEC = 2.0


class AsrError(Exception):
    """Расшифровка не удалась.

    Граф это не считает фатальным: анализ строится и без транскрипта, на кадрах
    и подписи. Поэтому текст здесь — для лога, не для пользователя.
    """


@dataclass(slots=True)
class Transcript:
    text: str
    # Секунды звука, отданные распознавателю. Локально это не квота, а метрика:
    # видно, сколько времени модель реально работает.
    seconds: float
    provider: str
    language: str = ""
    language_probability: float = 0.0
    elapsed_sec: float = 0.0
    segments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_speech(self) -> bool:
        return bool(self.text.strip())


class Transcriber(Protocol):
    async def transcribe(self, audio_path: Path, duration_sec: float) -> Transcript: ...


def _join_segments(segments: list[dict[str, Any]]) -> str:
    """Склеивает сегменты в текст, разбивая на абзацы по длинным паузам."""
    parts: list[str] = []
    previous_end = 0.0

    for index, segment in enumerate(segments):
        text = str(segment["text"]).strip()
        if not text:
            continue
        gap = float(segment["start"]) - previous_end
        separator = "\n\n" if index and gap > PARAGRAPH_GAP_SEC else " "
        parts.append((separator if parts else "") + text)
        previous_end = float(segment["end"])

    return "".join(parts).strip()


class LocalWhisper:
    """faster-whisper на CPU. Модель загружается один раз и живёт в процессе."""

    def __init__(self) -> None:
        self._model: Any = None
        # Загрузка модели — секунды и заметная память. Лок гарантирует, что при
        # гонке она не начнётся дважды.
        self._lock = asyncio.Lock()

    def _model_source(self) -> str:
        """Путь к запечённой в образ модели либо её имя для скачивания.

        В образе модель лежит заранее: на runtime не нужен доступ к
        huggingface.co, который с российского VPS может быть недоступен.
        """
        baked = settings.whisper_model_dir / settings.whisper_model
        if (baked / "model.bin").exists():
            return str(baked)
        log.warning(
            "Модели нет в %s — faster-whisper попробует скачать её сам. "
            "Это работает только при доступе к huggingface.co.",
            baked,
        )
        return settings.whisper_model

    def _load_blocking(self) -> Any:
        from faster_whisper import WhisperModel

        started = time.monotonic()
        model = WhisperModel(
            self._model_source(),
            device="cpu",
            compute_type=settings.whisper_compute_type,
            cpu_threads=settings.whisper_threads,
            download_root=str(settings.whisper_model_dir),
        )
        log.info(
            "Модель whisper «%s» (%s) загружена за %.1f с",
            settings.whisper_model,
            settings.whisper_compute_type,
            time.monotonic() - started,
        )
        return model

    async def _get_model(self) -> Any:
        async with self._lock:
            if self._model is None:
                try:
                    self._model = await asyncio.to_thread(self._load_blocking)
                except Exception as exc:
                    raise AsrError(f"не удалось загрузить модель: {exc}") from exc
            return self._model

    def _transcribe_blocking(self, model: Any, audio_path: Path) -> tuple[list[dict], Any]:
        segments_iter, info = model.transcribe(
            str(audio_path),
            language=settings.whisper_language or None,
            beam_size=settings.whisper_beam_size,
            # VAD выкидывает музыку и тишину до модели. Заодно избавляет от
            # любимой болезни whisper — галлюцинаций на не-речи.
            vad_filter=True,
            condition_on_previous_text=False,
        )
        # segments — генератор: работа происходит при его обходе, и обход должен
        # остаться внутри этого потока, иначе распознавание уедет в event loop.
        segments = [
            {"start": s.start, "end": s.end, "text": s.text}
            for s in segments_iter
        ]
        return segments, info

    async def transcribe(self, audio_path: Path, duration_sec: float) -> Transcript:
        model = await self._get_model()
        started = time.monotonic()

        try:
            segments, info = await asyncio.to_thread(self._transcribe_blocking, model, audio_path)
        except AsrError:
            raise
        except Exception as exc:
            raise AsrError(f"whisper упал на {audio_path.name}: {exc}") from exc

        elapsed = time.monotonic() - started
        seconds = duration_sec or float(getattr(info, "duration", 0.0) or 0.0)
        text = _join_segments(segments)

        log.info(
            "whisper: %.0f с звука за %.1f с (×%.1f реального времени), "
            "язык %s (%.2f), сегментов %d, символов %d",
            seconds, elapsed, (seconds / elapsed) if elapsed else 0.0,
            getattr(info, "language", "?"),
            float(getattr(info, "language_probability", 0.0) or 0.0),
            len(segments), len(text),
        )

        return Transcript(
            text=text,
            seconds=seconds,
            provider=f"faster-whisper/{settings.whisper_model}",
            language=str(getattr(info, "language", "") or ""),
            language_probability=float(getattr(info, "language_probability", 0.0) or 0.0),
            elapsed_sec=elapsed,
            segments=segments,
        )


_transcriber: Transcriber | None = None


def get_transcriber() -> Transcriber:
    """Один экземпляр на процесс: модель не должна грузиться на каждое видео."""
    global _transcriber
    if _transcriber is None:
        _transcriber = LocalWhisper()
    return _transcriber
