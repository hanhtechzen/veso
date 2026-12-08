-- Giá trị Jackpot (đồng) của từng kỳ Vietlott Power 6/55 và Mega 6/45, đọc từ trang chi tiết kỳ quay trên
-- vietlott.vn cùng lúc với kết quả. Power có Jackpot 1 và Jackpot 2; Mega chỉ có một Jackpot (jackpot2 để trống).
CREATE TABLE IF NOT EXISTS draw_jackpots (
  draw_id     text PRIMARY KEY REFERENCES lottery_draws(id) ON DELETE CASCADE,
  jackpot1    bigint NOT NULL CHECK (jackpot1 > 0),
  jackpot2    bigint CHECK (jackpot2 > 0),
  source_code text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
