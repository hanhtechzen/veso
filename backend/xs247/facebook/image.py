"""Vẽ ảnh bảng vé dò kết quả xổ số (PNG 1080px) bằng Pillow để đăng Facebook Page."""
from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont

from ..domain.games import GAMES
from ..site.data import DISPLAY, REGION_NAMES, dmy, weekday

# Bảng màu đồng bộ thương hiệu XS247 (đỏ thẫm - vàng kim - xanh đen sắc nét)
BG_OUTER = (242, 244, 248)
CARD_BG = (255, 255, 255)
ROW_ALT = (247, 249, 252)
GOLD_BG = (255, 246, 214)
GOLD_ACCENT = (242, 176, 30)
GOLD_DARK = (168, 112, 8)
RED_MAIN = (190, 32, 32)
RED_DARK = (142, 18, 18)
INK = (20, 27, 45)
MUTED = (91, 101, 120)
LINE = (218, 224, 234)
WHITE = (255, 255, 255)

PRIZE_SHORT_VN = {
    "db": "ĐẶC BIỆT",
    "g1": "Giải Nhất",
    "g2": "Giải Nhì",
    "g3": "Giải Ba",
    "g4": "Giải Tư",
    "g5": "Giải Năm",
    "g6": "Giải Sáu",
    "g7": "Giải Bảy",
    "g8": "Giải Tám",
}

_SANS_REGULAR = [
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
]
_SANS_BOLD = [
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
# Chữ số trong bảng: kiểu Arial đậm (Liberation Sans cùng số đo với Arial trên Linux), giống bảng kết quả trên web
_MONO_BOLD = [
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


@lru_cache(maxsize=64)
def _font(size: int, *, bold: bool = False, mono: bool = False):
    candidates = _MONO_BOLD if mono else (_SANS_BOLD if bold else _SANS_REGULAR)
    for p in candidates:
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_box(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[int, int]:
    bb = draw.textbbox((0, 0), text, font=font)
    return bb[2] - bb[0], bb[3] - bb[1]


def _draw_centered(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, font, fill) -> None:
    x0, y0, x1, y1 = box
    bb = draw.textbbox((0, 0), text, font=font)
    w, h = bb[2] - bb[0], bb[3] - bb[1]
    tx = x0 + (x1 - x0 - w) / 2 - bb[0]
    ty = y0 + (y1 - y0 - h) / 2 - bb[1]
    draw.text((tx, ty), text, font=font, fill=fill)


def _chunk_rows(nums: list[str], region: str, code: str) -> list[list[str]]:
    """Chia danh sách số của một giải thành các hàng cân đối để chữ luôn to, dễ đọc."""
    n = len(nums)
    if n <= 3:
        return [nums]
    if n == 4:
        return [nums[:4]]
    if n == 6:
        return [nums[:3], nums[3:]]
    if n == 7:
        return [nums[:4], nums[4:]]
    cols = 4 if n >= 8 else 3
    return [nums[i:i + cols] for i in range(0, n, cols)]


def _domain_label(site_url: str, site_name: str) -> str:
    if site_url:
        host = urlsplit(site_url).netloc
        if host and "localhost" not in host and "127.0.0.1" not in host:
            return host
    return site_name or "XS247"


def _draw_header(draw: ImageDraw.ImageDraw, width: int, x0: int, y0: int, x1: int, header_h: int,
                 badge: str, title: str, subtitle: str) -> None:
    draw.rounded_rectangle((x0, y0, x1, y0 + header_h), radius=24, fill=RED_MAIN)
    # Che góc dưới của header để nối liền với bảng bên dưới
    draw.rectangle((x0, y0 + header_h - 24, x1, y0 + header_h), fill=RED_MAIN)
    # Viền vàng kim trang trí dưới header
    draw.rectangle((x0, y0 + header_h - 8, x1, y0 + header_h), fill=GOLD_ACCENT)

    # Nhãn nhỏ trên đầu
    f_badge = _font(21, bold=True)
    bw, bh = _text_box(draw, badge, f_badge)
    pill_h = bh + 16
    bx0 = (width - bw) // 2 - 26
    bx1 = (width + bw) // 2 + 26
    draw.rounded_rectangle((bx0, y0 + 20, bx1, y0 + 20 + pill_h), radius=pill_h // 2, fill=RED_DARK, outline=GOLD_ACCENT, width=2)
    _draw_centered(draw, (bx0, y0 + 20, bx1, y0 + 20 + pill_h), badge, f_badge, GOLD_ACCENT)

    # Tiêu đề chính (tự thu nhỏ cỡ chữ nếu tên đài dài)
    title_size = 50
    while title_size > 32:
        f_title = _font(title_size, bold=True)
        tw, _ = _text_box(draw, title, f_title)
        if tw <= (x1 - x0 - 64):
            break
        title_size -= 3
    _draw_centered(draw, (x0 + 24, y0 + 72, x1 - 24, y0 + 142), title, f_title, WHITE)

    # Dòng ngày tháng
    f_sub = _font(28, bold=False)
    _draw_centered(draw, (x0 + 24, y0 + 142, x1 - 24, y0 + header_h - 14), subtitle, f_sub, (255, 238, 200))


def _draw_footer(draw: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, footer_h: int,
                 site_name: str, site_url: str) -> None:
    draw.rounded_rectangle((x0, y0, x1, y0 + footer_h), radius=24, fill=INK)
    draw.rectangle((x0, y0, x1, y0 + 24), fill=INK)
    f_left = _font(24, bold=True)
    f_right = _font(22, bold=False)
    dom = _domain_label(site_url, site_name)
    left_txt = f"●  {site_name.upper()}  •  {dom}"
    right_txt = "Kết quả xổ số chính thức"
    bb_l = draw.textbbox((0, 0), left_txt, font=f_left)
    ty_l = y0 + (footer_h - (bb_l[3] - bb_l[1])) / 2 - bb_l[1]
    draw.text((x0 + 32, ty_l), left_txt, font=f_left, fill=GOLD_ACCENT)

    bb_r = draw.textbbox((0, 0), right_txt, font=f_right)
    rw = bb_r[2] - bb_r[0]
    ty_r = y0 + (footer_h - (bb_r[3] - bb_r[1])) / 2 - bb_r[1]
    draw.text((x1 - 32 - rw, ty_r), right_txt, font=f_right, fill=(205, 214, 230))


def _render_traditional(region: str, draw_info: dict, prizes: dict[str, list[str]],
                        *, site_name: str, site_url: str, include_loto: bool) -> bytes:
    W = 1080
    pad = 36
    x0, x1 = pad, W - pad
    label_w = 200
    nx0 = x0 + label_w

    order = [c for c in DISPLAY.get(region, DISPLAY["mn"]) if prizes.get(c)]
    if not order:
        order = list(prizes.keys())

    # Tính chiều cao từng hàng giải
    row_specs: list[tuple[str, list[list[str]], int]] = []
    for code in order:
        chunks = _chunk_rows(list(prizes.get(code, [])), region, code)
        if code == "db":
            rh = 108
        elif (region in ("mn", "mt") and code == "g8") or (region == "mb" and code == "g7"):
            rh = 84
        else:
            rh = 68 * len(chunks) + 12
        row_specs.append((code, chunks, rh))

    header_h = 204
    table_h = sum(rh for _, _, rh in row_specs)
    loto_h = 0
    by_head: dict[int, list[str]] = {i: [] for i in range(10)}
    if include_loto:
        lotos = sorted(n[-2:] for nums in prizes.values() for n in nums if len(n) >= 2 and n[-2:].isdigit())
        if lotos:
            for s in lotos:
                by_head[int(s[0])].append(s)
            loto_h = 52 + 5 * 46 + 16
    footer_h = 68
    H = pad + header_h + table_h + loto_h + footer_h + pad

    img = Image.new("RGB", (W, H), BG_OUTER)
    d = ImageDraw.Draw(img)

    # Bóng đổ nhẹ và nền thẻ chính
    d.rounded_rectangle((x0 + 4, pad + 6, x1 + 4, H - pad + 6), radius=24, fill=(214, 220, 230))
    d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, fill=CARD_BG)

    sname = "MIỀN BẮC" if region == "mb" else (draw_info.get("pname") or draw_info.get("province_name") or draw_info.get("province_code") or "").upper()
    rname = REGION_NAMES.get(region, region).upper()
    day = draw_info["draw_date"]
    badge = "VÉ DÒ KẾT QUẢ XỔ SỐ KIẾN THIẾT"
    title = f"XỔ SỐ {sname}"
    subtitle = f"{weekday(day)}, ngày {dmy(day)}" + (f"  •  {rname}" if region != "mb" else "  •  XSMB")
    _draw_header(d, W, x0, pad, x1, header_h, badge, title, subtitle)

    # Vẽ các hàng giải thưởng
    cy = pad + header_h
    for idx, (code, chunks, rh) in enumerate(row_specs):
        is_db = code == "db"
        is_red_sub = (region in ("mn", "mt") and code == "g8") or (region == "mb" and code == "g7")
        bg = GOLD_BG if is_db else (CARD_BG if idx % 2 == 0 else ROW_ALT)
        d.rectangle((x0, cy, x1, cy + rh), fill=bg)
        d.line((x0, cy + rh, x1, cy + rh), fill=GOLD_ACCENT if is_db else LINE, width=2 if is_db else 1)
        d.line((nx0, cy, nx0, cy + rh), fill=GOLD_ACCENT if is_db else LINE, width=2 if is_db else 1)

        lbl_font = _font(28 if is_db else 25, bold=is_db or is_red_sub)
        lbl_color = RED_MAIN if is_db else (INK if is_red_sub else MUTED)
        _draw_centered(d, (x0 + 8, cy, nx0 - 8, cy + rh), PRIZE_SHORT_VN.get(code, code.upper()), lbl_font, lbl_color)

        sub_h = rh / max(1, len(chunks))
        for r_i, row_nums in enumerate(chunks):
            ry0 = int(cy + r_i * sub_h)
            ry1 = int(cy + (r_i + 1) * sub_h)
            cols = max(1, len(row_nums))
            cw = (x1 - nx0) / cols
            if is_db:
                n_font = _font(62, bold=True, mono=True)
                n_color = RED_MAIN
            elif is_red_sub:
                n_font = _font(46, bold=True, mono=True)
                n_color = RED_MAIN
            elif code == "g1":
                n_font = _font(44, bold=True, mono=True)
                n_color = INK
            else:
                n_font = _font(38 if cols <= 3 else 35, bold=True, mono=True)
                n_color = INK

            for c_i, num in enumerate(row_nums):
                cx0 = int(nx0 + c_i * cw)
                cx1 = int(nx0 + (c_i + 1) * cw)
                if c_i > 0:
                    d.line((cx0, ry0 + 10, cx0, ry1 - 10), fill=LINE, width=1)
                spaced = num
                _draw_centered(d, (cx0 + 6, ry0, cx1 - 6, ry1), spaced, n_font, n_color)
        cy += rh

    # Vẽ bảng Đầu - Đuôi 2 số cuối gọn ở dưới
    if loto_h:
        d.rectangle((x0, cy, x1, cy + 48), fill=(238, 242, 248))
        d.line((x0, cy + 48, x1, cy + 48), fill=LINE, width=1)
        _draw_centered(d, (x0, cy, x1, cy + 48), "BẢNG ĐẦU - ĐUÔI HAI SỐ CUỐI", _font(23, bold=True), INK)
        cy += 48
        half_w = (x1 - x0) // 2
        f_hd = _font(23, bold=True)
        f_val = _font(24, bold=True, mono=True)
        for i in range(5):
            ry0 = cy + i * 46
            ry1 = ry0 + 46
            bg = CARD_BG if i % 2 == 0 else ROW_ALT
            d.rectangle((x0, ry0, x1, ry1), fill=bg)
            d.line((x0, ry1, x1, ry1), fill=LINE, width=1)
            d.line((x0 + half_w, ry0, x0 + half_w, ry1), fill=LINE, width=2)
            for side, head in ((0, i), (1, i + 5)):
                sx0 = x0 + side * half_w
                d.rectangle((sx0, ry0, sx0 + 96, ry1), fill=(244, 246, 250))
                d.line((sx0 + 96, ry0, sx0 + 96, ry1), fill=LINE, width=1)
                _draw_centered(d, (sx0 + 4, ry0, sx0 + 96, ry1), f"Đầu {head}", f_hd, RED_MAIN if head in (0, 5) else INK)
                vals = ", ".join(s[1] for s in by_head[head]) if by_head[head] else "—"
                # Cắt gọn nếu quá dài
                while len(vals) > 27 and "," in vals:
                    vals = vals.rsplit(",", 1)[0] + "…"
                bb = d.textbbox((0, 0), vals, font=f_val)
                ty = ry0 + (46 - (bb[3] - bb[1])) / 2 - bb[1]
                d.text((sx0 + 112, ty), vals, font=f_val, fill=INK if by_head[head] else MUTED)
        cy += 5 * 46 + 16

    # Viền ngoài thẻ & chân trang
    _draw_footer(d, x0, H - pad - footer_h, x1, footer_h, site_name, site_url)
    d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, outline=RED_MAIN, width=3)

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _draw_ball(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, text: str, *, special: bool = False) -> None:
    fill = GOLD_ACCENT if special else RED_MAIN
    rim = GOLD_DARK if special else RED_DARK
    txt_color = INK if special else WHITE
    draw.ellipse((cx - r + 3, cy - r + 5, cx + r + 3, cy + r + 5), fill=(210, 216, 226))
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill, outline=rim, width=4)
    # Ánh sáng nhẹ phía trên quả bóng (không chạm chữ số ở giữa)
    hl_w, hl_h = int(r * 0.42), int(r * 0.18)
    draw.ellipse((cx - hl_w // 2, cy - int(r * 0.76), cx + hl_w // 2, cy - int(r * 0.76) + hl_h),
                 fill=(255, 224, 120) if special else (228, 82, 82))
    _draw_centered(draw, (cx - r, cy - r, cx + r, cy + r), text, _font(44, bold=True, mono=True), txt_color)


def _render_game(game, draw_info: dict, prizes: dict[str, list[str]],
                 *, site_name: str, site_url: str) -> bytes:
    W = 1080
    pad = 36
    x0, x1 = pad, W - pad
    header_h = 204
    footer_h = 68

    if game.kind in ("pick", "dice"):
        body_h = 290
        H = pad + header_h + body_h + footer_h + pad
        img = Image.new("RGB", (W, H), BG_OUTER)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((x0 + 4, pad + 6, x1 + 4, H - pad + 6), radius=24, fill=(214, 220, 230))
        d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, fill=CARD_BG)

        day = draw_info["draw_date"]
        seq = draw_info.get("draw_seq")
        seq_txt = f"Kỳ #{seq:0{game.seq_width}d}  •  " if seq else ""
        _draw_header(d, W, x0, pad, x1, header_h, "KẾT QUẢ XỔ SỐ TỰ CHỌN", game.name.upper(),
                     f"{seq_txt}{weekday(day)}, ngày {dmy(day)}")

        cy0 = pad + header_h
        _draw_centered(d, (x0, cy0 + 22, x1, cy0 + 66), "BỘ SỐ TRÚNG THƯỞNG CHÍNH THỨC", _font(26, bold=True), MUTED)

        main = list(prizes.get("main", []))
        special = list(prizes.get("special", []))
        total_balls = len(main) + (1 if special else 0)
        ball_r = 52 if total_balls <= 7 else 38
        gap = 22 if total_balls <= 7 else 12
        plus_w = 54 if special else 0
        row_w = total_balls * (ball_r * 2) + max(0, len(main) - 1) * gap + (plus_w + gap if special else 0)
        sx = (W - row_w) // 2 + ball_r
        by = cy0 + 165
        for i, num in enumerate(main):
            _draw_ball(d, sx + i * (ball_r * 2 + gap), by, ball_r, num, special=False)
        if special:
            px = sx + len(main) * (ball_r * 2 + gap) - gap // 2 + plus_w // 2 - ball_r
            _draw_centered(d, (px - 24, by - 30, px + 24, by + 30), "+", _font(48, bold=True), GOLD_DARK)
            _draw_ball(d, px + plus_w // 2 + gap // 2 + ball_r, by, ball_r, special[0], special=True)
            _draw_centered(d, (px + plus_w // 2 + gap // 2, by + ball_r + 12, px + plus_w // 2 + gap // 2 + ball_r * 2, by + ball_r + 44),
                           "ĐẶC BIỆT", _font(20, bold=True), GOLD_DARK)

        _draw_footer(d, x0, H - pad - footer_h, x1, footer_h, site_name, site_url)
        d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, outline=RED_MAIN, width=3)
        buf = BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    # Các trò digits (Max 3D, Max 3D Pro, Điện toán 1*2*3, Thần Tài 4): dùng bảng giải
    mapped_order = []
    for code, name, _cnt, _dg in game.prizes:
        if prizes.get(code):
            mapped_order.append((code, name, _chunk_rows(list(prizes[code]), game.region, code)))
    row_h_list = [104 if c == "db" else 68 * len(ch) + 14 for c, _, ch in mapped_order]
    H = pad + header_h + sum(row_h_list) + footer_h + pad
    img = Image.new("RGB", (W, H), BG_OUTER)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((x0 + 4, pad + 6, x1 + 4, H - pad + 6), radius=24, fill=(214, 220, 230))
    d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, fill=CARD_BG)
    day = draw_info["draw_date"]
    seq = draw_info.get("draw_seq")
    seq_txt = f"Kỳ #{seq:0{game.seq_width}d}  •  " if seq else ""
    _draw_header(d, W, x0, pad, x1, header_h, "KẾT QUẢ XỔ SỐ ĐIỆN TOÁN", game.name.upper(),
                 f"{seq_txt}{weekday(day)}, ngày {dmy(day)}")
    cy = pad + header_h
    nx0 = x0 + 230
    for idx, ((code, name, chunks), rh) in enumerate(zip(mapped_order, row_h_list)):
        is_db = code == "db"
        d.rectangle((x0, cy, x1, cy + rh), fill=GOLD_BG if is_db else (CARD_BG if idx % 2 == 0 else ROW_ALT))
        d.line((x0, cy + rh, x1, cy + rh), fill=GOLD_ACCENT if is_db else LINE, width=2 if is_db else 1)
        d.line((nx0, cy, nx0, cy + rh), fill=GOLD_ACCENT if is_db else LINE, width=2 if is_db else 1)
        _draw_centered(d, (x0 + 10, cy, nx0 - 10, cy + rh), name, _font(25, bold=is_db), RED_MAIN if is_db else MUTED)
        sub_h = rh / max(1, len(chunks))
        for r_i, r_nums in enumerate(chunks):
            ry0, ry1 = int(cy + r_i * sub_h), int(cy + (r_i + 1) * sub_h)
            cw = (x1 - nx0) / max(1, len(r_nums))
            for c_i, num in enumerate(r_nums):
                _draw_centered(d, (int(nx0 + c_i * cw), ry0, int(nx0 + (c_i + 1) * cw), ry1),
                               num, _font(52 if is_db else 38, bold=True, mono=True), RED_MAIN if is_db else INK)
        cy += rh

    _draw_footer(d, x0, H - pad - footer_h, x1, footer_h, site_name, site_url)
    d.rounded_rectangle((x0, pad, x1, H - pad), radius=24, outline=RED_MAIN, width=3)
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_ticket_png(
    region: str,
    draw: dict,
    prizes: dict[str, list[str]],
    *,
    site_name: str = "XS247",
    site_url: str = "",
    include_loto: bool = True,
) -> bytes:
    """Tạo ảnh PNG bảng kết quả cho một kỳ quay bất kỳ."""
    game_code = draw.get("game") or ""
    if game_code in GAMES:
        return _render_game(GAMES[game_code], draw, prizes, site_name=site_name, site_url=site_url)
    return _render_traditional(region, draw, prizes, site_name=site_name, site_url=site_url, include_loto=include_loto)
