-- Поддержка второй платформы (TikTok): shortcode был уникален глобально, а
-- Instagram и TikTok используют разные форматы id, так что коллизия
-- маловероятна, но не невозможна — и без колонки платформы её нечем
-- отличить. DEFAULT 'instagram' размечает существующие записи автоматически.
ALTER TABLE videos ADD COLUMN platform TEXT NOT NULL DEFAULT 'instagram'
    CHECK (platform IN ('instagram', 'tiktok'));

ALTER TABLE videos DROP CONSTRAINT videos_shortcode_key;
ALTER TABLE videos ADD CONSTRAINT videos_platform_shortcode_key UNIQUE (platform, shortcode);
