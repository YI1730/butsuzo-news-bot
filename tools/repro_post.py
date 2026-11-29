"""news.json の 1 件を、取得直後の状態に戻したつもりで採点・投稿文の作成をやり直し、結果を表示する（保存しない）。

採点や投稿文の決まりを変えたときの再現テスト用。repro_post.yml から手動で実行する（ANTHROPIC_API_KEY が要る）。
  python tools/repro_post.py <記事ID> [取得からの経過分（既定 95）]
"""

from __future__ import annotations

import copy
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import anthropic  # noqa: E402

import curate_news as cn  # noqa: E402


def main() -> int:
    news_id = sys.argv[1]
    minutes = int(sys.argv[2]) if len(sys.argv) > 2 else 95
    src = next(it for it in cn.load_news_data()["items"] if it.get("id") == news_id)
    it = copy.deepcopy(src)
    t = (datetime.now(cn.JST) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    it["fetched_at"] = it["published_at"] = t
    it.pop("ai", None)
    client, usage = anthropic.Anthropic(), cn.Usage()
    cn.score_items(client, usage, [it], [])
    ai = it["ai"]
    print(f"採点: {ai['score']}点（元 {src.get('ai', {}).get('score')}点）・分類 {ai['category']}・"
          f"仏像が主役 {ai.get('buddha_main')}・会場 {ai['event'].get('place')}\n理由: {ai['reason']}")
    body = cn.fetch_article_text(it["url"]) or it.get("description", "")
    note, names, venue = cn.venue_guidance(it, body)
    print(f"公式の会場: {venue or '（記載なし）'}・紛らわしい施設名: {names or 'なし'}")
    ok = True
    for i in range(3):
        text = cn.write_post(client, usage, it)
        bad = cn.venue_mistake(text or "", names, venue) if names else None
        print(f"投稿文{i + 1}: {text}\n  会場の確認: {'NG ' + bad if bad else 'OK'}")
        ok = ok and not bad
    print(f"費用 約${usage.cost():.4f}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
