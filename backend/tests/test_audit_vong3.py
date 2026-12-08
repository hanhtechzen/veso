"""Audit SEO vòng 3: trang theo thứ của trò chơi không lỗi 500, trang chưa có dữ liệu không vào sitemap và gắn noindex,
/cong-cu/ noindex, trang ngày Vietlott có kỳ trước/sau, dấu / cuối chuyển 301, link thống kê, offline.html, robots."""
from __future__ import annotations

import re
from datetime import date

import httpx

from xs247.site import routes
from tests.test_seo import ROOT, SITE, Cur, _locs
from tests.test_seo_fixes import WeekDB, _app

PW_DAYS = [date(2026, 10, 29), date(2026, 10, 27), date(2026, 10, 24)]  # Power 6/55: thứ Năm, thứ Ba, thứ Bảy
PROVS = {"tp-hcm": "TP. Hồ Chí Minh", "ca-mau": "Cà Mau"}                 # Cà Mau: chưa có kỳ nào


class GameDB(WeekDB):
    """WeekDB thêm Power 6/55 ba kỳ và một đài miền Nam chưa có dữ liệu."""

    def _pw(self, day: date) -> dict:
        return {**self.draws["vl-power655-2026-10-29"], "id": f"vl-power655-{day.isoformat()}", "draw_date": day,
                "draw_seq": 1417 - PW_DAYS.index(day)}

    async def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        p = params or ()
        if "from lottery_draws d join provinces p" in s and "d.province_code = %s" in s:
            if p[0] == "tp-hcm":
                return Cur([self.draws["mn-tp-hcm-2026-10-26"]])
            if p[0] != "power655":
                return Cur([])
            days = ([d for d in PW_DAYS if d == p[1]] if "d.draw_date = %s" in s
                    else [d for d in PW_DAYS if d < p[1]] if "d.draw_date < %s" in s else PW_DAYS)
            m = re.search(r"limit (\d+)", s)
            return Cur([self._pw(d) for d in days][:int(m.group(1)) if m else None])
        if "from lottery_results r" in s and "r.draw_id = any(%s)" in s and all(i.startswith("vl-power655") for i in p[0]):
            pr = self.prizes["vl-power655-2026-10-29"]
            return Cur([{"draw_id": i, "prize_code": k, "position": j, "number": n}
                        for i in p[0] for k, nums in pr.items() for j, n in enumerate(nums)])
        if "province_code = %s" in s and "max(draw_date)" in s and "draw_date < %s" in s:
            return Cur(row={"d": next((d for d in PW_DAYS if d < p[1]), None) if p[0] == "power655" else None})
        if "province_code = %s" in s and "min(draw_date)" in s and "draw_date > %s" in s:
            return Cur(row={"d": next((d for d in reversed(PW_DAYS) if d > p[1]), None) if p[0] == "power655" else None})
        if "from provinces where code = %s" in s:
            return Cur([{"code": p[0], "name": PROVS[p[0]], "region_code": "mn", "active": True}] if p[0] in PROVS else [])
        if "from provinces p left join draw_schedules" in s:
            return Cur([{"code": c, "name": n, "days": [1]} for c, n in PROVS.items()] if p[0] == "mn" else [])
        return await super().execute(sql, params)


async def _get(app, url, method="GET"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, url)


def _noindex(html: str) -> bool:
    return '<meta name="robots" content="noindex' in html


def _main_words(html: str) -> int:
    main = re.search(r"<main.*?</main>", html, re.S).group(0)
    return len(re.sub(r"<[^>]+>", " ", main).split())


# ===================== 1. Trang theo thứ chỉ có ở 3 miền =====================
async def test_game_weekday_slug_is_404_not_500():
    app = _app(GameDB())
    for url in ("/vietlott-power-655-thu-2", "/xs-dien-toan-123-chu-nhat", "/vietlott-keno-thu-5"):
        assert (await _get(app, url)).status_code == 404, url


# ===================== 2. Trang chưa có dữ liệu =====================
async def test_sitemap_skips_pages_without_data():
    locs = _locs((await _get(_app(GameDB()), "/sitemap-trang.xml")).text)
    for path in ("/vietlott", "/vietlott-power-655", "/xs-tp-hcm", "/thong-ke-xs-tp-hcm"):
        assert SITE + path in locs, path
    for path in ("/xs-dien-toan", "/xs-dien-toan-123", "/xs-than-tai-4", "/xs-dien-toan-6x36", "/vietlott-keno",
                 "/xs-ca-mau", "/thong-ke-xs-ca-mau", "/cong-cu/"):
        assert SITE + path not in locs, path


async def test_pages_without_data_are_noindex():
    app = _app(GameDB())
    for url in ("/xs-dien-toan-123", "/xs-dien-toan", "/vietlott-keno", "/xs-ca-mau", "/thong-ke-xs-ca-mau",
                "/thong-ke-vietlott-keno", "/thong-ke-vietlott-max-3d"):
        r = await _get(app, url)
        assert r.status_code == 200 and _noindex(r.text), url
        assert "Quản trị cần" not in r.text and "hướng dẫn chạy" not in r.text, url
    for url in ("/vietlott", "/vietlott-power-655", "/vietlott-power-655-27-10-2026", "/xs-tp-hcm", "/xsmb"):
        r = await _get(app, url)
        assert r.status_code == 200 and not _noindex(r.text), url


# ===================== 3. /cong-cu/ =====================
def test_tools_page_is_noindex_follow():
    h = (ROOT / "web" / "cong-cu" / "index.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex, follow">' in h[:h.index("</head>")]


# ===================== 5. Trang ngày Vietlott =====================
async def test_vietlott_day_page_links_neighbour_draws_and_earlier_results():
    h = (await _get(_app(GameDB()), "/vietlott-power-655-27-10-2026")).text
    assert re.search(r'<a [^>]*href="/vietlott-power-655-24-10-2026"[^>]*rel="prev"', h)
    assert re.search(r'<a [^>]*href="/vietlott-power-655-29-10-2026"[^>]*rel="next"', h)
    after = h.split("Các kỳ trước", 1)[1]
    assert 'href="/vietlott-power-655-24-10-2026"' in after, "bảng các kỳ trước ngày đang xem"
    assert 'href="/thong-ke-vietlott-power-655"' in h and 'href="/vietlott-power-655"' in h
    assert _main_words(h) >= 150, _main_words(h)


async def test_vietlott_day_page_edges_have_one_side_only():
    app = _app(GameDB())
    first, last = (await _get(app, "/vietlott-power-655-24-10-2026")).text, (await _get(app, "/vietlott-power-655-29-10-2026")).text
    assert 'rel="prev"' not in first and 'href="/vietlott-power-655-27-10-2026"' in first
    assert 'rel="next"' not in last and 'rel="prev"' in last


# ===================== 6. Dấu / cuối =====================
def _slash_app():
    app = _app(GameDB())
    app.add_middleware(routes.SlashRedirect)
    return app


async def test_trailing_slash_redirects_permanently():
    app = _slash_app()
    r = await _get(app, "/xsmb/?trang=2")
    assert r.status_code == 301 and r.headers["location"] == "/xsmb?trang=2"
    r = await _get(app, "/xsmn-26-10-2026/")
    assert r.status_code == 301 and r.headers["location"] == "/xsmn-26-10-2026"
    # Không thành chuyển hướng mở sang tên miền khác
    r = await _get(app, "http://test//evil.example/")
    assert r.status_code == 301 and r.headers["location"] == "/evil.example"


async def test_trailing_slash_leaves_home_api_and_non_get_alone():
    app = _slash_app()
    assert (await _get(app, "/")).status_code == 200
    assert (await _get(app, "/v1/khong-co/")).status_code != 301
    assert (await _get(app, "/xsmb/", method="POST")).status_code != 301


def test_api_app_installs_slash_redirect():
    src = (ROOT / "backend" / "xs247" / "api" / "main.py").read_text(encoding="utf-8")
    assert "add_middleware(SlashRedirect)" in src


# ===================== Vệ sinh =====================
async def test_stats_scope_has_plain_links_to_each_option():
    h = (await _get(_app(GameDB()), "/thong-ke-xsmn")).text
    links = h.split('class="chip-links', 1)[1].split("</nav>", 1)[0]
    for path in ("/thong-ke-xs-tp-hcm", "/thong-ke-xs-ca-mau", "/thong-ke-xsmb", "/thong-ke-vietlott-power-655"):
        assert f'href="{path}"' in links, path
    assert 'href="/thong-ke-xsmn"' not in links, "không link tới chính trang đang xem"


def test_offline_page_is_noindex():
    h = (ROOT / "web" / "offline.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex">' in h


async def test_robots_lets_google_read_noindex_on_search_page():
    app = _app(GameDB())
    assert "Disallow: /tim-kiem" not in (await _get(app, "/robots.txt")).text.splitlines()
    assert _noindex((await _get(app, "/tim-kiem?q=khong-co-gi")).text)
