"""Bộ cào trang chính thức vietlott.vn cho Power 6/55.

Gọi cùng endpoint AJAX mà trang kết quả của Vietlott dùng (theo dự án mã nguồn mở
vietvudanh/vietlott-data). Mỗi trang trả về khoảng 6 kỳ; đi lùi theo PageIndex đến khi gặp ngày cần tìm.
Cột kết quả có 7 số: 6 số chính, sau dấu "|" là số đặc biệt.

Giá trị Jackpot không có trong bảng này: khi đã thấy kỳ cần tìm, bộ cào tải thêm trang chi tiết của kỳ
(/vi/trung-thuong/ket-qua-trung-thuong/655?id=01433) và nối vào sau bảng, ngăn bởi DETAIL_MARK, để bản gốc
lưu lại có đủ cả hai. Trang chi tiết lỗi thì vẫn lấy kết quả như cũ, chỉ thiếu Jackpot.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime

import httpx

from .base import DrawRef, FetchResult, Parsed, ParseError
from .html_util import SourceBlocked, strip_tags
from .scrape_base import BROWSER_UA, ScrapeAdapter

log = logging.getLogger(__name__)

URL = "https://vietlott.vn/ajaxpro/Vietlott.PlugIn.WebParts.Game655CompareWebPart,Vietlott.PlugIn.WebParts.ashx"
ORENDER = {"SiteId": "main.frontend.vi", "SiteAlias": "main.vi", "UserSessionId": "", "SiteLang": "vi",
           "IsPageDesign": False, "ExtraParam1": "", "ExtraParam2": "", "ExtraParam3": "", "SiteURL": "",
           "WebPage": None, "SiteName": "Vietlott", "OrgPageAlias": None, "PageAlias": None, "RefKey": None,
           "FullPageAlias": None}
ROW_RE = re.compile(r"<tr[^>]*>([\s\S]*?)</tr>", re.I)
TD_RE = re.compile(r"<td[^>]*>([\s\S]*?)</td>", re.I)
SPAN_RE = re.compile(r"<span[^>]*>([\s\S]*?)</span>", re.I)
DETAIL_URL = "https://vietlott.vn/vi/trung-thuong/ket-qua-trung-thuong/{game}?id={seq:05d}&nocatche=1"
DETAIL_MARK = b"\n<!-- xs247: trang chi tiet ky quay -->\n"
HEAD_RE = re.compile(r"Kỳ quay thưởng\s*#?\s*(\d+)\s*ngày\s*(\d{2}/\d{2}/\d{4})", re.I)
JACKPOT_RE = re.compile(r"Giá trị Jackpot\s*([12])?\s*:?\s*(\d{1,3}(?:\.\d{3})+)\s*(?:VNĐ|đồng)", re.I)
# Jackpot khởi điểm 30 tỷ (Power) / 12 tỷ (Mega), Jackpot 2 từ 3 tỷ: số ngoài khoảng này là đọc sai
JACKPOT_MIN, JACKPOT_MAX = 1_000_000_000, 10_000_000_000_000


def parse_rows(html_content: str, main_count: int = 6, has_special: bool = True) -> list[dict]:
    """[{date, seq, main: [...], special: số hoặc None}] cho mỗi dòng trong bảng kết quả."""
    rows = []
    for tr in ROW_RE.findall(html_content):
        tds = TD_RE.findall(tr)
        if len(tds) < 3:
            continue
        try:
            d = datetime.strptime(strip_tags(tds[0]).strip(), "%d/%m/%Y").date()
        except ValueError:
            continue
        seq_txt = re.sub(r"\D", "", strip_tags(tds[1]))
        nums = [re.sub(r"\D", "", strip_tags(s)) for s in SPAN_RE.findall(tds[2])]
        nums = [n.zfill(2) for n in nums if n]
        if len(nums) != main_count + (1 if has_special else 0):
            continue
        rows.append({"date": d, "seq": int(seq_txt) if seq_txt else None, "main": nums[:main_count],
                     "special": nums[main_count] if has_special else None})
    return rows


def parse_jackpot(html_content: str) -> dict | None:
    """Đọc trang chi tiết một kỳ: {"seq", "date", "jackpot1", "jackpot2"} (đồng), None nếu không nhận ra.

    Power 6/55 ghi "Giá trị Jackpot 1" và "Giá trị Jackpot 2"; Mega 6/45 chỉ có "Giá trị Jackpot"
    (ghi vào jackpot1, jackpot2 là None).
    """
    text = strip_tags(html_content)
    head = HEAD_RE.search(text)
    if not head:
        return None
    try:
        day = datetime.strptime(head[2], "%d/%m/%Y").date()
    except ValueError:
        return None
    values: dict[str, int] = {}
    for m in JACKPOT_RE.finditer(text):
        key = "jackpot2" if m[1] == "2" else "jackpot1"
        n = int(m[2].replace(".", ""))
        if key not in values and JACKPOT_MIN <= n < JACKPOT_MAX:
            values[key] = n
    if "jackpot1" not in values:
        return None
    return {"seq": int(head[1]), "date": day, "jackpot1": values["jackpot1"], "jackpot2": values.get("jackpot2")}


def jackpot_for(detail_html: str, day: date, seq: int | None) -> dict | None:
    """Jackpot của đúng kỳ (cùng ngày, cùng số kỳ) trong trang chi tiết; None nếu trang là của kỳ khác."""
    jp = parse_jackpot(detail_html) if detail_html else None
    if not jp or jp["date"] != day or (seq and jp["seq"] != seq):
        return None
    return {"jackpot1": jp["jackpot1"], "jackpot2": jp["jackpot2"]}


class VietlottPower655Adapter(ScrapeAdapter):
    URL = URL
    KEY = "23bbd667"
    ROWS = 5
    MAIN = 6
    SPECIAL = True
    PAGE = "winning-number-655"
    DETAIL = "655"

    @property
    def user_agent(self) -> str:
        # Endpoint AJAX của Vietlott từ chối User-Agent lạ; mặc định giả lập trình duyệt như dự án gốc.
        return self.config.get("user_agent") or BROWSER_UA

    async def fetch(self, http, draw: DrawRef) -> FetchResult:
        await self.guard(http, self.URL)
        headers = self.headers({
            "Accept": "*/*", "Content-Type": "text/plain; charset=utf-8",
            "X-AjaxPro-Method": "ServerSideDrawResult", "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://vietlott.vn",
            "Referer": "https://vietlott.vn/vi/trung-thuong/ket-qua-trung-thuong/" + self.PAGE,
        })
        max_pages = int(self.config.get("max_pages", 10))
        last: FetchResult | None = None
        for page in range(max_pages):
            body = {"ORenderInfo": ORENDER, "Key": self.config.get("key", self.KEY), "GameDrawId": "",
                    "ArrayNumbers": [["" for _ in range(18)] for _ in range(self.ROWS)], "CheckMulti": False,
                    "PageIndex": page}
            r = await http.post(self.URL, content=json.dumps(body), headers=headers)
            self.check_blocked(r)
            if r.status_code != 200:
                return FetchResult(self.URL, r.status_code, b"")
            try:
                content = r.json()["value"]["HtmlContent"]
            except (ValueError, KeyError, TypeError) as e:
                raise ParseError(f"Vietlott trả dữ liệu không như mong đợi: {e}") from e
            rows = parse_rows(content, self.MAIN, self.SPECIAL)
            last = FetchResult(f"{self.URL}#page={page}", 200, content.encode("utf-8"), "text/html")
            row = next((x for x in rows if x["date"] == draw.draw_date), None)
            if row:
                return await self.with_detail(http, last, row["seq"])
            if not rows or min(x["date"] for x in rows) < draw.draw_date:
                return last
        return last or FetchResult(self.URL, 404, b"")

    def detail_url(self, seq: int) -> str:
        return DETAIL_URL.format(game=self.DETAIL, seq=seq)

    async def with_detail(self, http, res: FetchResult, seq: int | None) -> FetchResult:
        """Nối trang chi tiết kỳ (có giá trị Jackpot) vào sau bảng kết quả. Tắt bằng config {"jackpot": false}."""
        if not seq or not self.config.get("jackpot", True):
            return res
        url = self.detail_url(seq)
        try:
            await self.guard(http, url)
            # giãn cách với yêu cầu vừa gửi, như các nguồn khác (rate_limit_ms chỉ áp dụng giữa hai lần fetch)
            await asyncio.sleep(max(0.0, float(self.config.get("detail_delay_ms", 1000)) / 1000))
            r = await http.get(url, headers=self.headers({
                "Accept": "text/html", "Referer": "https://vietlott.vn/vi/trung-thuong/ket-qua-trung-thuong/" + self.PAGE}))
            self.check_blocked(r)
        except (httpx.HTTPError, SourceBlocked) as e:
            log.warning("Không tải được trang chi tiết %s (bỏ qua Jackpot): %s", url, e)
            return res
        if r.status_code != 200 or not r.content:
            return res
        return FetchResult(res.url, res.status, res.body + DETAIL_MARK + r.content, res.content_type)

    def parse(self, result: FetchResult, draw: DrawRef) -> Parsed:
        table, _, detail = result.body.partition(DETAIL_MARK)
        for row in parse_rows(table.decode("utf-8", errors="replace"), self.MAIN, self.SPECIAL):
            if row["date"] == draw.draw_date:
                prizes = {"main": row["main"]}
                if self.SPECIAL:
                    prizes["special"] = [row["special"]]
                meta = {"draw_seq": row["seq"]}
                jp = jackpot_for(detail.decode("utf-8", errors="replace"), draw.draw_date, row["seq"])
                if jp:
                    meta["jackpot"] = jp
                return Parsed(prizes=prizes, complete=True, meta=meta)
        return Parsed(prizes={})


class VietlottMega645Adapter(VietlottPower655Adapter):
    """Mega 6/45: cùng cấu trúc bảng với Power 6/55, chỉ có 6 số, không có số đặc biệt
    (theo dự án mã nguồn mở vietvudanh/vietlott-data)."""
    URL = "https://vietlott.vn/ajaxpro/Vietlott.PlugIn.WebParts.Game645CompareWebPart,Vietlott.PlugIn.WebParts.ashx"
    KEY = "8290fce2"
    ROWS = 6
    MAIN = 6
    SPECIAL = False
    PAGE = "winning-number-645"
    DETAIL = "645"
