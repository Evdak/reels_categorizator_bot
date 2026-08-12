"""Настройки из переменных окружения. Единственное место, где читается .env."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    bot_token: str = Field(alias="BOT_TOKEN")
    # NoDecode: без него pydantic-settings попытается разобрать значение как
    # JSON ещё до валидатора и упадёт на строке вида "123,456".
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list, alias="ALLOWED_USER_IDS"
    )

    # PostgreSQL
    database_url: str = Field(alias="DATABASE_URL")

    # GigaChat
    gigachat_credentials: str = Field(default="", alias="GIGACHAT_CREDENTIALS")
    gigachat_scope: str = Field(default="GIGACHAT_API_PERS", alias="GIGACHAT_SCOPE")
    gigachat_model_vision: str = Field(default="GigaChat-2-Max", alias="GIGACHAT_MODEL_VISION")
    gigachat_model_cheap: str = Field(default="GigaChat-2-Lite", alias="GIGACHAT_MODEL_CHEAP")
    gigachat_model_embeddings: str = Field(
        default="EmbeddingsGigaR", alias="GIGACHAT_MODEL_EMBEDDINGS"
    )
    gigachat_verify_ssl: bool = Field(default=False, alias="GIGACHAT_VERIFY_SSL")
    # Куда update-ca-certificates складывает системный набор корней вместе с
    # сертификатом Минцифры. Указывать путь приходится явно: httpx по умолчанию
    # доверяет только certifi и системный набор не видит (см. llm.py).
    gigachat_ca_bundle: Path = Field(
        default=Path("/etc/ssl/certs/ca-certificates.crt"), alias="GIGACHAT_CA_BUNDLE"
    )
    # Разбор контактного листа сильной моделью — десятки секунд. Дефолт SDK (30 с)
    # обрывает нормальные запросы.
    gigachat_timeout_sec: float = Field(default=120.0, alias="GIGACHAT_TIMEOUT_SEC")

    # Распознавание речи (локальный faster-whisper, CPU)
    whisper_model: str = Field(default="small", alias="WHISPER_MODEL")
    # int8 — квантование при загрузке: втрое меньше памяти и заметно быстрее на
    # CPU при почти том же качестве.
    whisper_compute_type: str = Field(default="int8", alias="WHISPER_COMPUTE_TYPE")
    # 0 — по числу ядер. Обработка последовательная, занимать все ядра не жалко.
    whisper_threads: int = Field(default=0, alias="WHISPER_THREADS")
    # Замерено: beam=5 против beam=1 стоит +25% времени и даёт заметно точнее
    # («сейчас пойду за сковородой» вместо «до сковорода»). Основное время съедает
    # энкодер, а он от beam не зависит — поэтому 5, а не 1.
    whisper_beam_size: int = Field(default=5, alias="WHISPER_BEAM_SIZE")
    # Пусто — автоопределение языка. Рилсы бывают и не на русском.
    whisper_language: str = Field(default="", alias="WHISPER_LANGUAGE")
    whisper_model_dir: Path = Field(default=Path("/opt/models"), alias="WHISPER_MODEL_DIR")

    # Instagram
    instagram_cookies_path: Path = Field(
        default=Path("/secrets/cookies.txt"), alias="INSTAGRAM_COOKIES_PATH"
    )
    instagram_proxy: str = Field(default="", alias="INSTAGRAM_PROXY")

    # TikTok — в отличие от Instagram, куки не обязательны: публичное видео
    # yt-dlp обычно отдаёт и без сессии, они нужны только на возрастные
    # ограничения и часть регионально закрытого контента. Path | None, а не
    # Path(""): пустой Path — это текущая директория, а не «не задано».
    tiktok_cookies_path: Path | None = Field(default=None, alias="TIKTOK_COOKIES_PATH")
    tiktok_proxy: str = Field(default="", alias="TIKTOK_PROXY")

    download_sleep_sec: float = Field(default=4.0, alias="DOWNLOAD_SLEEP_SEC")
    max_video_duration_sec: int = Field(default=300, alias="MAX_VIDEO_DURATION_SEC")

    # Разбор видео
    frame_mode: str = Field(default="grid", alias="FRAME_MODE")
    frame_count: int = Field(default=6, alias="FRAME_COUNT")

    # Прочее
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    media_dir: Path = Field(default=Path("/data/media"), alias="MEDIA_DIR")
    thumbs_dir: Path = Field(default=Path("/data/thumbs"), alias="THUMBS_DIR")
    stale_job_minutes: int = Field(default=10, alias="STALE_JOB_MINUTES")
    max_job_attempts: int = Field(default=3, alias="MAX_JOB_ATTEMPTS")

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _parse_user_ids(cls, value: object) -> object:
        """ALLOWED_USER_IDS приходит строкой "123,456" — пустая строка означает «всем»."""
        if isinstance(value, str):
            return [int(part) for part in value.replace(" ", "").split(",") if part]
        return value

    @field_validator("frame_mode")
    @classmethod
    def _check_frame_mode(cls, value: str) -> str:
        if value not in {"grid", "separate"}:
            raise ValueError("FRAME_MODE должен быть 'grid' или 'separate'")
        return value

    @field_validator("download_sleep_sec")
    @classmethod
    def _check_sleep(cls, value: float) -> float:
        # Общая пауза между заданиями любой платформы: Instagram считает каждый
        # запрос и вешает rate-limit на аккаунт, чьи куки используются, а
        # TikTok — на IP. Меньше 3 секунд — напрашиваться на блокировку.
        return max(value, 3.0)

    def is_user_allowed(self, user_id: int) -> bool:
        return not self.allowed_user_ids or user_id in self.allowed_user_ids


settings = Settings()  # type: ignore[call-arg]
