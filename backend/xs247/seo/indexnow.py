"""IndexNow: ngay khi một kỳ được công bố, báo cho Bing, Yandex, Seznam, Naver... đường dẫn trang kết quả mới.

Công cụ tìm kiếm chỉ nhận khi tệp khóa https://<tên miền>/<khóa>.txt trả về đúng khóa
(do site/routes.py phục vụ). Google không dùng IndexNow: Google tự đọc sitemap.xml.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from urllib.parse import urlsplit

from ..config import Settings
from ..domain.games import GAMES
from ..facebook.format import SKIP_GAMES, draw_url
from ..site.data import REGION_SLUG, WEEKDAY_SLUG_OF

log = logging.getLogger("xs247.indexnow")
KEY_RE = re.compile(r"^[A-Za-z0-9-]{8,128}$")
TOPICS = ("draw.published", "draw.corrected")


class IndexNowError(RuntimeError):
    pass


def key_valid(key: str) -> bool:
    return bool(KEY_RE.match((key or "").strip()))


def public_host(site_url: str) -> str | None:
    """Tên miền công khai của trang; None nếu là localhost/IP nội bộ (không báo IndexNow được)."""
    parts = urlsplit((site_url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or "." not in host:
        return None
    if host in ("localhost", "127.0.0.1") or host.endswith((".localhost", ".local", ".test")):
        return None
    return host


def enabled(settings: Settings) -> bool:
    return key_valid(settings.indexnow_key) and public_host(settings.site_url) is not None


def key_location(settings: Settings) -> str:
    return f"{settings.site_url.rstrip('/')}/{settings.indexnow_key.strip()}.txt"


def urls_for_draw(site_url: str, draw: dict) -> list[str]:
    """Trang của kỳ quay, trang kết quả mới nhất của miền/trò chơi, trang theo thứ (/xsmb-thu-5...) của miền,
    trang đài (nếu có) và trang chủ."""
    site = site_url.rstrip("/")
    region = draw["region_code"]
    game = draw.get("game") or ""
    urls = [draw_url(site, region, draw)]
    if game in GAMES:
        urls.append(f"{site}/{GAMES[game].slug}")
    elif region in REGION_SLUG:
        urls.append(f"{site}/{REGION_SLUG[region]}")
        day = draw.get("draw_date")
        if isinstance(day, date):  # trang theo thứ liệt kê kỳ mới nhất của thứ đó nên cũng vừa đổi
            urls.append(f"{site}/{REGION_SLUG[region]}-{WEEKDAY_SLUG_OF[day.weekday()]}")
        prov = draw.get("province_code") or ""
        if region in ("mn", "mt") and prov:
            urls.append(f"{site}/xs-{prov}")
    urls.append(f"{site}/")
    return list(dict.fromkeys(urls))


async def submit(http, settings: Settings, urls: list[str]) -> int:
    """Gửi danh sách đường dẫn (cùng tên miền) lên IndexNow. Trả về mã HTTP (200/202 là đã nhận)."""
    host = public_host(settings.site_url)
    key = settings.indexnow_key.strip()
    if not host or not key_valid(key):
        raise IndexNowError("Chưa bật IndexNow: cần INDEXNOW_KEY hợp lệ và SITE_URL là tên miền thật")
    own = [u for u in dict.fromkeys(urls) if (urlsplit(u).hostname or "").lower() == host]
    if not own:
        return 0
    body = {"host": host, "key": key, "keyLocation": key_location(settings), "urlList": own[:10000]}
    try:
        resp = await http.post(settings.indexnow_endpoint, json=body, timeout=15,
                               headers={"Content-Type": "application/json; charset=utf-8"})
    except Exception as e:  # noqa: BLE001
        raise IndexNowError(f"Không gửi được IndexNow: {e}") from e
    if resp.status_code not in (200, 202):
        raise IndexNowError(f"IndexNow trả về HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.status_code


async def on_events(pool, http, settings: Settings, rows: list[dict]) -> int:
    """Gom các kỳ vừa công bố/đính chính trong lô sự kiện và báo IndexNow một lần. Trả về số đường dẫn đã gửi."""
    if not enabled(settings):
        return 0
    ids = []
    for r in rows:
        if (r.get("topic") or r.get("type")) in TOPICS:
            did = (r.get("payload") or {}).get("draw_id")
            if did and did not in ids:
                ids.append(did)
    if not ids:
        return 0
    async with pool.connection() as conn:
        draws = await (await conn.execute(
            """SELECT d.id, d.region_code, d.province_code, d.draw_date, p.game
                 FROM lottery_draws d JOIN provinces p ON p.code = d.province_code
                WHERE d.id = ANY(%s)""",
            (ids,),
        )).fetchall()
    urls: list[str] = []
    for d in draws:
        if (d.get("game") or "") in SKIP_GAMES:  # Keno/Bingo18 vài phút một kỳ: không báo liên tục
            continue
        urls.extend(urls_for_draw(settings.site_url, d))
    urls = list(dict.fromkeys(urls))
    if not urls:
        return 0
    try:
        await submit(http, settings, urls)
    except IndexNowError as e:
        log.warning("%s", e)
        return 0
    log.info("IndexNow: đã báo %d đường dẫn", len(urls))
    return len(urls)
