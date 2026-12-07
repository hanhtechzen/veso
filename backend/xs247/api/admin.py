"""API quản trị (mục 6 tài liệu thiết kế). Đăng nhập bằng header Authorization: Bearer <token>.

Token cấu hình trong biến ADMIN_TOKENS="token:vai_trò:tên,...". Vai trò: viewer, editor, admin.
Ở bản chạy thật, đặt trang quản trị sau Cloudflare Access để thêm một lớp đăng nhập.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import dataclass

from datetime import date

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from ..audit import audit
from ..collector.live import collect_draws, pending_draws
from ..collector.pipeline import AlreadyPublishedError, get_draw, ingest, load_candidates, publish
from ..collector.planner import parse_draw_id
from ..config import VN_TZ, WINDOWS, get_settings
from ..db import load_structure
from ..domain.prizes import is_complete, normalize, ordered, validate
from ..domain.reconcile import diff
from .auth import check_csrf, current_user
from ..domain.games import GAMES
from .errors import ApiError
from .serialize import iso

router = APIRouter(prefix="/v1/admin", tags=["admin"])
RANK = {"viewer": 0, "editor": 1, "admin": 2}
log = logging.getLogger(__name__)


@dataclass
class Admin:
    name: str
    role: str
    username: str | None = None
    user_id: int | None = None

    @property
    def actor(self) -> str:
        return f"user:{self.username}" if self.username else f"token:{self.name}"


def require(role: str):
    """Chấp nhận phiên đăng nhập (cookie) hoặc token dịch vụ (header Authorization: Bearer ...)."""
    async def dep(request: Request, authorization: str | None = Header(None)) -> Admin:
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
            for t, (r, name) in get_settings().admin_token_map().items():
                if hmac.compare_digest(t, token):
                    if RANK.get(r, -1) < RANK[role]:
                        raise ApiError(403, "forbidden", f"Cần vai trò {role}")
                    return Admin(name, r)
            raise ApiError(401, "unauthorized", "Token không hợp lệ")
        user = await current_user(request)
        if not user:
            raise ApiError(401, "unauthorized", "Cần đăng nhập")
        check_csrf(request)
        if user["must_change_pw"]:
            raise ApiError(403, "must_change_password", "Cần đổi mật khẩu trước khi tiếp tục")
        if RANK.get(user["role"], -1) < RANK[role]:
            raise ApiError(403, "forbidden", f"Cần vai trò {role}")
        return Admin(user["display_name"], user["role"], user["username"], user["id"])
    return dep


def etag_of(d: dict) -> str:
    return f'"{d["current_version"] or 0}-{d["status"]}-{int(d["updated_at"].timestamp())}"'


@router.get("/review-queue")
async def review_queue(request: Request, _: Admin = Depends(require("viewer"))):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT id, region_code, province_code, draw_date, status, current_version, scheduled_at, warn_at,
                      (current_version IS NULL AND warn_at < now()) AS overdue
                 FROM lottery_draws
                WHERE status IN ('needs_review', 'verified', 'validated') OR (current_version IS NULL AND warn_at < now())
                ORDER BY scheduled_at DESC LIMIT 200""")).fetchall()
    return {"items": [{"id": r["id"], "region": r["region_code"], "province": r["province_code"],
                       "draw_date": r["draw_date"].isoformat(), "status": r["status"], "version": r["current_version"],
                       "overdue": r["overdue"], "draw_time": iso(r["scheduled_at"])} for r in rows]}


@router.get("/draws/{draw_id}/candidates")
async def candidates(request: Request, draw_id: str, _: Admin = Depends(require("viewer"))):
    async with request.app.state.pool.connection() as conn:
        d = await get_draw(conn, draw_id)
        if not d:
            raise ApiError(404, "draw_not_found", "Không có kỳ quay này")
        cands = await load_candidates(conn, draw_id)
        rows = await (await conn.execute(
            "SELECT id, created_at, created_by FROM result_candidates WHERE draw_id = %s", (draw_id,))).fetchall()
    meta = {r["id"]: r for r in rows}
    latest = {}
    for c in cands:
        latest[c.source_code] = c
    items = sorted(latest.values(), key=lambda c: c.priority)
    base = items[0].payload if items else {}
    return {
        "draw": {"id": d["id"], "status": d["status"], "version": d["current_version"]},
        "etag": etag_of(d),
        "candidates": [{"id": c.id, "source": c.source_code, "complete": c.is_complete, "checksum": c.checksum,
                        "created_at": iso(meta[c.id]["created_at"]), "created_by": meta[c.id]["created_by"],
                        "prizes": c.payload, "differences_vs_first": diff(base, c.payload)} for c in items],
    }


def _require_reason(draw: dict, reason: str | None) -> str | None:
    """Sửa kết quả đã công bố bắt buộc có lý do (>= 3 ký tự sau khi bỏ khoảng trắng đầu/cuối)."""
    r = reason.strip() if reason is not None else None
    if draw["current_version"] is not None and (r is None or len(r) < 3):
        raise ApiError(400, "invalid_param", "Sửa kết quả đã công bố cần ghi lý do (reason), tối thiểu 3 ký tự")
    return r or None


class VerifyIn(BaseModel):
    candidate_id: int
    reason: str | None = None


@router.post("/draws/{draw_id}/verify")
async def verify(request: Request, draw_id: str, body: VerifyIn, who: Admin = Depends(require("admin"))):
    async with request.app.state.pool.connection() as conn:
        d = await get_draw(conn, draw_id, lock=True)
        if not d:
            raise ApiError(404, "draw_not_found", "Không có kỳ quay này")
        c = await (await conn.execute("SELECT payload, is_complete FROM result_candidates WHERE id = %s AND draw_id = %s",
                                      (body.candidate_id, draw_id))).fetchone()
        if not c:
            raise ApiError(404, "candidate_not_found", "Không có bản ứng viên này")
        structure = await load_structure(conn, d["region_code"], d["draw_date"])
        errs = validate(structure, c["payload"])
        if errs:
            raise ApiError(422, "validation_failed", "Bản ứng viên sai cơ cấu giải", errs)
        reason = _require_reason(d, body.reason)
        try:
            version = await publish(conn, draw_id, body.candidate_id, who.actor, reason)
        except AlreadyPublishedError:
            raise ApiError(409, "already_published", "Bản này trùng với phiên bản đang công bố")
    return {"draw_id": draw_id, "version": version, "status": "published"}


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3)


@router.post("/draws/{draw_id}/needs-review")
async def needs_review(request: Request, draw_id: str, body: ReasonIn, who: Admin = Depends(require("editor"))):
    async with request.app.state.pool.connection() as conn:
        d = await get_draw(conn, draw_id, lock=True)
        if not d:
            raise ApiError(404, "draw_not_found", "Không có kỳ quay này")
        await conn.execute("UPDATE lottery_draws SET status = 'needs_review', updated_at = now() WHERE id = %s", (draw_id,))
        await audit(conn, who.actor, "needs_review", "lottery_draws", draw_id, {"status": d["status"]},
                    {"status": "needs_review", "reason": body.reason})
    return {"draw_id": draw_id, "status": "needs_review"}


class ResultsIn(BaseModel):
    prizes: dict[str, list[str]]
    reason: str | None = None


@router.put("/draws/{draw_id}/results")
async def put_results(request: Request, draw_id: str, body: ResultsIn, who: Admin = Depends(require("editor")),
                      if_match: str | None = Header(None)):
    """Nhập tay hoặc sửa kết quả. Tạo bản ứng viên nguồn 'manual', kỳ quay chuyển sang chờ xác minh."""
    async with request.app.state.pool.connection() as conn:
        d = await get_draw(conn, draw_id, lock=True)
        if not d:
            try:
                region, province, day = parse_draw_id(draw_id)
            except ValueError:
                raise ApiError(400, "invalid_param", "Mã kỳ quay phải có dạng <miền>-<đài>-<YYYY-MM-DD>")
            p = await (await conn.execute("SELECT region_code, game FROM provinces WHERE code = %s", (province,))).fetchone()
            if not p or p["region_code"] != region:
                raise ApiError(400, "invalid_param", "Không có đài này trong miền đã chọn")
            from datetime import datetime as _dt
            from datetime import time as _t
            w = WINDOWS.get(region)
            await conn.execute(
                """INSERT INTO lottery_draws (id, game, region_code, province_code, draw_date, scheduled_at, warn_at, critical_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (draw_id, p["game"], region, province, day, _dt.combine(day, w.live_start if w else _t(18, 0), VN_TZ),
                 _dt.combine(day, w.warn, VN_TZ) if w else None, _dt.combine(day, w.critical, VN_TZ) if w else None))
            d = await get_draw(conn, draw_id, lock=True)
        if if_match and if_match != etag_of(d):
            raise ApiError(409, "version_conflict", "Kỳ quay đã thay đổi, tải lại rồi thử lại")
        reason = _require_reason(d, body.reason)
        structure = await load_structure(conn, d["region_code"], d["draw_date"])
        prizes = normalize(body.prizes)
        if structure.game in GAMES and GAMES[structure.game].kind == "pick":  # cho phép gõ 9 thay vì 09
            prizes = {k: [n.zfill(2) if n.isdigit() else n for n in v] for k, v in prizes.items()}
        prizes = ordered(structure, prizes)
        errs = validate(structure, prizes)
        if errs or not is_complete(structure, prizes):
            raise ApiError(422, "validation_failed", "Sai cơ cấu giải", errs)
        out = await ingest(conn, request.app.state.settings, draw_id, "manual", prizes, created_by=who.actor)
        await conn.execute("UPDATE lottery_draws SET status = 'needs_review', updated_at = now() WHERE id = %s", (draw_id,))
        await audit(conn, who.actor, "manual_entry", "lottery_draws", draw_id, None,
                    {"candidate_id": out["candidate_id"], "reason": reason, "prizes": prizes})
    return {"draw_id": draw_id, "candidate_id": out["candidate_id"], "status": "needs_review"}


class CollectIn(BaseModel):
    draw_id: str


@router.post("/collect", status_code=202)
async def collect(request: Request, body: CollectIn, who: Admin = Depends(require("editor"))):
    ctx = request.app.state.collector
    tasks: dict[str, asyncio.Task] = getattr(request.app.state, "collect_tasks", None)
    if tasks is None:
        tasks = request.app.state.collect_tasks = {}
    running = tasks.get(body.draw_id)
    if running is not None and not running.done():
        raise ApiError(409, "collect_in_progress", "Kỳ quay này đang được thu thập")
    draws = await pending_draws(ctx, draw_ids=[body.draw_id], include_published=True)
    if not draws:
        raise ApiError(404, "draw_not_found", "Không có kỳ quay này hoặc chưa tới giờ quay")
    async with request.app.state.pool.connection() as conn:
        await audit(conn, who.actor, "collect", "lottery_draws", body.draw_id)
    draw_id = body.draw_id
    task = asyncio.create_task(collect_draws(ctx, draws))
    tasks[draw_id] = task

    def _done(t: asyncio.Task) -> None:
        if tasks.get(draw_id) is t:
            del tasks[draw_id]
        if not t.cancelled() and t.exception() is not None:
            exc = t.exception()
            log.error("Thu thập thủ công %s lỗi: %s", draw_id, exc, exc_info=exc)

    task.add_done_callback(_done)
    return {"draw_id": body.draw_id, "queued": True}


SOURCE_FIELDS = ("code", "name", "kind", "adapter", "config", "regions", "legal_approved", "enabled", "rate_limit_ms", "priority")


@router.get("/sources")
async def sources(request: Request, _: Admin = Depends(require("viewer"))):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute("SELECT * FROM data_sources ORDER BY priority, code")).fetchall()
    return {"items": [{k: r[k] for k in SOURCE_FIELDS} for r in rows]}


@router.get("/sources/{code}")
async def source(request: Request, code: str, _: Admin = Depends(require("viewer"))):
    async with request.app.state.pool.connection() as conn:
        r = await (await conn.execute("SELECT * FROM data_sources WHERE code = %s", (code,))).fetchone()
        if not r:
            raise ApiError(404, "source_not_found", "Không có nguồn này")
        h = await (await conn.execute(
            "SELECT checked_at, ok, latency_ms, error FROM source_health WHERE source_code = %s ORDER BY checked_at DESC LIMIT 20",
            (code,))).fetchall()
    return {**{k: r[k] for k in SOURCE_FIELDS}, "health": [{**x, "checked_at": iso(x["checked_at"])} for x in h]}


class SourcePatch(BaseModel):
    enabled: bool | None = None
    legal_approved: bool | None = None
    rate_limit_ms: int | None = Field(None, ge=0, le=600000)
    priority: int | None = None
    config: dict | None = None
    regions: list[str] | None = None


@router.patch("/sources/{code}")
async def patch_source(request: Request, code: str, body: SourcePatch, who: Admin = Depends(require("admin"))):
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise ApiError(400, "invalid_param", "Không có thay đổi")
    async with request.app.state.pool.connection() as conn:
        r = await (await conn.execute("SELECT * FROM data_sources WHERE code = %s FOR UPDATE", (code,))).fetchone()
        if not r:
            raise ApiError(404, "source_not_found", "Không có nguồn này")
        legal = changes.get("legal_approved", r["legal_approved"])
        if changes.get("enabled", r["enabled"]) and not legal:
            raise ApiError(422, "validation_failed", "Chỉ bật được nguồn đã duyệt pháp lý (legal_approved = true)")
        sets, args = [], []
        for k, v in changes.items():
            sets.append(f"{k} = %s"); args.append(Jsonb(v) if k == "config" else v)
        await conn.execute(f"UPDATE data_sources SET {', '.join(sets)} WHERE code = %s", (*args, code))
        await audit(conn, who.actor, "update_source", "data_sources", code,
                    {k: r[k] for k in changes}, changes)
    return {"code": code, "updated": list(changes)}


@router.get("/audit-logs")
async def audit_logs(request: Request, entity: str | None = None, entity_id: str | None = None,
                     actor: str | None = None, limit: int = 100, _: Admin = Depends(require("viewer"))):
    q, args = ["SELECT * FROM audit_logs WHERE true"], []
    for col, v in (("entity", entity), ("entity_id", entity_id), ("actor", actor)):
        if v:
            q.append(f"AND {col} = %s"); args.append(v)
    q.append("ORDER BY id DESC LIMIT %s"); args.append(min(max(limit, 1), 500))
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(" ".join(q), args)).fetchall()
    return {"items": [{**r, "at": iso(r["at"])} for r in rows]}


# ===================== Quản lý tài khoản =====================
def _user_out(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "display_name": u["display_name"], "role": u["role"],
            "active": u["active"], "totp_enabled": u["totp_enabled"], "must_change_password": u["must_change_pw"],
            "locked": bool(u["locked_until"] and u["locked_until"].timestamp() > __import__("time").time()),
            "last_login_at": iso(u["last_login_at"]), "created_at": iso(u["created_at"])}


@router.get("/users")
async def list_users(request: Request, _: Admin = Depends(require("admin"))):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute("SELECT * FROM admin_users ORDER BY id")).fetchall()
    return {"items": [_user_out(u) for u in rows]}


class UserIn(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9._-]{3,40}$")
    display_name: str = Field(min_length=1, max_length=80)
    role: str = Field(pattern=r"^(viewer|editor|admin)$")


@router.post("/users", status_code=201)
async def create_user(request: Request, body: UserIn, who: Admin = Depends(require("admin"))):
    from ..auth import hash_password
    import secrets
    temp = secrets.token_urlsafe(9) + "A1"
    async with request.app.state.pool.connection() as conn:
        exists = await (await conn.execute("SELECT 1 FROM admin_users WHERE username = %s", (body.username,))).fetchone()
        if exists:
            raise ApiError(409, "duplicate_user", "Tên đăng nhập đã tồn tại")
        u = await (await conn.execute(
            """INSERT INTO admin_users (username, display_name, role, password_hash, must_change_pw)
               VALUES (%s, %s, %s, %s, true) RETURNING *""",
            (body.username, body.display_name, body.role, hash_password(temp)))).fetchone()
        await audit(conn, who.actor, "create_user", "admin_users", str(u["id"]), None,
                    {"username": body.username, "role": body.role})
    return {"user": _user_out(u), "temporary_password": temp}


class UserPatch(BaseModel):
    display_name: str | None = None
    role: str | None = Field(None, pattern=r"^(viewer|editor|admin)$")
    active: bool | None = None
    reset_password: bool = False
    reset_totp: bool = False


@router.patch("/users/{user_id}")
async def patch_user(request: Request, user_id: int, body: UserPatch, who: Admin = Depends(require("admin"))):
    from ..auth import hash_password
    import secrets
    if who.user_id == user_id and (body.active is False or (body.role and body.role != "admin")):
        raise ApiError(400, "invalid_param", "Không thể tự khóa hoặc tự hạ quyền tài khoản của mình")
    async with request.app.state.pool.connection() as conn:
        u = await (await conn.execute("SELECT * FROM admin_users WHERE id = %s FOR UPDATE", (user_id,))).fetchone()
        if not u:
            raise ApiError(404, "user_not_found", "Không có tài khoản này")
        sets, args, temp = [], [], None
        for k in ("display_name", "role", "active"):
            v = getattr(body, k)
            if v is not None:
                sets.append(f"{k} = %s"); args.append(v)
        if body.reset_password:
            temp = secrets.token_urlsafe(9) + "A1"
            sets += ["password_hash = %s", "must_change_pw = true", "failed_logins = 0", "locked_until = NULL"]
            args.append(hash_password(temp))
        if body.reset_totp:
            sets += ["totp_enabled = false", "totp_secret = NULL"]
        if not sets:
            raise ApiError(400, "invalid_param", "Không có thay đổi")
        u2 = await (await conn.execute(f"UPDATE admin_users SET {', '.join(sets)} WHERE id = %s RETURNING *",
                                       (*args, user_id))).fetchone()
        if body.active is False or body.reset_password:
            await conn.execute("UPDATE admin_sessions SET revoked = true WHERE user_id = %s", (user_id,))
        await audit(conn, who.actor, "update_user", "admin_users", str(user_id),
                    {"role": u["role"], "active": u["active"]},
                    {k: v for k, v in body.model_dump().items() if v not in (None, False)})
    out = {"user": _user_out(u2)}
    if temp:
        out["temporary_password"] = temp
    return out


@router.get("/sources/{code}/probe")
async def probe_source(request: Request, code: str, draw_id: str, _: Admin = Depends(require("admin"))):
    """Thử tải và đọc một kỳ từ nguồn, không lưu gì."""
    from ..collector.probe import probe
    return await probe(request.app.state.collector, code, draw_id)


# ===================== Thống kê truy cập =====================
def _range(days: int | None, start: date | None, end: date | None) -> tuple[date, date]:
    from datetime import datetime as _dt, timedelta as _td
    from ..config import VN_TZ
    today = _dt.now(VN_TZ).date()
    end = end or today
    start = start or (end - _td(days=(days or 30) - 1))
    if start > end:
        start, end = end, start
    if (end - start).days > 730:
        raise ApiError(400, "invalid_param", "Khoảng thời gian tối đa 2 năm")
    return start, end


@router.get("/analytics")
async def analytics(request: Request, days: int | None = Query(None, ge=1, le=730), start: date | None = Query(None, alias="from"),
                    end: date | None = Query(None, alias="to"), _: Admin = Depends(require("viewer"))):
    from datetime import timedelta as _td
    from ..analytics import page_group
    a, b = _range(days, start, end)
    async with request.app.state.pool.connection() as conn:
        views = {r["day"]: r["v"] for r in await (await conn.execute(
            "SELECT day, sum(views) AS v FROM page_views_daily WHERE day BETWEEN %s AND %s GROUP BY day", (a, b))).fetchall()}
        visitors = {r["day"]: r["n"] for r in await (await conn.execute(
            "SELECT day, count(*) AS n FROM visitors_daily WHERE day BETWEEN %s AND %s GROUP BY day", (a, b))).fetchall()}
        pages = await (await conn.execute(
            "SELECT path, sum(views) AS v FROM page_views_daily WHERE day BETWEEN %s AND %s GROUP BY path ORDER BY v DESC", (a, b))).fetchall()
        refs = await (await conn.execute(
            "SELECT source, sum(views) AS v FROM referrers_daily WHERE day BETWEEN %s AND %s GROUP BY source ORDER BY v DESC LIMIT 20", (a, b))).fetchall()
        devs = await (await conn.execute(
            "SELECT device, count(*) AS n FROM visitors_daily WHERE day BETWEEN %s AND %s GROUP BY device ORDER BY n DESC", (a, b))).fetchall()
        depth = await (await conn.execute(
            "SELECT avg(pages)::float AS p FROM visitors_daily WHERE day BETWEEN %s AND %s", (a, b))).fetchone()
    daily, d = [], a
    while d <= b:
        daily.append({"day": d.isoformat(), "views": int(views.get(d, 0)), "visitors": int(visitors.get(d, 0))})
        d += _td(days=1)
    total_v = sum(x["views"] for x in daily)
    groups: dict[str, int] = {}
    for r in pages:
        g = page_group(r["path"])
        groups[g] = groups.get(g, 0) + int(r["v"])
    return {
        "from": a.isoformat(), "to": b.isoformat(),
        "totals": {"views": total_v, "visitors": sum(x["visitors"] for x in daily),
                   "pages_per_visitor": round(depth["p"] or 0, 2)},
        "daily": daily,
        "top_pages": [{"path": r["path"], "group": page_group(r["path"]), "views": int(r["v"])} for r in pages[:50]],
        "groups": sorted(({"group": k, "views": v} for k, v in groups.items()), key=lambda x: -x["views"]),
        "referrers": [{"source": r["source"], "views": int(r["v"])} for r in refs],
        "devices": [{"device": r["device"], "visitors": int(r["n"])} for r in devs],
    }


@router.get("/analytics.csv")
async def analytics_csv(request: Request, days: int | None = Query(None, ge=1, le=730), start: date | None = Query(None, alias="from"),
                        end: date | None = Query(None, alias="to"), _: Admin = Depends(require("viewer"))):
    from fastapi.responses import Response as _R
    from ..analytics import page_group
    a, b = _range(days, start, end)
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT day, path, views FROM page_views_daily WHERE day BETWEEN %s AND %s ORDER BY day, views DESC", (a, b))).fetchall()
    lines = ["ngay,duong_dan,nhom_trang,luot_xem"] + [f"{r['day'].isoformat()},{r['path']},\"{page_group(r['path'])}\",{r['views']}" for r in rows]
    return _R("\ufeff" + "\n".join(lines), media_type="text/csv; charset=utf-8",
              headers={"Content-Disposition": f"attachment; filename=truy-cap-{a}-{b}.csv"})


# ===================== Thành viên (tài khoản người dùng công khai) =====================
def _member(r: dict) -> dict:
    return {"id": r["id"], "email": r["email"], "display_name": r["display_name"], "disabled": r["disabled"],
            "must_change_password": r["must_change_pw"],
            "locked": bool(r["locked_until"] and r["locked_until"].timestamp() > __import__("time").time()),
            "created_at": iso(r["created_at"]), "last_login_at": iso(r["last_login_at"]),
            "provinces": r.get("provinces", 0), "sets": r.get("sets", 0)}


@router.get("/members")
async def list_members(request: Request, q: str = "", limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                       _: Admin = Depends(require("editor"))):
    like = f"%{q.strip().lower()}%"
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT u.*, (SELECT count(*) FROM user_fav_provinces f WHERE f.user_id = u.id) AS provinces,
                      (SELECT count(*) FROM user_fav_sets s WHERE s.user_id = u.id) AS sets
                 FROM users u WHERE (%s = '%%%%' OR lower(u.email) LIKE %s OR lower(u.display_name) LIKE %s)
                ORDER BY u.created_at DESC LIMIT %s OFFSET %s""", (like, like, like, limit, offset))).fetchall()
        total = (await (await conn.execute("SELECT count(*) AS n FROM users")).fetchone())["n"]
    return {"items": [_member(r) for r in rows], "total": total}


class MemberPatch(BaseModel):
    reset_password: bool = False
    disabled: bool | None = None


@router.patch("/members/{member_id}")
async def patch_member(request: Request, member_id: int, body: MemberPatch, who: Admin = Depends(require("admin"))):
    import secrets
    from ..auth import hash_password
    async with request.app.state.pool.connection() as conn:
        u = await (await conn.execute("SELECT * FROM users WHERE id = %s FOR UPDATE", (member_id,))).fetchone()
        if not u:
            raise ApiError(404, "member_not_found", "Không có thành viên này")
        temp, changes = None, {}
        if body.reset_password:
            temp = "lv-" + secrets.token_urlsafe(6) + "9"
            await conn.execute("""UPDATE users SET password_hash = %s, must_change_pw = true, failed_logins = 0, locked_until = NULL
                                  WHERE id = %s""", (hash_password(temp), member_id))
            changes["reset_password"] = True
        if body.disabled is not None:
            await conn.execute("UPDATE users SET disabled = %s WHERE id = %s", (body.disabled, member_id))
            changes["disabled"] = body.disabled
        if body.reset_password or body.disabled:
            await conn.execute("UPDATE user_sessions SET revoked = true WHERE user_id = %s", (member_id,))
        await audit(conn, who.actor, "update_member", "users", str(member_id), {"email": u["email"]}, changes)
        u2 = await (await conn.execute("SELECT * FROM users WHERE id = %s", (member_id,))).fetchone()
    out = {"member": _member(u2)}
    if temp:
        out["temporary_password"] = temp
    return out


@router.delete("/members/{member_id}")
async def delete_member(request: Request, member_id: int, who: Admin = Depends(require("admin"))):
    async with request.app.state.pool.connection() as conn:
        u = await (await conn.execute("SELECT email FROM users WHERE id = %s", (member_id,))).fetchone()
        if not u:
            raise ApiError(404, "member_not_found", "Không có thành viên này")
        await conn.execute("DELETE FROM users WHERE id = %s", (member_id,))
        await audit(conn, who.actor, "delete_member", "users", str(member_id), {"email": u["email"]}, None)
    return {"ok": True}


# ===================== Tin nhắn liên hệ =====================
@router.get("/contacts")
async def list_contacts(request: Request, status: str = "", q: str = "", limit: int = Query(100, ge=1, le=300),
                        _: Admin = Depends(require("editor"))):
    cond, args = ["true"], []
    if status in ("new", "doing", "done", "spam"):
        cond.append("status = %s"); args.append(status)
    if q.strip():
        cond.append("(lower(email) LIKE %s OR lower(name) LIKE %s OR lower(message) LIKE %s)")
        like = f"%{q.strip().lower()}%"; args += [like, like, like]
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(f"SELECT * FROM contact_messages WHERE {' AND '.join(cond)} ORDER BY created_at DESC LIMIT %s",
                                          (*args, limit))).fetchall()
        counts = {r["status"]: r["n"] for r in await (await conn.execute(
            "SELECT status, count(*) AS n FROM contact_messages GROUP BY status")).fetchall()}
    return {"items": [{**{k: r[k] for k in ("id", "name", "email", "phone", "topic", "message", "page", "user_id", "status", "admin_note", "handled_by")},
                       "created_at": iso(r["created_at"]), "handled_at": iso(r["handled_at"])} for r in rows], "counts": counts}


class ContactPatch(BaseModel):
    status: str | None = Field(None, pattern=r"^(new|doing|done|spam)$")
    admin_note: str | None = Field(None, max_length=2000)


@router.patch("/contacts/{cid}")
async def patch_contact(request: Request, cid: int, body: ContactPatch, who: Admin = Depends(require("editor"))):
    async with request.app.state.pool.connection() as conn:
        r = await (await conn.execute("SELECT * FROM contact_messages WHERE id = %s FOR UPDATE", (cid,))).fetchone()
        if not r:
            raise ApiError(404, "not_found", "Không có tin nhắn này")
        await conn.execute("""UPDATE contact_messages SET status = coalesce(%s, status), admin_note = coalesce(%s, admin_note),
                              handled_by = %s, handled_at = now() WHERE id = %s""", (body.status, body.admin_note, who.actor, cid))
        await audit(conn, who.actor, "update_contact", "contact_messages", str(cid), {"status": r["status"]},
                    {k: v for k, v in body.model_dump().items() if v is not None})
    return {"ok": True}


# ===================== Tin tức =====================
def _jv(v):
    """Giá trị cột -> JSON (datetime theo giờ Việt Nam, date dạng ISO)."""
    from datetime import datetime
    if isinstance(v, datetime):
        return iso(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def _row_out(r: dict) -> dict:
    return {k: _jv(v) for k, v in r.items()}


NEWS_LIST_COLS = ("id, kind, topic, dedupe_key, slug, title, summary, region_code, ref_date, source_name, source_url, feed_code, "
                  "published_at, updated_at, hidden, hidden_at")


@router.get("/news")
async def list_news(request: Request, kind: str = "", hidden: bool | None = None, q: str = "",
                    limit: int = Query(50, ge=1, le=200), _: Admin = Depends(require("viewer"))):
    cond, args = ["true"], []
    if kind in ("auto", "external"):
        cond.append("kind = %s"); args.append(kind)
    if hidden is not None:
        cond.append("hidden = %s"); args.append(hidden)
    if q.strip():
        cond.append("lower(title) LIKE %s"); args.append(f"%{q.strip().lower()}%")
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            f"SELECT {NEWS_LIST_COLS} FROM news_articles WHERE {' AND '.join(cond)} ORDER BY published_at DESC, id DESC LIMIT %s",
            (*args, limit))).fetchall()
    return {"items": [_row_out(r) for r in rows]}


class NewsPatch(BaseModel):
    hidden: bool


@router.patch("/news/{news_id}")
async def patch_news(request: Request, news_id: int, body: NewsPatch, who: Admin = Depends(require("editor"))):
    async with request.app.state.pool.connection() as conn:
        r = await (await conn.execute("SELECT * FROM news_articles WHERE id = %s FOR UPDATE", (news_id,))).fetchone()
        if not r:
            raise ApiError(404, "not_found", "Không có bài tin này")
        await conn.execute("UPDATE news_articles SET hidden = %s, hidden_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s",
                           (body.hidden, body.hidden, news_id))
        await audit(conn, who.actor, "hide_news" if body.hidden else "unhide_news", "news_articles", str(news_id),
                    {"hidden": r["hidden"], "title": r["title"]}, {"hidden": body.hidden})
    return {"id": news_id, "hidden": body.hidden}


@router.post("/news/sweep")
async def sweep_news(request: Request, who: Admin = Depends(require("admin"))):
    from datetime import datetime
    from ..news.service import sweep
    n = await sweep(request.app.state.pool, datetime.now(VN_TZ).date())
    async with request.app.state.pool.connection() as conn:
        await audit(conn, who.actor, "news_sweep", "news_articles", "-", None, {"written": n})
    return {"written": n}


@router.get("/news-feeds")
async def list_news_feeds(request: Request, _: Admin = Depends(require("viewer"))):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute("SELECT * FROM news_feeds ORDER BY code")).fetchall()
    return {"items": [_row_out(r) for r in rows]}


class NewsFeedPatch(BaseModel):
    enabled: bool | None = None
    legal_approved: bool | None = None
    include_pattern: str | None = Field(None, max_length=300)


@router.patch("/news-feeds/{code}")
async def patch_news_feed(request: Request, code: str, body: NewsFeedPatch, who: Admin = Depends(require("admin"))):
    import re
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k == "include_pattern" or v is not None}
    if not changes:
        raise ApiError(400, "invalid_param", "Không có thay đổi")
    if "include_pattern" in changes:
        changes["include_pattern"] = (changes["include_pattern"] or "").strip() or None
        if changes["include_pattern"]:
            try:
                re.compile(changes["include_pattern"])
            except re.error:
                raise ApiError(400, "invalid_param", "include_pattern không phải biểu thức chính quy hợp lệ")
    async with request.app.state.pool.connection() as conn:
        r = await (await conn.execute("SELECT * FROM news_feeds WHERE code = %s FOR UPDATE", (code,))).fetchone()
        if not r:
            raise ApiError(404, "not_found", "Không có nguồn tin này")
        legal = changes.get("legal_approved", r["legal_approved"])
        if changes.get("enabled") is True and not legal:
            raise ApiError(409, "legal_not_approved",
                           "Nguồn chưa được duyệt pháp lý (giấy phép dùng lại RSS). Duyệt trước khi bật.")
        if not legal and "enabled" not in changes and r.get("enabled"):
            changes["enabled"] = False   # thu hồi duyệt pháp lý thì tự tắt nguồn
        sets, args = [], []
        for k, v in changes.items():
            sets.append(f"{k} = %s"); args.append(v)
        await conn.execute(f"UPDATE news_feeds SET {', '.join(sets)} WHERE code = %s", (*args, code))
        await audit(conn, who.actor, "update_news_feed", "news_feeds", code, {k: r.get(k) for k in changes}, changes)
    return {"code": code, "updated": list(changes)}


# ===================== Facebook Page =====================
ALLOWED_FB_REGIONS = {"mb", "mn", "mt", "vl", "mega", "lotto", "max3d", "max3dpro", "dt123", "tt4", "dt6x36"}


def _req_settings(request: Request):
    return getattr(request.app.state, "settings", None) or get_settings()


@router.get("/facebook")
async def get_facebook_admin(request: Request, limit: int = Query(50, ge=1, le=200), _: Admin = Depends(require("viewer"))):
    from ..facebook.reels import ffmpeg_available
    from ..facebook.service import load_config, mask_token
    s = _req_settings(request)
    async with request.app.state.pool.connection() as conn:
        cfg = await load_config(conn, s)
        posts = await (await conn.execute(
            """SELECT fp.draw_id, fp.region_code, fp.province_code, fp.draw_date, fp.version, fp.status,
                      fp.fb_post_id, fp.attempts, fp.last_error, fp.posted_at, fp.updated_at, p.name AS pname
                 FROM facebook_posts fp
                 LEFT JOIN provinces p ON p.code = fp.province_code
                ORDER BY fp.updated_at DESC, fp.draw_id DESC LIMIT %s""",
            (limit,),
        )).fetchall()
        reels = await (await conn.execute(
            """SELECT fp.draw_id, fp.region_code, fp.province_code, fp.draw_date, fp.version, fp.status,
                      fp.fb_post_id, fp.attempts, fp.last_error, fp.posted_at, fp.updated_at, p.name AS pname
                 FROM facebook_reels fp
                 LEFT JOIN provinces p ON p.code = fp.province_code
                ORDER BY fp.updated_at DESC, fp.draw_id DESC LIMIT %s""",
            (limit,),
        )).fetchall()
        recent_draws = await (await conn.execute(
            """SELECT d.id, d.region_code, d.draw_date, p.name AS pname
                 FROM lottery_draws d JOIN provinces p ON p.code = d.province_code
                WHERE d.current_version IS NOT NULL AND p.game NOT IN ('keno', 'bingo18')
                ORDER BY d.draw_date DESC, d.published_at DESC NULLS LAST LIMIT 20"""
        )).fetchall()
    return {
        "config": {
            "enabled": cfg.enabled,
            "page_id": cfg.page_id,
            "page_name": cfg.page_name,
            "has_token": bool(cfg.page_access_token),
            "token_masked": mask_token(cfg.page_access_token),
            "regions": list(cfg.regions),
            "with_image": cfg.with_image,
            "include_loto": cfg.include_loto,
            "footer_note": cfg.footer_note,
            "reels_enabled": cfg.reels_enabled,
            "reels_regions": list(cfg.reels_regions),
            "reels_music": bool(cfg.reels_music),
            "ffmpeg_ok": ffmpeg_available(cfg.ffmpeg_path),
        },
        "posts": [_row_out(r) for r in posts],
        "reels": [_row_out(r) for r in reels],
        "recent_draws": [_row_out(r) for r in recent_draws],
    }


class FacebookConfigPatch(BaseModel):
    enabled: bool | None = None
    page_id: str | None = Field(None, max_length=120)
    page_name: str | None = Field(None, max_length=200)
    page_access_token: str | None = Field(None, max_length=1000)
    clear_token: bool = False
    regions: list[str] | None = None
    with_image: bool | None = None
    include_loto: bool | None = None
    footer_note: str | None = Field(None, max_length=1000)
    reels_enabled: bool | None = None
    reels_regions: list[str] | None = None


def _clean_regions(regions: list[str] | None) -> list[str] | None:
    if regions is None:
        return None
    cleaned = [r.strip().lower() for r in regions if r.strip()]
    invalid = [r for r in cleaned if r not in ALLOWED_FB_REGIONS]
    if invalid:
        raise ApiError(400, "invalid_param", f"Miền không hợp lệ: {', '.join(invalid)}")
    if not cleaned:
        raise ApiError(400, "invalid_param", "Cần chọn ít nhất một miền/loại xổ số")
    return cleaned


@router.patch("/facebook")
async def patch_facebook_config(request: Request, body: FacebookConfigPatch, who: Admin = Depends(require("admin"))):
    from ..facebook.service import load_config
    s = _req_settings(request)
    cleaned_regions = _clean_regions(body.regions)
    reels_regions = _clean_regions(body.reels_regions)

    async with request.app.state.pool.connection() as conn:
        await conn.execute("INSERT INTO facebook_config (id) VALUES (1) ON CONFLICT DO NOTHING")
        cur_row = await (await conn.execute("SELECT * FROM facebook_config WHERE id = 1 FOR UPDATE")).fetchone()
        sets = ["updated_at = now()"]
        args: list = []
        audit_after: dict = {}

        if body.enabled is not None:
            sets.append("enabled = %s"); args.append(body.enabled); audit_after["enabled"] = body.enabled
        if body.page_id is not None:
            pid = body.page_id.strip()
            sets.append("page_id = %s"); args.append(pid); audit_after["page_id"] = pid
        if body.page_name is not None:
            pname = body.page_name.strip()
            sets.append("page_name = %s"); args.append(pname); audit_after["page_name"] = pname
        if body.clear_token:
            sets.append("page_access_token = ''"); audit_after["token"] = "cleared"
        elif body.page_access_token is not None and body.page_access_token.strip():
            sets.append("page_access_token = %s"); args.append(body.page_access_token.strip()); audit_after["token"] = "updated"
        if cleaned_regions is not None:
            sets.append("regions = %s"); args.append(cleaned_regions); audit_after["regions"] = cleaned_regions
        if body.with_image is not None:
            sets.append("with_image = %s"); args.append(body.with_image); audit_after["with_image"] = body.with_image
        if body.include_loto is not None:
            sets.append("include_loto = %s"); args.append(body.include_loto); audit_after["include_loto"] = body.include_loto
        if body.footer_note is not None:
            note = body.footer_note.strip()
            sets.append("footer_note = %s"); args.append(note); audit_after["footer_note"] = note
        if body.reels_enabled is not None:
            sets.append("reels_enabled = %s"); args.append(body.reels_enabled); audit_after["reels_enabled"] = body.reels_enabled
        if reels_regions is not None:
            sets.append("reels_regions = %s"); args.append(reels_regions); audit_after["reels_regions"] = reels_regions

        await conn.execute(f"UPDATE facebook_config SET {', '.join(sets)} WHERE id = 1", tuple(args))
        cfg = await load_config(conn, s)
        if (cfg.enabled or cfg.reels_enabled) and not cfg.has_credentials:
            raise ApiError(400, "invalid_param", "Cần nhập Page ID và Page Access Token trước khi bật tự động đăng")
        await audit(conn, who.actor, "update_facebook", "facebook_config", "1",
                    {"enabled": cur_row["enabled"], "page_id": cur_row["page_id"]} if cur_row else None, audit_after)
    return {"ok": True}


class FacebookTestIn(BaseModel):
    page_id: str | None = None
    page_access_token: str | None = None


@router.post("/facebook/test")
async def test_facebook_connection(request: Request, body: FacebookTestIn, who: Admin = Depends(require("admin"))):
    from ..collector.context import make_http
    from ..facebook.service import FacebookApiError, load_config, verify_page_token
    s = _req_settings(request)
    async with request.app.state.pool.connection() as conn:
        cfg = await load_config(conn, s)
    pid = (body.page_id or "").strip() or cfg.page_id
    tok = (body.page_access_token or "").strip() or cfg.page_access_token
    if not pid or not tok:
        raise ApiError(400, "invalid_param", "Cần nhập Page ID và Page Access Token để kiểm tra")

    http = getattr(getattr(request.app.state, "collector", None), "http", None) or getattr(request.app.state, "http", None)
    try:
        if http is not None:
            info = await verify_page_token(http, pid, tok, s.facebook_api_version)
        else:
            async with make_http(s) as client:
                info = await verify_page_token(client, pid, tok, s.facebook_api_version)
    except FacebookApiError as e:
        raise ApiError(400, "facebook_error", str(e))

    if info.get("name"):
        async with request.app.state.pool.connection() as conn:
            await conn.execute(
                "UPDATE facebook_config SET page_name = %s, updated_at = now() WHERE id = 1 AND (page_id = %s OR page_id = '')",
                (info["name"], pid),
            )
    return {"ok": True, "page": info}


@router.get("/facebook/preview/{draw_id}.png")
async def preview_facebook_png(request: Request, draw_id: str, _: Admin = Depends(require("viewer"))):
    from fastapi.responses import Response
    from ..facebook.image import render_ticket_png
    from ..facebook.service import load_config, load_draw_with_prizes
    s = _req_settings(request)
    async with request.app.state.pool.connection() as conn:
        cfg = await load_config(conn, s)
        draw, prizes = await load_draw_with_prizes(conn, draw_id)
    if not draw or not prizes:
        raise ApiError(404, "draw_not_found", "Kỳ quay chưa tồn tại hoặc chưa được công bố")
    png = render_ticket_png(draw["region_code"], draw, prizes, site_name=s.site_name, site_url=s.site_url, include_loto=cfg.include_loto)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/facebook/preview/{draw_id}")
async def preview_facebook_caption(request: Request, draw_id: str, _: Admin = Depends(require("viewer"))):
    from ..facebook.format import format_caption
    from ..facebook.service import load_config, load_draw_with_prizes
    s = _req_settings(request)
    async with request.app.state.pool.connection() as conn:
        cfg = await load_config(conn, s)
        draw, prizes = await load_draw_with_prizes(conn, draw_id)
    if not draw or not prizes:
        raise ApiError(404, "draw_not_found", "Kỳ quay chưa tồn tại hoặc chưa được công bố")
    caption = format_caption(
        s.site_url, draw["region_code"], draw, prizes,
        include_loto=cfg.include_loto, footer_note=cfg.footer_note, site_name=s.site_name,
    )
    return {"draw_id": draw_id, "caption": caption, "image_url": f"/v1/admin/facebook/preview/{draw_id}.png"}


@router.get("/facebook/reel-preview/{draw_id}.png")
async def preview_reel_frame(request: Request, draw_id: str, _: Admin = Depends(require("viewer"))):
    """Khung hình dọc của video Reels (xem nhanh, không dựng video)."""
    from fastapi.responses import Response
    from ..facebook.reels import render_reel_frame
    from ..facebook.service import load_draw_with_prizes
    s = _req_settings(request)
    async with request.app.state.pool.connection() as conn:
        draw, prizes = await load_draw_with_prizes(conn, draw_id)
    if not draw or not prizes:
        raise ApiError(404, "draw_not_found", "Kỳ quay chưa tồn tại hoặc chưa được công bố")
    png = render_reel_frame(draw["region_code"], draw, prizes, site_name=s.site_name, site_url=s.site_url)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


async def _manual_post(request: Request, draw_id: str, who: Admin, kind: str):
    from ..collector.context import make_http
    from ..facebook.service import post_draw, post_reel
    fn = post_draw if kind == "photo" else post_reel
    s = _req_settings(request)
    http = getattr(getattr(request.app.state, "collector", None), "http", None) or getattr(request.app.state, "http", None)
    if http is not None:
        res = await fn(request.app.state.pool, http, s, draw_id, force=True)
    else:
        async with make_http(s) as client:
            res = await fn(request.app.state.pool, client, s, draw_id, force=True)
    async with request.app.state.pool.connection() as conn:
        await audit(conn, who.actor, "facebook_post" if kind == "photo" else "facebook_reel", "lottery_draws",
                    draw_id, None, {"status": res.get("status"), "fb_post_id": res.get("fb_post_id")})
    if res.get("status") == "posted":
        return res
    reason_map = {
        "not_configured": "Chưa cấu hình Page ID và Page Access Token",
        "unpublished": "Kỳ quay này chưa có kết quả công bố",
        "skip_game": "Trò chơi quay liên tục không hỗ trợ đăng bài lẻ",
    }
    msg = res.get("error") or reason_map.get(res.get("reason") or "", "Không đăng được lên Facebook Page")
    raise ApiError(400, "facebook_error", msg)


@router.post("/facebook/post/{draw_id}")
async def post_facebook_manual(request: Request, draw_id: str, who: Admin = Depends(require("editor"))):
    return await _manual_post(request, draw_id, who, "photo")


@router.post("/facebook/reel/{draw_id}")
async def post_facebook_reel_manual(request: Request, draw_id: str, who: Admin = Depends(require("editor"))):
    return await _manual_post(request, draw_id, who, "reel")

