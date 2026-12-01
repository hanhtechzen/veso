"""Lệnh quản trị: python -m xs247.cli <lệnh>

  migrate                         Tạo/cập nhật bảng
  plan --date 2026-10-29          Lập kỳ quay dự kiến của một ngày
  collect --draw ID | --date D    Chạy một lượt tải từ các nguồn đang bật
  simulate-live --draw ID         Giả lập buổi quay trực tiếp từ tệp mẫu (để thử SSE)
  sources                         Liệt kê nguồn dữ liệu và trạng thái
  probe-source CODE --draw ID     Thử tải và đọc một kỳ từ một nguồn, KHÔNG lưu gì (để kiểm tra bộ cào)
  source-enable CODE              Duyệt và bật một nguồn (ghi nhật ký)
  source-disable CODE             Tắt một nguồn
  create-admin --username U --name "Tên" [--role admin] [--password P]
                                  Tạo tài khoản quản trị (không có --password: tạo mật khẩu tạm, bắt đổi khi đăng nhập)
  backfill --region mn --days 120 Tải bù kết quả các ngày đã qua từ các nguồn đang bật
  forecast                        Tạo dự báo cho các kỳ sắp quay và chấm các dự báo đã có kết quả
  doctor                          Tự kiểm tra cấu hình, dữ liệu và bảo mật
  feed [--game keno] [--pages 1]  Đọc kết quả theo dòng (Keno, Bingo18, Lotto 5/35, Max 3D); nhiều trang để tải bù
  probe-feed GAME                 Thử đọc một trang kết quả của trò chơi, KHÔNG lưu gì
  backtest --region mb [--province mb] [--last 365] [--k 10]
                                  Kiểm thử lùi các mô hình trên dữ liệu trong cơ sở dữ liệu
  fb-test                         Kiểm tra kết nối Page ID & Page Access Token với Facebook
  fb-post --draw ID [--dry-run] [--out kq.png]
                                  Đăng ngay một kỳ quay lên Facebook Page (hoặc xuất thử ảnh vé dò)
  fb-reel --draw ID [--dry-run] [--out reel.mp4]
                                  Đăng ngay video Reels của một kỳ (hoặc chỉ dựng thử video)
  indexnow-key                    In một khóa IndexNow ngẫu nhiên để dán vào INDEXNOW_KEY trong .env
  indexnow-submit (--draw ID | URL ...)
                                  Báo IndexNow các trang của một kỳ quay hoặc các đường dẫn tùy ý
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import date
from pathlib import Path

from redis.asyncio import Redis

from .collector.context import Ctx, make_http
from .collector.live import collect_draws, flush_alerts, pending_draws
from .collector.pipeline import get_draw, ingest
from .collector.planner import plan_day
from .config import get_settings
from .db import load_structure, make_pool, migrate
from .events import relay_once


async def _with_ctx(fn):
    s = get_settings()
    pool = make_pool(s.database_url, max_size=5)
    await pool.open(wait=True)
    ctx = Ctx(s, pool, make_http(s))
    try:
        return await fn(ctx)
    finally:
        await ctx.http.aclose()
        await pool.close()


async def cmd_plan(day: date) -> None:
    async def run(ctx):
        async with ctx.pool.connection() as conn:
            n = await plan_day(conn, day)
        print(f"Đã lập {n} kỳ quay dự kiến cho {day}")
    await _with_ctx(run)


async def cmd_collect(draw: str | None, day: date | None) -> None:
    async def run(ctx):
        if day:
            async with ctx.pool.connection() as conn:
                await plan_day(conn, day)
        draws = await pending_draws(ctx, day=day, draw_ids=[draw] if draw else None, include_published=bool(draw))
        print(f"Tải {len(draws)} kỳ quay...")
        await collect_draws(ctx, draws)
        async with ctx.pool.connection() as conn:
            for d in draws:
                row = await get_draw(conn, d["id"])
                print(f"  {row['id']}: {row['status']} (phiên bản {row['current_version']})")
    await _with_ctx(run)


async def cmd_simulate(draw_id: str, interval: float) -> None:
    async def run(ctx):
        s = ctx.settings
        f = Path(s.fixture_dir) / f"{draw_id}.json"
        full = json.loads(f.read_text(encoding="utf-8"))["prizes"]
        redis = Redis.from_url(s.redis_url)
        try:
            async with ctx.pool.connection() as conn:
                d = await get_draw(conn, draw_id)
                if not d:
                    print("Chưa có kỳ quay này. Chạy 'plan --date' trước."); return
                if d["current_version"] is not None:
                    print("Kỳ này đã công bố; giả lập vẫn phát số nhưng không tạo phiên bản mới.")
                structure = await load_structure(conn, d["region_code"], d["draw_date"])
            order = [p.code for p in structure.prizes]
            if "db" in order:  # giải đặc biệt quay cuối
                order = [c for c in order if c != "db"] + ["db"]
            partial: dict[str, list[str]] = {}
            for code in order:
                for n in full.get(code, []):
                    partial.setdefault(code, []).append(n)
                    async with ctx.pool.connection() as conn:
                        await ingest(conn, s, draw_id, "fixture-a", partial)
                    await relay_once(ctx.pool, redis)
                    print(f"  {code}: {n}")
                    await asyncio.sleep(interval)
            async with ctx.pool.connection() as conn:
                out = await ingest(conn, s, draw_id, "fixture-b", full)
            ctx.alerts.extend(out["alerts"])
            await relay_once(ctx.pool, redis)
            await flush_alerts(ctx)
            async with ctx.pool.connection() as conn:
                row = await get_draw(conn, draw_id)
            print(f"Xong: {draw_id} -> {row['status']} (phiên bản {row['current_version']})")
        finally:
            await redis.aclose()
    await _with_ctx(run)


async def cmd_sources() -> None:
    async def run(ctx):
        async with ctx.pool.connection() as conn:
            rows = await (await conn.execute("SELECT * FROM data_sources ORDER BY priority, code")).fetchall()
        print(f"{'Mã':<18}{'Loại':<12}{'Miền':<10}{'Duyệt':<8}{'Bật':<6}Tên")
        for r in rows:
            print(f"{r['code']:<18}{r['kind']:<12}{','.join(r['regions']) or 'tất cả':<10}"
                  f"{'có' if r['legal_approved'] else 'chưa':<8}{'có' if r['enabled'] else 'tắt':<6}{r['name']}")
    await _with_ctx(run)


async def cmd_probe(code: str, draw_id: str) -> None:
    from .collector.probe import probe

    async def run(ctx):
        r = await probe(ctx, code, draw_id)
        if r.get("url"):
            print(f"URL:        {r['url']}\nHTTP:       {r['http_status']}\nDung lượng: {r['bytes']} byte")
        if r.get("error"):
            print(("LỖI: " if "Lỗi" in r["error"] or "Không có" in r["error"] else "") + r["error"]); return
        for p in r["prizes"]:
            print(f"  {p['name']:<14}{' '.join(p['numbers']) or '(chưa có)'}")
        print("Đủ giải:    " + ("có" if r["complete"] else "chưa"))
        print("Kiểm tra:   " + ("hợp lệ" if not r["errors"] else "; ".join(r["errors"])))
        if r.get("meta"):
            print(f"Thông tin:  {r['meta']}")
    await _with_ctx(run)


async def cmd_source_toggle(code: str, enable: bool) -> None:
    from .audit import audit

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            r = await (await conn.execute("SELECT * FROM data_sources WHERE code = %s FOR UPDATE", (code,))).fetchone()
            if not r:
                print(f"Không có nguồn {code}"); return
            if enable:
                await conn.execute("UPDATE data_sources SET legal_approved = true, enabled = true WHERE code = %s", (code,))
            else:
                await conn.execute("UPDATE data_sources SET enabled = false WHERE code = %s", (code,))
            await audit(conn, "cli", "enable_source" if enable else "disable_source", "data_sources", code,
                        {"legal_approved": r["legal_approved"], "enabled": r["enabled"]},
                        {"legal_approved": True if enable else r["legal_approved"], "enabled": enable})
        print(f"Đã {'bật' if enable else 'tắt'} nguồn {code}.")
    await _with_ctx(run)


async def cmd_create_admin(username: str, name: str, role: str, password: str | None) -> None:
    import secrets

    from .audit import audit
    from .auth import hash_password, password_problem

    must_change = password is None
    if password is None:
        password = secrets.token_urlsafe(9) + "A1"
    elif password_problem(password):
        print(password_problem(password)); return

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            ex = await (await conn.execute("SELECT id FROM admin_users WHERE username = %s", (username,))).fetchone()
            if ex:
                await conn.execute("UPDATE admin_users SET password_hash = %s, must_change_pw = %s, role = %s, active = true, "
                                   "failed_logins = 0, locked_until = NULL, totp_enabled = false, totp_secret = NULL WHERE id = %s",
                                   (hash_password(password), must_change, role, ex["id"]))
                await audit(conn, "cli", "reset_user", "admin_users", str(ex["id"]), None, {"role": role})
                print(f"Đã đặt lại mật khẩu cho {username} và tắt xác thực hai lớp (bật lại trong Tài khoản của tôi).")
            else:
                r = await (await conn.execute(
                    "INSERT INTO admin_users (username, display_name, role, password_hash, must_change_pw) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id", (username, name, role, hash_password(password), must_change))).fetchone()
                await audit(conn, "cli", "create_user", "admin_users", str(r["id"]), None, {"username": username, "role": role})
                print(f"Đã tạo tài khoản {username} ({role}).")
        if must_change:
            print(f"Mật khẩu tạm: {password}\nĐăng nhập tại /admin.html, hệ thống sẽ yêu cầu đổi mật khẩu.")
    await _with_ctx(run)


async def cmd_backfill(region: str, days: int) -> None:
    from datetime import timedelta

    from .config import VN_TZ
    from datetime import datetime

    async def run(ctx):
        today = datetime.now(VN_TZ).date()
        start = today - timedelta(days=days)
        async with ctx.pool.connection() as conn:
            d = start
            while d <= today:
                await plan_day(conn, d)
                d += timedelta(days=1)
        draws = await pending_draws(ctx, region=region, since=start)
        print(f"{len(draws)} kỳ {region} chưa có kết quả từ {start}. Bắt đầu tải (tôn trọng giới hạn tần suất)...")
        for i in range(0, len(draws), 10):
            await collect_draws(ctx, draws[i:i + 10])
            print(f"  đã xử lý {min(i + 10, len(draws))}/{len(draws)}")
        left = await pending_draws(ctx, region=region, since=start)
        print(f"Xong. Còn {len(left)} kỳ chưa có kết quả (ngày nghỉ, nguồn chưa có, hoặc chờ quản trị duyệt).")
    await _with_ctx(run)


async def cmd_forecast() -> None:
    from .forecast.service import evaluate_pending, generate_upcoming

    async def run(ctx):
        made = await generate_upcoming(ctx.pool)
        done = await evaluate_pending(ctx.pool)
        print(f"Tạo {made} dự báo mới, chấm {done} dự báo.")
    await _with_ctx(run)


async def cmd_backtest(region: str, province: str | None, last: int, k: int | None) -> None:
    from datetime import date as _d

    from .forecast.service import K_VALUES, backtest, load_history

    from .domain.games import REGION_PROVINCE
    province = province or REGION_PROVINCE.get(region)
    if not province:
        print("Cần --province cho miền này (ví dụ --province tp-hcm)"); return

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            days, draws, game = await load_history(conn, province, _d(9999, 1, 1))
        kk = k or (K_VALUES[game][0] if len(K_VALUES[game]) == 1 else 10)
        if kk not in K_VALUES[game]:
            print(f"k phải là một trong {K_VALUES[game]}"); return
        print(f"{province}: {len(draws)} kỳ trong cơ sở dữ liệu, kiểm thử {min(last, len(draws) - 1)} kỳ gần nhất, K = {kk}")
        res = backtest(draws, game, region, last, kk, province=province)
        print(f"{'Mô hình':<10}{'Số kỳ':>7}{'Precision':>11}{'Ngẫu nhiên':>12}{'Chênh lệch':>18}  Kết luận")
        verdict = {"better": "tốt hơn ngẫu nhiên", "worse": "kém hơn ngẫu nhiên", "no_difference": "không khác biệt",
                   "insufficient": "chưa đủ kỳ để kết luận"}
        for mid, r in res.items():
            if not r.get("n"):
                print(f"{mid:<10}  chưa đủ dữ liệu"); continue
            print(f"{mid:<10}{r['n']:>7}{r['precision']:>11.2%}{r['baseline_precision']:>12.2%}"
                  f"{r['diff'] * 100:>+10.2f} ±{r['ci95'] * 100:.2f} điểm %  {verdict[r['verdict']]}"
                  + (f"  Brier {r['brier']:.4f} / đều {r['brier_uniform']:.4f}" if r.get('brier') else ""))
    await _with_ctx(run)


async def cmd_doctor() -> int:
    from .doctor import BAD, WARN, run_checks

    async def run(ctx):
        rows = await run_checks(ctx)
        for lvl, area, msg in rows:
            print(f"{lvl} {area:<14}{msg}")
        bad = sum(1 for r in rows if r[0] == BAD)
        warn = sum(1 for r in rows if r[0] == WARN)
        print(f"\nKết quả: {bad} lỗi, {warn} cảnh báo. (OK = ổn, !! = nên xem lại, XX = cần sửa)")
        return 1 if bad else 0
    return await _with_ctx(run)


async def cmd_feed(game: str | None, pages: int) -> None:
    from .collector.feed import run_feed

    async def run(ctx):
        res = await run_feed(ctx, game, pages=pages, force=True)
        if not res:
            print("Không có nguồn theo dòng nào đang bật. Bật bằng: source-enable vietlott-keno (hoặc vietlott-lotto535...).")
        for g, (n, k) in res.items():
            print(f"{g}: {n} kỳ mới, {k} kỳ đã có")
    await _with_ctx(run)


async def cmd_probe_feed(game: str) -> None:
    from .sources.vietlott_feed import VietlottFeedAdapter

    async def run(ctx):
        ad = VietlottFeedAdapter(f"probe-{game}", {"game": game, "respect_robots": True}, ctx.settings)
        try:
            res, rows = await ad.fetch_page(ctx.http, 0)
        except Exception as e:  # noqa: BLE001
            print(f"LỖI: {type(e).__name__}: {e}"); return
        print(f"URL:  {res.url}\nHTTP: {res.status}\nĐọc được {len(rows)} kỳ")
        for r in rows[:5]:
            print(f"  {r.day:%d/%m/%Y} kỳ {r.seq}: " + "; ".join(f"{k}={' '.join(v)}" for k, v in r.prizes.items()))
    await _with_ctx(run)


async def cmd_fb_test() -> int:
    from .facebook.service import FacebookApiError, load_config, verify_page_token

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            cfg = await load_config(conn, ctx.settings)
        if not cfg.has_credentials:
            print("Chưa cấu hình FACEBOOK_PAGE_ID và FACEBOOK_PAGE_ACCESS_TOKEN (trong .env hoặc /admin.html).")
            return 1
        try:
            info = await verify_page_token(ctx.http, cfg.page_id, cfg.page_access_token, cfg.api_version)
        except FacebookApiError as e:
            print(f"LỖI: {e}")
            return 1
        print(f"Kết nối thành công!\n  Page ID:   {info['id']}\n  Tên Page:  {info['name']}")
        if info.get("link"):
            print(f"  Đường dẫn: {info['link']}")
        print(f"  Trạng thái tự động đăng: {'ĐANG BẬT' if cfg.enabled else 'Đang tắt'} (miền: {', '.join(cfg.regions)})")
        return 0
    return await _with_ctx(run)


async def cmd_fb_post(draw_id: str, dry_run: bool, out_path: str | None) -> int:
    from .facebook.format import format_caption
    from .facebook.image import render_ticket_png
    from .facebook.service import load_config, load_draw_with_prizes, post_draw

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            cfg = await load_config(conn, ctx.settings)
            draw, prizes = await load_draw_with_prizes(conn, draw_id)
        if not draw or not prizes:
            print(f"Kỳ {draw_id} chưa tồn tại hoặc chưa công bố kết quả.")
            return 1
        caption = format_caption(
            ctx.settings.site_url, draw["region_code"], draw, prizes,
            include_loto=cfg.include_loto, footer_note=cfg.footer_note, site_name=ctx.settings.site_name,
        )
        if out_path:
            png = render_ticket_png(
                draw["region_code"], draw, prizes,
                site_name=ctx.settings.site_name, site_url=ctx.settings.site_url, include_loto=cfg.include_loto,
            )
            Path(out_path).write_bytes(png)
            print(f"Đã lưu ảnh vé dò ({len(png):,} byte) tại: {out_path}")
        if dry_run:
            print("\n--- NỘI DUNG BÀI ĐĂNG ---\n" + caption)
            return 0
        res = await post_draw(ctx.pool, ctx.http, ctx.settings, draw_id, force=True)
        if res["status"] == "posted":
            print(f"Đã đăng thành công {draw_id} lên Facebook Page! Mã bài: {res.get('fb_post_id') or '(ok)'}")
            return 0
        print(f"Không đăng được ({res['status']}): {res.get('error') or res.get('reason')}")
        return 1
    return await _with_ctx(run)


async def cmd_fb_reel(draw_id: str, dry_run: bool, out_path: str | None) -> int:
    from .facebook.reels import ReelBuildError, build_reel_mp4, format_reel_caption, render_reel_frame
    from .facebook.service import load_config, load_draw_with_prizes, post_reel

    async def run(ctx):
        async with ctx.pool.connection() as conn:
            cfg = await load_config(conn, ctx.settings)
            draw, prizes = await load_draw_with_prizes(conn, draw_id)
        if not draw or not prizes:
            print(f"Kỳ {draw_id} chưa tồn tại hoặc chưa công bố kết quả.")
            return 1
        s = ctx.settings
        if out_path or dry_run:
            print("--- MÔ TẢ REELS ---\n" + format_reel_caption(s.site_url, draw["region_code"], draw, prizes,
                                                                 site_name=s.site_name, footer_note=cfg.footer_note))
        if out_path:
            frame = render_reel_frame(draw["region_code"], draw, prizes, site_name=s.site_name, site_url=s.site_url)
            try:
                mp4 = await build_reel_mp4(frame, seconds=cfg.reels_seconds, music_path=cfg.reels_music,
                                           ffmpeg=cfg.ffmpeg_path)
            except ReelBuildError as e:
                print(f"LỖI: {e}")
                return 1
            Path(out_path).write_bytes(mp4)
            print(f"Đã lưu video ({len(mp4):,} byte) tại: {out_path}")
        if dry_run:
            return 0
        res = await post_reel(ctx.pool, ctx.http, s, draw_id, force=True)
        if res["status"] == "posted":
            print(f"Đã đăng Reels {draw_id} lên Facebook Page! Mã video: {res.get('fb_post_id') or '(ok)'}")
            return 0
        print(f"Không đăng được ({res['status']}): {res.get('error') or res.get('reason')}")
        return 1
    return await _with_ctx(run)


async def cmd_indexnow_submit(draw_id: str | None, urls: list[str]) -> int:
    from .facebook.service import load_draw_with_prizes
    from .seo import indexnow

    async def run(ctx):
        s = ctx.settings
        if not indexnow.enabled(s):
            print("Chưa bật IndexNow: cần INDEXNOW_KEY hợp lệ (lệnh indexnow-key) và SITE_URL là tên miền thật.")
            return 1
        todo = list(urls)
        if draw_id:
            async with ctx.pool.connection() as conn:
                draw, _ = await load_draw_with_prizes(conn, draw_id)
            if not draw:
                print(f"Kỳ {draw_id} chưa tồn tại hoặc chưa công bố kết quả.")
                return 1
            todo += indexnow.urls_for_draw(s.site_url, draw)
        if not todo:
            print("Cần --draw ID hoặc ít nhất một đường dẫn.")
            return 1
        try:
            code = await indexnow.submit(ctx.http, s, todo)
        except indexnow.IndexNowError as e:
            print(f"LỖI: {e}")
            return 1
        if code == 0:
            print(f"Không có đường dẫn nào thuộc {indexnow.public_host(s.site_url)} để gửi.")
            return 1
        print(f"IndexNow đã nhận (HTTP {code}):\n  " + "\n  ".join(dict.fromkeys(todo)))
        return 0
    return await _with_ctx(run)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="xs247")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    sp = sub.add_parser("plan"); sp.add_argument("--date", required=True, type=date.fromisoformat)
    sc = sub.add_parser("collect"); sc.add_argument("--draw"); sc.add_argument("--date", type=date.fromisoformat)
    ss = sub.add_parser("simulate-live"); ss.add_argument("--draw", required=True); ss.add_argument("--interval", type=float, default=1.5)
    sub.add_parser("sources")
    sq = sub.add_parser("probe-source"); sq.add_argument("code"); sq.add_argument("--draw", required=True)
    se = sub.add_parser("source-enable"); se.add_argument("code")
    sd = sub.add_parser("source-disable"); sd.add_argument("code")
    sa = sub.add_parser("create-admin"); sa.add_argument("--username", required=True); sa.add_argument("--name", required=True)
    sa.add_argument("--role", default="admin", choices=["viewer", "editor", "admin"]); sa.add_argument("--password")
    sb = sub.add_parser("backfill"); sb.add_argument("--region", required=True, choices=["mb", "mn", "mt", "vl", "mega"])
    sb.add_argument("--days", type=int, default=60)
    sub.add_parser("forecast")
    sub.add_parser("doctor")
    sf = sub.add_parser("feed"); sf.add_argument("--game"); sf.add_argument("--pages", type=int, default=1)
    spf = sub.add_parser("probe-feed"); spf.add_argument("game", choices=["lotto535", "keno", "max3d", "max3dpro", "bingo18"])
    st = sub.add_parser("backtest"); st.add_argument("--region", required=True, choices=["mb", "mn", "mt", "vl", "mega"])
    st.add_argument("--province"); st.add_argument("--last", type=int, default=365); st.add_argument("--k", type=int)
    sub.add_parser("fb-test")
    sfb = sub.add_parser("fb-post"); sfb.add_argument("--draw", required=True)
    sfb.add_argument("--dry-run", action="store_true"); sfb.add_argument("--out")
    sfr = sub.add_parser("fb-reel"); sfr.add_argument("--draw", required=True)
    sfr.add_argument("--dry-run", action="store_true"); sfr.add_argument("--out")
    sub.add_parser("indexnow-key")
    sin = sub.add_parser("indexnow-submit"); sin.add_argument("--draw"); sin.add_argument("urls", nargs="*")
    a = p.parse_args()
    if a.cmd == "migrate":
        applied = migrate(get_settings().database_url)
        print("Đã áp dụng: " + (", ".join(applied) if applied else "không có gì mới"))
    elif a.cmd == "plan":
        asyncio.run(cmd_plan(a.date))
    elif a.cmd == "collect":
        if not a.draw and not a.date:
            p.error("cần --draw hoặc --date")
        asyncio.run(cmd_collect(a.draw, a.date))
    elif a.cmd == "simulate-live":
        asyncio.run(cmd_simulate(a.draw, a.interval))
    elif a.cmd == "sources":
        asyncio.run(cmd_sources())
    elif a.cmd == "probe-source":
        asyncio.run(cmd_probe(a.code, a.draw))
    elif a.cmd == "create-admin":
        asyncio.run(cmd_create_admin(a.username.lower(), a.name, a.role, a.password))
    elif a.cmd == "backfill":
        asyncio.run(cmd_backfill(a.region, a.days))
    elif a.cmd == "feed":
        asyncio.run(cmd_feed(a.game, a.pages))
    elif a.cmd == "probe-feed":
        asyncio.run(cmd_probe_feed(a.game))
    elif a.cmd == "doctor":
        raise SystemExit(asyncio.run(cmd_doctor()))
    elif a.cmd == "forecast":
        asyncio.run(cmd_forecast())
    elif a.cmd == "backtest":
        asyncio.run(cmd_backtest(a.region, a.province, a.last, a.k))
    elif a.cmd in ("source-enable", "source-disable"):
        asyncio.run(cmd_source_toggle(a.code, a.cmd == "source-enable"))
    elif a.cmd == "fb-test":
        raise SystemExit(asyncio.run(cmd_fb_test()))
    elif a.cmd == "fb-post":
        raise SystemExit(asyncio.run(cmd_fb_post(a.draw, a.dry_run, a.out)))
    elif a.cmd == "fb-reel":
        raise SystemExit(asyncio.run(cmd_fb_reel(a.draw, a.dry_run, a.out)))
    elif a.cmd == "indexnow-key":
        import secrets
        print(secrets.token_hex(16))
    elif a.cmd == "indexnow-submit":
        raise SystemExit(asyncio.run(cmd_indexnow_submit(a.draw, a.urls)))


if __name__ == "__main__":
    main()
