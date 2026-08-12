ALTER TABLE videos ADD COLUMN media_type TEXT NOT NULL DEFAULT 'video'
    CHECK (media_type IN ('video', 'photo', 'carousel'));
