"""Định dạng nội dung bài đăng Facebook Page cho từng kỳ quay (3 miền & Vietlott).

Thuần (không truy cập CSDL). Tuân thủ quy định nội dung công khai: chỉ nêu kết quả chính thức,
tuyệt đối không chứa từ ngữ dự đoán/soi cầu/cờ bạc để an toàn cho Facebook Page.
"""
from __future__ import annotations

import re

from ..domain.games import GAMES
from ..domain.prizes import DEFAULT_STRUCTURES
from ..site.data import DISPLAY, REGION_NAMES, REGION_SLUG, dmy, head_tail, slug_date, weekday

SKIP_GAMES = {"keno", "bingo18"}  # quay vài phút một kỳ: không tự đăng lên Page tránh spam

PRIZE_LABELS = {
    "db": "Giải Đặc Biệt",
    "g1": "Giải Nhất",
    "g2": "Giải Nhì",
    "g3": "Giải Ba",
    "g4": "Giải Tư",
    "g5": "Giải Năm",
    "g6": "Giải Sáu",
    "g7": "Giải Bảy",
    "g8": "Giải Tám",
}


def _station_name(region: str, draw: dict) -> str:
    if region == "mb":
        return "Miền Bắc"
    return draw.get("pname") or draw.get("province_name") or draw.get("province_code") or REGION_NAMES.get(region, region)


def _hashtag_slug(code: str) -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", code or "") if p]
    return "".join(p.capitalize() for p in parts)


def draw_url(site_url: str, region: str, draw: dict) -> str:
    """Đường dẫn trang kết quả trên web tương ứng với kỳ quay."""
    site = (site_url or "").rstrip("/")
    day_s = slug_date(draw["draw_date"])
    game_code = draw.get("game") or ""
    if game_code in GAMES:
        g = GAMES[game_code]
        return f"{site}/{g.slug}-{day_s}" if site else f"/{g.slug}-{day_s}"
    rslug = REGION_SLUG.get(region, "xsmb")
    path = f"/{rslug}-{day_s}"
    return f"{site}{path}" if site else path


def _format_two_digits(prizes: dict[str, list[str]]) -> str:
    lotos = sorted(n[-2:] for nums in prizes.values() for n in nums if len(n) >= 2 and n[-2:].isdigit())
    if not lotos:
        return ""
    by_head: dict[int, list[str]] = {i: [] for i in range(10)}
    for s in lotos:
        by_head[int(s[0])].append(s)
    # Kiểm tra đồng bộ với head_tail
    _ = head_tail(lotos)
    lines = ["📌 Bảng 2 số cuối theo đầu:"]
    for h in range(10):
        vals = ", ".join(by_head[h]) if by_head[h] else "—"
        lines.append(f"• Đầu {h}: {vals}")
    return "\n".join(lines)


def format_caption(
    site_url: str,
    region: str,
    draw: dict,
    prizes: dict[str, list[str]],
    *,
    include_loto: bool = True,
    footer_note: str = "",
    site_name: str = "XS247",
) -> str:
    """Tạo nội dung chữ (caption) đăng lên Facebook Page cho một kỳ quay."""
    game_code = draw.get("game") or ""
    if game_code in SKIP_GAMES:
        return ""

    day = draw["draw_date"]
    wday = weekday(day)
    dmy_s = dmy(day)
    url = draw_url(site_url, region, draw)

    if game_code in GAMES:
        g = GAMES[game_code]
        seq = draw.get("draw_seq")
        seq_txt = f"Kỳ #{seq:0{g.seq_width}d} • " if seq else ""
        lines = [
            f"🎯 KẾT QUẢ {g.name.upper()}",
            f"📅 {seq_txt}{wday}, ngày {dmy_s}",
            "",
        ]
        if g.kind == "pick":
            main = " - ".join(prizes.get("main", []))
            lines.append(f"🎱 Bộ số trúng thưởng: {main}")
            if prizes.get("special"):
                lines.append(f"🌟 Số đặc biệt: {prizes['special'][0]}")
        elif g.kind == "dice":
            nums = prizes.get("main", [])
            total = sum(int(n) for n in nums if n.isdigit())
            lines.append(f"🎲 Kết quả: {' - '.join(nums)}" + (f" (Tổng: {total})" if nums else ""))
        else:
            for code, name, _cnt, _dg in g.prizes:
                vals = prizes.get(code, [])
                if vals:
                    icon = "🏆" if code == "db" else "🔸"
                    lines.append(f"{icon} {name}: {' - '.join(vals)}")

        tags = f"#XoSo #KetQuaXoSo #Vietlott #{_hashtag_slug(g.code)}"
    else:
        sname = _station_name(region, draw)
        rslug = REGION_SLUG.get(region, "xs").upper()
        rlabel = f" ({REGION_NAMES[region].upper()})" if region != "mb" and region in REGION_NAMES else ""
        lines = [
            f"🎯 KẾT QUẢ XỔ SỐ {sname.upper()}{rlabel}",
            f"📅 {wday}, ngày {dmy_s}",
            "",
        ]
        # Đưa Giải Đặc Biệt & Giải Nhất lên đầu caption để người xem trên điện thoại thấy ngay trước nút "Xem thêm"
        order = ["db", "g1"] + [c for c in DISPLAY.get(region, DEFAULT_STRUCTURES["mn"].codes) if c not in ("db", "g1")]
        for code in order:
            vals = prizes.get(code, [])
            if not vals:
                continue
            label = PRIZE_LABELS.get(code, code.upper())
            if code == "db":
                lines.append(f"🏆 {label}: {' - '.join(vals)}")
            elif code == "g1":
                lines.append(f"🥇 {label}: {' - '.join(vals)}")
            else:
                lines.append(f"🔸 {label}: {' - '.join(vals)}")

        if include_loto:
            two = _format_two_digits(prizes)
            if two:
                lines.extend(["", two])

        pcode = draw.get("province_code") or ""
        extra_tag = f" #XoSo{_hashtag_slug(pcode)}" if pcode and pcode != "mb" else ""
        tags = f"#XoSo #KetQuaXoSo #{rslug}{extra_tag} #VeSo"

    if url and url.startswith(("http://", "https://")) and "localhost" not in url:
        base = site_url.rstrip("/")
        lines.extend([
            "",
            f"🔎 Xem chi tiết & dò vé tại {site_name}: {url}",
            f"📷 Chụp ảnh vé dò tự động: {base}/do-ve-anh.html",
        ])
        if region in REGION_SLUG and game_code not in GAMES:
            lines.append(f"📊 Thống kê {REGION_NAMES[region]}: {base}/thong-ke-{REGION_SLUG[region]}")
    elif site_name:
        lines.extend(["", f"🔎 Kết quả cập nhật từ {site_name}"])

    note = (footer_note or "").strip()
    if note:
        lines.extend(["", note])

    lines.extend(["", tags])
    return "\n".join(lines)
