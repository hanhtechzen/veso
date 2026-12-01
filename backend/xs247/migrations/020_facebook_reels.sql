-- Reels: video dọc dựng từ ảnh vé dò, cấu hình riêng và lịch sử đăng riêng với bài ảnh.
ALTER TABLE facebook_config
  ADD COLUMN IF NOT EXISTS reels_enabled boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS reels_regions text[] NOT NULL DEFAULT '{mb}';

CREATE TABLE IF NOT EXISTS facebook_reels (
  draw_id       text PRIMARY KEY REFERENCES lottery_draws(id) ON DELETE CASCADE,
  region_code   text NOT NULL,
  province_code text NOT NULL,
  draw_date     date NOT NULL,
  version       integer NOT NULL DEFAULT 1,
  status        text NOT NULL CHECK (status IN ('pending', 'posted', 'failed')),
  fb_post_id    text,
  caption       text NOT NULL DEFAULT '',
  attempts      integer NOT NULL DEFAULT 0,
  last_error    text,
  posted_at     timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS facebook_reels_date_idx ON facebook_reels (draw_date DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS facebook_reels_status_idx ON facebook_reels (status, updated_at DESC);
