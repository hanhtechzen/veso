"""Giá trị Jackpot Vietlott (Power 6/55, Mega 6/45): lưu khi bộ cào đọc được cùng với kết quả kỳ quay,
và tìm các kỳ đã công bố mà còn thiếu để worker lấy bù (trang chi tiết kỳ có thể lên chậm hơn bảng kết quả)."""
from __future__ import annotations

from datetime import date

JACKPOT_GAMES = ("power655", "mega645")


def _amount(v) -> int | None:
    return v if type(v) is int and v > 0 else None


async def save_jackpot(conn, draw_id: str, source_code: str, jp: dict | None) -> bool:
    """Ghi (hoặc cập nhật) Jackpot của một kỳ; bỏ qua nếu thiếu Jackpot 1."""
    j1, j2 = _amount((jp or {}).get("jackpot1")), _amount((jp or {}).get("jackpot2"))
    if not j1:
        return False
    await conn.execute(
        """INSERT INTO draw_jackpots (draw_id, jackpot1, jackpot2, source_code) VALUES (%s, %s, %s, %s)
           ON CONFLICT (draw_id) DO UPDATE SET jackpot1 = EXCLUDED.jackpot1, jackpot2 = EXCLUDED.jackpot2,
                  source_code = EXCLUDED.source_code, updated_at = now()""",
        (draw_id, j1, j2, source_code))
    return True


async def draws_missing_jackpot(conn, since: date) -> list[dict]:
    """Kỳ Power/Mega đã công bố từ ngày since mà chưa có Jackpot."""
    cur = await conn.execute(
        """SELECT d.* FROM lottery_draws d LEFT JOIN draw_jackpots j ON j.draw_id = d.id
            WHERE d.province_code = ANY(%s) AND d.current_version IS NOT NULL AND d.draw_date >= %s
              AND j.draw_id IS NULL
            ORDER BY d.scheduled_at""", (list(JACKPOT_GAMES), since))
    return await cur.fetchall()
