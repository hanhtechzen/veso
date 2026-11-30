-- Tự động đăng kết quả xổ số lên Facebook Page: cấu hình và lịch sử đăng từng kỳ quay.
CREATE TABLE IF NOT EXISTS facebook_config (
  id                 smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  enabled            boolean NOT NULL DEFAULT false,
  page_id            text NOT NULL DEFAULT '',
  page_name          text NOT NULL DEFAULT '',
  page_access_token  text NOT NULL DEFAULT '',
  regions            text[] NOT NULL DEFAULT '{mb,mn,mt,vl,mega}',
  with_image         boolean NOT NULL DEFAULT true,
  include_loto       boolean NOT NULL DEFAULT true,
  footer_note        text NOT NULL DEFAULT '',
  updated_at         timestamptz NOT NULL DEFAULT now()
);

INSERT INTO facebook_config (id) VALUES (1) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS facebook_posts (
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

CREATE INDEX IF NOT EXISTS facebook_posts_date_idx ON facebook_posts (draw_date DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS facebook_posts_status_idx ON facebook_posts (status, updated_at DESC);
