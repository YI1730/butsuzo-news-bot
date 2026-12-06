"""docs/data/news.json の件数上限を「取得元（source）ごと」に適用する共通処理。

以前は各スクリプトが全体で 500 件に切り詰めていたため、Google ニュースの
取り込みが増えると、特別公開（kanbutsu 等）や書籍・グッズ（amazon_goods）の
記事が押し出されて消えていた。取得元ごとに上限を持たせ、互いに影響しないようにする。
"""

from __future__ import annotations

import re

from collections import defaultdict
from datetime import datetime, timedelta, timezone

MAX_ITEMS_PER_SOURCE = 300

# AI 採点（curate_news.py）のしきい値。ダッシュボード表示でも同じ値を使う。
CANDIDATE_THRESHOLD = 70   # これ以上を「⭐配信候補」として投稿文を作り通知する
NOISE_THRESHOLD = 30       # これ未満はダッシュボードのニュースタブに出さない


MAX_BOOK_ITEMS = 5000   # 書籍と雑誌は漏らさず残す（グッズの新着に押し出されないよう、別の枠にする）


def trim_per_source(items: list[dict], cap: int = MAX_ITEMS_PER_SOURCE) -> list[dict]:
    """並び順（新しい順）を保ったまま、各 source を先頭から cap 件までに絞る。
    Amazon の書籍と雑誌は、グッズとは別の枠（MAX_BOOK_ITEMS 件）で数える。"""
    counts: dict[tuple, int] = defaultdict(int)
    kept = []
    for item in items:
        src = item.get("source", "")
        is_book = src == "amazon_goods" and goods_kind(item) != "goods"
        key = (src, is_book)
        if counts[key] < (MAX_BOOK_ITEMS if is_book else cap):
            counts[key] += 1
            kept.append(item)
    return kept


NEWS_POST_HEADER = "【仏像速報】"

# PWA の「スキップ」で投稿済みとして扱う記事（記事の id と URL だけ。PWA が GitHub に直接書く）
from pathlib import Path as _Path  # noqa: E402
SKIPPED_FILE = _Path(__file__).parent / "docs" / "data" / "skipped_news.json"


def load_skipped() -> tuple[set[str], set[str]]:
    """スキップした記事の (id の集合, URL の集合)。ファイルが無ければ空。"""
    import json as _json
    try:
        items = _json.loads(SKIPPED_FILE.read_text(encoding="utf-8")).get("items", [])
    except Exception:
        return set(), set()
    return ({x["id"] for x in items if x.get("id")}, {x["url"] for x in items if x.get("url")})


def clean_news_title(title: str) -> str:
    """Google ニュースのタイトル末尾の「 - 配信元名」を除く。"""
    head, sep, _ = title.rpartition(" - ")
    return head.strip() if sep and head.strip() else title.strip()


NEWS_TITLE_MAX = 70   # 投稿に載せる記事タイトルの上限（字）。長い題名で文章が削られないように


def post_title(title: str, limit: int = NEWS_TITLE_MAX) -> str:
    """投稿に載せる記事タイトル。長すぎるときは、区切り（。・空白）で、無ければ字数で「…」に縮める。"""
    t = clean_news_title(title)
    if len(t) <= limit:
        return t
    cut = t[:limit]
    m = max(cut.rfind("。"), cut.rfind(" "), cut.rfind("　"))
    return (cut[:m + 1] if m >= limit // 2 and cut[m] == "。" else cut[:m] if m >= limit // 2 else cut).rstrip() + "…"


def compose_news_post(comment: str, title: str, header: str = NEWS_POST_HEADER, max_title: int | None = None) -> str:
    """ニュース投稿の本文。文章 → 【見出し】記事タイトル の順（URL は X が末尾に付ける）。

    見出しは通常【仏像速報】。御開帳カレンダーのリマインドでは【あすから公開】などに変わる。
    max_title を渡すと、長い記事タイトルを縮める（ニュースは NEWS_TITLE_MAX。書名は切らないので渡さない）。
    """
    t = post_title(title, max_title) if max_title else clean_news_title(title)
    return f"{comment.strip()}\n\n{header}{t}"


# ── 書籍の並び順（generate_dashboard.py が並べる。rank_books.py が採点） ──
# 並び順は「発売日の新しい順」（予約受付中の新刊が先頭）。発売日が同じなら取り込み日の新しい順、発売日不明は最後。
BOOK_HIDE_BELOW = 10         # これ未満は仏像と無関係とみなし表示しない
BOOK_KIND_MAGAZINE = "magazine"            # 雑誌の仏像特集号（scrape_magazines.py）
BOOK_HEADER_BOOK = "【仏像新刊】"
BOOK_HEADER_MAGAZINE = "【仏像特集】"


BOOK_HEADER_J_BOOK = "【仏像の本】"           # 2つめのアカウント（美しい日本の仏像）側の見出し
BOOK_HEADER_J_MAGAZINE = "【仏像特集号】"
BOOK_HEADER_J_GOODS = "【仏像のグッズ】"
BOOK_J_HASHTAGS = ""   # 書籍・グッズの投稿はタグなし（book_hashtags）。2026-12-07 まで "#仏像"
BOOK_MAIN_TAG = "butsuzo03-22"
BOOK_J_TAG = "j_butsuzo-22"
BOOK_J_DELAY_DAYS = 0                           # 2つめのアカウントも取り込み直後から投稿できる（2026-11-13 代表の判断で日をずらすのをやめた）


def book_header(item: dict, account: str = "main") -> str:
    """書籍の投稿の見出し。account="main" は【仏像新刊】／雑誌は【仏像特集】、account="j" は【仏像の本】／【仏像特集号】。
    item の header には左右されない。"""
    mag = item.get("book_kind") == BOOK_KIND_MAGAZINE
    if account == "j":
        if goods_kind(item) == "goods":
            return BOOK_HEADER_J_GOODS
        return BOOK_HEADER_J_MAGAZINE if mag else BOOK_HEADER_J_BOOK
    return BOOK_HEADER_MAGAZINE if mag else BOOK_HEADER_BOOK


def set_amazon_tag(url: str, tag: str) -> str:
    """Amazon の URL のアソシエイトタグを tag にする（Amazon 以外の URL はそのまま）。"""
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

    if "amazon.co.jp" not in url:
        return url
    parsed = urlparse(url)
    qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
    qs["tag"] = tag
    return urlunparse(parsed._replace(query=urlencode(qs)))


def is_affiliate_url(url: str) -> bool:
    return "amazon.co.jp" in url and "tag=" in url


def with_pr(hashtags: str, url: str = "") -> str:
    """ハッシュタグをそのまま返す（#PR は付けない。2026-11-10 代表の判断で取り消し）。残っていれば外す。"""
    return " ".join(hashtags.replace("#PR", "").split())


def book_link(item: dict, account: str = "main") -> str:
    """投稿に付けるリンク。account="j" は2つめのアカウントのタグ。"""
    url = item.get("url", "")
    return set_amazon_tag(url, BOOK_J_TAG) if account == "j" else url


def book_hashtags(item: dict, account: str = "main") -> str:
    """書籍・雑誌・グッズの投稿にはハッシュタグを付けない（2026-12-07 代表の判断）。
    タグがあると読み手がタグを押して離れ、Amazon のリンクが踏まれにくくなるため。両方のアカウントとも。"""
    return ""


def book_post_tail(item: dict, account: str = "main") -> str:
    """紹介文の後ろに付く部分: 「\n\n【見出し】書名\n#PR #タグ…」。"""
    tags = book_hashtags(item, account)
    return compose_news_post("", item.get("title", ""), book_header(item, account)) + (f"\n{tags}" if tags else "")


GOODS_TITLE_WORDS = ("カレンダー", "フィギュア", "御朱印帳", "手ぬぐい", "手拭", "ポスター", "ストラップ", "キーホルダー",
                     "ぬいぐるみ", "置物", "Tシャツ", "トートバッグ", "マグカップ", "ステッカー", "シール", "缶バッジ",
                     "アクリルスタンド", "ガチャ", "カプセルトイ", "パズル", "一筆箋", "ポストカード", "クリアファイル")


MAG_AMAZON_WAIT_DAYS = 7     # 雑誌は Amazon の商品ページが見つかるまで出さない。発売日からこの日数たっても無ければ出版社のリンクで出す
MAG_AMAZON_WAIT_NO_DATE_DAYS = 14   # 発売日が分からない号は、取り込んでからこの日数


def magazine_waiting_amazon(item: dict, now: datetime | None = None) -> bool:
    """Amazon のリンク（アソシエイト）が無い雑誌の号を、PWA に出さずに待たせるか。
    出版社・Fujisan のリンクでは紹介料にならないため、Amazon に載るまで待つ。
    待つのは「発売日から MAG_AMAZON_WAIT_DAYS 日」と「取り込んでから MAG_AMAZON_WAIT_DAYS 日」の遅いほうまで
    （発売日が分からなければ取り込んでから MAG_AMAZON_WAIT_NO_DATE_DAYS 日）。過ぎたら出版社のリンクで出す。"""
    if item.get("book_kind") != BOOK_KIND_MAGAZINE or item.get("asin"):
        return False
    now = now or datetime.now(timezone(timedelta(hours=9)))
    limits = []
    try:
        rd = datetime.strptime(item.get("release_date", ""), "%Y-%m-%d").replace(tzinfo=now.tzinfo)
        limits.append(rd + timedelta(days=MAG_AMAZON_WAIT_DAYS))
        wait_after_fetch = MAG_AMAZON_WAIT_DAYS
    except ValueError:
        wait_after_fetch = MAG_AMAZON_WAIT_NO_DATE_DAYS
    try:
        limits.append(datetime.fromisoformat(item.get("fetched_at", "")) + timedelta(days=wait_after_fetch))
    except ValueError:
        pass
    return bool(limits) and now < max(limits)


def goods_kind(item: dict) -> str:
    """書籍・グッズタブでの種類: "magazine"（雑誌の特集号）/ "goods"（グッズ。カレンダーなど本の検索で
    見つかったものも題名で判定）/ "book"（書籍）。"""
    if item.get("book_kind") == BOOK_KIND_MAGAZINE:
        return "magazine"
    if item.get("item_type") != "book" or any(w in (item.get("title") or "") for w in GOODS_TITLE_WORDS):
        return "goods"
    return "book"


def book_author(item: dict) -> str:
    """Amazon の説明文「Amazonで◯◯の書名。…」から著者名を取り出す。分からなければ空。"""
    desc, title = item.get("description") or "", item.get("title") or ""
    if not desc.startswith("Amazonで") or not title:
        return ""
    i = desc.find("の" + title[:8])
    name = desc[len("Amazonで"):i].strip() if i > len("Amazonで") else ""
    return name if 0 < len(name) <= 60 else ""


def book_plain_title(item: dict) -> str:
    """書名から末尾の叢書・シリーズ名（「 (光文社新書 1401)」など）を外す。"""
    import re as _re
    t = (item.get("title") or "").strip()
    return _re.sub(r"\s*[（(][^（）()]*[)）]\s*$", "", t) or t


def j_book_post(item: dict, content: str = "", title: str | None = None) -> str:
    """2つめのアカウント（美しい日本の仏像）側の投稿文。仏像リンク側（感想 → 見出し・書名）とは形を変え、
    見出し → 『書名』 → 著者・発売日・内容の項目 → ハッシュタグ、の目録のような形にする（感想は入れない）。"""
    from datetime import date as _date
    mag = item.get("book_kind") == BOOK_KIND_MAGAZINE
    rd = book_release_date(item)
    lines = [book_header(item, "j"), f"『{book_plain_title(item) if title is None else title}』"]
    author = "" if mag or goods_kind(item) == "goods" else book_author(item)
    if author:
        lines.append(f"著者：{author}")
    if rd:
        lines.append(f"発売日：{rd.year}年{rd.month}月{rd.day}日" + ("（予約受付中）" if rd > _date.today() else ""))
    if content.strip():
        lines.append(("特集：" if mag else "内容：") + content.strip())
    tags = book_hashtags(item, "j")
    return "\n".join(lines) + (f"\n\n{tags}" if tags else "")


def j_available_at(item: dict):
    """2つめのアカウントのボタンが押せるようになる日時（取り込みの BOOK_J_DELAY_DAYS 日後）。不明なら None。"""
    from datetime import datetime as _dt, timedelta as _d
    try:
        return _dt.fromisoformat(item.get("fetched_at", "")) + _d(days=BOOK_J_DELAY_DAYS)
    except ValueError:
        return None


def longest_common_run(a: str, b: str) -> int:
    """a と b に共通して現れる、最も長い連続した文字列の長さ。"""
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


def bigram_similarity(a: str, b: str) -> float:
    """文字のバイグラム（2 文字ずつ）の集合の Jaccard 類似度。0〜1。"""
    def grams(t: str) -> set[str]:
        t = re.sub(r"\s+", "", t)
        return {t[i:i + 2] for i in range(len(t) - 1)}
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / len(ga | gb) if ga and gb else 0.0


SIMILAR_RUN_CHARS = 15
SIMILAR_BIGRAM = 0.4


def too_similar(a: str, b: str) -> bool:
    """2 つの投稿文が似すぎか。15 字以上の同じ並びがある、またはバイグラムの類似度が高すぎる。"""
    return longest_common_run(a, b) >= SIMILAR_RUN_CHARS or bigram_similarity(a, b) >= SIMILAR_BIGRAM


def book_fetched_key(item: dict) -> str:
    """取り込み日時の並び替えキー（ISO 8601 の文字列。無ければ空）。"""
    return item.get("fetched_at") or ""


def book_sort_key(item: dict) -> tuple:
    """書籍の並び替えキー（reverse=True で発売日の新しい順。発売日不明は最後、同じ日は取り込みの新しい順）。"""
    rd = book_release_date(item)
    return (rd is not None, rd.isoformat() if rd else "", book_fetched_key(item))


def book_release_date(item: dict):
    """書籍の発売日（date）。scrape_amazon.py が release_date を持たせる前の書籍は、
    published_at が 0 時ちょうど（＝発売日から作った値）なら発売日とみなす。"""
    from datetime import datetime as _dt
    s = item.get("release_date") or ""
    if not s:
        p = item.get("published_at") or ""
        if "T00:00:00" in p:
            s = p[:10]
    try:
        return _dt.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


# ── 古い記事の再配信の検出 ──
# 写真ページなどが、何年も前の記事のまま新しい日付で Google ニュースに出直すことがある
# （山陽新聞の photo/detail など）。記事ページ自身の日付を読んで、配信日より大きく古ければ古い記事とみなす
STALE_DAYS = 90
_DATE_RE = re.compile(r"(20\d\d)\s*[年/.\-]\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})")
_META_DATE_KEYS = ("article:published_time", "og:article:published_time", "datepublished", "pubdate",
                   "publishdate", "date", "dc.date.issued", "dc.date", "sailthru.date")


def _to_date(y: int, m: int, d: int):
    from datetime import date as _d
    try:
        return _d(y, m, d)
    except ValueError:
        return None


def detect_page_date(content: bytes):
    """記事ページ自身の公開日（date）。メタ情報・JSON-LD・time 要素・本文冒頭の日付の順に探す。見つからなければ None。"""
    from bs4 import BeautifulSoup

    try:
        soup = BeautifulSoup(content[:400_000], "html.parser")
    except Exception:
        return None
    for m in soup.find_all("meta"):
        key = (m.get("property") or m.get("name") or m.get("itemprop") or "").lower()
        if key in _META_DATE_KEYS:
            hit = _DATE_RE.search((m.get("content") or "").replace("T", " "))
            if hit:
                d = _to_date(*(int(x) for x in hit.groups()))
                if d:
                    return d
    for sc in soup.find_all("script", type="application/ld+json"):
        hit = re.search(r'"datePublished"\s*:\s*"(\d{4})-(\d{2})-(\d{2})', sc.string or "")
        if hit:
            d = _to_date(*(int(x) for x in hit.groups()))
            if d:
                return d
    t = soup.find("time", attrs={"datetime": True})
    if t:
        hit = _DATE_RE.search(t["datetime"])
        if hit:
            d = _to_date(*(int(x) for x in hit.groups()))
            if d:
                return d
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    hit = _DATE_RE.search(" ".join(root.get_text(" ", strip=True).split())[:1500])
    return _to_date(*(int(x) for x in hit.groups())) if hit else None


def is_stale(page_date, ref_iso: str | None) -> bool:
    """記事ページの日付が、配信日（なければ今日）より STALE_DAYS 日以上古ければ True。"""
    from datetime import date as _d, datetime as _dt, timedelta as _td

    if page_date is None:
        return False
    try:
        ref = _dt.fromisoformat(ref_iso).date() if ref_iso else _d.today()
    except ValueError:
        ref = _d.today()
    return page_date < ref - _td(days=STALE_DAYS)


from datetime import timedelta as _td, timezone as _tz  # noqa: E402

JST_TZ = _tz(_td(hours=9))


# ── X の文字数（重み付き 280）と、投稿文の自動短縮 ──
# X（twitter-text v3）では ASCII 等は 1、日本語・全角・絵文字は 2、URL は長さにかかわらず 23 と数える。
# 投稿画面を開く URL（intent）は text と url を別に渡すので、url は「23 + 区切りの空白 1」として数える。
X_LIMIT = 280
X_URL_WEIGHT = 23


def x_weighted_length(text: str) -> int:
    """X の重み付き文字数。ASCII 等は 1、日本語や絵文字は 2。"""
    n = 0
    for ch in text:
        cp = ord(ch)
        if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223 or 8242 <= cp <= 8247:
            n += 1
        else:
            n += 2
    return n


def intent_weighted_length(text: str, url: str = "") -> int:
    """x.com/intent/post に text と url を渡したときの、投稿全体の重み付き文字数。"""
    return x_weighted_length(text) + ((X_URL_WEIGHT + 1) if url else 0)


_SENTENCE_END = "。！？!?\n"


def _split_sentences(text: str) -> list[str]:
    """句点・感嘆符・改行で文に分ける（区切りは前の文に残す）。"""
    out, cur = [], ""
    for ch in text:
        cur += ch
        if ch in _SENTENCE_END:
            out.append(cur)
            cur = ""
    if cur:
        out.append(cur)
    return out


def shorten_to_weight(text: str, max_weight: int) -> str:
    """text を重み max_weight 以内に縮める。文の区切りで切り、1 文目だけで超えるときは読点で、
    それでも超えるときは文字単位で切って「…」を付ける。収まるなら text をそのまま返す。"""
    text = text.strip()
    if x_weighted_length(text) <= max_weight:
        return text
    if max_weight <= 0:
        return ""
    kept = ""
    for s in _split_sentences(text):
        if x_weighted_length((kept + s).strip()) > max_weight:
            break
        kept += s
    if kept.strip():
        return kept.strip()
    first = _split_sentences(text)[0]
    kept = ""
    for part in re.split(r"(?<=[、，,])", first):
        if x_weighted_length(kept + part) > max_weight - 2:
            break
        kept += part
    kept = kept.rstrip("、，, ")
    if kept:
        return kept + "。"
    kept = ""
    for ch in first:
        if x_weighted_length(kept + ch + "…") > max_weight:
            break
        kept += ch
    return kept + "…" if kept else ""


def fit_x_post(head: str, middle: str, tail: str, url: str = "", limit: int = X_LIMIT) -> str:
    """head + middle + tail を、url 込みで重み付き limit 以内にして返す。

    縮めるのは middle（コメントや紹介文）だけ。head（見出し・書名など）と tail、url は切らない。
    middle を空にしても収まらないときは、head と tail だけを返す（呼び出し側で警告する）。
    """
    full = head + middle + tail
    if intent_weighted_length(full, url) <= limit:
        return full
    room = limit - intent_weighted_length(head + tail, url)
    short = shorten_to_weight(middle, room) if room > 0 else ""
    if not short:
        return (head.rstrip("\n") + tail).strip("\n")
    return head + short + tail


def fit_headline_post(header: str, title: str, hashtags: str, url: str = "", limit: int = X_LIMIT) -> str:
    """文章の無い投稿（見出し・題名・ハッシュタグ）を重み付き limit 以内にする。
    収まらなければ、まずハッシュタグを外し（#PR だけは残す）、それでも超えるときだけ題名を「…」で縮める（最後の手段）。"""
    text = f"{header}\n{title}\n{hashtags}".rstrip("\n")
    if intent_weighted_length(text, url) <= limit:
        return text
    keep = "#PR" if hashtags.split()[:1] == ["#PR"] else ""
    text = f"{header}\n{title}" + (f"\n{keep}" if keep else "")
    if intent_weighted_length(text, url) <= limit:
        return text
    room = limit - intent_weighted_length(f"{header}\n" + (f"\n{keep}" if keep else ""), url)
    return f"{header}\n{shorten_to_weight(title, room)}" + (f"\n{keep}" if keep else "")


# ── 投稿文に使ってはいけない語（生成した文の自動チェックと、プロンプトの規則の両方で使う） ──
BANNED_POST_WORDS = ("仏様", "仏さま", "仏さん", "癒やし", "癒し", "感動", "圧倒", "驚き", "最高", "興奮")


def find_banned_words(text: str) -> list[str]:
    """text に含まれる禁止語（BANNED_POST_WORDS）の一覧。"""
    return [w for w in BANNED_POST_WORDS if w in text]
