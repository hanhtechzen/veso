"""Jackpot Vietlott (Power 6/55, Mega 6/45): đọc từ trang chi tiết kỳ quay trên vietlott.vn, lưu theo kỳ,
hiện trên thẻ trang chủ và trang /vietlott-power-655, /vietlott-mega-645.

Fixture trong backend/fixtures/vietlott/ là bản lưu thật của vietlott.vn ngày 08/12/2026:
  power655-bang-ket-qua.json, mega645-bang-ket-qua.json  phản hồi AJAX bảng kết quả (PageIndex 0)
  power655-chi-tiet-01433.html, mega645-chi-tiet-01598.html  trang chi tiết kỳ 01433 (05/12) và 01598 (06/12)
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from xs247.collector import live
from xs247.collector.context import Ctx
from xs247.collector.jackpot import draws_missing_jackpot, save_jackpot
from xs247.config import Settings
from xs247.sources.base import DrawRef, FetchResult
from xs247.sources.vietlott import (DETAIL_MARK, VietlottMega645Adapter, VietlottPower655Adapter,
                                   jackpot_for, parse_jackpot)
from xs247.site import data as D
from xs247.site import routes

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "vietlott"
POWER_J1, POWER_J2 = 63_338_488_500, 3_347_893_100
MEGA_J = 36_187_252_500


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _table(name: str) -> str:
    return json.loads(_read(name))["value"]["HtmlContent"]


POWER_REF = DrawRef("vl-power655-2026-12-05", "power655", "vl", "power655", date(2026, 12, 5))
MEGA_REF = DrawRef("mega-mega645-2026-12-06", "mega645", "mega", "mega645", date(2026, 12, 6))


# ---------------- đọc trang chi tiết ----------------
def test_parse_jackpot_power_real_page():
    jp = parse_jackpot(_read("power655-chi-tiet-01433.html"))
    assert jp == {"seq": 1433, "date": date(2026, 12, 5), "jackpot1": POWER_J1, "jackpot2": POWER_J2}


def test_parse_jackpot_mega_real_page_has_single_jackpot():
    jp = parse_jackpot(_read("mega645-chi-tiet-01598.html"))
    assert jp == {"seq": 1598, "date": date(2026, 12, 6), "jackpot1": MEGA_J, "jackpot2": None}


def test_parse_jackpot_unknown_page_or_bad_amount():
    assert parse_jackpot("<html><body>Bảo trì hệ thống</body></html>") is None
    assert parse_jackpot(_read("power655-bang-ket-qua.json")) is None  # bảng kết quả không có Jackpot
    head = "<h5>Kỳ quay thưởng <b>#01433</b> ngày <b>05/12/2026</b></h5>"
    # số quá nhỏ (đọc nhầm) thì bỏ, thiếu Jackpot 1 thì coi như không có
    assert parse_jackpot(head + "<h5>Giá trị Jackpot 1</h5><h3>12.500</h3><p>VNĐ</p>") is None
    only_j2 = parse_jackpot(head + "<h5>Giá trị Jackpot 1</h5><h3>12.500</h3><p>VNĐ</p>"
                                   "<h5>Giá trị Jackpot 2</h5><h3>3.000.000.000</h3><p>VNĐ</p>")
    assert only_j2 is None


def test_jackpot_for_rejects_page_of_another_draw():
    html = _read("power655-chi-tiet-01433.html")
    assert jackpot_for(html, date(2026, 12, 5), 1433) == {"jackpot1": POWER_J1, "jackpot2": POWER_J2}
    assert jackpot_for(html, date(2026, 12, 3), 1432) is None
    assert jackpot_for(html, date(2026, 12, 5), 1432) is None
    assert jackpot_for("", date(2026, 12, 5), 1433) is None


# ---------------- bộ cào: tải bảng + trang chi tiết ----------------
class FakeVietlott:
    """Giả vietlott.vn: robots.txt không có (404), endpoint AJAX trả bảng thật, trang chi tiết trả bản lưu thật."""

    def __init__(self, table_json: str, detail_html: str | None, detail_status: int = 200, detail_error: bool = False):
        self.table, self.detail, self.status, self.error = table_json, detail_html, detail_status, detail_error
        self.detail_urls: list[str] = []
        self.posts = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.method == "POST":
            self.posts += 1
            return httpx.Response(200, content=self.table.encode("utf-8"), headers={"content-type": "application/json"})
        self.detail_urls.append(str(request.url))
        if self.error:
            raise httpx.ConnectError("mất kết nối", request=request)
        return httpx.Response(self.status, content=(self.detail or "").encode("utf-8"))


async def _fetch_parse(adapter, ref, site: FakeVietlott):
    async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as http:
        res = await adapter.fetch(http, ref)
    return res, adapter.parse(res, ref)


async def test_power_fetch_appends_detail_and_parse_reads_jackpot():
    site = FakeVietlott(_read("power655-bang-ket-qua.json"), _read("power655-chi-tiet-01433.html"))
    ad = VietlottPower655Adapter("vietlott-web", {"detail_delay_ms": 0}, Settings())
    res, p = await _fetch_parse(ad, POWER_REF, site)
    assert site.detail_urls == ["https://vietlott.vn/vi/trung-thuong/ket-qua-trung-thuong/655?id=01433&nocatche=1"]
    assert DETAIL_MARK in res.body  # bản gốc lưu lại có cả bảng và trang chi tiết
    assert p.prizes == {"main": ["08", "11", "17", "21", "25", "50"], "special": ["38"]} and p.complete
    assert p.meta == {"draw_seq": 1433, "jackpot": {"jackpot1": POWER_J1, "jackpot2": POWER_J2}}


async def test_mega_fetch_reads_single_jackpot():
    site = FakeVietlott(_read("mega645-bang-ket-qua.json"), _read("mega645-chi-tiet-01598.html"))
    ad = VietlottMega645Adapter("vietlott-mega", {"detail_delay_ms": 0}, Settings())
    _res, p = await _fetch_parse(ad, MEGA_REF, site)
    assert site.detail_urls == ["https://vietlott.vn/vi/trung-thuong/ket-qua-trung-thuong/645?id=01598&nocatche=1"]
    assert len(p.prizes["main"]) == 6 and "special" not in p.prizes
    assert p.meta == {"draw_seq": 1598, "jackpot": {"jackpot1": MEGA_J, "jackpot2": None}}


async def test_detail_page_of_other_draw_gives_no_jackpot():
    """Kỳ 03/12 (01432) nhưng trang chi tiết trả về kỳ 01433: không được gán nhầm Jackpot."""
    site = FakeVietlott(_read("power655-bang-ket-qua.json"), _read("power655-chi-tiet-01433.html"))
    ad = VietlottPower655Adapter("vietlott-web", {"detail_delay_ms": 0}, Settings())
    ref = DrawRef("vl-power655-2026-12-03", "power655", "vl", "power655", date(2026, 12, 3))
    _res, p = await _fetch_parse(ad, ref, site)
    assert site.detail_urls[0].endswith("id=01432&nocatche=1")
    assert p.prizes["main"] and p.meta == {"draw_seq": 1432}


@pytest.mark.parametrize("kw", [{"detail_status": 500}, {"detail_error": True}, {"detail_status": 200}])
async def test_detail_failure_still_returns_result_without_jackpot(kw):
    detail = "<html>trang lỗi</html>" if kw.get("detail_status") == 200 else None
    site = FakeVietlott(_read("power655-bang-ket-qua.json"), detail, **kw)
    ad = VietlottPower655Adapter("vietlott-web", {"detail_delay_ms": 0}, Settings())
    _res, p = await _fetch_parse(ad, POWER_REF, site)
    assert p.prizes["special"] == ["38"] and p.meta == {"draw_seq": 1433}


async def test_jackpot_can_be_turned_off_and_missing_draw_skips_detail():
    site = FakeVietlott(_read("power655-bang-ket-qua.json"), _read("power655-chi-tiet-01433.html"))
    ad = VietlottPower655Adapter("vietlott-web", {"detail_delay_ms": 0, "jackpot": False}, Settings())
    _res, p = await _fetch_parse(ad, POWER_REF, site)
    assert site.detail_urls == [] and p.meta == {"draw_seq": 1433}
    # kỳ chưa có trong bảng (chưa quay): không tải trang chi tiết
    ad = VietlottPower655Adapter("vietlott-web", {"detail_delay_ms": 0, "max_pages": 1}, Settings())
    future = DrawRef("vl-power655-2026-12-08", "power655", "vl", "power655", date(2026, 12, 8))
    _res, p = await _fetch_parse(ad, future, site)
    assert site.detail_urls == [] and p.prizes == {}


def test_old_raw_copy_without_detail_still_parses():
    """Bản gốc lưu trước khi có tính năng này (chỉ có bảng) vẫn đọc được kết quả như cũ."""
    ad = VietlottPower655Adapter("vietlott-web", {}, Settings())
    table = _table("power655-bang-ket-qua.json").encode("utf-8")
    p = ad.parse(FetchResult("u", 200, table), POWER_REF)
    assert p.meta == {"draw_seq": 1433} and p.prizes["main"][0] == "08"


# ---------------- lưu Jackpot ----------------
class Cur:
    def __init__(self, rows=None):
        self.rows = rows or []

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None


class _CM:
    def __init__(self, value=None):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *a):
        return False


class RecConn:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), tuple(params or ())))
        return Cur()

    def transaction(self):
        return _CM()


class RecPool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        return _CM(self.conn)


async def test_save_jackpot_upserts_and_validates():
    conn = RecConn()
    assert await save_jackpot(conn, "vl-power655-2026-12-05", "vietlott-web", {"jackpot1": POWER_J1, "jackpot2": POWER_J2})
    sql, params = conn.calls[0]
    assert sql.startswith("INSERT INTO draw_jackpots") and "ON CONFLICT (draw_id) DO UPDATE" in sql
    assert params == ("vl-power655-2026-12-05", POWER_J1, POWER_J2, "vietlott-web")
    assert await save_jackpot(conn, "mega-mega645-2026-12-06", "vietlott-mega", {"jackpot1": MEGA_J, "jackpot2": None})
    assert conn.calls[1][1] == ("mega-mega645-2026-12-06", MEGA_J, None, "vietlott-mega")
    for bad in (None, {}, {"jackpot1": 0}, {"jackpot1": -5}, {"jackpot1": "63"}, {"jackpot1": True}):
        assert not await save_jackpot(conn, "x", "s", bad)
    assert len(conn.calls) == 2


async def test_draws_missing_jackpot_query():
    conn = RecConn()
    await draws_missing_jackpot(conn, date(2026, 12, 6))
    sql, params = conn.calls[0]
    assert "LEFT JOIN draw_jackpots" in sql and "current_version IS NOT NULL" in sql and "j.draw_id IS NULL" in sql
    assert params == (["power655", "mega645"], date(2026, 12, 6))


async def _collect_with(monkeypatch, status: str) -> RecConn:
    """Chạy collect_draws thật với bộ cào thật; chỉ thay phần mạng (fetch_raw), CSDL và ingest."""
    body = _table("power655-bang-ket-qua.json").encode("utf-8") + DETAIL_MARK + _read("power655-chi-tiet-01433.html").encode("utf-8")
    src = {"code": "vietlott-web", "adapter": "vietlott_655", "config": {}, "rate_limit_ms": 0}

    async def fake_sources(conn, settings, region):
        return [src]

    async def fake_fetch_raw(ctx, s, adapter, ref):
        return 7, FetchResult("u", 200, body, "text/html")

    async def fake_ingest(conn, settings, draw_id, source_code, prizes, **kw):
        return {"status": status, "alerts": [], "candidate_id": 1}

    monkeypatch.setattr(live, "active_sources", fake_sources)
    monkeypatch.setattr(live, "fetch_raw", fake_fetch_raw)
    monkeypatch.setattr(live, "ingest", fake_ingest)
    conn = RecConn()
    draw = {"id": POWER_REF.id, "game": "power655", "region_code": "vl", "province_code": "power655",
            "draw_date": POWER_REF.draw_date, "draw_seq": None}
    async with httpx.AsyncClient() as http:
        await live.collect_draws(Ctx(Settings(), RecPool(conn), http), [draw])
    return conn


async def test_collect_draws_stores_jackpot_with_result(monkeypatch):
    conn = await _collect_with(monkeypatch, "complete")
    ins = [p for s, p in conn.calls if s.startswith("INSERT INTO draw_jackpots")]
    assert ins == [(POWER_REF.id, POWER_J1, POWER_J2, "vietlott-web")]


async def test_collect_draws_skips_jackpot_when_result_invalid(monkeypatch):
    conn = await _collect_with(monkeypatch, "invalid")
    assert not [s for s, _ in conn.calls if "draw_jackpots" in s]


# ---------------- định dạng và hiển thị ----------------
def test_jackpot_text_vietnamese_format():
    assert D.jackpot_text(52_345_678_900) == "52,3 tỷ"
    assert D.jackpot_text(POWER_J1) == "63,3 tỷ" and D.jackpot_text(POWER_J2) == "3,3 tỷ"
    assert D.jackpot_text(MEGA_J) == "36,1 tỷ"  # cắt bớt, không làm tròn lên
    assert D.jackpot_text(30_000_000_000) == "30 tỷ"
    assert D.jackpot_text(1_234_567_890_123) == "1.234,5 tỷ"
    assert D.jackpot_text(None) == "" and D.jackpot_text(0) == ""
    assert D.vnd(POWER_J1) == "63.338.488.500 đồng"
    assert D.jackpot_line("power655", {"jackpot1": POWER_J1, "jackpot2": POWER_J2}) == "Jackpot 1: 63,3 tỷ, Jackpot 2: 3,3 tỷ"
    assert D.jackpot_line("mega645", {"jackpot1": MEGA_J, "jackpot2": None}) == "Jackpot: 36,1 tỷ"
    assert D.jackpot_line("power655", None) == "" and D.jackpot_line("power655", {"jackpot1": None}) == ""


def test_game_result_macro_shows_jackpot_and_plus_sign():
    from xs247.domain.games import GAMES
    t = routes.templates.env.from_string('{% from "macros_game.html" import game_result %}{{ game_result(g, d) }}')
    d = {"prizes": {"main": ["08", "11", "17", "21", "25", "50"], "special": ["38"]},
         "jackpot": {"jackpot1": POWER_J1, "jackpot2": POWER_J2}}
    html = t.render(g=GAMES["power655"], d=d)
    assert '<span class="rk-plus" aria-hidden="true">+</span><span class="rk-n sp"' in html
    assert 'class="vl-jackpot"' in html and "Jackpot 1: <b>" in html and ">63,3 tỷ</data>" in html
    assert "Jackpot 2: <b>" in html and ">3,3 tỷ</data>" in html and 'title="63.338.488.500 đồng"' in html
    mega = t.render(g=GAMES["mega645"], d={"prizes": {"main": ["01"]}, "jackpot": {"jackpot1": MEGA_J, "jackpot2": None}})
    assert "Jackpot: <b>" in mega and ">36,1 tỷ</data>" in mega and "Jackpot 1" not in mega and "rk-plus" not in mega
    none = t.render(g=GAMES["power655"], d={"prizes": {"main": ["01"], "special": ["02"]}})
    assert "vl-jackpot" not in none


# ---- trang dựng với CSDL giả ----
POWER_DRAW = {"id": "vl-power655-2026-12-05", "region_code": "vl", "province_code": "power655", "draw_date": date(2026, 12, 5),
              "draw_seq": 1433, "current_version": 1, "pname": "Power 6/55", "game": "power655"}
MEGA_DRAW = {"id": "mega-mega645-2026-12-06", "region_code": "mega", "province_code": "mega645", "draw_date": date(2026, 12, 6),
             "draw_seq": 1598, "current_version": 1, "pname": "Mega 6/45", "game": "mega645"}
RESULTS = ([{"draw_id": POWER_DRAW["id"], "prize_code": "main", "position": i, "number": n}
            for i, n in enumerate(["08", "11", "17", "21", "25", "50"])]
           + [{"draw_id": POWER_DRAW["id"], "prize_code": "special", "position": 0, "number": "38"}]
           + [{"draw_id": MEGA_DRAW["id"], "prize_code": "main", "position": i, "number": n}
              for i, n in enumerate(["02", "09", "18", "27", "33", "41"])])
JACKPOTS = [{"draw_id": POWER_DRAW["id"], "jackpot1": POWER_J1, "jackpot2": POWER_J2},
            {"draw_id": MEGA_DRAW["id"], "jackpot1": MEGA_J, "jackpot2": None}]


class SiteDB:
    def __init__(self, jackpots=JACKPOTS, broken_jackpots=False):
        self.jackpots, self.broken = jackpots, broken_jackpots

    async def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "from draw_jackpots" in s:
            if self.broken:
                raise RuntimeError('relation "draw_jackpots" does not exist')
            return Cur([j for j in self.jackpots if j["draw_id"] in params[0]])
        if "max(published_at)" in s:
            return Cur([{"n": 0, "p": None}])
        if "max(draw_date)" in s:
            return Cur([{"d": None}])
        if "from lottery_results" in s:
            return Cur([r for r in RESULTS if r["draw_id"] in params[0]])
        if "from lottery_draws d join provinces" in s:
            return Cur([d for d in (POWER_DRAW, MEGA_DRAW) if d["province_code"] == params[0]])
        return Cur()

    def transaction(self):
        return _CM()


class SitePool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return _CM(self.db)


async def _get(path: str, db: SiteDB) -> str:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.pool = SitePool(db)
    app.state.settings = Settings(_env_file=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(path)
    assert r.status_code == 200, r.text[:500]
    return r.text


async def test_home_cards_show_jackpot():
    html = await _get("/", SiteDB())
    power = html[html.index('href="/vietlott-power-655">Vietlott Power 6/55'):]
    power = power[:power.index("</section>")]
    assert "Jackpot 1: <b>" in power and ">63,3 tỷ</data>" in power and ">3,3 tỷ</data>" in power
    assert 'class="rk-plus"' in power
    mega = html[html.index('href="/vietlott-mega-645">Vietlott Mega 6/45'):]
    mega = mega[:mega.index("</section>")]
    assert "Jackpot: <b>" in mega and ">36,1 tỷ</data>" in mega


async def test_home_without_jackpot_data_shows_nothing():
    for db in (SiteDB(jackpots=[]), SiteDB(broken_jackpots=True)):
        html = await _get("/", db)
        assert 'class="vl-jackpot"' not in html
        assert 'href="/vietlott-power-655">Vietlott Power 6/55' in html and "rk-n sp" in html  # kết quả vẫn hiện


async def test_game_pages_show_jackpot_in_hero_and_description():
    html = await _get("/vietlott-power-655", SiteDB())
    hero = html[html.index('class="vl-latest"'):]
    hero = hero[:hero.index("</section>")]
    assert "Jackpot 1: <b>" in hero and ">63,3 tỷ</data>" in hero and ">3,3 tỷ</data>" in hero
    assert "Jackpot 1: 63,3 tỷ, Jackpot 2: 3,3 tỷ." in html  # câu tóm tắt và thẻ mô tả
    assert 'name="description" content="' in html and "Jackpot 1: 63,3 tỷ" in html.split('name="description" content="', 1)[1].split('"', 1)[0]
    mega = await _get("/vietlott-mega-645", SiteDB())
    assert "Jackpot: <b>" in mega and ">36,1 tỷ</data>" in mega and "Jackpot: 36,1 tỷ." in mega


async def test_game_page_day_view_shows_jackpot():
    html = await _get("/vietlott-power-655-05-12-2026", SiteDB())
    assert 'class="vl-jackpot"' in html and ">63,3 tỷ</data>" in html


async def test_game_page_without_jackpot_shows_nothing():
    html = await _get("/vietlott-power-655", SiteDB(jackpots=[]))
    assert 'class="vl-jackpot"' not in html and "Jackpot 1:" not in html
    assert "rk-n" in html or "vl-ball" in html
