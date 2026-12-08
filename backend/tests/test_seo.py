"""SEO: sitemap chia mục (đủ trang, có lastmod), thẻ SEO trang tĩnh, ảnh chia sẻ riêng cho từng trang kết quả."""
from __future__ import annotations

import json
import re
from datetime import date
from io import BytesIO
from pathlib import Path

import httpx
from fastapi import FastAPI
from PIL import Image

from xs247.config import Settings
from xs247.site import data as D
from xs247.site import routes

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "backend" / "fixtures"
SITE = "https://xs247.mobi"
MB_DAYS = [date(2026, 10, 29), date(2026, 10, 28)]
MN_DAYS = [date(2026, 10, 26)]


class Cur:
    def __init__(self, rows=None, row=None):
        self.rows = rows or []
        self.row = row

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.row if self.row is not None else (self.rows[0] if self.rows else None)


class SeoDB:
    """CSDL giả: 1 đài miền Nam, miền Bắc 2 ngày, Power 6/55 1 kỳ; kết quả lấy từ fixtures."""

    def __init__(self):
        self.prizes = {d: json.loads((FIXTURES / f"{d}.json").read_text(encoding="utf-8"))["prizes"]
                       for d in ("mn-tp-hcm-2026-10-26", "mb-mb-2026-10-29", "vl-power655-2026-10-29")}
        self.draws = {
            "mn-tp-hcm-2026-10-26": {"id": "mn-tp-hcm-2026-10-26", "region_code": "mn", "province_code": "tp-hcm",
                                     "draw_date": date(2026, 10, 26), "draw_seq": None, "current_version": 1,
                                     "pname": "TP. Hồ Chí Minh", "game": "xs"},
            "mb-mb-2026-10-29": {"id": "mb-mb-2026-10-29", "region_code": "mb", "province_code": "mb",
                                 "draw_date": date(2026, 10, 29), "draw_seq": None, "current_version": 1,
                                 "pname": "Miền Bắc", "game": "xs"},
            "vl-power655-2026-10-29": {"id": "vl-power655-2026-10-29", "region_code": "vl", "province_code": "power655",
                                       "draw_date": date(2026, 10, 29), "draw_seq": 1417, "current_version": 1,
                                       "pname": "Power 6/55", "game": "power655"},
        }
        self.renders = 0

    async def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        p = params or ()
        if "group by province_code" in s:
            return Cur([{"province_code": "mb", "d": MB_DAYS[0]}, {"province_code": "tp-hcm", "d": MN_DAYS[0]},
                        {"province_code": "power655", "d": date(2026, 10, 29)}])
        if "select distinct draw_date" in s and "region_code = %s" in s:
            days = {"mb": MB_DAYS, "mn": MN_DAYS}.get(p[0], [])
            return Cur([{"draw_date": d} for d in days])
        if "select distinct draw_date" in s and "province_code = %s" in s:
            return Cur([{"draw_date": date(2026, 10, 29)}] if p[0] == "power655" else [])
        if "from provinces p left join draw_schedules" in s:
            return Cur([{"code": "tp-hcm", "name": "TP. Hồ Chí Minh", "days": [1, 6]}] if p[0] == "mn" else [])
        if "max(published_at)" in s:
            return Cur(row={"d": None})
        if "from news_articles" in s:
            return Cur([])
        if "from lottery_draws d join provinces p" in s and "where d.id = %s" in s:
            d = self.draws.get(p[0])
            return Cur([d] if d else [])
        if "from lottery_results" in s and "version = %s" in s:
            pr = self.prizes.get(p[0], {})
            return Cur([{"prize_code": k, "number": n} for k, nums in pr.items() for n in nums])
        return Cur([])


class Pool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        db = self.db

        class CM:
            async def __aenter__(self_):
                return db

            async def __aexit__(self_, *a):
                return False
        return CM()


def _app(db=None) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.pool = Pool(db or SeoDB())
    app.state.settings = Settings(_env_file=None, site_url=SITE)
    return app


async def _get(app, url):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(url)


def _locs(xml: str) -> list[str]:
    return re.findall(r"<loc>([^<]+)</loc>", xml)


# ===================== Sitemap =====================
async def test_sitemap_is_an_index_of_section_files():
    app = _app()
    r = await _get(app, "/sitemap.xml")
    assert r.status_code == 200 and "<sitemapindex" in r.text
    locs = _locs(r.text)
    for name in ("trang", "xsmb", "xsmn", "vietlott-power-655", "tin-tuc"):
        assert f"{SITE}/sitemap-{name}.xml" in locs
    assert f"{SITE}/sitemap-xsmt.xml" not in locs, "mục rỗng không đưa vào index"
    assert "<lastmod>2026-10-29</lastmod>" in r.text
    for loc in locs:  # mọi tệp trong index đều mở được
        assert (await _get(app, loc.replace(SITE, ""))).status_code == 200
    assert (await _get(app, "/sitemap-khong-co.xml")).status_code == 404


async def test_pages_sitemap_has_fixed_pages_stats_and_province_lastmod():
    r = await _get(_app(), "/sitemap-trang.xml")
    locs = _locs(r.text)
    for path in ("/", "/xsmb", "/xsmn", "/xs-tp-hcm", "/thong-ke-xs-tp-hcm", "/lich-quay-xo-so", "/luat-choi",
                 "/lien-he", "/so-sanh", "/live.html", "/thong-ke-phan-tich.html", "/choi-thu.html",
                 "/do-ve-anh.html", "/vietlott", "/vietlott-power-655", "/thong-ke-vietlott-power-655"):
        assert SITE + path in locs, path
    assert f"<loc>{SITE}/xs-tp-hcm</loc><lastmod>2026-10-26</lastmod>" in r.text
    # Trò chưa có dữ liệu: không đưa trang gần như trống vào sitemap (trang có noindex); /cong-cu/ cũng noindex
    assert f"{SITE}/vietlott-keno" not in locs and f"{SITE}/thong-ke-vietlott-keno" not in locs
    assert f"{SITE}/cong-cu/" not in locs
    assert len(locs) == len(set(locs)), "không lặp đường dẫn"


async def test_day_sitemaps_list_each_result_day():
    mb = _locs((await _get(_app(), "/sitemap-xsmb.xml")).text)
    assert mb == [f"{SITE}/xsmb-29-10-2026", f"{SITE}/xsmb-28-10-2026"]
    vl = _locs((await _get(_app(), "/sitemap-vietlott-power-655.xml")).text)
    assert vl == [f"{SITE}/vietlott-power-655-29-10-2026"]


async def test_sections_split_above_50000_urls(monkeypatch):
    monkeypatch.setattr(D, "SITEMAP_MAX_URLS", 1)
    sections = await D.sitemap_sections(SeoDB())
    assert sections["xsmb"] == [("/xsmb-29-10-2026", MB_DAYS[0])]
    assert sections["xsmb-2"] == [("/xsmb-28-10-2026", MB_DAYS[1])]


def test_robots_points_to_sitemap_index():
    assert "/sitemap.xml" in Path(routes.__file__).read_text(encoding="utf-8")


# ===================== Trang tĩnh =====================
STATIC = {"live.html": "/live.html", "choi-thu.html": "/choi-thu.html",
          "thong-ke-phan-tich.html": "/thong-ke-phan-tich.html", "do-ve-anh.html": "/do-ve-anh.html",
          "cong-cu/index.html": "/cong-cu/"}


def test_static_pages_have_description_canonical_and_open_graph():
    for rel, path in STATIC.items():
        h = (ROOT / "web" / rel).read_text(encoding="utf-8")
        head = h[:h.index("</head>")]
        assert head.count('name="description"') == 1, rel
        m = re.search(r'name="description" content="([^"]+)"', head)
        assert m and 50 <= len(m.group(1)) <= 170, (rel, m and len(m.group(1)))
        assert f'<link rel="canonical" href="{SITE}{path}">' in head, rel
        assert f'property="og:url" content="{SITE}{path}"' in head and 'property="og:image"' in head, rel
        assert re.search(r"<title>[^<]{15,70}</title>", head), rel


def test_static_pages_are_in_fixed_sitemap_pages():
    for path in STATIC.values():
        if path == "/cong-cu/":  # ứng dụng một trang, noindex: không đưa vào sitemap
            assert path not in D.FIXED_PAGES
        else:
            assert path in D.FIXED_PAGES


# ===================== Ảnh chia sẻ từng kỳ =====================
async def test_draw_image_route_serves_png_and_caches():
    db = SeoDB()
    app = _app(db)
    routes._IMG_CACHE.clear()
    r = await _get(app, "/anh-ket-qua/mb-mb-2026-10-29.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(BytesIO(r.content)).width == 1080
    assert "max-age=604800" in r.headers["cache-control"]
    assert ("mb-mb-2026-10-29", 1) in routes._IMG_CACHE
    assert (await _get(app, "/anh-ket-qua/khong-co-ky-nay-2026.png")).status_code == 404
    assert (await _get(app, "/anh-ket-qua/..%2Fetc.png")).status_code == 404


async def test_day_page_shares_its_own_result_image(monkeypatch):
    db = SeoDB()
    draw = {**db.draws["mb-mb-2026-10-29"], "prizes": db.prizes["mb-mb-2026-10-29"], "loto": [1, 2, 3]}

    async def latest_day(conn, region):
        return MB_DAYS[0]

    async def day_draws(conn, region, day):
        return [draw]

    async def neighbour_days(conn, region, day):
        return MB_DAYS[1], None
    monkeypatch.setattr(D, "latest_day", latest_day)
    monkeypatch.setattr(D, "day_draws", day_draws)
    monkeypatch.setattr(D, "neighbour_days", neighbour_days)
    r = await _get(_app(db), "/xsmb-29-10-2026")
    assert r.status_code == 200, r.text[:300]
    assert f'<meta property="og:image" content="{SITE}/anh-ket-qua/mb-mb-2026-10-29.png">' in r.text
    assert 'property="og:image:alt" content="Bảng kết quả xổ số Miền Bắc ngày 29/10/2026"' in r.text


def test_base_template_uses_per_page_og_image_with_fallback():
    tpl = (Path(routes.__file__).parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert "og_image or (site_url ~ '/icons/og.png')" in tpl
    assert 'name="twitter:card" content="summary_large_image"' in tpl
    assert routes._draw_image_url(SITE, {"id": "mb-mb-2026-10-29"}) == f"{SITE}/anh-ket-qua/mb-mb-2026-10-29.png"
    assert routes._draw_image_url(SITE, None) is None
