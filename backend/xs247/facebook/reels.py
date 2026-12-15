"""Reels: dựng video dọc 9:16 (1080x1920) từ ảnh vé dò để đăng Facebook Reels.

Khung hình vẽ bằng Pillow (tiêu đề, giải đặc biệt, ảnh vé dò, tên miền), video dựng bằng ffmpeg
với hiệu ứng phóng to chậm; có nhạc nền nếu cấu hình tệp nhạc có bản quyền, không thì để im lặng.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from ..domain.games import GAMES
from ..site.data import REGION_SLUG, dmy, weekday
from .format import _station_name, draw_url
from .image import GOLD_ACCENT, INK, RED_DARK, RED_MAIN, WHITE, _domain_label, _draw_centered, _font, _text_box, render_ticket_png

W, H = 1080, 1920
FPS = 30
MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", "/app/media"))


class ReelBuildError(RuntimeError):
    pass


def _headline(region: str, draw: dict, prizes: dict[str, list[str]]) -> tuple[str, str]:
    """(tiêu đề ngắn, dòng kết quả nổi bật) cho đầu video và đầu caption."""
    game = draw.get("game") or ""
    if game in GAMES:
        g = GAMES[game]
        title = f"KẾT QUẢ {g.name.replace('Vietlott ', '').upper()}"
        if g.kind == "pick":
            main = " ".join(prizes.get("main", []))
            sp = prizes.get("special") or []
            return title, (f"{main} | {sp[0]}" if sp else main)
        first = (prizes.get("db") or prizes.get("main") or [""])
        return title, " - ".join(first[:2])
    if region == "mb":
        title = "KẾT QUẢ XSMB"
    else:
        title = f"XỔ SỐ {_station_name(region, draw).upper()}"
    db = (prizes.get("db") or [""])[0]
    return title, (f"ĐẶC BIỆT {db}" if db else "")


def format_reel_caption(site_url: str, region: str, draw: dict, prizes: dict[str, list[str]], *,
                        site_name: str = "XS247", footer_note: str = "") -> str:
    """Mô tả ngắn cho Reels: tiêu đề, kết quả nổi bật, đường dẫn, hashtag. Không dùng từ ngữ lô đề, soi cầu."""
    title, highlight = _headline(region, draw, prizes)
    day = draw["draw_date"]
    lines = [f"🎯 {title} {weekday(day)} ngày {dmy(day)}"]
    if highlight:
        lines.append(f"🏆 {highlight}")
    url = draw_url(site_url, region, draw)
    if url.startswith(("http://", "https://")) and "localhost" not in url:
        base = site_url.rstrip("/")
        lines.append(f"🔎 Dò vé đầy đủ tại {site_name}: {url}")
        lines.append(f"📷 Chụp ảnh vé dò tự động: {base}/do-ve-anh.html")
    if (footer_note or "").strip():
        lines.append(footer_note.strip())
    game = draw.get("game") or ""
    tag = GAMES[game].code.capitalize() if game in GAMES else REGION_SLUG.get(region, "xs").upper()
    lines.append(f"#KetQuaXoSo #XoSo #{tag} #reels")
    return "\n".join(lines)


def render_reel_frame(region: str, draw: dict, prizes: dict[str, list[str]], *, site_name: str = "XS247",
                      site_url: str = "", include_loto: bool = False) -> bytes:
    """Khung hình dọc 1080x1920 (PNG): tiêu đề, kết quả nổi bật, ảnh vé dò ở giữa, tên miền ở chân."""
    img = Image.new("RGB", (W, H), RED_DARK)
    d = ImageDraw.Draw(img)
    # Nền chuyển màu đỏ đậm -> đỏ thương hiệu
    for y in range(H):
        t = y / H
        c = tuple(int(RED_DARK[i] + (RED_MAIN[i] - RED_DARK[i]) * t) for i in range(3))
        d.line([(0, y), (W, y)], fill=c)

    title, highlight = _headline(region, draw, prizes)
    day = draw["draw_date"]
    f_title = _font(76, bold=True)
    while _text_box(d, title, f_title)[0] > W - 80 and f_title.size > 40:
        f_title = _font(f_title.size - 4, bold=True)
    # Facebook phủ tên Page, mô tả và nút bấm lên ~14% trên và ~35% dưới của Reels:
    # tiêu đề, Giải Đặc Biệt và tên miền đặt trong vùng an toàn (y 270-650), ảnh vé dò ở dưới.
    _draw_centered(d, (0, 270, W, 370), title, f_title, WHITE)
    _draw_centered(d, (0, 372, W, 428), f"{weekday(day)}, ngày {dmy(day)}", _font(42), (255, 236, 200))
    if highlight:
        f_hi = _font(64, bold=True)
        while _text_box(d, highlight, f_hi)[0] > W - 160 and f_hi.size > 34:
            f_hi = _font(f_hi.size - 4, bold=True)
        tw, _ = _text_box(d, highlight, f_hi)
        bw = min(W - 80, tw + 90)
        d.rounded_rectangle(((W - bw) // 2, 450, (W + bw) // 2, 560), radius=55, fill=GOLD_ACCENT)
        _draw_centered(d, (0, 450, W, 560), highlight, f_hi, INK)
    label = _domain_label(site_url, site_name)
    _draw_centered(d, (0, 575, W, 635), f"Dò vé đầy đủ tại {label}", _font(44, bold=True), WHITE)

    # Ảnh vé dò thu vào phần còn lại (rộng tối đa 1000, cao tối đa 1230)
    ticket = Image.open(BytesIO(render_ticket_png(region, draw, prizes, site_name=site_name, site_url=site_url,
                                                  include_loto=include_loto))).convert("RGB")
    box_w, box_h, top = 1000, 1230, 665
    scale = min(box_w / ticket.width, box_h / ticket.height)
    ticket = ticket.resize((int(ticket.width * scale), int(ticket.height * scale)), Image.LANCZOS)
    img.paste(ticket, ((W - ticket.width) // 2, top))
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def resolve_music(music_path: str) -> Path | None:
    """Tệp nhạc nền: đường dẫn tuyệt đối, hoặc tên tệp trong thư mục media (/app/media trong Docker)."""
    name = (music_path or "").strip()
    if not name:
        return None
    p = Path(name)
    if not p.is_absolute():
        p = MEDIA_DIR / name
    return p if p.is_file() else None


def ffmpeg_available(ffmpeg: str = "ffmpeg") -> bool:
    return bool(shutil.which(ffmpeg) or Path(ffmpeg).is_file())


def ffmpeg_args(frame: Path, out: Path, *, seconds: int, music: Path | None) -> list[str]:
    """Tham số ffmpeg: ảnh tĩnh phóng to chậm 1.00 -> ~1.06, H.264 + AAC, 30 khung hình/giây, đúng 9:16."""
    frames = seconds * FPS
    zoom = (f"scale={W * 2}:{H * 2},"
            f"zoompan=z='min(zoom+0.0004,1.06)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":s={W}x{H}:fps={FPS},format=yuv420p")
    args = ["-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-i", str(frame)]
    if music:
        args += ["-stream_loop", "-1", "-i", str(music)]
    else:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    args += ["-vf", zoom, "-map", "0:v", "-map", "1:a", "-t", str(seconds),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-r", str(FPS),
             "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
             "-af", f"afade=t=out:st={max(seconds - 2, 0)}:d=2",
             "-shortest", "-movflags", "+faststart", str(out)]
    return args


async def build_reel_mp4(frame_png: bytes, *, seconds: int = 12, music_path: str = "",
                         ffmpeg: str = "ffmpeg", timeout: float = 180) -> bytes:
    """Dựng MP4 từ khung hình bằng ffmpeg (chạy tiến trình con, không chặn vòng lặp sự kiện)."""
    seconds = max(5, min(int(seconds or 12), 60))
    if not ffmpeg_available(ffmpeg):
        raise ReelBuildError("Máy chủ chưa cài ffmpeg nên chưa dựng được video Reels")
    music = resolve_music(music_path)
    with tempfile.TemporaryDirectory(prefix="xs247-reel-") as tmp:
        frame = Path(tmp) / "frame.png"
        out = Path(tmp) / "reel.mp4"
        frame.write_bytes(frame_png)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, *ffmpeg_args(frame, out, seconds=seconds, music=music),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as e:
            proc.kill()
            await proc.wait()
            raise ReelBuildError("Dựng video quá lâu, đã dừng ffmpeg") from e
        if proc.returncode != 0 or not out.is_file():
            raise ReelBuildError(f"ffmpeg lỗi: {(err or b'').decode('utf-8', 'replace')[-300:]}")
        return out.read_bytes()


__all__ = ["ReelBuildError", "build_reel_mp4", "ffmpeg_available", "format_reel_caption", "render_reel_frame"]
