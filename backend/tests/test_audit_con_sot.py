"""Các mục còn sót sau bản audit SEO/UI: link Máy thời gian ở chân trang, link Mega 6/45 khi dò vé bằng ảnh,
JSON-LD + FAQ của ba trang tĩnh, meta trang chủ, NewsArticle + og:type, CSS (bảng đầu đuôi, lưới hai cột,
tương phản màu), Telegram gửi ảnh kết quả, IndexNow báo cả trang theo thứ."""
from __future__ import annotations

import json
import re
from datetime import date
from html import unescape

import httpx
import pytest

from xs247 import notify
from xs247.config import Settings
from xs247.domain.games import GAMES
from xs247.seo import indexnow
from xs247.site import routes
from tests.test_seo import ROOT, SITE, Cur
from tests.test_seo_fixes import _app, _desc, _get
from tests.test_site import FORBIDDEN

WEB = ROOT / "web"
TEMPLATES = ROOT / "backend" / "xs247" / "site" / "templates"
HEX = r"(#[0-9A-Fa-f]{6})"


def _read(*parts: str) -> str:
    return WEB.joinpath(*parts).read_text(encoding="utf-8")


def _ld_graph(html: str) -> list[dict]:
    out: list[dict] = []
    for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        data = json.loads(raw)
        out += data.get("@graph", [data])
    return out


def _visible(html: str) -> str:
    """Chữ người đọc thấy: bỏ script/style và thẻ, gộp khoảng trắng."""
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return " ".join(unescape(t).split())


# ===================== 1. Chân trang: Máy thời gian =====================
def test_footer_time_machine_link_opens_the_time_machine():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert '<a href="/cong-cu/#may-thoi-gian">Máy thời gian</a>' in base
    assert '#kq">Máy thời gian' not in base
    tien_ich = dict(routes.FOOT_COLS)["Tiện ích"]
    assert ("/cong-cu/#may-thoi-gian", "Máy thời gian") in tien_ich
    assert [h for h, label in tien_ich if label == "Máy thời gian"] == ["/cong-cu/#may-thoi-gian"]
    assert 'data-view="may-thoi-gian"' in _read("cong-cu", "index.html"), "đích của link phải có thật"


async def test_nav_js_footer_links_the_time_machine():
    r = await _get(_app(), "/nav.js")
    assert r.status_code == 200
    assert '["/cong-cu/#may-thoi-gian", "Máy thời gian"]' in r.text
    assert '["/cong-cu/#kq", "Máy thời gian"]' not in r.text


# ===================== 2. Dò vé bằng ảnh: link kỳ quay Vietlott =====================
def test_photo_check_links_each_vietlott_game_to_its_own_page():
    h = _read("do-ve-anh.html")
    fn = re.search(r"function drawLink\(d, g\) \{(.*?)\n\}", h, re.S).group(1)
    links = dict(re.findall(r"if \(g === '(\w+)'\) return '([^']+)';", fn))
    assert links["mega645"] == "/vietlott-mega-645"
    assert set(links) == {"power655", "mega645", "lotto535", "max3d", "max3dpro"}
    for code, href in links.items():
        assert href == "/" + GAMES[code].slug, (code, href)


# ===================== 3. Trang tĩnh: title, WebApplication, FAQ =====================
STATIC_TOOLS = {
    "do-ve-anh.html": "Dò vé số bằng hình ảnh",
    "choi-thu.html": "Chơi thử xổ số",
    "thong-ke-phan-tich.html": "Thống kê xổ số",
}


@pytest.mark.parametrize(("rel", "title_start"), STATIC_TOOLS.items())
def test_static_tools_have_full_title_webapp_and_faq_jsonld(rel, title_start):
    h = _read(rel)
    head = h[:h.index("</head>")]
    title = re.search(r"<title>([^<]+)</title>", head).group(1)
    assert title.startswith(title_start) and title.endswith(" | XS247") and len(title) <= 70, title
    assert f'<meta property="og:title" content="{title}">' in head
    canonical = re.search(r'<link rel="canonical" href="([^"]+)">', head).group(1)

    graph = {x["@type"]: x for x in _ld_graph(head)}
    app = graph["WebApplication"]
    assert app["url"] == canonical and app["name"] and app["applicationCategory"] and app["operatingSystem"]
    assert app["inLanguage"] == "vi-VN" and app["isAccessibleForFree"] is True
    assert app["offers"] == {"@type": "Offer", "price": "0", "priceCurrency": "VND"}
    assert app["publisher"]["name"] == "XS247" and app["publisher"]["url"] == SITE + "/"

    faq = graph["FAQPage"]["mainEntity"]
    assert 3 <= len(faq) <= 6
    text = _visible(h)
    assert "Câu hỏi thường gặp" in text
    for q in faq:
        assert q["@type"] == "Question" and q["acceptedAnswer"]["@type"] == "Answer"
        assert q["name"] in text, f"câu hỏi phải hiện trên trang: {q['name']}"
        assert q["acceptedAnswer"]["text"] in text, f"câu trả lời phải hiện trên trang: {q['acceptedAnswer']['text']}"
    bad = FORBIDDEN.search(h)
    assert not bad, bad and bad.group(0)


# ===================== 4. Meta trang chủ, NewsArticle, og:type =====================
async def test_home_meta_description_fits_search_snippet():
    h = (await _get(_app(), "/")).text
    d = unescape(_desc(h))
    assert 120 <= len(d) <= 155, (len(d), d)
    assert "Mega 6/45" in d and "Power 6/55" in d
    assert '<meta property="og:type" content="website">' in h
    assert "article:published_time" not in h


async def test_news_article_jsonld_has_image_author_logo_and_og_article():
    from tests.test_news import NewsDB, _art, _mb_draw
    from xs247.news.articles import weekly_article
    a = weekly_article("mb", date(2026, 11, 9), [_mb_draw()])
    row = _art(5, topic="weekly_stats", slug=a["slug"], title=a["title"], summary=a["summary"], body=a["body"],
               dedupe_key=a["dedupe_key"])
    r = await _get(_app(NewsDB([row])), "/tin-tuc/" + a["slug"])
    assert r.status_code == 200, r.text[:300]
    art = {x["@type"]: x for x in _ld_graph(r.text)}["NewsArticle"]
    images = art["image"] if isinstance(art["image"], list) else [art["image"]]
    assert images and all(u.startswith(SITE + "/") and u.endswith(".png") for u in images), images
    assert art["author"] == {"@type": "Organization", "name": "XS247", "url": SITE + "/"}
    assert art["publisher"]["@type"] == "Organization" and art["publisher"]["name"] == "XS247"
    assert art["publisher"]["logo"] == {"@type": "ImageObject", "url": f"{SITE}/icons/icon-512.png"}
    assert '<meta property="og:type" content="article">' in r.text
    assert '<meta property="og:type" content="website">' not in r.text
    assert '<meta property="article:published_time" content="2026-11-01T11:00:00+07:00">' in r.text


# ===================== 5. CSS =====================
def _lum(hex_: str) -> float:
    c = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    c = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_contrast_helper_matches_wcag_reference_values():
    assert round(_contrast("#000000", "#FFFFFF"), 1) == 21.0
    assert round(_contrast("#0FA37F", "#F1F0F8"), 2) == 2.83  # giá trị audit nêu: chưa đạt 4.5
    assert round(_contrast("#FFFFFF", "#FF2D55"), 2) == 3.65


def test_head_tail_row_labels_fit_on_mobile():
    css = _read("assets", "site.css")
    widths = [int(w) for w in re.findall(r"\.qs-ht tbody th\{[^}]*?width:(\d+)px", css)]
    assert widths and min(widths) >= 40, widths


def test_two_column_grid_does_not_stretch_cards():
    css = _read("assets", "site.css")
    rule = re.search(r"(?m)^\.grid2\{([^}]*)\}", css).group(1)
    assert "align-items:start" in rule


def test_south_accent_text_meets_wcag_aa_in_light_and_dark():
    css = _read("assets", "site.css")
    light = re.search(r":root\{([^}]*)\}", css).group(1)
    surface2 = re.search(r"--surface-2:" + HEX, light).group(1)
    mn = re.search(r'(?m)^body\[data-region="mn"\]\{--acc:' + HEX, css).group(1)
    assert _contrast(mn, surface2) >= 4.5 and _contrast(mn, "#FFFFFF") >= 4.5, mn
    assert re.search(r'\.card\[data-region="mn"\]\{--acc:' + HEX, css).group(1) == mn
    weekly = re.search(r"\.news-pill\.t-weekly_stats\{background:" + HEX, css).group(1)
    assert _contrast("#FFFFFF", weekly) >= 4.5, weekly
    # Chế độ tối: nền tối nên màu nhấn giữ sáng; chữ vẫn phải đủ tương phản
    dark = re.search(r"@media \(prefers-color-scheme:dark\)\{:root\{([^}]*)\}", css).group(1)
    dark_s2 = re.search(r"--surface-2:" + HEX, dark).group(1)
    m = re.search(r'@media \(prefers-color-scheme:dark\)\{body\[data-region="mn"\][^{]*\{--acc:' + HEX, css)
    dark_mn = m.group(1)
    assert _contrast(dark_mn, dark_s2) >= 4.5, dark_mn
    assert m.start() > css.index('.card[data-region="mn"]'), "luật chế độ tối phải đứng sau luật sáng để được áp dụng"
    lv = _read("assets", "lv-colors.css")
    lv_mn = re.search(r'(?m)^body\[data-region="mn"\]\{--acc:' + HEX, lv).group(1)
    assert _contrast(lv_mn, surface2) >= 4.5, lv_mn


@pytest.mark.parametrize("rel", [("assets", "site.css"), ("assets", "lv-header.css"), ("cong-cu", "index.html")])
def test_brand_badge_white_text_meets_wcag_aa(rel):
    css = _read(*rel)
    bg = re.search(r"\.brand-live\{[^}]*background:" + HEX + r";color:#fff", css).group(1)
    assert _contrast("#FFFFFF", bg) >= 4.5, (rel, bg)


@pytest.mark.parametrize("rel", [("assets", "site.css"), ("assets", "lv-header.css")])
def test_hot_badge_white_text_meets_wcag_aa(rel):
    css = _read(*rel)
    stops = re.search(r"nav\.main \.hot\{[^}]*linear-gradient\(135deg," + HEX + "," + HEX + r"\)", css).groups()
    assert all(_contrast("#FFFFFF", s) >= 4.5 for s in stops), (rel, stops)


# ===================== 6. Telegram gửi ảnh kết quả =====================
DRAW = {"id": "mb-mb-2026-10-29", "region_code": "mb", "province_code": "mb", "game": "xs", "draw_date": date(2026, 10, 29),
        "draw_seq": None, "pname": "Miền Bắc", "current_version": 1}
PRIZES = {"db": ["12345"], "g1": ["67890"], "g7": ["01", "23", "45", "67"]}
EVENTS = [{"topic": "draw.published", "payload": {"draw_id": DRAW["id"], "version": 1}}]


class _TgDB:
    def __init__(self, draw):
        self.draw = draw

    async def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "from lottery_draws d join provinces p" in s:
            return Cur(row=self.draw if params[0] == self.draw["id"] else None)
        if "from lottery_results" in s:
            return Cur(rows=[{"prize_code": k, "number": n} for k, v in PRIZES.items() for n in v])
        return Cur()


class _TgPool:
    def __init__(self, draw=DRAW):
        self.db = _TgDB(draw)

    def connection(self):
        db = self.db

        class CM:
            async def __aenter__(self_):
                return db

            async def __aexit__(self_, *a):
                return False
        return CM()


def _tg_settings(**kw) -> Settings:
    base = {"site_url": SITE, "telegram_bot_token": "123:abc", "telegram_results_chat_id": "@xs247_kq"}
    base.update(kw)
    return Settings(_env_file=None, **base)


async def _run_tg(settings: Settings, photo_status: int = 200, draw: dict = DRAW) -> list[tuple[str, dict]]:
    sent: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "api.telegram.org" and req.url.path.startswith("/bot123:abc/")
        method = req.url.path.rsplit("/", 1)[-1]
        sent.append((method, json.loads(req.content)))
        if method == "sendPhoto" and photo_status != 200:
            return httpx.Response(photo_status, json={"ok": False, "description": "Bad Request: failed to get HTTP URL content"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await notify.on_events(_TgPool(draw), http, settings, EVENTS)
    return sent


async def test_telegram_sends_result_image_with_text_caption():
    sent = await _run_tg(_tg_settings())
    assert [m for m, _ in sent] == ["sendPhoto"]
    body = sent[0][1]
    assert body["chat_id"] == "@xs247_kq"
    assert body["photo"] == f"{SITE}/anh-ket-qua/mb-mb-2026-10-29.png"
    assert body["caption"] == notify.format_message(SITE, "mb", DRAW, PRIZES)
    assert "Đặc biệt: 12345" in body["caption"] and len(body["caption"]) <= 1024


async def test_telegram_falls_back_to_text_when_image_cannot_be_sent():
    sent = await _run_tg(_tg_settings(), photo_status=400)
    assert [m for m, _ in sent] == ["sendPhoto", "sendMessage"]
    assert sent[1][1] == {"chat_id": "@xs247_kq", "text": sent[0][1]["caption"], "disable_web_page_preview": True}


async def test_telegram_sends_text_when_site_is_not_public():
    """Telegram không tải được ảnh từ localhost: gửi thẳng tin văn bản."""
    sent = await _run_tg(_tg_settings(site_url="http://localhost"))
    assert [m for m, _ in sent] == ["sendMessage"]
    assert "Đặc biệt: 12345" in sent[0][1]["text"]


async def test_telegram_still_skips_keno():
    keno = {**DRAW, "id": "vl-keno-2026-10-29-0100", "region_code": "vl", "province_code": "keno", "game": "keno",
            "draw_seq": 100}
    assert await _run_tg(_tg_settings(), draw=keno) == []


def test_telegram_image_url_matches_share_image_route():
    assert notify.image_url(SITE + "/", "mn-tp-hcm-2026-10-26") == routes._draw_image_url(SITE, {"id": "mn-tp-hcm-2026-10-26"})


# ===================== 6b. IndexNow: trang theo thứ =====================
@pytest.mark.parametrize(("region", "prov", "day", "weekday_path"), [
    ("mb", "mb", date(2026, 10, 29), "/xsmb-thu-5"),
    ("mn", "tp-hcm", date(2026, 10, 26), "/xsmn-thu-2"),
    ("mt", "da-nang", date(2026, 10, 31), "/xsmt-thu-7"),
])
def test_indexnow_pings_weekday_page_of_the_draw(region, prov, day, weekday_path):
    urls = indexnow.urls_for_draw(SITE, {"region_code": region, "province_code": prov, "draw_date": day, "game": "xs"})
    assert f"{SITE}{weekday_path}" in urls
    assert urls.index(f"{SITE}{weekday_path}") > urls.index(f"{SITE}/{weekday_path[1:5]}")


async def test_indexnow_weekday_urls_are_real_pages():
    """Đường dẫn IndexNow báo phải là trang có thật (cùng mẫu đường dẫn với route trang theo thứ)."""
    r = await _get(_app(), "/xsmb-thu-5")
    assert r.status_code == 200
    urls = indexnow.urls_for_draw(SITE, {"region_code": "mb", "province_code": "mb", "draw_date": date(2026, 10, 29), "game": "xs"})
    assert f'<link rel="canonical" href="{SITE}/xsmb-thu-5">' in r.text and f"{SITE}/xsmb-thu-5" in urls


def test_indexnow_has_no_weekday_page_for_vietlott():
    vl = indexnow.urls_for_draw(SITE, {"region_code": "vl", "province_code": "power655",
                                       "draw_date": date(2026, 10, 29), "game": "power655"})
    assert not any(re.search(r"-(thu-\d|chu-nhat)$", u) for u in vl), vl
