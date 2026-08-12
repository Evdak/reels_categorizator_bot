FROM python:3.12-slim

# ffmpeg — извлечение кадров, аудио и сборка контактного листа.
# ca-certificates — база для сертификатов Минцифры (см. ниже).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Сертификаты «Russian Trusted Root CA» для api.gigachat.ru.
# Каталог certs/ может быть пустым — тогда шаг ничего не делает, и работать
# придётся с GIGACHAT_VERIFY_SSL=false (только для локальной отладки).
# Заполнить: scripts/fetch_certs.sh
COPY certs/ /usr/local/share/ca-certificates/russian-trusted/
RUN update-ca-certificates || true

WORKDIR /app

# Зависимости отдельным слоем — переустанавливаются только при правке pyproject.
# uv подключается монтированием, а не COPY: сам бинарник в образе не нужен, а
# COPY оставил бы его 45 МБ в слое даже после удаления.
COPY pyproject.toml ./
RUN --mount=from=ghcr.io/astral-sh/uv:latest,source=/uv,target=/usr/local/bin/uv \
    uv pip install --system --no-cache -r pyproject.toml

# Модель распознавания речи запекается в образ, а не скачивается при первом
# запуске: на runtime не нужен доступ к huggingface.co, который с российского
# VPS может быть недоступен, и первый рилс не ждёт полгигабайта загрузки.
# Размер образа растёт примерно на 0,5 ГБ для small.
# Сменить модель: docker compose build --build-arg WHISPER_MODEL=medium
#
# chown здесь же, одним слоем с загрузкой: отдельный `chown -R` переписал бы
# все файлы модели в новый слой и удвоил образ на полгигабайта.
ARG WHISPER_MODEL=small
RUN python -c "from faster_whisper import download_model; \
    download_model('${WHISPER_MODEL}', output_dir='/opt/models/${WHISPER_MODEL}')" \
    && chown -R 10001:10001 /opt/models

COPY migrations/ ./migrations/
COPY scripts/ ./scripts/
COPY src/ ./src/

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Непривилегированный пользователь: контейнер тянет недоверенный контент из
# интернета и скармливает его ffmpeg — под root это делать не стоит.
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/media /data/thumbs \
    && chown -R app:app /data /app
USER app

CMD ["python", "-m", "bot.main"]
