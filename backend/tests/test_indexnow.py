"""IndexNow: báo Bing/Yandex ngay khi có trang kết quả mới, tệp khóa và bảo vệ khi chạy localhost."""
from __future__ import annotations

import json
from datetime import date

import httpx
from fastapi import FastAPI

from xs247.config import Settings
from xs247.seo import indexnow
from xs247.site import routes

KEY = "0123456789abcdef0123456789abcdef"


def _settings(**kw) -> Settings:
    base = {"site_url": "https://xs247.mobi", "indexnow_key": KEY}
    base.update(kw)
    return Settings(_env_file=None, **base)


def test_enabled_only_with_valid_key_and_public_domain():
    assert indexnow.enabled(_settings()) is True
    assert indexnow.enabled(_settings(indexnow_key="")) is False
    assert indexnow.enabled(_settings(indexnow_key="ngan")) is False
    assert indexnow.enabled(_settings(indexnow_key="co dau cach 1234")) is False
    for local in ("http://localhost", "http://127.0.0.1:8000", "http://xs247.test"):
        assert indexnow.enabled(_settings(site_url=local)) is False
    assert indexnow.key_location(_settings()) == f"https://xs247.mobi/{KEY}.txt"


def test_urls_for_draw_by_region_and_game():
    site = "https://xs247.mobi"
    mn = indexnow.urls_for_draw(site, {"region_code": "mn", "province_code": "tp-hcm",
                                       "draw_date": date(2026, 10, 26), "game": "xs"})
    assert mn == [f"{site}/xsmn-26-10-2026", f"{site}/xsmn", f"{site}/xsmn-thu-2", f"{site}/xs-tp-hcm", f"{site}/"]
    mb = indexnow.urls_for_draw(site, {"region_code": "mb", "province_code": "mb",
                                       "draw_date": date(2026, 10, 29), "game": "xs"})
    assert mb == [f"{site}/xsmb-29-10-2026", f"{site}/xsmb", f"{site}/xsmb-thu-5", f"{site}/"]
    vl = indexnow.urls_for_draw(site, {"region_code": "vl", "province_code": "power655",
                                       "draw_date": date(2026, 10, 29), "game": "power655"})
    assert vl == [f"{site}/vietlott-power-655-29-10-2026", f"{site}/vietlott-power-655", f"{site}/"]


async def test_submit_sends_protocol_body_and_drops_foreign_urls():
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://api.indexnow.org/indexnow"
        seen.append(json.loads(req.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        code = await indexnow.submit(http, _settings(), ["https://xs247.mobi/xsmb", "https://khac.com/x",
                                                          "https://xs247.mobi/xsmb"])
    assert code == 202
    assert seen == [{"host": "xs247.mobi", "key": KEY, "keyLocation": f"https://xs247.mobi/{KEY}.txt",
                     "urlList": ["https://xs247.mobi/xsmb"]}]


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return self.rows


class _Pool:
    def __init__(self, draws):
        self.draws = draws
        self.queries: list = []

    def connection(self):
        pool = self

        class CM:
            async def __aenter__(self_):
                class Conn:
                    async def execute(self__, sql, params=None):
                        pool.queries.append(params)
                        ids = params[0]
                        return _Cur([d for d in pool.draws if d["id"] in ids])
                return Conn()

            async def __aexit__(self_, *a):
                return False
        return CM()


async def test_on_events_batches_published_draws_and_skips_keno():
    pool = _Pool([
        {"id": "mn-tp-hcm-2026-10-26", "region_code": "mn", "province_code": "tp-hcm", "draw_date": date(2026, 10, 26), "game": "xs"},
        {"id": "mn-vung-tau-2026-10-26", "region_code": "mn", "province_code": "vung-tau", "draw_date": date(2026, 10, 26), "game": "xs"},
        {"id": "vl-keno-1", "region_code": "keno", "province_code": "keno", "draw_date": date(2026, 10, 26), "game": "keno"},
    ])
    bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200)

    rows = [
        {"topic": "draw.published", "payload": {"draw_id": "mn-tp-hcm-2026-10-26", "version": 1}},
        {"topic": "draw.published", "payload": {"draw_id": "mn-vung-tau-2026-10-26", "version": 1}},
        {"topic": "draw.published", "payload": {"draw_id": "vl-keno-1", "version": 1}},
        {"topic": "prize.updated", "payload": {"draw_id": "mn-tp-hcm-2026-10-26"}},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        n = await indexnow.on_events(pool, http, _settings(), rows)
    assert len(bodies) == 1, "gom cả lô thành một lần gửi"
    urls = bodies[0]["urlList"]
    assert n == len(urls)
    assert "https://xs247.mobi/xsmn-26-10-2026" in urls and "https://xs247.mobi/xs-vung-tau" in urls
    assert urls.count("https://xs247.mobi/xsmn") == 1 and not any("keno" in u for u in urls)


async def test_on_events_does_nothing_on_localhost_or_failure():
    def boom(req):
        raise AssertionError("không được gọi IndexNow khi chạy localhost")

    rows = [{"topic": "draw.published", "payload": {"draw_id": "mn-tp-hcm-2026-10-26"}}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as http:
        assert await indexnow.on_events(_Pool([]), http, _settings(site_url="http://localhost"), rows) == 0

    pool = _Pool([{"id": "mn-tp-hcm-2026-10-26", "region_code": "mn", "province_code": "tp-hcm",
                   "draw_date": date(2026, 10, 26), "game": "xs"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429))) as http:
        assert await indexnow.on_events(pool, http, _settings(), rows) == 0


async def test_key_file_route_serves_only_the_configured_key():
    app = FastAPI()
    app.include_router(routes.router)
    app.state.settings = _settings()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        ok = await c.get(f"/{KEY}.txt")
        other = await c.get("/khac-khoa-1234.txt")
        robots = await c.get("/robots.txt")
    assert ok.status_code == 200 and ok.text == KEY
    assert other.status_code == 404
    assert robots.status_code == 200 and "Sitemap:" in robots.text

    app.state.settings = _settings(indexnow_key="")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/.txt")).status_code == 404
