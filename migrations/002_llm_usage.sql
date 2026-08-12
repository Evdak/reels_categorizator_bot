-- Расход токенов GigaChat.
--
-- В плане на этом месте был «учёт лимита SaluteSpeech с предупреждением», но
-- SaluteSpeech из проекта ушёл, а распознавание речи стало локальным — квоты у
-- него нет. Живой лимит теперь один: токены GigaChat, и они обновляются раз в
-- месяц. Поэтому считаем их, а не минуты речи.
--
-- Пользователь в таблице не хранится намеренно: квота выдана на ключ GigaChat, а
-- не на человека, и делить её по tg_user_id было бы ложной точностью. Расход в
-- /stats показывается как общий по установке.
CREATE TABLE llm_usage (
    id             BIGSERIAL PRIMARY KEY,
    model          TEXT NOT NULL,
    -- Что именно делали: «Разбор» (рилс), «Разбор запроса», «Ранжирование».
    -- Видно, на что уходит бюджет: один рилс дороже сотни поисков.
    label          TEXT NOT NULL,
    input_tokens   INT NOT NULL DEFAULT 0,
    output_tokens  INT NOT NULL DEFAULT 0,
    elapsed_sec    REAL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX llm_usage_created_idx ON llm_usage (created_at);
