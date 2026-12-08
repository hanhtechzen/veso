"""Sửa lỗi SEO kỹ thuật: trang theo thứ, /xsmb khác trang ngày, robots, JSON-LD trang chủ, trang tĩnh không lộ cấu hình."""
from __future__ import annotations

import json
import re
from datetime import date

import httpx
from fastapi import FastAPI

from xs247.config import Settings
from xs247.site import data as D
from xs247.site import routes
from tests.test_seo import MB_DAYS, ROOT, SITE, Cur, Pool, SeoDB


class WeekDB(SeoDB):
    """SeoDB thêm truy vấn theo nhiều ngày / cả miền (trang theo thứ, các ngày trước trên /xsmb)."""

    def _mb(self, day: date) -> dict:
        return {**self.draws["mb-mb-2026-10-29"], "id": f"mb-mb-{day.isoformat()}", "draw_date": day}

    async def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        p = params or ()
        if "from lottery_draws d join provinces p" in s and "d.draw_date = any(%s)" in s:
            return Cur([self._mb(d) for d in sorted(p[1], reverse=True)] if p[0] == "mb" else [])
        if "from lottery_draws d join provinces p" in s and "d.region_code = %s and d.draw_date = %s" in s:
            return Cur([self._mb(p[1])] if p[0] == "mb" and p[1] in MB_DAYS else [])
        if "from lottery_draws d join provinces p" in s and s.endswith("limit 8") and p == ("mb",):
            return Cur([self._mb(d) for d in MB_DAYS])
        if "from lottery_results r" in s and "r.draw_id = any(%s)" in s:
            pr = self.prizes["mb-mb-2026-10-29"]
            return Cur([{"draw_id": i, "prize_code": k, "position": j, "number": n}
                        for i in p[0] for k, nums in pr.items() for j, n in enumerate(nums)])
        if "max(draw_date)" in s and "draw_date < %s" in s:
            return Cur(row={"d": next((d for d in MB_DAYS if d < p[1]), None)})
        if "count(*) as n, max(published_at)" in s:
            return Cur(row={"n": 0, "p": None})
        if "min(draw_date)" in s:
            return Cur(row={"d": None})
        if "max(draw_date)" in s and "region_code = %s" in s:
            return Cur(row={"d": MB_DAYS[0] if p[0] == "mb" else None})
        return await super().execute(sql, params)


def _app(db=None, **settings) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.pool = Pool(db or WeekDB())
    app.state.settings = Settings(_env_file=None, site_url=SITE, **settings)
    return app


async def _get(app, url):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(url)


def _desc(html: str) -> str:
    return re.search(r'<meta name="description" content="([^"]*)"', html).group(1)


# ===================== Trang theo thứ =====================
async def test_weekday_page_lists_recent_draws_of_that_weekday():
    r = await _get(_app(), "/xsmb-thu-5")  # 29/10/2026 là thứ Năm
    assert r.status_code == 200, r.text[:300]
    h = r.text
    assert "XSMB Thứ Năm" in h and 'href="/xsmb-29-10-2026"' in h
    assert "/xsmb-28-10-2026" not in h.split("<main")[1].split("Xem thêm")[0], "chỉ các ngày thứ Năm"
    assert 'class="kq ' in h, "có bảng kết quả đầy đủ"
    assert f'<link rel="canonical" href="{SITE}/xsmb-thu-5"' in h


async def test_weekday_page_without_data_is_404():
    assert (await _get(_app(), "/xsmb-thu-2")).status_code == 404
    assert (await _get(_app(), "/xsmb-thu-9")).status_code == 404


async def test_pages_sitemap_lists_weekday_pages_that_have_data():
    xml = (await _get(_app(), "/sitemap-trang.xml")).text
    assert f"<loc>{SITE}/xsmb-thu-5</loc><lastmod>2026-10-29</lastmod>" in xml
    assert f"<loc>{SITE}/xsmb-thu-4</loc><lastmod>2026-10-28</lastmod>" in xml
    assert "/xsmb-thu-2<" not in xml


def test_weekday_slugs_cover_the_whole_week():
    assert sorted(D.WEEKDAY_SLUGS.values()) == list(range(7))
    assert D.WEEKDAY_SLUGS["chu-nhat"] == 6 and D.WEEKDAY_SLUGS["thu-2"] == 0


# ===================== /xsmb khác /xsmb-dd-mm-yyyy =====================
async def test_latest_page_differs_from_day_page():
    app = _app()
    latest, day = await _get(app, "/xsmb"), await _get(app, "/xsmb-29-10-2026")
    assert latest.status_code == day.status_code == 200
    assert _desc(latest.text) != _desc(day.text)
    assert "các ngày trước" in latest.text and 'href="/xsmb-28-10-2026"' in latest.text
    assert "các ngày trước" not in day.text
    assert 'href="/xsmb-thu-5"' in day.text, "trang ngày trỏ tới trang theo thứ"


# ===================== robots.txt =====================
async def test_robots_lets_google_fetch_public_api_but_blocks_private_parts():
    txt = (await _get(_app(), "/robots.txt")).text
    lines = txt.splitlines()
    assert "Disallow: /v1/" not in lines, "không chặn cả /v1/: Google cần dữ liệu để dựng trang tĩnh"
    for path in ("/v1/admin/", "/v1/auth/", "/v1/user/", "/admin.html", "/chon-ngay"):
        assert f"Disallow: {path}" in lines
    assert f"Sitemap: {SITE}/sitemap.xml" in lines


def test_caddy_marks_api_responses_noindex():
    caddy = (ROOT / "Caddyfile").read_text(encoding="utf-8")
    assert re.search(r'header /v1/\* X-Robots-Tag "noindex"', caddy)


def test_caddy_redirects_www_to_bare_domain():
    caddy = (ROOT / "Caddyfile").read_text(encoding="utf-8")
    m = re.search(r"@www header_regexp (\w+) Host \^www\\\.\(\.\+\)\$\n\s*redir @www https://\{re\.(\w+)\.1\}\{uri\} permanent", caddy)
    assert m, "www.<tên miền> phải chuyển 301 về tên miền chính"
    assert m.group(1) == m.group(2), "tên nhóm regex phải khớp placeholder"


# ===================== JSON-LD trang chủ =====================
def _graph(html: str) -> list[dict]:
    raw = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1)
    return json.loads(raw)["@graph"]


async def test_home_jsonld_has_search_action_and_same_as():
    h = (await _get(_app(social_urls="https://www.youtube.com/@xs247, http://khong-https.vn", facebook_page_id="123"), "/")).text
    g = {x["@type"]: x for x in _graph(h)}
    act = g["WebSite"]["potentialAction"]
    assert act["@type"] == "SearchAction" and act["target"]["urlTemplate"] == f"{SITE}/tim-kiem?q={{search_term_string}}"
    assert g["Organization"]["sameAs"] == ["https://www.youtube.com/@xs247", "https://www.facebook.com/123"]


async def test_home_jsonld_omits_empty_contact_fields():
    h = (await _get(_app(contact_email="", contact_phone=""), "/")).text
    org = {x["@type"]: x for x in _graph(h)}["Organization"]
    assert "email" not in org["contactPoint"] and "telephone" not in org["contactPoint"] and "sameAs" not in org


async def test_home_links_every_vietlott_game_and_weekday_pages():
    h = (await _get(_app(), "/")).text
    for path in ("/vietlott-keno", "/vietlott-bingo18", "/vietlott-lotto-535", "/vietlott-max-3d", "/vietlott-max-3d-pro",
                 "/xsmb-thu-2", "/xsmb-chu-nhat"):
        assert f'href="{path}"' in h, path
    # Trên điện thoại bảng kết quả đứng trước khối dò vé
    assert 'class="home-flow"' in h
    css = (ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    assert ".home-flow>.grid2{order:1}" in css


# ===================== Trang tĩnh =====================
def test_stats_page_does_not_leak_ai_config_or_call_admin_me():
    h = (ROOT / "web" / "thong-ke-phan-tich.html").read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY" not in h
    assert "/v1/auth/me" not in h and "/v1/auth/whoami" in h
    assert re.search(r'id="aiCard" hidden', h)
    assert "/v1/auth/me" not in (ROOT / "web" / "cong-cu" / "index.html").read_text(encoding="utf-8")


async def test_nav_js_adds_footer_to_static_pages():
    r = await _get(_app(), "/nav.js")
    assert r.status_code == 200
    assert "lv-foot" in r.text and "/so-ket-qua-xsmb-30-ngay" in r.text
    assert ".lv-foot" in (ROOT / "web" / "assets" / "lv-header.css").read_text(encoding="utf-8")


async def test_whoami_is_200_for_guests():
    from xs247.api import auth
    app = FastAPI()
    app.include_router(auth.router)
    app.state.pool = Pool(SeoDB())
    app.state.settings = Settings(_env_file=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/v1/auth/whoami")
    assert r.status_code == 200 and r.json() == {"user": None}
    assert "no-store" in r.headers["cache-control"]
