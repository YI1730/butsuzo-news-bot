"""@butsuzolink の投稿ごとの反応（表示回数・いいね・リポストなど）を記録し、月 1 回「点数と実際の反応」を突き合わせる。

post_metrics.yml から実行する。結果は非公開リポジトリに置く（PRIVATE_DIR）。
- collect（毎週）: 投稿から 7〜14 日たった投稿の反応を X API で読み、post_metrics.json に記録する。
  反応は投稿から数日でほぼ止まるので、どの投稿も「7〜14 日後」の 1 回だけ測り、投稿どうしで比べられるようにする。
  記事と結び付いた投稿（data/x_posts.json の news_id）には、そのときの採点（点数・分類・理由など）も写しておく
  （news.json は古い記事を間引くため、あとから点数が分からなくなるのを防ぐ）。
- report（毎月 15 日）: 先月の投稿の反応を点数帯・分類ごとにまとめ、点数のわりに反応が大きい・小さい投稿を挙げて
  score_review/YYYY-MM.md に書く。採点の決まり（curate_news.py の SCORE_SYSTEM）の見直しに使う。

X API: 自分の投稿の読み取り（GET /2/users/:id/tweets、ユーザー認証）は「owned reads」で 1 件 $0.001。
同じ投稿を同じ日（UTC）に読み直しても重ねて課金されない。月 250 件ほどの投稿なら月 $0.25 前後。
表示回数などは public_metrics、リンクのクリック数などは non_public_metrics（投稿から 30 日以内のみ）。
スクレイピングはしない。
"""

from __future__ import annotations

import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PRIVATE_DIR = Path(os.environ.get("PRIVATE_DIR", "private"))
OUT = PRIVATE_DIR / "post_metrics.json"
REPORT_DIR = PRIVATE_DIR / "score_review"
X_POSTS = ROOT / "data" / "x_posts.json"
NEWS = ROOT / "docs" / "data" / "news.json"
X_API = "https://api.twitter.com/2"
MIN_AGE_DAYS = 7          # 反応がほぼ出そろうまで待つ日数
MAX_LOOKBACK_DAYS = 28    # 実行が抜けたときにさかのぼる上限（リンクのクリック数は投稿から 30 日以内しか読めない）
MAX_READ_PER_RUN = 400    # 1 回の読み取りの上限（費用の上限: 約 $0.40）
PRICE_OWNED_READ = 0.001
METRIC_KEYS = ("impression_count", "like_count", "retweet_count", "reply_count", "quote_count", "bookmark_count")
PRIVATE_KEYS = ("url_link_clicks", "user_profile_clicks", "engagements")
SCORE_BANDS = ((90, "90〜"), (80, "80〜89"), (70, "70〜79"), (0, "〜69"))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def score_snapshot(news_id: str, news_by_id: dict) -> dict:
    it = news_by_id.get(news_id) if news_id else None
    if not it:
        return {}
    ai = it.get("ai") or {}
    return {k: v for k, v in {
        "score": ai.get("score"), "category": ai.get("category"), "reason": ai.get("reason"),
        "source": it.get("source"), "freshness": ai.get("freshness"), "buddha_main": ai.get("buddha_main"),
        "header": ai.get("post_header") or it.get("header"), "fetched_at": it.get("fetched_at"),
        "score_version": ai.get("score_version"),
    }.items() if v is not None}


def build_record(tweet: dict, xp: dict, news_by_id: dict, now: datetime) -> dict:
    created = datetime.fromisoformat(tweet["created_at"].replace("Z", "+00:00"))
    pub = tweet.get("public_metrics") or {}
    npm = tweet.get("non_public_metrics") or {}
    news_id = xp.get("news_id", "")
    return {
        "id": tweet["id"],
        "posted_at": created.astimezone(timezone(timedelta(hours=9))).isoformat(timespec="seconds"),
        "kind": xp.get("kind", "other"),
        "news_id": news_id,
        "title": xp.get("title", ""),
        "text": tweet.get("text", "")[:200],
        "metrics": {k: pub.get(k, 0) for k in METRIC_KEYS} | {k: npm[k] for k in PRIVATE_KEYS if k in npm},
        "measured_at": now.astimezone(timezone(timedelta(hours=9))).isoformat(timespec="seconds"),
        "age_days": round((now - created).total_seconds() / 86400, 1),
        "scoring": score_snapshot(news_id, news_by_id),
    }


def collect(session, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    state = load_json(OUT, {})
    state.setdefault("posts", {})
    end = now - timedelta(days=MIN_AGE_DAYS)
    floor = now - timedelta(days=MAX_LOOKBACK_DAYS)
    start = max(floor, datetime.fromisoformat(state["window_end"])) if state.get("window_end") else end - timedelta(days=7)
    if start >= end:
        print("::notice::反応の記録: 新しく測る投稿なし")
        return 0
    if not state.get("user_id"):
        r = session.get(f"{X_API}/users/me", timeout=20)
        r.raise_for_status()
        state["user_id"] = r.json()["data"]["id"]
    params = {"max_results": 100, "exclude": "replies,retweets", "start_time": iso_z(start), "end_time": iso_z(end),
              "tweet.fields": "created_at,public_metrics,non_public_metrics"}
    tweets, token = [], None
    while len(tweets) < MAX_READ_PER_RUN:
        if token:
            params["pagination_token"] = token
        r = session.get(f"{X_API}/users/{state['user_id']}/tweets", params=params, timeout=30)
        if r.status_code != 200:
            print(f"::warning::反応の取得に失敗 HTTP {r.status_code}", file=sys.stderr)
            return 1
        body = r.json()
        tweets += body.get("data", [])
        token = body.get("meta", {}).get("next_token")
        if not token:
            break
    xposts = {p["id"]: p for p in load_json(X_POSTS, {}).get("posts", [])}
    news_by_id = {it["id"]: it for it in load_json(NEWS, {}).get("items", []) if it.get("id")}
    for t in tweets:
        state["posts"][t["id"]] = build_record(t, xposts.get(t["id"], {}), news_by_id, now)
    state["window_end"] = end.isoformat(timespec="seconds")
    state["updated_at"] = now.isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"::notice::反応の記録 {len(tweets)}件（X API 約${len(tweets) * PRICE_OWNED_READ:.3f}）")
    return 0


def band(score) -> str:
    if score is None:
        return "点数なし（記事以外）"
    return next(label for lo, label in SCORE_BANDS if score >= lo)


def med(vals: list) -> float:
    return statistics.median(vals) if vals else 0


def report(month: str | None = None, now: datetime | None = None) -> Path | None:
    """month（YYYY-MM、既定は先月）の投稿の「点数と反応」の突き合わせを Markdown に書く。"""
    now = now or datetime.now(timezone(timedelta(hours=9)))
    if not month:
        month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    posts = [p for p in load_json(OUT, {}).get("posts", {}).values() if p["posted_at"].startswith(month)]
    if not posts:
        print(f"::notice::{month} の反応の記録がないため、振り返りを作らない")
        return None
    imp = lambda p: p["metrics"].get("impression_count", 0)  # noqa: E731
    news = [p for p in posts if p.get("scoring", {}).get("score") is not None]
    lines = [f"# 点数と反応の振り返り {month}", "",
             f"- 投稿 {len(posts)} 件（記事と結び付いた投稿 {len(news)} 件）。反応は投稿の 7〜14 日後に測った値",
             "- 採点の決まり（curate_news.py の SCORE_SYSTEM・下限点）の見直しに使う", "",
             "## 点数帯ごと（中央値）", "", "| 点数 | 件数 | 表示回数 | いいね | リポスト | リンククリック |",
             "|---|---|---|---|---|---|"]
    groups = defaultdict(list)
    for p in posts:
        groups[band(p.get("scoring", {}).get("score"))].append(p)
    for _, label in SCORE_BANDS + ((None, "点数なし（記事以外）"),):
        g = groups.get(label, [])
        if g:
            lines.append(f"| {label} | {len(g)} | {med([imp(p) for p in g]):,.0f} | "
                         f"{med([p['metrics'].get('like_count', 0) for p in g]):,.0f} | "
                         f"{med([p['metrics'].get('retweet_count', 0) for p in g]):,.0f} | "
                         f"{med([p['metrics'].get('url_link_clicks', 0) for p in g]):,.0f} |")
    lines += ["", "## 分類ごと（記事の投稿、中央値）", "", "| 分類 | 件数 | 平均点 | 表示回数 | いいね |", "|---|---|---|---|---|"]
    cats = defaultdict(list)
    for p in news:
        cats[p["scoring"].get("category", "不明")].append(p)
    for c, g in sorted(cats.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {c} | {len(g)} | {statistics.mean(p['scoring']['score'] for p in g):.0f} | "
                     f"{med([imp(p) for p in g]):,.0f} | {med([p['metrics'].get('like_count', 0) for p in g]):,.0f} |")
    base = med([imp(p) for p in news]) or 1

    def row(p):
        s = p["scoring"]
        return (f"| {s.get('score')} | {imp(p):,} | {p['metrics'].get('like_count', 0)} | {s.get('category', '')} | "
                f"{s.get('source', '')} | {(p.get('title') or p['text'])[:40]} | {s.get('reason', '')} |")
    head = ["| 点数 | 表示回数 | いいね | 分類 | 取得元 | 記事 | 採点の理由 |", "|---|---|---|---|---|---|---|"]
    under = sorted((p for p in news if p["scoring"]["score"] < 85 and imp(p) >= 2 * base), key=imp, reverse=True)
    over = sorted((p for p in news if p["scoring"]["score"] >= 85 and imp(p) <= 0.5 * base), key=imp)
    lines += ["", f"## 点数のわりに反応が大きかった投稿（85 点未満で、表示回数が記事投稿の中央値 {base:,.0f} の 2 倍以上）", ""]
    lines += (head + [row(p) for p in under[:15]]) if under else ["該当なし"]
    lines += ["", "## 点数のわりに反応が小さかった投稿（85 点以上で、表示回数が中央値の半分以下）", ""]
    lines += (head + [row(p) for p in over[:15]]) if over else ["該当なし"]
    lines += ["", "## 表示回数の上位 10 件", ""]
    top = sorted(posts, key=imp, reverse=True)[:10]
    lines += ["| 表示回数 | いいね | リポスト | 点数 | 投稿 |", "|---|---|---|---|---|"]
    lines += [f"| {imp(p):,} | {p['metrics'].get('like_count', 0)} | {p['metrics'].get('retweet_count', 0)} | "
              f"{p.get('scoring', {}).get('score', '-')} | {(p.get('title') or p['text'])[:50]} |" for p in top]
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"{month}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # 公開リポジトリの Actions のログに中身を出さない（件数だけ）
    print(f"::notice::振り返り {month}: 投稿 {len(posts)}件・反応が点数より大きい {len(under)}件・小さい {len(over)}件")
    return out


def main() -> int:
    mode = (sys.argv[1] if len(sys.argv) > 1 else "collect").strip()
    if mode == "report":
        report(sys.argv[2] if len(sys.argv) > 2 else None)
        return 0
    import post_visit_tweet as pv
    return collect(pv.get_oauth_session())


if __name__ == "__main__":
    sys.exit(main())
