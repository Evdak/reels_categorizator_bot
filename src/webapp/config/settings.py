"""Настройки Django. Переменные окружения общие с ботом (BOT_TOKEN, DATABASE_URL) —
контейнер получает их через `env_file: .env` в docker-compose, здесь читаются
напрямую из os.environ, без .env-файла (в контейнере физического файла нет)."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
DEBUG = os.environ.get("DJANGO_DEBUG", "false").lower() in {"1", "true", "yes"}

MINIAPP_HOST = os.environ.get("MINIAPP_HOST", "")
ALLOWED_HOSTS = [h for h in (MINIAPP_HOST, "localhost", "127.0.0.1") if h]

# Telegram WebApp initData: HMAC проверяется тем же токеном, что и у бота.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

INSTALLED_APPS = [
    "django.contrib.staticfiles",
    "catalog",
    "miniapp",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "catalog.authentication.telegram_auth_middleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
            ],
        },
    },
]

ASGI_APPLICATION = "config.asgi.application"

_db_url = urlparse(os.environ.get("DATABASE_URL", ""))
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _db_url.path.lstrip("/"),
        "USER": _db_url.username,
        "PASSWORD": _db_url.password,
        "HOST": _db_url.hostname,
        "PORT": _db_url.port or 5432,
        "OPTIONS": {"pool": {"min_size": 1, "max_size": 5}},
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

USE_TZ = True
TIME_ZONE = "UTC"
LANGUAGE_CODE = "ru"

STATIC_URL = "static/"
STATIC_ROOT = os.environ.get("DJANGO_STATIC_ROOT", "/app/static")

THUMBS_DIR = Path(os.environ.get("THUMBS_DIR", "/data/thumbs"))

# nginx стоит перед Django и терминирует TLS — доверяем его заголовку.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_TRUSTED_ORIGINS = [f"https://{MINIAPP_HOST}"] if MINIAPP_HOST else []

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}
