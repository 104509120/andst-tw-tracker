#!/usr/bin/env python3
"""
日本 and ST 官網資料補強（獨立於每日價格爬蟲，失敗不影響價格紀錄）

對每件商品：
  1. 找出日本官網「確實存在」的商品頁網址（例：https://www.dot-st.com/pageboy/disp/item/635139/）
  2. 擷取頁面上的「商品詳細」與「レビューの要約」日文內容
  3. 翻成流暢的台灣繁體中文
  4. 寫入 data/items/{sku}.json 的 "jp" 欄位

用法：
  python jp_enrich.py                       # 依優先順序補強，預設每次最多 1500 件
  python jp_enrich.py --limit 300           # 自訂處理件數
  python jp_enrich.py --sku 635139 --debug  # 只測單一商品，並把原始 HTML 存到 debug/jp/

翻譯：
  - 若有環境變數 ANTHROPIC_API_KEY，使用 Claude（品質最佳，建議）
  - 否則退回免金鑰的 Google 翻譯端點（可用，但語氣較生硬）
"""
import argparse
import concurrent.futures
import json
import os
import random
import re
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

JP_BASE = "https://www.dot-st.com"
TW_TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TW_TZ)
TODAY = NOW.strftime("%Y-%m-%d")

HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
    "Referer": "https://www.dot-st.com/",
}

SECTION_DETAIL = "商品詳細"
SECTION_REVIEW = "レビューの要約"

# 出現這些獨立標題時，表示前一個區塊已經結束
STOP_TITLES = [
    "商品詳細", "レビューの要約", "レビュー", "レビュー一覧", "お客様のレビュー", "カスタマーレビュー", "投稿されたレビュー",
    "サイズ", "サイズ表", "サイズについて", "サイズ・スペック", "コーディネート",
    "この商品を見た人は", "この商品を買った人は", "関連商品", "おすすめ商品", "おすすめ",
    "最近チェックした商品", "ランキング", "配送・返品について", "お届けについて", "返品・交換について",
    "ショップ情報", "ブランド情報", "ブランドについて", "よくあるご質問", "よくある質問",
    "商品に関するお問い合わせ", "お問い合わせ",
]
NOISE_LINES = {"もっと見る", "閉じる", "続きを読む", "詳細を見る", "すべて見る", "▼", "▲", ">", "＞", "もっとみる"}

# 狀態重試間隔（天）
RENDER_ENABLED = True
REFRESH_OK_DAYS = 30
RETRY_NOT_FOUND_DAYS = 7
RETRY_BLOCKED_DAYS = 1


# --------------------------------------------------------------------------- #
# 網路
# --------------------------------------------------------------------------- #
def fetch(url: str, timeout: int = 25, retries: int = 2):
    from curl_cffi import requests  # 延後匯入，方便離線測試解析函式

    for attempt in range(retries + 1):
        try:
            resp = requests.get(
                url, headers=HEADERS, impersonate="chrome", timeout=timeout, allow_redirects=True
            )
            if resp.status_code in (403, 429, 503) and attempt < retries:
                time.sleep(5 * (attempt + 1))
                continue
            return resp
        except Exception:
            if attempt == retries:
                return None
            time.sleep(2 * (attempt + 1))
    return None


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


_STOP_NORMS = {_norm(t) for t in STOP_TITLES}


def _clean_lines(raw: str) -> str:
    lines = []
    for line in raw.replace("　", " ").split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        # 行尾黏著的「もっと見る」等按鈕文字
        line = re.sub(r"\s*(?:もっと見る|もっとみる|続きを読む|詳細を見る|すべて見る|閉じる)\s*$", "", line).strip()
        if not line or line in NOISE_LINES:
            continue
        lines.append(line)
    text = "\n".join(lines)
    return text[:4000].strip()


def _collect_after(node, own_title: str) -> str:
    """從標題節點之後依文件順序收集文字，直到遇到下一個區塊標題"""
    from bs4 import NavigableString, Comment

    block_tags = {
        "p", "div", "li", "ul", "ol", "br", "tr", "dt", "dd", "dl", "table",
        "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "th", "td", "button",
    }
    own = _norm(own_title)
    parts = []
    for el in node.next_elements:
        if isinstance(el, Comment):
            continue
        if isinstance(el, NavigableString):
            t = str(el).strip()
            if not t:
                continue
            n = _norm(t)
            if n != own and n in _STOP_NORMS:
                break
            parts.append(t)
        elif getattr(el, "name", None) in ("h1", "h2", "h3", "h4", "h5", "h6"):
            # 遇到下一個標題＝區塊結束（標題本身的文字節點已在上面處理，這裡只處理「新標題」）
            if _norm(el.get_text()) != own and parts:
                break
            parts.append("\n")
        elif getattr(el, "name", None) in block_tags:
            parts.append("\n")
        if sum(len(p) for p in parts) > 6000:
            break
    return _clean_lines(" ".join(parts).replace(" \n ", "\n").replace("\n ", "\n").replace(" \n", "\n"))


def extract_section(soup, title: str) -> str:
    """找出標題為 title 的區塊文字；若頁面上有多處（如導覽頁籤），取內容最長者"""
    t_norm = _norm(title)
    best = ""
    for node in soup.find_all(string=True):
        n = _norm(str(node))
        if not n:
            continue
        if n == t_norm or (n.startswith(t_norm) and len(n) <= len(t_norm) + 6):
            text = _collect_after(node, title)
            # 若標題與內文同一段，去掉標題本身
            if len(text) > len(best):
                best = text
    return best


PARSER_VERSION = 3  # 解析／翻譯邏輯版本；提高後，舊版處理出的資料會在下次排程優先重做

_JSONLD_TYPES = {"Product", "ProductGroup"}


REVIEW_START = "良い点"
REVIEW_END_MARK = "示すものではありません"  # 免責聲明最後一句：…and STの見解を示すものではありません。
_DASH_LINE = re.compile(r"^[ー―─━\-=＝_・\s]{3,}$")


def extract_review_summary(text: str) -> str:
    """
    評論區渲染後的文字依序為：
      良い点 / （正文）/ お客さまの投稿に基づきAIで生成されたものです。/ 商品レビューは…見解を示すものではありません。
      / トップカスタマーレビュー / 並び替え … / 絞り込み … （後面是一大串篩選條件，全部不要）
    只取從「良い点」到免責聲明最後一句（含）。
    """
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if ln == REVIEW_START), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines)) if REVIEW_END_MARK in lines[i]), None)
    if end is None:
        # 找不到免責聲明時，寧可取空，也不要把篩選條件等雜訊混進來
        return ""
    block = lines[start : end + 1]
    return "\n".join(block) if len(block) >= 3 else ""


def strip_decor_lines(text: str) -> str:
    """移除只由「ーーー」之類符號組成的分隔線，並收斂連續空行"""
    out = []
    for ln in text.split("\n"):
        if _DASH_LINE.match(ln):
            continue
        if not ln.strip() and (not out or not out[-1]):
            continue
        out.append(ln.rstrip())
    return "\n".join(out).strip()


def jsonld_description(soup) -> str:
    """日本官網在頁面底部以伺服器端輸出 JSON-LD（ProductGroup），其 description 即「商品詳細」的說明文"""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text() or "{}")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for d in items:
            if isinstance(d, dict) and d.get("@type") in _JSONLD_TYPES and d.get("description"):
                return format_description(str(d["description"]))
    return ""


def format_description(text: str) -> str:
    """JSON-LD 的說明文換行都被壓成空白，依日文語句與段落記號還原成易讀的分行"""
    t = text.replace("\\n", "\n").replace("　", " ")
    t = re.sub(r"[ \t]*[ー―─\-]{3,}[ \t]*", "\n\n", t)          # 「ーーー」分隔線 → 空行
    t = re.sub(r"(?<=[。！？!?])[ \t]+", "\n", t)                 # 句末空白 → 換行
    t = re.sub(r"[ \t]+(?=(?:【|〈|＜|※|・))", "\n", t)           # 段落／條列記號前換行
    t = re.sub(r"(?<=】)[ \t]+", "\n", t)
    t = re.sub(r"(?<=〉)[ \t]+", "\n", t)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.split("\n")]
    out, blank = [], False
    for ln in lines:
        if not ln:
            blank = bool(out)
            continue
        if blank:
            out.append("")
            blank = False
        out.append(ln)
    return "\n".join(out)[:4000].strip()


def _looks_like_junk(text: str) -> bool:
    """Vue 範本殘字（{{ }}）、頁尾導覽等代表抓錯區塊"""
    return "{{" in text or "PAGE TOP" in text or "Copyright" in text


def _text_of(node) -> str:
    return _clean_lines(node.get_text("\n")) if node else ""


def parse_jp_page(html: str, rendered: bool = False) -> dict:
    """
    回傳 {"detail": str, "review": str, "detail_source": str}（找不到則為空字串）

    - 商品說明：優先取 JSON-LD（靜態 HTML 就有）；若是瀏覽器渲染後的頁面，另補上 #tab-info 內
      的商品コメント與素材／洗濯表示。
    - 使用心得摘要（レビューの要約）：由 Zeta Voice 以 JavaScript 載入，只有渲染後的頁面才有。
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    ld_desc = jsonld_description(soup)  # 先取，因為下面會移除 script

    detail, source = ld_desc, "jsonld"
    review = ""

    if rendered:
        # 商品コメント（basExp）：渲染後才有文字；與 JSON-LD 通常相同，取較完整者
        comment = _text_of(soup.select_one("#tab-info .item-detail-comment"))
        if comment and not _looks_like_junk(comment) and len(comment) > len(detail):
            detail, source = comment, "rendered"

        # 規格表：只挑對消費者有用的「素材」「洗濯表示」
        specs = []
        for tr in soup.select("#tab-info .item-detail-spectable tr"):
            th = _text_of(tr.find("th"))
            td = _text_of(tr.find("td"))
            if th in ("素材", "洗濯表示") and td and not _looks_like_junk(td):
                specs.append(f"{th}：{td.replace(chr(10), ' ')}")
        if specs:
            detail = (detail + "\n\n" if detail else "") + "\n".join(specs)

        # 使用心得摘要：只在評論區塊內找標題，避免誤抓頁面其他地方
        scope = soup.select_one("#zeta-voice-box") or soup.select_one("#tab-review")
        if scope is not None:
            for tag in scope(["script", "style", "noscript", "template"]):
                tag.decompose()
            cand = extract_review_summary(_text_of(scope))
            if cand and not _looks_like_junk(cand):
                review = cand

    detail = strip_decor_lines(detail)
    if len(detail) < 15 or _looks_like_junk(detail):
        detail = ""
    if len(review) < 10:
        review = ""
    return {"detail": detail, "review": review, "detail_source": source}


# --------------------------------------------------------------------------- #
# 瀏覽器渲染（取得 JavaScript 載入的素材與使用心得摘要）
# --------------------------------------------------------------------------- #
_tls = threading.local()


def render_page(url: str, timeout_ms: int = 35000) -> str | None:
    """用無頭瀏覽器載入頁面並等待評論區塊載入完成，回傳渲染後的 HTML；失敗回傳 None"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    try:
        if not hasattr(_tls, "browser"):
            _tls.pw = sync_playwright().start()
            _tls.browser = _tls.pw.chromium.launch(args=["--no-sandbox"])
            _tls.ctx = _tls.browser.new_context(locale="ja-JP", user_agent=RENDER_UA)
            # 圖片、字型、影片與追蹤碼不影響文字，擋掉以加快速度
            _tls.ctx.route(
                "**/*",
                lambda r: r.abort()
                if r.request.resource_type in ("image", "media", "font")
                else r.continue_(),
            )
        page = _tls.ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            # 商品コメント由 Vue 填入
            try:
                page.wait_for_function(
                    "() => { const e = document.querySelector('#tab-info .item-detail-comment');"
                    " return e && e.innerText.trim().length > 10; }",
                    timeout=15000,
                )
            except Exception:
                pass
            # 評論區（Zeta Voice）載入
            try:
                page.wait_for_function(
                    "() => { const e = document.querySelector('#ZVList');"
                    " return e && e.innerText.trim().length > 20; }",
                    timeout=15000,
                )
            except Exception:
                pass
            page.wait_for_timeout(800)
            return page.content()
        finally:
            page.close()
    except Exception as exc:
        print(f"[render] {url} 失敗：{str(exc)[:120]}", flush=True)
        return None


RENDER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# 官網商品頁網址比對
# --------------------------------------------------------------------------- #
# 日本官網（dot-st.com）各品牌的網址代號。來源：官網導覽列實際連結（/{代號}/）。
# 商品頁網址格式：https://www.dot-st.com/{代號}/disp/item/{貨號}/
BRAND_SLUGS = {
    "LAKOLE": "lakole", "niko and ...": "nikoand", "studio CLIP": "studioclip",
    "GLOBAL WORK": "globalwork", "repipi armario": "repipiarmario", "LOWRYS FARM": "lowrysfarm",
    "JEANASIS": "jeanasis", "RAGEBLUE": "rageblue", "PAGEBOY": "pageboy", "LEPSIM": "lepsim",
    "HARE": "hare", "Heather": "heather", "BARNYARDSTORM": "barnyardstorm",
    "apart by lowrys": "apartbylowrys", "mysty woman": "mystywoman", "Andemiu": "andemiu",
    "Elura": "elura", "ALAND": "aland", "Chaos": "chaos", "Curensology": "curensology",
    "BABYLONE": "babylone", "BAYFLOW": "bayflow", "◎index": "index",
}
# 品牌對不上時，依序嘗試的代號（只在品牌未知時使用）
FALLBACK_SLUGS = [
    "nikoand", "studioclip", "globalwork", "lowrysfarm", "lakole", "lepsim", "pageboy", "jeanasis",
    "rageblue", "repipiarmario", "hare", "heather", "index", "apartbylowrys", "mystywoman", "andemiu",
    "elura", "elmira", "aland", "moodisme", "todaysspecial", "georges", "barnyardstorm", "babylone",
    "chaos", "curensology", "bayflow", "brill",
]
MAX_CANDIDATES = 10
RESOLVER_VERSION = 2  # 找頁面邏輯版本；提高後，先前「找不到」的商品會立刻重試


def _abs(url: str) -> str:
    return url if url.startswith("http") else JP_BASE + url


def jp_brand(rec: dict) -> str:
    """商品的品牌；舊資料標成「其他品牌」時，依標題重新辨識（沿用爬蟲的辨識規則）"""
    brand = rec.get("brand") or ""
    if brand in ("", "其他品牌"):
        try:
            from scraper import match_known_brand

            brand = match_known_brand(rec.get("title", "")) or brand
        except Exception:
            pass
    return brand


def candidate_urls(sku: str, brand: str, known_url: str | None) -> list[str]:
    urls = [known_url] if known_url else []
    slug = BRAND_SLUGS.get(brand)
    slugs = [slug] if slug else []
    if not slug:
        guess = re.sub(r"[^a-z0-9]", "", brand.lower())
        if guess:
            slugs.append(guess)
        slugs += FALLBACK_SLUGS
    urls += [f"{JP_BASE}/{sl}/disp/item/{sku}/" for sl in dict.fromkeys(slugs)]
    return list(dict.fromkeys(urls))[:MAX_CANDIDATES]


def _is_item_page(resp, sku: str) -> bool:
    if resp is None or resp.status_code != 200:
        return False
    final = str(getattr(resp, "url", "") or "")
    if final:
        return f"/disp/item/{sku}" in final
    return f"/disp/item/{sku}" in resp.text and "product-jsonld" in resp.text


def resolve_jp_page(sku: str, brand: str, known_url: str | None):
    """
    依品牌代號組出日本官網商品頁網址並確認頁面存在。
    回傳 (status, url, html)；status: ok / not_found / blocked
    """
    blocked = False
    for url in candidate_urls(sku, brand, known_url):
        resp = fetch(url)
        if _is_item_page(resp, sku):
            return "ok", url, resp.text
        if resp is not None and resp.status_code in (403, 429, 503):
            blocked = True
    return ("blocked" if blocked else "not_found"), None, ""


# --------------------------------------------------------------------------- #
# 翻譯（日文 → 台灣繁體中文）
# --------------------------------------------------------------------------- #
SYSTEM_DETAIL = (
    "你是專業的日文轉台灣繁體中文服飾電商譯者。請把使用者提供的日本服飾商品說明，"
    "翻成流暢、自然、符合台灣用語習慣的繁體中文。規則：\n"
    "1. 只輸出譯文，不要加任何說明、前言或結語。\n"
    "2. 保留原文的換行與條列結構。\n"
    "3. 數字、尺寸、素材成分比例、洗滌方式必須照實翻譯，不可增減或臆測原文沒有的資訊。\n"
    "4. 品牌名、型號、色名可保留原文或採台灣常見譯名。\n"
    "5. 使用台灣慣用詞彙（例如：褲子、外套、洗衣機、尺寸、材質）。"
)
SYSTEM_REVIEW = (
    "你是專業的日文轉台灣繁體中文服飾電商譯者。以下是日本官網對顧客使用心得所做的摘要，"
    "請翻成流暢、自然、符合台灣用語習慣的繁體中文，語氣保持客觀。規則：\n"
    "1. 只輸出譯文，不要加任何說明、前言或結語。\n"
    "2. 保留原文的換行與條列結構。\n"
    "3. 不可增減或臆測原文沒有的資訊。\n"
    "4. 使用台灣慣用詞彙（例如：褲子、外套、尺寸、版型、質感）。"
)


def translate_claude(text: str, system: str) -> str | None:
    from curl_cffi import requests

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("JP_TRANSLATE_MODEL", "claude-haiku-5-5")
    for attempt in range(3):
        try:
            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 2000,
                    "system": system,
                    "messages": [{"role": "user", "content": text}],
                },
                timeout=60,
            )
            if resp.status_code == 200:
                blocks = resp.json().get("content", [])
                out = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
                return out or None
            if resp.status_code in (429, 500, 502, 503, 529):
                time.sleep(4 * (attempt + 1))
                continue
            print(f"[翻譯] Claude API 回應 {resp.status_code}: {resp.text[:200]}", flush=True)
            return None
        except Exception as exc:
            print(f"[翻譯] Claude API 例外：{exc}", flush=True)
            time.sleep(3 * (attempt + 1))
    return None


# --- Google 翻譯（免金鑰備援）：全域節流、端點輪替、退避重試 ----------------------
TR_VERSION = 1  # 翻譯後處理規則版本；改了對照表或轉換邏輯時提高，舊快取會作廢
TR_CACHE_PATH = "data/jp_tr_cache.json"
TR_MIN_INTERVAL = float(os.environ.get("JP_TR_INTERVAL", "1.0"))  # 兩次請求最短間隔（秒）
_tr_lock = threading.Lock()
_tr_next = 0.0
_tr_cache: dict[str, str] = {}
_tr_count: dict[str, int] = {}
TR_STATS = {"requests": 0, "fail": 0, "hits": 0}
_tr_fail_logged = 0


def _throttle(extra: float = 0.0):
    """所有執行緒共用的節流：確保兩次請求之間至少間隔 TR_MIN_INTERVAL 秒"""
    global _tr_next
    with _tr_lock:
        wait = _tr_next - time.time()
        if wait > 0:
            time.sleep(wait)
        _tr_next = time.time() + TR_MIN_INTERVAL + extra


def _gtx_once(text: str, endpoint: int):
    """回傳 (譯文或 None, 狀態說明)"""
    from curl_cffi import requests

    if endpoint == 0:
        resp = requests.post(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "ja", "tl": "zh-TW", "dt": "t"},
            data={"q": text},
            timeout=30,
        )
    else:
        resp = requests.get(
            "https://clients5.google.com/translate_a/t",
            params={"client": "dict-chrome-ex", "sl": "ja", "tl": "zh-TW", "q": text},
            timeout=30,
        )
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code} {resp.text[:80]!r}"
    data = resp.json()
    if endpoint == 0:
        return "".join(seg[0] for seg in data[0] if seg and seg[0]), "ok"
    if isinstance(data, dict) and data.get("sentences"):
        return "".join(x.get("trans", "") for x in data["sentences"]), "ok"
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, str):
            return "".join(x for x in data if isinstance(x, str)), "ok"
        if isinstance(first, list) and first and isinstance(first[0], str):
            return "".join(x[0] for x in data if x and isinstance(x[0], str)), "ok"
    return None, "unexpected response"


TR_DISABLED = False          # 斷路器：連續失敗過多就停用翻譯，避免空等數小時
_tr_consec_fail = 0
TR_FAIL_LIMIT = 6            # 連續幾次整組端點都失敗就停用


def _lingva_once(text: str, host: str):
    from curl_cffi import requests
    from urllib.parse import quote

    resp = requests.get(f"https://{host}/api/v1/ja/zh-TW/{quote(text, safe='')}", timeout=30)
    if resp.status_code != 200:
        return None, f"{host} HTTP {resp.status_code}"
    t = (resp.json() or {}).get("translation")
    return (t, "ok") if t else (None, f"{host} empty")


def gtx_translate(text: str) -> str | None:
    """翻譯一段文字；依序嘗試 Google 兩個端點與 Lingva 公開鏡像，全部失敗回傳 None。
    GitHub 的機房 IP 常被 Google 限流（HTTP 429/500），所以失敗不長時間重試，改由斷路器停用。"""
    global _tr_fail_logged, TR_DISABLED, _tr_consec_fail
    if TR_DISABLED:
        return None
    tries = [("g0", lambda t: _gtx_once(t, 0)), ("g1", lambda t: _gtx_once(t, 1))]
    if len(text) <= 1200:  # Lingva 把文字放在網址裡，只用於短文字
        tries += [("lingva", lambda t, h=h: _lingva_once(t, h)) for h in LINGVA_HOSTS]
    for name, fn in tries:
        _throttle()
        TR_STATS["requests"] += 1
        try:
            zh, why = fn(text)
        except Exception as exc:
            zh, why = None, f"exception {str(exc)[:80]}"
        if zh and zh.strip():
            _tr_consec_fail = 0
            return zh
        TR_STATS["fail"] += 1
        if _tr_fail_logged < 8:
            _tr_fail_logged += 1
            print(f"[翻譯] 失敗（{name}）：{why}", flush=True)
        if "429" in str(why):
            time.sleep(5)
    _tr_consec_fail += 1
    if _tr_consec_fail >= TR_FAIL_LIMIT:
        TR_DISABLED = True
        print("[翻譯] 連續失敗，本次停用伺服器端翻譯（頁面會改由瀏覽器即時翻譯，下次排程再補）", flush=True)
    return None


LINGVA_HOSTS = ["lingva.ml", "lingva.lunar.icu"]


def load_tr_cache():
    try:
        with open(TR_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == TR_VERSION:
            _tr_cache.update(data.get("lines", {}))
    except Exception:
        pass


def save_tr_cache():
    """只保存「出現過兩次以上」的行（各商品共用的注意事項、品牌固定文案等），避免快取無限膨脹"""
    keep = {ln: zh for ln, zh in _tr_cache.items() if _tr_count.get(ln, 0) >= 2 or ln in _persisted}
    try:
        with open(TR_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({"version": TR_VERSION, "lines": keep}, f, ensure_ascii=False, indent=0)
    except Exception as exc:
        print(f"[翻譯] 快取寫入失敗：{exc}", flush=True)


_persisted: set[str] = set()


def translate_many(lines: list[str], kind: str):
    """
    把多行日文翻成台灣繁體。回傳 {日文行: 譯文}；任何一行失敗回傳 None。
    相同的行只翻一次（命中快取），其餘合併成少數幾次請求。
    """
    result: dict[str, str] = {}
    todo: list[str] = []
    for ln in lines:
        _tr_count[ln] = _tr_count.get(ln, 0) + 1
        if ln in result:
            continue
        if ln in _tr_cache:
            result[ln] = _tr_cache[ln]
            TR_STATS["hits"] += 1
        elif ln not in todo:
            todo.append(ln)
    if not todo:
        return result

    def store(ln, zh):
        zh = zh.strip()
        result[ln] = zh
        _tr_cache[ln] = zh

    # 有 Claude 金鑰時優先使用
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        system = SYSTEM_DETAIL if kind == "detail" else SYSTEM_REVIEW
        out = translate_claude("\n".join(todo), system)
        parts = [p for p in (out or "").split("\n") if p.strip()]
        if out and len(parts) == len(todo):
            for ln, zh in zip(todo, parts):
                store(ln, zh)
            return result

    # 免金鑰：把待翻的行合併成每批約 1200 字，一次請求
    batches, cur, size = [], [], 0
    for ln in todo:
        if cur and size + len(ln) > 1200:
            batches.append(cur)
            cur, size = [], 0
        cur.append(ln)
        size += len(ln) + 1
    if cur:
        batches.append(cur)

    for batch in batches:
        zh_all = gtx_translate("\n".join(batch))
        parts = [p for p in (zh_all or "").split("\n")]
        if zh_all and len([p for p in parts if p.strip()]) == len(batch):
            parts = [p for p in parts if p.strip()]
            for ln, zh in zip(batch, parts):
                store(ln, to_tw(zh))
            continue
        # 行數對不上（翻譯把行合併或拆開了）：逐行翻
        for ln in batch:
            zh = gtx_translate(ln)
            if not zh:
                return None
            store(ln, to_tw(zh))
    return result


# --- 繁體中文（台灣）後處理 ---------------------------------------------------
# Google 翻譯即使指定繁體，仍常混入簡體字與中國大陸用語。處理順序：
#   1) OpenCC s2twp：簡體字 → 繁體字，並套用台灣慣用詞彙
#   2) 服飾用語對照表：補上 OpenCC 沒涵蓋的詞
TW_GLOSSARY = [
    ("面料", "布料"), ("佩戴", "穿戴"), ("厘米", "公分"), ("釐米", "公分"),
    ("垂坠", "垂墜"), ("宽松", "寬鬆"), ("寬松", "寬鬆"), ("显瘦", "顯瘦"), ("松紧", "鬆緊"),
    ("開叉", "開衩"), ("衩口", "開衩"), ("不起球", "不易起毛球"), ("起球", "起毛球"),
    ("性價比", "CP值"), ("質量", "品質"), ("視頻", "影片"), ("尺碼", "尺寸"), ("打底", "內搭"),
]
# 沒有 OpenCC 時，用來偵測「明確是簡體」的字（兩岸字形不同的常見字）
_SIMPLIFIED_PROBE = set("们说还与衬裤让时带领风头为质对针织开这来现发长见门东车买卖马鸟鱼国应听写专业优点极给红蓝绿绒袜袄缝线脚鞋帽围裙裤暖轻厚薄软颜处实体样让总觉记认识")

_opencc = None


def get_opencc():
    """回傳 OpenCC('s2twp') 轉換器；套件沒裝或不能用時回傳 None"""
    global _opencc
    if _opencc is None:
        try:
            from opencc import OpenCC

            cc = OpenCC("s2twp")
            if cc.convert("这个裤子很舒适") != "這個褲子很舒適":
                raise RuntimeError("OpenCC 自我檢查失敗")
            _opencc = cc
        except Exception as exc:
            print(f"[翻譯] 無法使用 OpenCC：{exc}", flush=True)
            _opencc = False
    return _opencc or None


def to_tw(text: str) -> str:
    """把翻譯結果整理成台灣繁體中文"""
    cc = get_opencc()
    if cc:
        text = cc.convert(text)
    for src, dst in TW_GLOSSARY:
        if src != dst:
            text = text.replace(src, dst)
    # 常見標點：簡體環境的引號、半形標點改為全形
    text = text.replace("“", "「").replace("”", "」").replace("‘", "『").replace("’", "』")
    text = re.sub(r"(?<=[\u4e00-\u9fff」』）])\s*,\s*(?=[\u4e00-\u9fff「『（])", "，", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff」』）])\s*;\s*(?=[\u4e00-\u9fff「『（])", "；", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff」』）])\s*:\s*(?=[\u4e00-\u9fff「『（])", "：", text)
    return text


def has_simplified(text: str) -> bool:
    return any(c in _SIMPLIFIED_PROBE for c in text or "")


# --- 使用心得摘要：固定句型不交給機器翻譯 --------------------------------------
REVIEW_HEADINGS = {"良い点": "優點", "気になる点": "待留意的地方", "悪い点": "缺點", "改善点": "待改善的地方"}
REVIEW_FIXED = [
    ("お客さまの投稿に基づきAIで生成されたものです", "本摘要由 AI 根據顧客的投稿生成。"),
    ("見解を示すものではありません", "商品評論為顧客本人的感想與意見，不代表 and ST 的立場。"),
]


def translate_review(ja: str):
    """
    逐行處理：標題與免責聲明用固定的台灣繁體譯文（避免被機器翻譯弄壞，例如把 and ST 吃掉）；
    其餘正文才翻譯。回傳 (譯文或 None, 引擎名稱)
    """
    slots, body = [], []
    for ln in ja.split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        if ln in REVIEW_HEADINGS:
            slots.append(("fixed", REVIEW_HEADINGS[ln]))
            continue
        fixed = next((zh for key, zh in REVIEW_FIXED if key in ln), None)
        if fixed:
            slots.append(("fixed", fixed))
            continue
        slots.append(("tr", ln))
        body.append(ln)
    done = translate_many(body, "review") if body else {}
    if done is None:
        return None, ""
    out = [val if kind == "fixed" else done[val] for kind, val in slots]
    return "\n".join(out), _engine_name()


def translate(text: str, kind: str):
    """商品說明：逐行翻譯並保留原有分行與空行。回傳 (譯文或 None, 引擎名稱)"""
    lines = text.split("\n")
    body = [ln.strip() for ln in lines if ln.strip()]
    done = translate_many(body, kind) if body else {}
    if done is None:
        return None, ""
    out = [done[ln.strip()] if ln.strip() else "" for ln in lines]
    return "\n".join(out).strip(), _engine_name()


def _engine_name() -> str:
    return "claude" if os.environ.get("ANTHROPIC_API_KEY", "").strip() else "gtx"


# --------------------------------------------------------------------------- #
# 單件處理與排程
# --------------------------------------------------------------------------- #
def days_since(date_str: str | None) -> float:
    if not date_str:
        return 9999
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=TW_TZ)
        return (NOW - d).total_seconds() / 86400
    except Exception:
        return 9999


def needs_translation(jp: dict) -> bool:
    return bool(
        (jp.get("detail_ja") and not jp.get("detail_zh")) or (jp.get("review_ja") and not jp.get("review_zh"))
    )


def priority(rec: dict) -> int | None:
    """數字越小越優先；None 表示目前不需處理。
    -1 舊版解析結果｜0 從未處理／找頁面邏輯已更新｜1 只缺翻譯｜2 已有靜態說明、待渲染取得使用心得
    3 定期更新｜4 先前找不到／被擋，隔段時間重試"""
    jp = rec.get("jp") or {}
    status = jp.get("status")
    age = days_since(jp.get("checked_at"))
    if not status:
        return 0
    if status in ("ok", "no_sections", "pending_render") and jp.get("parser_version") != PARSER_VERSION:
        return -1
    if status in ("not_found", "blocked") and jp.get("resolver_version") != RESOLVER_VERSION:
        return 0
    if status == "pending_render":
        return 1 if needs_translation(jp) else 2
    if status == "ok":
        if needs_translation(jp):
            return 1
        return 3 if age >= REFRESH_OK_DAYS else None
    if status == "blocked":
        return 4 if age >= RETRY_BLOCKED_DAYS else None
    if status == "no_sections":
        return 4 if age >= RETRY_NOT_FOUND_DAYS else None
    return 4 if age >= RETRY_NOT_FOUND_DAYS else None


def apply_translation(jp: dict, old: dict, parsed: dict):
    """把解析結果寫入 jp，需要時翻譯（原文沒變且已有譯文就不重翻）"""
    for kind, key in (("detail", "detail"), ("review", "review")):
        ja = parsed.get(key)
        if not ja:
            jp.pop(f"{key}_ja", None)
            jp.pop(f"{key}_zh", None)
            continue
        if ja != old.get(f"{key}_ja") or not old.get(f"{key}_zh"):
            jp[f"{key}_ja"] = ja
            jp.pop(f"{key}_zh", None)
            zh, engine = translate_review(ja) if kind == "review" else translate(ja, kind)
            if zh:
                jp[f"{key}_zh"] = zh
                jp["translator"] = engine


def translate_only(rec: dict) -> dict:
    """已有日文原文、只缺譯文：不重新抓頁面，直接補翻"""
    jp = dict(rec.get("jp") or {})
    parsed = {"detail": jp.get("detail_ja"), "review": jp.get("review_ja")}
    apply_translation(jp, {}, parsed)  # old 為空 → 一律重翻缺譯文的欄位
    return jp


def process_item(rec: dict, debug: bool = False, render: bool = True) -> dict:
    """回傳新的 jp 欄位內容。render=False 時只抓靜態頁（快），使用心得留待第二階段渲染取得"""
    sku = rec["sku"]
    old = rec.get("jp") or {}
    jp = dict(old)
    # 只缺翻譯、已有原文（且不需再渲染）：直接補翻
    if old.get("status") in ("ok", "pending_render") and old.get("parser_version") == PARSER_VERSION \
            and needs_translation(old) and not (render and old.get("status") == "pending_render"):
        return translate_only(rec)

    time.sleep(0.3 + random.uniform(0.0, 0.3))
    status, url, html = resolve_jp_page(sku, jp_brand(rec), old.get("url"))
    jp["checked_at"] = TODAY
    jp["resolver_version"] = RESOLVER_VERSION

    if status != "ok":
        jp["status"] = status
        return jp

    jp["url"] = url
    if debug:
        os.makedirs("debug/jp", exist_ok=True)
        with open(f"debug/jp/{sku}.html", "w", encoding="utf-8") as f:
            f.write(html)

    parsed = parse_jp_page(html)
    rendered_ok = False
    if render and RENDER_ENABLED:
        rendered = render_page(url)
        if rendered:
            rendered_ok = True
            if debug:
                with open(f"debug/jp/{sku}.rendered.html", "w", encoding="utf-8") as f:
                    f.write(rendered)
            parsed_r = parse_jp_page(rendered, rendered=True)
            if parsed_r["detail"] or not parsed["detail"]:
                parsed["detail"], parsed["detail_source"] = (
                    parsed_r["detail"] or parsed["detail"],
                    parsed_r["detail_source"],
                )
            parsed["review"] = parsed_r["review"]
        jp["rendered"] = rendered_ok
    else:
        jp["rendered"] = False

    jp["parser_version"] = PARSER_VERSION
    if not render and not parsed["detail"]:
        jp["status"] = "pending_render"  # 靜態頁沒有說明，交給第二階段渲染
        return jp
    if not parsed["detail"] and not parsed["review"]:
        jp["status"] = "no_sections" if (rendered_ok or not RENDER_ENABLED) else "pending_render"
        for k in ("detail_ja", "detail_zh", "review_ja", "review_zh"):
            jp.pop(k, None)
        return jp

    done_render = render and (rendered_ok or not RENDER_ENABLED)
    jp["status"] = "ok" if done_render else "pending_render"
    apply_translation(jp, old, parsed)
    jp["detail_source"] = parsed.get("detail_source", "page")
    return jp


def load_record(sku: str) -> dict | None:
    path = f"data/items/{sku}.json"
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_record(rec: dict):
    with open(f"data/items/{rec['sku']}.json", "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2)


def run_phase(name, targets, render, workers, deadline, args, stats):
    """執行一個階段；回傳處理件數"""
    if not targets:
        return 0
    print(f"[{name}] 預計處理 {len(targets)} 件", flush=True)
    done = 0

    def work(sku: str):
        rec = load_record(sku)
        if not rec or time.time() > deadline:
            return sku, rec, None
        try:
            return sku, rec, process_item(rec, debug=args.debug, render=render)
        except Exception as exc:  # 單件失敗不影響整批
            print(f"[錯誤] {sku}：{str(exc)[:150]}", flush=True)
            return sku, rec, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for sku, rec, jp in ex.map(work, targets):
            done += 1
            if jp is None:
                continue
            rec["jp"] = jp
            save_record(rec)
            stats[jp["status"]] = stats.get(jp["status"], 0) + 1
            if jp["status"] == "ok" and needs_translation(jp):
                stats["untranslated"] += 1
            if args.debug:
                print(json.dumps(jp, ensure_ascii=False, indent=2), flush=True)
            if done % 100 == 0 or done == len(targets):
                print(f"[{name}] 進度 {done}/{len(targets)} | {stats} | 翻譯 {TR_STATS}", flush=True)
                if _tr_cache:
                    save_tr_cache()
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=3000, help="每個階段最多處理幾件")
    ap.add_argument("--budget-min", type=int, default=240, help="超過此分鐘數就不再開始新的項目")
    ap.add_argument("--sku", help="只處理指定貨號（測試用）")
    ap.add_argument("--debug", action="store_true", help="儲存原始 HTML 並印出解析結果")
    ap.add_argument("--no-render", action="store_true", help="不啟動瀏覽器渲染（只抓靜態商品說明，不含使用心得摘要）")
    ap.add_argument("--workers", type=int, default=3, help="瀏覽器渲染階段的同時處理數")
    args = ap.parse_args()
    global RENDER_ENABLED
    RENDER_ENABLED = not args.no_render

    if not os.environ.get("ANTHROPIC_API_KEY", "").strip() and get_opencc() is None:
        print("[錯誤] 沒有 OpenCC，翻譯結果無法保證是台灣繁體中文。請先 pip install opencc-python-reimplemented", flush=True)
        sys.exit(1)

    if not os.path.exists("data/index.json"):
        print("找不到 data/index.json，請先執行 scraper.py", flush=True)
        sys.exit(1)
    with open("data/index.json", "r", encoding="utf-8") as f:
        index_items = json.load(f).get("items", [])

    load_tr_cache()
    _persisted.update(_tr_cache.keys())
    print(f"翻譯引擎：{'Claude' if os.environ.get('ANTHROPIC_API_KEY') else 'Google 免金鑰備援'}；快取 {len(_tr_cache)} 行", flush=True)

    deadline = time.time() + args.budget_min * 60
    stats = {"ok": 0, "pending_render": 0, "no_sections": 0, "not_found": 0, "blocked": 0, "untranslated": 0}

    def collect(pset):
        ordered = sorted(index_items, key=lambda x: x.get("listed_date", ""), reverse=True)
        out = []
        for it in ordered:
            rec = load_record(it["sku"])
            if not rec:
                continue
            p = priority(rec)
            if p in pset:
                out.append((p, it["sku"]))
        out.sort(key=lambda x: x[0])
        return [sku for _, sku in out][: args.limit]

    if args.sku:
        run_phase("單件", [args.sku], True, 1, deadline, args, stats)
    else:
        # 階段一：靜態抓取（快）＋翻譯補齊，讓大多數商品先有「商品詳細」
        run_phase("靜態", collect({-1, 0, 1}), False, 2, deadline, args, stats)
        # 階段二：瀏覽器渲染，取得使用心得摘要與動態載入的說明
        if RENDER_ENABLED:
            run_phase("渲染", collect({2, 3, 4}), True, args.workers, deadline, args, stats)

    save_tr_cache()
    print(f"完成：{stats} | 翻譯 {TR_STATS}", flush=True)
    if stats["blocked"] and not stats["ok"] and not stats["pending_render"]:
        print("[警告] 日本官網拒絕連線（可能封鎖資料中心 IP），本次沒有取得任何頁面。", flush=True)


if __name__ == "__main__":
    main()
