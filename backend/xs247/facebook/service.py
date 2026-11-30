"""Dịch vụ đăng kết quả lên Facebook Page qua Graph API, lưu lịch sử chống trùng và quét bù."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..config import VN_TZ, Settings
from .format import SKIP_GAMES, draw_url, format_caption
from .image import render_ticket_png

log = logging.getLogger("xs247.facebook")
GRAPH_BASE = "https://graph.facebook.com"
DEFAULT_REGIONS = ("mb", "mn", "mt", "vl", "mega")


class FacebookApiError(RuntimeError):
    """Lỗi trả về từ Facebook Graph API (đã lọc bỏ thông tin nhạy cảm)."""


@dataclass(frozen=True)
class EffectiveConfig:
    enabled: bool
    page_id: str
    page_name: str
    page_access_token: str
    regions: tuple[str, ...]
    with_image: bool
    include_loto: bool
    footer_note: str
    api_version: str = "v21.0"
    max_age_days: int = 1

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.page_id.strip() and self.page_access_token.strip())

    @property
    def has_credentials(self) -> bool:
        return bool(self.page_id.strip() and self.page_access_token.strip())


def _parse_regions(val: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not val:
        return DEFAULT_REGIONS
    if isinstance(val, str):
        items = [x.strip().lower() for x in val.split(",") if x.strip()]
    else:
        items = [str(x).strip().lower() for x in val if str(x).strip()]
    return tuple(dict.fromkeys(items)) or DEFAULT_REGIONS


def mask_token(token: str) -> str:
    t = (token or "").strip()
    if not t:
        return ""
    if len(t) <= 10:
        return "••••••••"
    return f"{t[:5]}••••••{t[-4:]}"


def _scrub(text: str, token: str) -> str:
    if token and token in text:
        text = text.replace(token, "***")
    return text[:400]


async def load_config(conn, settings: Settings) -> EffectiveConfig:
    """Kết hợp cấu hình trong bảng facebook_config (ưu tiên nếu đã nhập trên trang Quản trị) với biến môi trường .env."""
    row = await (await conn.execute("SELECT * FROM facebook_config WHERE id = 1")).fetchone()
    env_regions = _parse_regions(settings.facebook_regions)
    if not row:
        return EffectiveConfig(
            enabled=settings.facebook_enabled,
            page_id=settings.facebook_page_id.strip(),
            page_name="",
            page_access_token=settings.facebook_page_access_token.strip(),
            regions=env_regions,
            with_image=settings.facebook_with_image,
            include_loto=settings.facebook_include_loto,
            footer_note=settings.facebook_footer.strip(),
            api_version=settings.facebook_api_version,
            max_age_days=settings.facebook_max_age_days,
        )
    db_has_creds = bool((row.get("page_id") or "").strip() and (row.get("page_access_token") or "").strip())
    page_id = (row["page_id"].strip() if row.get("page_id") and row["page_id"].strip() else settings.facebook_page_id.strip())
    token = (row["page_access_token"].strip() if row.get("page_access_token") and row["page_access_token"].strip()
             else settings.facebook_page_access_token.strip())
    enabled = bool(row["enabled"]) if db_has_creds else bool(row["enabled"] or settings.facebook_enabled)
    regions = _parse_regions(row.get("regions")) if row.get("regions") else env_regions
    footer = (row.get("footer_note") or "").strip() or settings.facebook_footer.strip()
    return EffectiveConfig(
        enabled=enabled,
        page_id=page_id,
        page_name=(row.get("page_name") or "").strip(),
        page_access_token=token,
        regions=regions,
        with_image=bool(row.get("with_image", settings.facebook_with_image)),
        include_loto=bool(row.get("include_loto", settings.facebook_include_loto)),
        footer_note=footer,
        api_version=settings.facebook_api_version,
        max_age_days=settings.facebook_max_age_days,
    )


def _extract_graph_error(resp, token: str) -> str:
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            code = err.get("code")
            msg = err.get("message") or "Lỗi không xác định từ Facebook"
            return _scrub(f"Facebook API ({code}): {msg}" if code else f"Facebook API: {msg}", token)
    except Exception:  # noqa: BLE001
        pass
    return _scrub(f"HTTP {resp.status_code}: {resp.text[:250]}", token)


async def verify_page_token(http, page_id: str, token: str, api_version: str = "v21.0") -> dict:
    """Kiểm tra Page ID và Page Access Token có hợp lệ và có quyền truy cập Page không."""
    pid = (page_id or "").strip()
    tok = (token or "").strip()
    if not pid or not tok:
        raise FacebookApiError("Cần nhập đầy đủ Page ID và Page Access Token")
    url = f"{GRAPH_BASE}/{api_version}/{pid}"
    try:
        resp = await http.get(
            url,
            params={"fields": "id,name,link,fan_count"},
            headers={"Authorization": f"Bearer {tok}"},
            timeout=15,
        )
    except Exception as e:  # noqa: BLE001
        raise FacebookApiError(_scrub(f"Không kết nối được Facebook Graph API: {e}", tok)) from e
    if resp.status_code >= 400:
        raise FacebookApiError(_extract_graph_error(resp, tok))
    data = resp.json()
    return {
        "id": str(data.get("id") or pid),
        "name": str(data.get("name") or ""),
        "link": data.get("link"),
        "fan_count": data.get("fan_count"),
    }


async def load_draw_with_prizes(conn, draw_id: str) -> tuple[dict | None, dict[str, list[str]]]:
    d = await (await conn.execute(
        """SELECT d.*, p.name AS pname, p.game
             FROM lottery_draws d JOIN provinces p ON p.code = d.province_code
            WHERE d.id = %s""",
        (draw_id,),
    )).fetchone()
    if not d or not d.get("current_version"):
        return None, {}
    rows = await (await conn.execute(
        """SELECT prize_code, number FROM lottery_results
            WHERE draw_id = %s AND version = %s ORDER BY prize_code, position""",
        (draw_id, d["current_version"]),
    )).fetchall()
    prizes: dict[str, list[str]] = {}
    for r in rows:
        prizes.setdefault(r["prize_code"], []).append(r["number"])
    return dict(d), prizes


async def publish_to_facebook(
    http,
    cfg: EffectiveConfig,
    settings: Settings,
    draw: dict,
    prizes: dict[str, list[str]],
) -> tuple[str, str]:
    """Đăng 1 kỳ quay lên Facebook Page. Trả về (fb_post_id, caption)."""
    region = draw["region_code"]
    caption = format_caption(
        settings.site_url,
        region,
        draw,
        prizes,
        include_loto=cfg.include_loto,
        footer_note=cfg.footer_note,
        site_name=settings.site_name,
    )
    if not caption:
        raise FacebookApiError("Trò chơi này không hỗ trợ đăng bài riêng lẻ")

    tok = cfg.page_access_token.strip()
    pid = cfg.page_id.strip()
    headers = {"Authorization": f"Bearer {tok}"}

    try:
        if cfg.with_image:
            png = render_ticket_png(
                region,
                draw,
                prizes,
                site_name=settings.site_name,
                site_url=settings.site_url,
                include_loto=cfg.include_loto,
            )
            resp = await http.post(
                f"{GRAPH_BASE}/{cfg.api_version}/{pid}/photos",
                headers=headers,
                data={"caption": caption, "published": "true"},
                files={"source": (f"ket-qua-{draw['id']}.png", png, "image/png")},
                timeout=30,
            )
        else:
            url = draw_url(settings.site_url, region, draw)
            form = {"message": caption}
            if url.startswith(("http://", "https://")) and "localhost" not in url:
                form["link"] = url
            resp = await http.post(
                f"{GRAPH_BASE}/{cfg.api_version}/{pid}/feed",
                headers=headers,
                data=form,
                timeout=20,
            )
    except Exception as e:  # noqa: BLE001
        raise FacebookApiError(_scrub(f"Lỗi mạng khi gọi Facebook API: {e}", tok)) from e

    if resp.status_code >= 400:
        raise FacebookApiError(_extract_graph_error(resp, tok))

    body = resp.json() if resp.content else {}
    fb_post_id = str(body.get("post_id") or body.get("id") or "")
    return fb_post_id, caption


async def post_draw(
    pool,
    http,
    settings: Settings,
    draw_id: str,
    *,
    force: bool = False,
    today: date | None = None,
) -> dict:
    """Đăng một kỳ quay đã công bố lên Facebook Page (an toàn chống đăng trùng).

    - force=False: chỉ đăng khi tính năng đang bật, đúng miền cho phép, kỳ mới trong phạm vi max_age_days và chưa đăng.
    - force=True: dùng cho nút 'Đăng ngay / Đăng lại' của quản trị hoặc CLI (chỉ cần đã có Page ID + Token).
    """
    now_day = today or datetime.now(VN_TZ).date()
    async with pool.connection() as conn:
        cfg = await load_config(conn, settings)
        if not cfg.has_credentials:
            return {"draw_id": draw_id, "status": "skipped", "reason": "not_configured"}
        if not force and not cfg.enabled:
            return {"draw_id": draw_id, "status": "skipped", "reason": "disabled"}

        draw, prizes = await load_draw_with_prizes(conn, draw_id)
        if not draw or not prizes:
            return {"draw_id": draw_id, "status": "skipped", "reason": "unpublished"}

        if (draw.get("game") or "") in SKIP_GAMES:
            return {"draw_id": draw_id, "status": "skipped", "reason": "skip_game"}

        region = draw["region_code"]
        if not force and region not in cfg.regions:
            return {"draw_id": draw_id, "status": "skipped", "reason": "region_filtered"}

        if not force and (now_day - draw["draw_date"]).days > cfg.max_age_days:
            return {"draw_id": draw_id, "status": "skipped", "reason": "too_old"}

        # Giữ chỗ nguyên tử chống đăng trùng: sự kiện công bố và lượt quét bù chạy song song trong worker,
        # nên chỉ một lượt được chuyển kỳ sang 'pending'. Không ép đăng thì chỉ giữ chỗ khi chưa có
        # bản ghi hoặc lần trước bị lỗi; đang 'pending' (lượt khác đang đăng) hoặc đã 'posted' thì bỏ qua.
        claimed = await (await conn.execute(
            """INSERT INTO facebook_posts (draw_id, region_code, province_code, draw_date, version, status, attempts, updated_at)
               VALUES (%s, %s, %s, %s, %s, 'pending', 1, now())
               ON CONFLICT (draw_id) DO UPDATE
                 SET status = 'pending', version = EXCLUDED.version, attempts = facebook_posts.attempts + 1, updated_at = now()
               WHERE %s OR facebook_posts.status = 'failed'
               RETURNING attempts""",
            (draw_id, region, draw["province_code"], draw["draw_date"], draw["current_version"], force),
        )).fetchone()
        if not claimed:
            existing = await (await conn.execute(
                "SELECT status, fb_post_id, attempts FROM facebook_posts WHERE draw_id = %s",
                (draw_id,),
            )).fetchone()
            if existing and existing["status"] == "posted":
                return {"draw_id": draw_id, "status": "already_posted", "fb_post_id": existing["fb_post_id"]}
            return {"draw_id": draw_id, "status": "skipped", "reason": "in_progress"}

    try:
        fb_post_id, caption = await publish_to_facebook(http, cfg, settings, draw, prizes)
    except Exception as e:  # noqa: BLE001
        err_msg = _scrub(str(e), cfg.page_access_token)
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE facebook_posts SET status = 'failed', last_error = %s, updated_at = now() WHERE draw_id = %s",
                (err_msg, draw_id),
            )
        log.warning("Không đăng được kỳ %s lên Facebook Page: %s", draw_id, err_msg)
        return {"draw_id": draw_id, "status": "failed", "error": err_msg}

    async with pool.connection() as conn:
        await conn.execute(
            """UPDATE facebook_posts
                  SET status = 'posted', fb_post_id = %s, caption = %s, last_error = NULL,
                      posted_at = now(), updated_at = now()
                WHERE draw_id = %s""",
            (fb_post_id, caption, draw_id),
        )
    log.info("Đã đăng kết quả %s lên Facebook Page (%s)", draw_id, fb_post_id or "ok")
    return {"draw_id": draw_id, "status": "posted", "fb_post_id": fb_post_id}


async def on_events(pool, http, settings: Settings, rows: list[dict]) -> int:
    """Móc trực tiếp vào relay sự kiện của Worker: kỳ nào vừa công bố xong là đăng ngay đài đó lên Facebook."""
    ids = []
    for r in rows:
        topic = r.get("topic") or r.get("type")
        payload = r.get("payload") or {}
        if topic == "draw.published" and payload.get("version", 1) == 1:
            did = payload.get("draw_id")
            if did and did not in ids:
                ids.append(did)
    if not ids:
        return 0

    posted = 0
    for draw_id in ids:
        res = await post_draw(pool, http, settings, draw_id, force=False)
        if res.get("status") == "posted":
            posted += 1
    return posted


async def sweep(pool, http, settings: Settings, today: date | None = None, max_attempts: int = 3) -> int:
    """Quét bù định kỳ: đăng các kỳ mới công bố trong ngày (hoặc hôm qua) chưa được đăng hoặc bị lỗi mạng tạm thời."""
    now_day = today or datetime.now(VN_TZ).date()
    async with pool.connection() as conn:
        cfg = await load_config(conn, settings)
        if not cfg.ready:
            return 0
        since = now_day - timedelta(days=cfg.max_age_days)
        rows = await (await conn.execute(
            """SELECT d.id
                 FROM lottery_draws d
                 JOIN provinces p ON p.code = d.province_code
                 LEFT JOIN facebook_posts fp ON fp.draw_id = d.id
                WHERE d.current_version IS NOT NULL
                  AND d.draw_date >= %s
                  AND d.region_code = ANY(%s)
                  AND p.game <> ALL(%s)
                  AND (fp.draw_id IS NULL OR (fp.status = 'failed' AND fp.attempts < %s))
                ORDER BY d.draw_date ASC, d.published_at ASC NULLS LAST, d.id ASC
                LIMIT 25""",
            (since, list(cfg.regions), list(SKIP_GAMES), max_attempts),
        )).fetchall()

    posted = 0
    for r in rows:
        res = await post_draw(pool, http, settings, r["id"], force=False, today=now_day)
        if res.get("status") == "posted":
            posted += 1
    return posted
