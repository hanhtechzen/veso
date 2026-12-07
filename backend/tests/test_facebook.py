"""Kiểm thử tính năng tự động đăng kết quả từng đài kèm ảnh vé dò PNG lên Facebook Page."""
from __future__ import annotations

import inspect
import json
import re
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from xs247.api import admin
from xs247.api.errors import install
from xs247.config import VN_TZ, Settings
from xs247.facebook.format import draw_url, format_caption
from xs247.facebook.image import render_ticket_png
from xs247.facebook.service import mask_token, on_events, post_draw, sweep, verify_page_token
from xs247.news.filter import is_clean

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture_prizes(name: str) -> dict[str, list[str]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["prizes"]


# ===================== Định dạng nội dung & tuân thủ từ ngữ =====================
def test_caption_southern_station_full_and_clean():
    prizes = _fixture_prizes("mn-tp-hcm-2026-10-26.json")
    draw = {"id": "mn-tp-hcm-2026-10-26", "pname": "TP. Hồ Chí Minh", "province_code": "tp-hcm",
            "draw_date": date(2026, 10, 26), "game": "xs"}
    cap = format_caption("https://xs247.mobi", "mn", draw, prizes, footer_note="Đại lý vé số Minh Phát - 0909 123 456")
    assert "TP. HỒ CHÍ MINH" in cap and "MIỀN NAM" in cap
    assert "26/10/2026" in cap
    assert "Giải Đặc Biệt: 472899" in cap
    assert "Giải Tám: 74" in cap
    assert "Bảng 2 số cuối theo đầu:" in cap
    assert "https://xs247.mobi/xsmn-26-10-2026" in cap
    assert "Đại lý vé số Minh Phát" in cap
    assert "#XSMN" in cap and "#XoSoTpHcm" in cap
    assert is_clean(cap) is True


def test_caption_northern_and_localhost_omits_broken_link():
    prizes = _fixture_prizes("mb-mb-2026-10-29.json")
    draw = {"id": "mb-mb-2026-10-29", "pname": "Miền Bắc", "province_code": "mb",
            "draw_date": date(2026, 10, 29), "game": "xs"}
    cap = format_caption("http://localhost", "mb", draw, prizes)
    assert "XỔ SỐ MIỀN BẮC" in cap
    assert "53401" in cap
    assert "http://localhost" not in cap
    assert is_clean(cap) is True


def test_caption_vietlott_and_skip_high_frequency_games():
    prizes = _fixture_prizes("vl-power655-2026-10-29.json")
    draw = {"id": "vl-power655-2026-10-29", "pname": "Power 6/55", "province_code": "power655",
            "draw_date": date(2026, 10, 29), "draw_seq": 1417, "game": "power655"}
    cap = format_caption("https://xs247.mobi", "vl", draw, prizes)
    assert "VIETLOTT POWER 6/55" in cap and "#01417" in cap
    assert "09 - 29 - 33 - 38 - 45 - 46" in cap and "53" in cap
    assert draw_url("https://xs247.mobi", "vl", draw) == "https://xs247.mobi/vietlott-power-655-29-10-2026"
    assert is_clean(cap) is True

    # Keno và Bingo18 quay vài phút một kỳ: không tạo caption tự đăng tránh khóa Page
    for gcode in ("keno", "bingo18"):
        assert format_caption("https://xs247.mobi", gcode, {"draw_date": date(2026, 10, 29), "game": gcode}, {"main": ["01"]}) == ""


# ===================== Vẽ ảnh vé dò PNG =====================
@pytest.mark.parametrize("region,draw,prizes", [
    ("mn", {"pname": "TP. Hồ Chí Minh", "province_code": "tp-hcm", "draw_date": date(2026, 10, 26), "game": "xs"},
     _fixture_prizes("mn-tp-hcm-2026-10-26.json")),
    ("mb", {"pname": "Miền Bắc", "province_code": "mb", "draw_date": date(2026, 10, 29), "game": "xs"},
     _fixture_prizes("mb-mb-2026-10-29.json")),
    ("vl", {"pname": "Power 6/55", "province_code": "power655", "draw_date": date(2026, 10, 29), "draw_seq": 1417, "game": "power655"},
     _fixture_prizes("vl-power655-2026-10-29.json")),
    ("max3d", {"pname": "Max 3D", "province_code": "max3d", "draw_date": date(2026, 10, 28), "draw_seq": 830, "game": "max3d"},
     {"db": ["123", "456"], "g1": ["111", "222", "333", "444"], "g2": ["555"] * 6, "g3": ["777"] * 8}),
])
def test_render_ticket_png_produces_valid_1080px_image(region, draw, prizes):
    png = render_ticket_png(region, draw, prizes, site_name="XS247", site_url="https://xs247.mobi")
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(BytesIO(png))
    assert img.format == "PNG"
    assert img.width == 1080
    assert img.height >= 450


# ===================== CSDL giả lập cho dịch vụ & API quản trị =====================
class FakeCur:
    def __init__(self, rows):
        self._rows = list(rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)


class FakeState:
    def __init__(self, day: date = date(2026, 11, 30)):
        self.config = {
            "id": 1,
            "enabled": True,
            "page_id": "1234567890",
            "page_name": "Vé Số Minh Phát",
            "page_access_token": "EAABsecretTokenValue9876",
            "regions": ["mb", "mn", "mt", "vl", "mega"],
            "with_image": True,
            "include_loto": True,
            "footer_note": "Đổi số trúng nhanh",
        }
        self.draws = {
            f"mn-tp-hcm-{day.isoformat()}": {
                "id": f"mn-tp-hcm-{day.isoformat()}",
                "region_code": "mn",
                "province_code": "tp-hcm",
                "pname": "TP. Hồ Chí Minh",
                "game": "xs",
                "draw_date": day,
                "draw_seq": None,
                "current_version": 1,
                "prizes": _fixture_prizes("mn-tp-hcm-2026-10-26.json"),
            },
            "mn-tp-hcm-2026-08-01": {
                "id": "mn-tp-hcm-2026-08-01",
                "region_code": "mn",
                "province_code": "tp-hcm",
                "pname": "TP. Hồ Chí Minh",
                "game": "xs",
                "draw_date": date(2026, 8, 1),
                "draw_seq": None,
                "current_version": 1,
                "prizes": _fixture_prizes("mn-tp-hcm-2026-10-26.json"),
            },
        }
        self.posts: dict[str, dict] = {}
        self.reels: dict[str, dict] = {}
        self.audits: list[tuple] = []


class FakeConn:
    def __init__(self, st: FakeState):
        self.st = st

    async def execute(self, sql: str, params=None):
        s = " ".join(sql.split()).lower()
        p = params or ()
        if "from facebook_config" in s:
            return FakeCur([dict(self.st.config)])
        if s.startswith("insert into facebook_config"):
            return FakeCur([])
        if s.startswith("update facebook_config set"):
            # Tách gán cột đơn giản cho test PATCH / test connection
            assign_part = sql.split("SET", 1)[1].split("WHERE", 1)[0]
            idx = 0
            for piece in assign_part.split(","):
                col = piece.split("=")[0].strip()
                rhs = piece.split("=")[1].strip()
                if "%s" in rhs:
                    self.st.config[col] = p[idx]
                    idx += 1
                elif "''" in rhs:
                    self.st.config[col] = ""
            return FakeCur([])
        if "from lottery_draws d join provinces p" in s and "where d.id = %s" in s:
            d = self.st.draws.get(p[0])
            return FakeCur([d] if d else [])
        if "from lottery_results" in s:
            d = self.st.draws.get(p[0])
            if not d:
                return FakeCur([])
            out = [{"prize_code": k, "number": n} for k, nums in d["prizes"].items() for n in nums]
            return FakeCur(out)
        m = re.search(r"facebook_(posts|reels)", s)
        store = (self.st.posts if m.group(1) == "posts" else self.st.reels) if m else None
        if m and s.startswith("select status, fb_post_id, attempts from"):
            row = store.get(p[0])
            return FakeCur([dict(row)] if row else [])
        if m and s.startswith("insert into facebook_"):
            did, reg, prov, ddate, ver, force = p
            prev = store.get(did)
            # Mô phỏng ON CONFLICT ... DO UPDATE ... WHERE force OR status = 'failed' RETURNING
            if prev and not force and prev["status"] != "failed":
                return FakeCur([])
            store[did] = {
                "draw_id": did, "region_code": reg, "province_code": prov, "draw_date": ddate,
                "version": ver, "status": "pending", "fb_post_id": prev.get("fb_post_id") if prev else None,
                "attempts": (prev["attempts"] + 1) if prev else 1, "last_error": None,
                "posted_at": None, "updated_at": None, "pname": self.st.draws[did]["pname"],
            }
            return FakeCur([{"attempts": store[did]["attempts"]}])
        if m and s.startswith("update facebook_") and "set status = 'posted'" in s:
            fb_id, cap, did = p
            store[did].update({"status": "posted", "fb_post_id": fb_id, "caption": cap, "last_error": None})
            return FakeCur([])
        if m and s.startswith("update facebook_") and "set status = 'failed'" in s:
            err, did = p
            store[did].update({"status": "failed", "last_error": err})
            return FakeCur([])
        if m and "select d.id from lottery_draws d" in s:
            since, regions, skip_games, max_att = p
            rows = []
            for did, d in self.st.draws.items():
                fp = store.get(did)
                if d["draw_date"] >= since and d["region_code"] in regions and d["game"] not in skip_games:
                    if fp is None or (fp["status"] == "failed" and fp["attempts"] < max_att):
                        rows.append({"id": did})
            return FakeCur(rows)
        if m and " fp left join provinces" in s:
            return FakeCur(list(store.values()))
        if "from lottery_draws d join provinces p" in s and "limit 20" in s:
            return FakeCur([{"id": d["id"], "region_code": d["region_code"], "draw_date": d["draw_date"], "pname": d["pname"]}
                            for d in self.st.draws.values()])
        if "insert into audit_logs" in s:
            self.st.audits.append(p)
            return FakeCur([])
        return FakeCur([])


class FakePool:
    def __init__(self, st: FakeState):
        self.st = st

    def connection(self):
        st = self.st

        class CM:
            async def __aenter__(self_):
                return FakeConn(st)

            async def __aexit__(self_, *a):
                return False

        return CM()


async def test_on_events_posts_photo_once_and_skips_duplicate_and_old_backfill():
    # on_events lấy ngày thật theo giờ Việt Nam, nên kỳ "hôm nay" phải là ngày chạy test
    today = datetime.now(VN_TZ).date()
    st = FakeState(today)
    pool = FakePool(st)
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        assert "EAABsecretTokenValue9876" not in str(req.url), "Không bao giờ gắn token trên URL"
        assert req.headers.get("Authorization") == "Bearer EAABsecretTokenValue9876"
        assert req.url.path == "/v21.0/1234567890/photos"
        assert b"\x89PNG\r\n\x1a\n" in req.content
        return httpx.Response(200, json={"id": "999111", "post_id": "1234567890_999111"})

    settings = Settings(_env_file=None, site_url="https://xs247.mobi")
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        # 1. Kỳ hôm nay vừa công bố -> đăng ngay
        n1 = await on_events(pool, http, settings, [{"topic": "draw.published", "payload": {"draw_id": draw_id, "version": 1}}])
        assert n1 == 1 and len(calls) == 1
        assert st.posts[draw_id]["status"] == "posted"
        assert st.posts[draw_id]["fb_post_id"] == "1234567890_999111"

        # 2. Sự kiện lặp lại -> chống đăng trùng
        n2 = await on_events(pool, http, settings, [{"topic": "draw.published", "payload": {"draw_id": draw_id, "version": 1}}])
        assert n2 == 0 and len(calls) == 1

        # 3. Backfill kỳ cũ từ vài tháng trước -> tự động bỏ qua để không dội hàng trăm bài lên Page
        res_old = await post_draw(pool, http, settings, "mn-tp-hcm-2026-08-01", force=False, today=today)
        assert res_old["status"] == "skipped" and res_old["reason"] == "too_old"
        assert len(calls) == 1

        # 4. Quản trị bấm "Đăng ngay" (force=True) thì kỳ cũ vẫn đăng được theo ý muốn
        res_force = await post_draw(pool, http, settings, "mn-tp-hcm-2026-08-01", force=True, today=today)
        assert res_force["status"] == "posted" and len(calls) == 2


async def test_failed_post_scrubs_token_and_sweep_retries():
    today = date(2026, 11, 30)
    st = FakeState(today)
    pool = FakePool(st)
    attempt = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(400, json={"error": {"code": 190, "message": "Bad token EAABsecretTokenValue9876 expired"}})
        return httpx.Response(200, json={"post_id": "1234567890_777"})

    settings = Settings(_env_file=None, site_url="https://xs247.mobi")
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        r1 = await post_draw(pool, http, settings, draw_id, today=today)
        assert r1["status"] == "failed"
        assert "EAABsecretTokenValue9876" not in r1["error"]
        assert st.posts[draw_id]["status"] == "failed" and st.posts[draw_id]["attempts"] == 1

        # Lượt quét bù 5 phút sau sẽ tự động đăng lại thành công
        retried = await sweep(pool, http, settings, today=today)
        assert retried == 1
        assert st.posts[draw_id]["status"] == "posted"
        assert st.posts[draw_id]["fb_post_id"] == "1234567890_777"


async def test_sweep_does_not_double_post_draw_being_posted_by_event():
    """Quét bù lấy danh sách trước rồi mới đăng: kỳ mà sự kiện công bố đang đăng ('pending') không được đăng lần hai."""
    today = date(2026, 11, 30)
    st = FakeState(today)
    pool = FakePool(st)
    calls: list[httpx.Request] = []
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    st.posts[draw_id] = {"draw_id": draw_id, "status": "pending", "fb_post_id": None, "attempts": 1}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"post_id": "1234567890_1"})

    settings = Settings(_env_file=None, site_url="https://xs247.mobi")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await post_draw(pool, http, settings, draw_id, force=False, today=today)
    assert res == {"draw_id": draw_id, "status": "skipped", "reason": "in_progress"}
    assert calls == []
    assert st.posts[draw_id]["status"] == "pending" and st.posts[draw_id]["attempts"] == 1


async def test_verify_page_token():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == "Bearer TOK123"
        return httpx.Response(200, json={"id": "12345", "name": "Page Vé Số 247", "fan_count": 5200})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        info = await verify_page_token(http, "12345", "TOK123")
    assert info["name"] == "Page Vé Số 247" and info["id"] == "12345"
    assert mask_token("EAABsecretTokenValue9876") == "EAABs••••••9876"


# ===================== API quản trị & Worker =====================
async def test_admin_facebook_endpoints_mask_token_and_serve_preview(monkeypatch):
    today = date(2026, 11, 30)
    st = FakeState(today)
    tok = "a" * 32
    s = Settings(_env_file=None, admin_tokens=f"{tok}:admin:tester", site_url="https://xs247.mobi")
    monkeypatch.setattr(admin, "get_settings", lambda: s)
    app = FastAPI()
    install(app)
    app.include_router(admin.router)
    app.state.pool = FakePool(st)
    app.state.settings = s
    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"post_id": "1234567890_555", "id": "1234567890", "name": "Vé Số Minh Phát"})
    ))
    headers = {"Authorization": f"Bearer {tok}"}
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            g = await c.get("/v1/admin/facebook", headers=headers)
            assert g.status_code == 200
            body = g.json()
            assert body["config"]["has_token"] is True
            assert "EAABsecretTokenValue9876" not in json.dumps(body)

            p = await c.patch("/v1/admin/facebook", headers=headers,
                              json={"regions": ["mn", "mb"], "footer_note": "Đại lý Minh Phát"})
            assert p.status_code == 200
            assert st.config["regions"] == ["mn", "mb"]
            assert "EAABsecretTokenValue9876" not in json.dumps(st.audits, default=lambda o: getattr(o, "obj", str(o)))

            bad = await c.patch("/v1/admin/facebook", headers=headers, json={"regions": ["keno"]})
            assert bad.status_code == 400

            prev_png = await c.get(f"/v1/admin/facebook/preview/{draw_id}.png", headers=headers)
            assert prev_png.status_code == 200
            assert prev_png.headers["content-type"] == "image/png"
            assert prev_png.content.startswith(b"\x89PNG\r\n\x1a\n")

            prev_cap = await c.get(f"/v1/admin/facebook/preview/{draw_id}", headers=headers)
            assert prev_cap.status_code == 200 and "472899" in prev_cap.json()["caption"]

            manual = await c.post(f"/v1/admin/facebook/post/{draw_id}", headers=headers)
            assert manual.status_code == 200 and manual.json()["fb_post_id"] == "1234567890_555"
    finally:
        await app.state.http.aclose()


def test_worker_registers_facebook_hook_and_sweep():
    from xs247.worker import Worker
    src = inspect.getsource(Worker.run)
    assert "facebook-sweep" in src
    assert "fb.on_events" in src
    # Đăng mạng xã hội và IndexNow chạy nền, không chặn việc chuyển sự kiện trực tiếp
    assert "asyncio.create_task(promote(rows))" in src and "indexnow.on_events" in src


# ===================== Reels =====================
def _mn_draw(day: date) -> dict:
    return {"id": f"mn-tp-hcm-{day.isoformat()}", "region_code": "mn", "pname": "TP. Hồ Chí Minh",
            "province_code": "tp-hcm", "draw_date": day, "game": "xs"}


def test_reel_frame_is_vertical_1080x1920_and_caption_is_clean():
    from xs247.facebook.reels import format_reel_caption, render_reel_frame
    day = date(2026, 10, 26)
    prizes = _fixture_prizes("mn-tp-hcm-2026-10-26.json")
    png = render_reel_frame("mn", _mn_draw(day), prizes, site_name="XS247", site_url="https://xs247.mobi")
    img = Image.open(BytesIO(png))
    assert (img.width, img.height) == (1080, 1920)

    cap = format_reel_caption("https://xs247.mobi", "mn", _mn_draw(day), prizes, footer_note="Đại lý Minh Phát")
    assert "TP. HỒ CHÍ MINH" in cap and "26/10/2026" in cap and "ĐẶC BIỆT 472899" in cap
    assert "https://xs247.mobi/xsmn-26-10-2026" in cap and "Đại lý Minh Phát" in cap and "#reels" in cap
    assert is_clean(cap) is True
    assert "đề" not in cap.lower().replace("đặc", "")

    vl = {"id": "vl-power655-2026-10-29", "region_code": "vl", "pname": "Power 6/55", "province_code": "power655",
          "draw_date": date(2026, 10, 29), "draw_seq": 1417, "game": "power655"}
    vcap = format_reel_caption("https://xs247.mobi", "vl", vl, _fixture_prizes("vl-power655-2026-10-29.json"))
    assert "POWER 6/55" in vcap and "09 29 33 38 45 46" in vcap


def test_ffmpeg_args_vertical_with_and_without_music(tmp_path):
    from xs247.facebook.reels import ffmpeg_args
    silent = ffmpeg_args(tmp_path / "f.png", tmp_path / "o.mp4", seconds=12, music=None)
    joined = " ".join(silent)
    assert "anullsrc" in joined and "s=1080x1920" in joined and "-t 12" in joined
    assert "libx264" in joined and "+faststart" in joined
    music = ffmpeg_args(tmp_path / "f.png", tmp_path / "o.mp4", seconds=12, music=tmp_path / "m.mp3")
    assert "-stream_loop" in music and str(tmp_path / "m.mp3") in music and "anullsrc" not in " ".join(music)


def test_resolve_music_from_media_dir(tmp_path, monkeypatch):
    from xs247.facebook import reels
    (tmp_path / "nhac.mp3").write_bytes(b"ID3")
    monkeypatch.setattr(reels, "MEDIA_DIR", tmp_path)
    assert reels.resolve_music("nhac.mp3") == tmp_path / "nhac.mp3"
    assert reels.resolve_music("khong-co.mp3") is None
    assert reels.resolve_music("") is None


async def test_build_reel_mp4_with_real_ffmpeg():
    imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
    from xs247.facebook.reels import build_reel_mp4, render_reel_frame
    day = date(2026, 10, 26)
    frame = render_reel_frame("mn", _mn_draw(day), _fixture_prizes("mn-tp-hcm-2026-10-26.json"))
    mp4 = await build_reel_mp4(frame, seconds=5, ffmpeg=imageio_ffmpeg.get_ffmpeg_exe())
    assert mp4[4:8] == b"ftyp" and len(mp4) > 10_000


async def test_build_reel_mp4_without_ffmpeg_raises():
    from xs247.facebook.reels import ReelBuildError, build_reel_mp4
    with pytest.raises(ReelBuildError, match="ffmpeg"):
        await build_reel_mp4(b"png", ffmpeg="khong-co-ffmpeg-xyz")


async def test_post_reel_uploads_in_three_steps_once(monkeypatch):
    from xs247.facebook import service
    today = datetime.now(VN_TZ).date()
    st = FakeState(today)
    st.config.update({"enabled": False, "reels_enabled": True, "reels_regions": ["mn"]})
    pool = FakePool(st)
    calls: list[httpx.Request] = []

    async def fake_build(frame, **kw):
        assert frame.startswith(b"\x89PNG")
        return b"\x00\x00\x00\x18ftypmp42FAKEVIDEO"
    monkeypatch.setattr(service, "build_reel_mp4", fake_build)

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        assert "EAABsecretTokenValue9876" not in str(req.url)
        if req.url.host == "graph.facebook.com":
            assert req.url.path == "/v21.0/1234567890/video_reels"
            assert req.headers["Authorization"] == "Bearer EAABsecretTokenValue9876"
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            if form["upload_phase"] == "start":
                return httpx.Response(200, json={"video_id": "v77", "upload_url": "https://rupload.facebook.com/video-upload/v21.0/v77"})
            assert form["upload_phase"] == "finish" and form["video_id"] == "v77" and form["video_state"] == "PUBLISHED"
            assert "description" in form
            return httpx.Response(200, json={"success": True})
        assert req.url.host == "rupload.facebook.com"
        assert req.headers["Authorization"] == "OAuth EAABsecretTokenValue9876"
        assert req.headers["offset"] == "0" and req.headers["file_size"] == str(len(req.content))
        assert b"FAKEVIDEO" in req.content
        return httpx.Response(200, json={"success": True})

    settings = Settings(_env_file=None, site_url="https://xs247.mobi")
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        # Bài ảnh đang tắt, Reels bật: sự kiện công bố chỉ đăng Reels
        n = await on_events(pool, http, settings, [{"topic": "draw.published", "payload": {"draw_id": draw_id, "version": 1}}])
        assert n == 1 and len(calls) == 3
        assert st.reels[draw_id]["status"] == "posted" and st.reels[draw_id]["fb_post_id"] == "v77"
        assert draw_id not in st.posts
        # Lượt quét bù sau đó không đăng lại
        assert await sweep(pool, http, settings, today=today) == 0
        assert len(calls) == 3


async def test_post_reel_failure_is_recorded_and_scrubbed(monkeypatch):
    from xs247.facebook import service
    today = date(2026, 11, 30)
    st = FakeState(today)
    st.config.update({"enabled": False, "reels_enabled": True, "reels_regions": ["mn"]})
    pool = FakePool(st)

    async def fake_build(frame, **kw):
        return b"mp4"
    monkeypatch.setattr(service, "build_reel_mp4", fake_build)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 100, "message": "token EAABsecretTokenValue9876 lacks permission"}})

    settings = Settings(_env_file=None, site_url="https://xs247.mobi")
    draw_id = f"mn-tp-hcm-{today.isoformat()}"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await service.post_reel(pool, http, settings, draw_id, today=today)
    assert res["status"] == "failed" and "EAABsecretTokenValue9876" not in res["error"]
    assert st.reels[draw_id]["status"] == "failed"


async def test_admin_reels_config_and_frame_preview(monkeypatch):
    today = date(2026, 11, 30)
    st = FakeState(today)
    st.config.update({"reels_enabled": False, "reels_regions": ["mb"]})
    tok = "a" * 32
    s = Settings(_env_file=None, admin_tokens=f"{tok}:admin:tester", site_url="https://xs247.mobi")
    monkeypatch.setattr(admin, "get_settings", lambda: s)
    app = FastAPI()
    install(app)
    app.include_router(admin.router)
    app.state.pool = FakePool(st)
    app.state.settings = s
    headers = {"Authorization": f"Bearer {tok}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        p = await c.patch("/v1/admin/facebook", headers=headers, json={"reels_enabled": True, "reels_regions": ["mb", "mn"]})
        assert p.status_code == 200
        assert st.config["reels_enabled"] is True and st.config["reels_regions"] == ["mb", "mn"]
        g = (await c.get("/v1/admin/facebook", headers=headers)).json()
        assert g["config"]["reels_enabled"] is True and g["config"]["reels_regions"] == ["mb", "mn"]
        assert "ffmpeg_ok" in g["config"] and g["reels"] == []
        bad = await c.patch("/v1/admin/facebook", headers=headers, json={"reels_regions": ["keno"]})
        assert bad.status_code == 400
        img = await c.get(f"/v1/admin/facebook/reel-preview/mn-tp-hcm-{today.isoformat()}.png", headers=headers)
        assert img.status_code == 200 and Image.open(BytesIO(img.content)).size == (1080, 1920)
