FROM python:3.12-slim

# В отличие от корневого Dockerfile (bot/worker), веб-процессу не нужны ни
# ffmpeg, ни модель whisper — только Django поверх той же БД.
WORKDIR /app

COPY pyproject.toml ./
RUN --mount=from=ghcr.io/astral-sh/uv:latest,source=/uv,target=/usr/local/bin/uv \
    uv pip install --system --no-cache -r pyproject.toml

COPY src/ ./src/

ENV PYTHONPATH=/app/src:/app/src/webapp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/thumbs /app/static \
    && chown -R app:app /data /app
USER app

WORKDIR /app/src/webapp
CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8000"]
