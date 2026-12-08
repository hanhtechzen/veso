"""Truy vấn dữ liệu cho các trang công khai (đã công bố)."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from ..domain.games import GAMES

log = logging.getLogger(__name__)

REGION_NAMES = {"mb": "miền Bắc", "mn": "miền Nam", "mt": "miền Trung"}
REGION_SLUG = {"mb": "xsmb", "mn": "xsmn", "mt": "xsmt"}
SLUG_REGION = {v: k for k, v in REGION_SLUG.items()}
DISPLAY = {
    "mb": ["db", "g1", "g2", "g3", "g4", "g5", "g6", "g7"],
    "mn": ["g8", "g7", "g6", "g5", "g4", "g3", "g2", "g1", "db"],
    "mt": ["g8", "g7", "g6", "g5", "g4", "g3", "g2", "g1", "db"],
}
PRIZE_SHORT = {"db": "ĐB", **{f"g{i}": f"G{i}" for i in range(1, 9)}}
WEEKDAY = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ nhật"]


def dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def slug_date(d: date) -> str:
    return d.strftime("%d-%m-%Y")


def parse_slug_date(s: str) -> date | None:
    try:
        dd, mm, yy = (int(x) for x in s.split("-"))
        return date(yy, mm, dd)
    except (ValueError, TypeError):
        return None


def weekday(d: date) -> str:
    return WEEKDAY[d.weekday()]


# Trang theo thứ: /xsmb-thu-2 ... /xsmb-chu-nhat (giá trị là date.weekday(): 0 = thứ Hai)
WEEKDAY_SLUGS = {"thu-2": 0, "thu-3": 1, "thu-4": 2, "thu-5": 3, "thu-6": 4, "thu-7": 5, "chu-nhat": 6}
WEEKDAY_SLUG_OF = {v: k for k, v in WEEKDAY_SLUGS.items()}


async def weekday_days(conn, region: str, wd: int, limit: int = 5) -> list[date]:
    """Các ngày quay gần nhất của miền rơi vào thứ wd (0 = thứ Hai), mới nhất trước."""
    rows = await (await conn.execute(
        """SELECT DISTINCT draw_date FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL
              AND EXTRACT(ISODOW FROM draw_date) = %s ORDER BY draw_date DESC LIMIT %s""", (region, wd + 1, limit))).fetchall()
    days = [r["draw_date"] for r in rows if r["draw_date"].weekday() == wd]
    return sorted(days, reverse=True)[:limit]


async def days_draws(conn, region: str, days: list[date]) -> list[dict]:
    """Kết quả của miền trong các ngày cho trước, mới nhất trước."""
    if not days:
        return []
    return await _draws(conn, "d.region_code = %s AND d.draw_date = ANY(%s)", (region, list(days)), order="d.draw_date DESC, p.name")


async def _draws(conn, where: str, args: tuple, limit: int | None = None, order: str = "d.draw_date DESC, p.name") -> list[dict]:
    """Các kỳ đã công bố kèm kết quả, gom theo kỳ."""
    sql = f"""SELECT d.id, d.region_code, d.province_code, d.draw_date, d.draw_seq, d.current_version, p.name AS pname, p.game
                FROM lottery_draws d JOIN provinces p ON p.code = d.province_code
               WHERE d.current_version IS NOT NULL AND {where} ORDER BY {order}""" + (f" LIMIT {int(limit)}" if limit else "")
    draws = await (await conn.execute(sql, args)).fetchall()
    if not draws:
        return []
    rows = await (await conn.execute(
        """SELECT r.draw_id, r.prize_code, r.position, r.number FROM lottery_results r
             JOIN lottery_draws d ON d.id = r.draw_id AND r.version = d.current_version
            WHERE r.draw_id = ANY(%s) ORDER BY r.draw_id, r.prize_code, r.position""", ([d["id"] for d in draws],))).fetchall()
    prizes: dict[str, dict[str, list[str]]] = {}
    for r in rows:
        prizes.setdefault(r["draw_id"], {}).setdefault(r["prize_code"], []).append(r["number"])
    out = []
    for d in draws:
        pr = prizes.get(d["id"], {})
        loto = sorted(int(n[-2:]) for v in pr.values() for n in v) if d["game"] == "xs" else []
        out.append({**d, "prizes": pr, "loto": loto})
    return out


async def latest_day(conn, region: str) -> date | None:
    r = await (await conn.execute(
        "SELECT max(draw_date) AS d FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL", (region,))).fetchone()
    return r["d"]


async def neighbour_days(conn, region: str, day: date) -> tuple[date | None, date | None]:
    prev = await (await conn.execute(
        "SELECT max(draw_date) AS d FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL AND draw_date < %s",
        (region, day))).fetchone()
    nxt = await (await conn.execute(
        "SELECT min(draw_date) AS d FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL AND draw_date > %s",
        (region, day))).fetchone()
    return prev["d"], nxt["d"]


async def day_draws(conn, region: str, day: date) -> list[dict]:
    return await _draws(conn, "d.region_code = %s AND d.draw_date = %s", (region, day), order="p.name")


async def province(conn, code: str) -> dict | None:
    return await (await conn.execute("SELECT * FROM provinces WHERE code = %s AND active", (code,))).fetchone()


async def province_draws(conn, code: str, limit: int = 10) -> list[dict]:
    return await _draws(conn, "d.province_code = %s", (code,), limit=limit, order="d.draw_date DESC")


async def region_range(conn, region: str, days: int) -> list[dict]:
    last = await latest_day(conn, region)
    if not last:
        return []
    return await _draws(conn, "d.region_code = %s AND d.draw_date > %s", (region, last - timedelta(days=days)),
                        order="d.draw_date DESC, p.name")


async def game_draws(conn, game: str, limit: int = 20, day: date | None = None) -> list[dict]:
    if day:
        return await _draws(conn, "d.province_code = %s AND d.draw_date = %s", (game, day), order="d.draw_seq DESC NULLS LAST")
    return await _draws(conn, "d.province_code = %s", (game,), limit=limit, order="d.draw_date DESC, d.draw_seq DESC NULLS LAST")


async def game_neighbour_days(conn, game: str, day: date) -> tuple[date | None, date | None]:
    """Ngày quay liền trước và liền sau của một trò chơi (để có nút Kỳ trước / Kỳ sau)."""
    prev = await (await conn.execute(
        "SELECT max(draw_date) AS d FROM lottery_draws WHERE province_code = %s AND current_version IS NOT NULL AND draw_date < %s",
        (game, day))).fetchone()
    nxt = await (await conn.execute(
        "SELECT min(draw_date) AS d FROM lottery_draws WHERE province_code = %s AND current_version IS NOT NULL AND draw_date > %s",
        (game, day))).fetchone()
    return (prev or {}).get("d"), (nxt or {}).get("d")


async def game_draws_before(conn, game: str, day: date, limit: int = 5) -> list[dict]:
    """Các kỳ ngay trước một ngày (bảng "Các kỳ trước" trên trang ngày)."""
    return await _draws(conn, "d.province_code = %s AND d.draw_date < %s", (game, day), limit=limit,
                        order="d.draw_date DESC, d.draw_seq DESC NULLS LAST")


async def jackpots(conn, draw_ids: list[str]) -> dict[str, dict]:
    """Giá trị Jackpot (đồng) theo kỳ: {draw_id: {"jackpot1": ..., "jackpot2": ...}}; kỳ chưa có thì không có khóa.
    Lỗi (ví dụ chưa chạy migration) chỉ làm mất dòng Jackpot, không làm hỏng trang."""
    if not draw_ids:
        return {}
    try:
        async with conn.transaction():  # savepoint: lỗi ở đây không hủy các truy vấn sau trên cùng kết nối
            rows = await (await conn.execute(
                "SELECT draw_id, jackpot1, jackpot2 FROM draw_jackpots WHERE draw_id = ANY(%s)", (list(draw_ids),))).fetchall()
    except Exception:  # noqa: BLE001
        log.exception("Không đọc được bảng draw_jackpots")
        return {}
    return {r["draw_id"]: {"jackpot1": r["jackpot1"], "jackpot2": r["jackpot2"]} for r in rows}


def vnd(n: int) -> str:
    """63338488500 -> "63.338.488.500 đồng"."""
    return f"{int(n):,}".replace(",", ".") + " đồng"


def jackpot_text(n: int | None) -> str:
    """63.338.488.500 -> "63,3 tỷ"; 30.000.000.000 -> "30 tỷ". Lấy một chữ số thập phân và cắt bớt chứ không
    làm tròn lên, để không bao giờ ghi giá trị Jackpot cao hơn thực tế."""
    if not n:
        return ""
    if n < 1_000_000_000:
        return vnd(n)
    whole, tenth = divmod(int(n) // 100_000_000, 10)
    return f"{whole:,}".replace(",", ".") + (f",{tenth}" if tenth else "") + " tỷ"


def jackpot_line(game_code: str, jp: dict | None) -> str:
    """"Jackpot 1: 63,3 tỷ, Jackpot 2: 3,3 tỷ" (Power 6/55) hoặc "Jackpot: 36,1 tỷ" (Mega 6/45); "" nếu thiếu."""
    if not jp or not jp.get("jackpot1"):
        return ""
    if game_code != "power655":
        return f"Jackpot: {jackpot_text(jp['jackpot1'])}"
    out = f"Jackpot 1: {jackpot_text(jp['jackpot1'])}"
    return out + (f", Jackpot 2: {jackpot_text(jp['jackpot2'])}" if jp.get("jackpot2") else "")


async def next_draws(conn, now: datetime | None = None, games: list[str] | None = None, horizon: int = 8) -> dict[str, datetime]:
    """Giờ quay kế tiếp theo lịch (đã loại ngày nghỉ) của từng trò chơi Vietlott; dùng lại planner.day_slots.
    Trò chơi không có lịch trong draw_schedules (ví dụ Keno, Bingo18) sẽ không có trong kết quả."""
    from ..collector.planner import day_slots
    from ..config import VN_TZ
    now = (now or datetime.now(VN_TZ)).astimezone(VN_TZ)
    want = set(games or [g.code for g in GAMES.values() if g.family == "vietlott"])
    out: dict[str, datetime] = {}
    for i in range(horizon):
        day = now.date() + timedelta(days=i)
        for s in await day_slots(conn, day):
            code = s["province_code"]
            if code not in want:
                continue
            at = datetime.combine(day, s["draw_time"], VN_TZ)
            if at > now and (code not in out or at < out[code]):
                out[code] = at
        if want <= set(out):
            break
    return out


async def scheduled_count(conn, code: str, after: date, upto: date, limit: int = 120) -> int | None:
    """Số kỳ theo lịch (đã loại ngày nghỉ) của một trò chơi trong khoảng (after, upto]; None nếu khoảng quá dài.
    Dùng để tính số kỳ kế tiếp đúng cả khi dữ liệu đang thiếu vài kỳ gần nhất."""
    from ..collector.planner import day_slots
    if (upto - after).days > limit:
        return None
    n, day = 0, after + timedelta(days=1)
    while day <= upto:
        n += sum(1 for s in await day_slots(conn, day) if s["province_code"] == code)
        day += timedelta(days=1)
    return n


async def provinces_of(conn, region: str) -> list[dict]:
    return await (await conn.execute(
        """SELECT p.code, p.name, array_agg(DISTINCT s.iso_weekday ORDER BY s.iso_weekday) AS days
             FROM provinces p LEFT JOIN draw_schedules s ON s.province_code = p.code AND (s.valid_to IS NULL OR s.valid_to >= current_date)
            WHERE p.region_code = %s AND p.active GROUP BY p.code ORDER BY p.name""", (region,))).fetchall()


def gan_stats(draws_oldest_first: list[dict], top: int = 15) -> dict:
    """Lô gan (số kỳ liên tiếp chưa về) và tần suất 30 kỳ gần nhất."""
    last_seen: dict[int, int] = {}
    for i, d in enumerate(draws_oldest_first):
        for n in set(d["loto"]):
            last_seen[n] = i
    n_draws = len(draws_oldest_first)
    gan = sorted(((n, n_draws - 1 - last_seen.get(n, -1)) for n in range(100)), key=lambda x: (-x[1], x[0]))[:top]
    recent = draws_oldest_first[-30:]
    freq = {n: 0 for n in range(100)}
    for d in recent:
        for n in d["loto"]:
            freq[n] += 1
    hot = sorted(freq.items(), key=lambda x: (-x[1], x[0]))[:10]
    cold = sorted(freq.items(), key=lambda x: (x[1], x[0]))[:10]
    return {"gan": gan, "hot": hot, "cold": cold, "draws": n_draws, "recent": len(recent)}


def head_tail(lotos: list[str]) -> dict:
    """Đếm theo chữ số đầu và chữ số cuối của các lô 2 chữ số: {"dau": {0..9: n}, "duoi": {0..9: n}}."""
    dau = {i: 0 for i in range(10)}
    duoi = {i: 0 for i in range(10)}
    for n in lotos:
        dau[int(n[0])] += 1
        duoi[int(n[-1])] += 1
    return {"dau": dau, "duoi": duoi}


def snapshot_from_draws(region: str, draws: list[dict], top: int = 5) -> dict:
    """Thống kê nhanh của một miền từ các kỳ đã công bố (mọi đài). Đơn vị "gan" là số NGÀY quay của miền."""
    by_day: dict[date, list[int]] = {}
    for d in draws:
        by_day.setdefault(d["draw_date"], []).extend(d["loto"])
    days = sorted(by_day, reverse=True)           # mới nhất trước
    if not days:
        return {"region": region, "region_name": REGION_NAMES.get(region, region), "unit": "ngày", "as_of": None,
                "days": 0, "gan_top": [], "hot30": [], "head_tail": head_tail([])}
    gap: dict[int, int] = {}
    for i, day in enumerate(days):
        for n in set(by_day[day]):
            gap.setdefault(n, i)
    gan = sorted(((n, gap.get(n, len(days))) for n in range(100)), key=lambda x: (-x[1], x[0]))[:top]
    cut = days[0] - timedelta(days=30)
    freq = {n: 0 for n in range(100)}
    for day in days:
        if day > cut:
            for n in by_day[day]:
                freq[n] += 1
    hot = sorted(((n, c) for n, c in freq.items() if c), key=lambda x: (-x[1], x[0]))[:top]
    return {"region": region, "region_name": REGION_NAMES.get(region, region), "unit": "ngày", "as_of": days[0].isoformat(),
            "days": len(days), "gan_top": [{"number": f"{n:02d}", "days": g} for n, g in gan],
            "hot30": [{"number": f"{n:02d}", "count": c} for n, c in hot],
            "head_tail": head_tail([f"{n:02d}" for n in by_day[days[0]]])}


_SNAP_CACHE: dict[str, tuple[tuple, dict]] = {}


async def region_snapshot(conn, region: str) -> dict:
    """Thống kê nhanh của miền; lưu cache theo (số kỳ đã công bố, mốc công bố mới nhất) nên chỉ tính lại khi có kỳ mới/sửa."""
    mark = await (await conn.execute(
        "SELECT count(*) AS n, max(published_at) AS p FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL",
        (region,))).fetchone()
    key = (mark["n"], mark["p"])
    hit = _SNAP_CACHE.get(region)
    if hit and hit[0] == key:
        return hit[1]
    snap = snapshot_from_draws(region, await region_range(conn, region, 365))
    _SNAP_CACHE[region] = (key, snap)
    return snap


# Trang công khai không phụ thuộc dữ liệu: trang máy chủ tạo và trang tĩnh (Caddy phục vụ từ web/)
# (/cong-cu/ là ứng dụng một trang, mặc định hiện lại bảng XSMB: gắn noindex, không đưa vào sitemap)
FIXED_PAGES = ("/lich-quay-xo-so", "/luat-choi", "/so-sanh", "/lien-he",
               "/live.html", "/thong-ke-phan-tich.html", "/choi-thu.html", "/do-ve-anh.html")
SITEMAP_MAX_URLS = 50000  # giới hạn của giao thức sitemap cho mỗi tệp


async def sitemap_sections(conn, stats_games: tuple[str, ...] = ()) -> dict[str, list[tuple[str, date | None]]]:
    """Sitemap chia theo mục, mỗi mục một tệp: 'trang' (trang chính, trang đài, thống kê, trang tĩnh),
    'tin-tuc', mỗi miền (xsmb, xsmn, xsmt) và mỗi trò chơi một tệp chứa các trang theo ngày."""
    latest_by_prov = {r["province_code"]: r["d"] for r in await (await conn.execute(
        """SELECT province_code, max(draw_date) AS d FROM lottery_draws
            WHERE current_version IS NOT NULL GROUP BY province_code""")).fetchall()}
    pages: list[tuple[str, date | None]] = [("/", max(latest_by_prov.values(), default=None))]
    out: dict[str, list[tuple[str, date | None]]] = {"trang": pages}
    for region, slug in REGION_SLUG.items():
        days = [r["draw_date"] for r in await (await conn.execute(
            """SELECT DISTINCT draw_date FROM lottery_draws WHERE region_code = %s AND current_version IS NOT NULL
                ORDER BY draw_date DESC""", (region,))).fetchall()]
        if days:
            pages.append((f"/{slug}", days[0]))
            pages.append((f"/thong-ke-{slug}", days[0]))
            for n in (30, 60, 90):
                pages.append((f"/so-ket-qua-{slug}-{n}-ngay", days[0]))
            out[slug] = [(f"/{slug}-{slug_date(d)}", d) for d in days]
            last_by_wd: dict[int, date] = {}
            for d in days:  # days mới nhất trước: lần gặp đầu tiên là ngày gần nhất của thứ đó
                last_by_wd.setdefault(d.weekday(), d)
            for wd in sorted(last_by_wd):
                pages.append((f"/{slug}-{WEEKDAY_SLUG_OF[wd]}", last_by_wd[wd]))
        if region != "mb":
            for p in await provinces_of(conn, region):
                # Đài chưa có kỳ nào: trang gần như trống (noindex), không đưa vào sitemap
                if last := latest_by_prov.get(p["code"]):
                    pages.append((f"/xs-{p['code']}", last))
                    pages.append((f"/thong-ke-xs-{p['code']}", last))
    for hub, family in (("/vietlott", "vietlott"), ("/xs-dien-toan", "dientoan")):
        if hub_last := max((latest_by_prov[g.code] for g in GAMES.values()
                            if g.family == family and latest_by_prov.get(g.code)), default=None):
            pages.append((hub, hub_last))
    for g in GAMES.values():
        last = latest_by_prov.get(g.code)
        if last:
            pages.append((f"/{g.slug}", last))
        if last and g.code in stats_games:
            pages.append((f"/thong-ke-{g.slug}", last))
        if last:
            days = [r["draw_date"] for r in await (await conn.execute(
                """SELECT DISTINCT draw_date FROM lottery_draws WHERE province_code = %s AND current_version IS NOT NULL
                    ORDER BY draw_date DESC""", (g.code,))).fetchall()]
            if days:
                out[g.slug] = [(f"/{g.slug}-{slug_date(d)}", d) for d in days]
    pages += [(p, None) for p in FIXED_PAGES]
    out["tin-tuc"] = await news_sitemap_entries(conn)
    # Mục nào vượt giới hạn 50.000 đường dẫn thì tách thành nhiều tệp: xsmn, xsmn-2, ...
    split: dict[str, list[tuple[str, date | None]]] = {}
    for name, entries in out.items():
        for i in range(0, max(len(entries), 1), SITEMAP_MAX_URLS):
            split[name if i == 0 else f"{name}-{i // SITEMAP_MAX_URLS + 1}"] = entries[i:i + SITEMAP_MAX_URLS]
    return split


# ---------------- tin tức ----------------
NEWS_COLS = ("id, kind, topic, slug, title, summary, body, region_code, draw_ids, ref_date, source_name, source_url, "
             "feed_code, published_at, updated_at")
NEWS_TOPICS = {"ket-qua": ["region_day"], "vietlott": ["vietlott_draw"], "thong-ke": ["weekly_stats"], "bao-chi": ["external"]}
NEWS_TOPIC_LABEL = {"region_day": "Kết quả", "vietlott_draw": "Vietlott", "weekly_stats": "Thống kê", "external": "Báo chí"}


async def news_count(conn, topics: list[str] | None = None) -> int:
    if topics:
        sql, args = "SELECT count(*) AS n FROM news_articles WHERE NOT hidden AND topic = ANY(%s)", (topics,)
    else:
        sql, args = "SELECT count(*) AS n FROM news_articles WHERE NOT hidden", ()
    r = await (await conn.execute(sql, args)).fetchone()
    return int(r["n"]) if r else 0


async def news_list(conn, limit: int = 20, offset: int = 0, topics: list[str] | None = None) -> tuple[list[dict], int]:
    """Bài hiển thị được, mới nhất trước; trả (danh sách, tổng số)."""
    where = "NOT hidden" + (" AND topic = ANY(%s)" if topics else "")
    args = ((topics,) if topics else ()) + (int(limit), int(offset))
    rows = await (await conn.execute(
        f"SELECT {NEWS_COLS} FROM news_articles WHERE {where} ORDER BY published_at DESC, id DESC LIMIT %s OFFSET %s", args)).fetchall()
    return list(rows), await news_count(conn, topics)


async def news_by_slug(conn, slug: str) -> dict | None:
    return await (await conn.execute(
        f"SELECT {NEWS_COLS} FROM news_articles WHERE NOT hidden AND kind = 'auto' AND slug = %s LIMIT 1", (slug,))).fetchone()


# Bài tự sinh chỉ nhắc lại kết quả (giải ĐB, giải nhất) của một ngày hoặc một kỳ: trùng nội dung với trang kết quả,
# nên đường dẫn /tin-tuc/<slug> chuyển hẳn (301) về trang kết quả và không đưa vào sitemap.
NEWS_REDIRECT_TOPICS = ("region_day", "vietlott_draw")


def news_target(a: dict) -> str | None:
    """Trang kết quả thay cho bài tin chỉ nhắc lại kết quả; None nếu bài có nội dung riêng (thống kê tuần, báo chí)."""
    if a.get("kind") != "auto" or a.get("topic") not in NEWS_REDIRECT_TOPICS:
        return None
    body = a.get("body") if isinstance(a.get("body"), dict) else {}
    link = body.get("day_link") or body.get("link")
    return link if isinstance(link, str) and link.startswith("/") and not link.startswith("//") else None


def news_href(a: dict) -> str | None:
    """Đường dẫn trong site của một bài (None với tin báo ngoài hoặc bài không có slug)."""
    return news_target(a) or (f"/tin-tuc/{a['slug']}" if a.get("kind") == "auto" and a.get("slug") else None)


async def news_sitemap_entries(conn) -> list[tuple[str, date | None]]:
    """Trang /tin-tuc và các bài có nội dung riêng. lastmod là ngày đăng: bài tự sinh không sửa nội dung sau khi đăng,
    nên dùng updated_at (bị đổi khi chạy lại bộ sinh bài) sẽ báo sai cho Google là hàng trăm bài cùng đổi một ngày."""
    out: list[tuple[str, date | None]] = []
    latest = await (await conn.execute("SELECT max(published_at) AS d FROM news_articles WHERE NOT hidden")).fetchone()
    d = latest.get("d") if latest else None
    out.append(("/tin-tuc", d.date() if isinstance(d, datetime) else d))
    rows = await (await conn.execute(
        "SELECT slug, topic, published_at FROM news_articles WHERE NOT hidden AND kind = 'auto' AND slug IS NOT NULL "
        "AND NOT (topic = ANY(%s)) ORDER BY published_at DESC LIMIT 5000", (list(NEWS_REDIRECT_TOPICS),))).fetchall()
    for r in rows:
        if not r.get("slug") or r.get("topic") in NEWS_REDIRECT_TOPICS:
            continue
        t = r.get("published_at")
        out.append((f"/tin-tuc/{r['slug']}", t.date() if isinstance(t, datetime) else None))
    return out


def compact(game, d: dict) -> str:
    """Kết quả một kỳ viết gọn trên một dòng (dùng cho danh sách và tin nhắn)."""
    pr = d["prizes"]
    if game.kind == "pick":
        return " ".join(pr.get("main", [])) + (f" + {pr['special'][0]}" if pr.get("special") else "")
    if game.kind == "dice":
        nums = pr.get("main", [])
        return " ".join(nums) + (f" (tổng {sum(int(n) for n in nums)})" if nums else "")
    return "; ".join(f"{name}: {' '.join(pr.get(code, []))}" for code, name, _c, _w in game.prizes)


def keno_stats(d: dict) -> dict:
    nums = [int(n) for n in d["prizes"].get("main", [])]
    return {"small": sum(1 for n in nums if n <= 40), "big": sum(1 for n in nums if n > 40),
            "even": sum(1 for n in nums if n % 2 == 0), "odd": sum(1 for n in nums if n % 2)}


async def region_draws(conn, region: str, limit: int) -> list[dict]:
    """K kỳ gần nhất của cả miền (miền Nam, Trung: mỗi đài mỗi ngày là một kỳ)."""
    return await _draws(conn, "d.region_code = %s", (region,), limit=limit, order="d.draw_date DESC, p.name")
