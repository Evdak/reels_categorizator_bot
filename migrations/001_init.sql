-- Начальная схема: каталог рилсов, результаты анализа и очередь заданий.

-- pg_trgm — нечёткий поиск по опечаткам и латинице в брендах.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- vector — заготовка под Фазу 6 (эмбеддинги). Включаем сразу: образ уже с
-- pgvector, а добавить колонку потом можно без простоя.
CREATE EXTENSION IF NOT EXISTS vector;


-- Конфигурация полнотекстового поиска для русского на словаре hunspell.
--
-- Встроенная конфигурация 'russian' использует snowball — алгоритмический
-- стеммер. Он справляется с регулярными окончаниями ('корма' и 'кормов' → 'корм'),
-- но ломается на беглой гласной: 'кошка' → 'кошк', а 'кошек' → 'кошек'.
-- Запрос «корм для кошек» не нашёл бы видео, описанное словом «кошка».
--
-- Словарь ru_ru.{affix,dict} доставляется образом (docker/postgres/Dockerfile).
-- russian_stem оставлен вторым в цепочке: если слова нет в словаре, отработает
-- snowball, а не потеряется вовсе.
CREATE TEXT SEARCH DICTIONARY russian_hunspell (
    TEMPLATE  = ispell,
    DictFile  = ru_ru,
    AffFile   = ru_ru,
    StopWords = russian
);

CREATE TEXT SEARCH CONFIGURATION russian_hs (COPY = russian);

ALTER TEXT SEARCH CONFIGURATION russian_hs
    ALTER MAPPING FOR word, hword, hword_part
    WITH russian_hunspell, russian_stem;


CREATE TABLE videos (
    id            BIGSERIAL PRIMARY KEY,
    -- Ключ дедупликации: один и тот же рилс не качаем дважды.
    shortcode     TEXT UNIQUE NOT NULL,
    url           TEXT NOT NULL,
    tg_user_id    BIGINT NOT NULL,
    author        TEXT,
    duration_sec  REAL,
    posted_at     DATE,
    caption       TEXT,
    transcript    TEXT,
    thumb_path    TEXT,
    -- Сколько секунд звука прошло через распознавание. Планировалось как учёт
    -- квоты SaluteSpeech; после переезда на локальный whisper — просто метрика.
    asr_seconds   REAL NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'partial'
                  CHECK (status IN ('ok', 'partial', 'failed')),
    added_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX videos_user_added_idx ON videos (tg_user_id, added_at DESC);
CREATE INDEX videos_asr_month_idx  ON videos (added_at) WHERE asr_seconds > 0;


CREATE TABLE analysis (
    video_id     BIGINT PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
    title        TEXT,
    summary      TEXT,
    category     TEXT,
    content_type TEXT,
    tags         JSONB NOT NULL DEFAULT '[]'::jsonb,
    entities     JSONB NOT NULL DEFAULT '[]'::jsonb,
    -- Синонимы и переформулировки от модели: стеммер сведёт «кошек» к «кошка»,
    -- но не догадается, что «еда для котов» — это про корм.
    synonyms     JSONB NOT NULL DEFAULT '[]'::jsonb,
    language     TEXT,
    has_speech   BOOLEAN,
    model        TEXT,
    analyzed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Всё, по чему ищем, склеено в одно поле.
    search_blob  TEXT NOT NULL DEFAULT '',
    -- Генерируемая колонка: пересчитывается сама при изменении search_blob,
    -- рассинхронизировать индекс и данные невозможно.
    -- ВАЖНО: конфигурация зашита в определение колонки, сменить её потом можно
    -- только с перезаписью таблицы — поэтому сразу словарная russian_hs.
    search_tsv   tsvector GENERATED ALWAYS AS
                 (to_tsvector('russian_hs', coalesce(search_blob, ''))) STORED
);

CREATE INDEX analysis_tsv_idx      ON analysis USING GIN (search_tsv);
CREATE INDEX analysis_trgm_idx     ON analysis USING GIN (search_blob gin_trgm_ops);
CREATE INDEX analysis_category_idx ON analysis (category);


CREATE TABLE jobs (
    id                   BIGSERIAL PRIMARY KEY,
    url                  TEXT NOT NULL,
    tg_user_id           BIGINT NOT NULL,
    tg_chat_id           BIGINT NOT NULL,
    -- Какое сообщение в Telegram редактировать по мере прохождения этапов.
    progress_message_id  BIGINT,
    state                TEXT NOT NULL DEFAULT 'queued'
                         CHECK (state IN ('queued', 'running', 'done', 'failed')),
    stage                TEXT,
    attempts             INT NOT NULL DEFAULT 0,
    last_error           TEXT,
    -- Ключ чекпоинта LangGraph: повтор продолжается с упавшего узла.
    thread_id            TEXT,
    video_id             BIGINT REFERENCES videos(id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at           TIMESTAMPTZ,
    finished_at          TIMESTAMPTZ
);

-- Частичный индекс: воркер интересуется только очередью, а не всей историей.
CREATE INDEX jobs_queue_idx ON jobs (created_at) WHERE state = 'queued';
CREATE INDEX jobs_stale_idx ON jobs (claimed_at) WHERE state = 'running';
