"""Google ニュースを Claude で採点し、配信すべき記事の X 投稿文を作って通知する。

news_hourly.yml から post_news.py の直後に毎時実行される。

1. 採点: 未採点のニュース（直近 SCORE_WINDOW_HOURS 時間）を、タイトル・要約・配信元で
   0〜100 点に採点する。複数件をまとめて 1 回の API 呼び出しで処理する。
   - 仏像と無関係な記事（「顔面重要文化財」等の比喩、近代建築の重文など）は低得点になり、
     ダッシュボードのニュースタブから外れる（NOISE_THRESHOLD 未満）
   - 同じ出来事の記事が複数あれば、最も情報量の多い 1 件以外を重複扱いにする
2. 投稿文: CANDIDATE_THRESHOLD 以上の記事は本文を読み、仏像リンクの投稿文を作る
3. 通知: 新しく配信候補になった記事を ntfy でスマホに通知する（NTFY_TOPIC 設定時のみ）

採点結果は各記事の "ai" フィールドに保存する（docs/data/news.json）。
ANTHROPIC_API_KEY が無い場合は何もせず正常終了する（ニュース取得自体は止めない）。
"""

from __future__ import annotations

import json
import re
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urldefrag, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from news_store import (BANNED_POST_WORDS, CANDIDATE_THRESHOLD, NEWS_POST_HEADER, NEWS_TITLE_MAX, NOISE_THRESHOLD, X_LIMIT,
                        X_URL_WEIGHT, compose_news_post, detect_page_date, find_banned_words, fit_x_post, is_stale,
                        load_skipped, x_weighted_length)
from post_news import (JST, RESOLVE_USER_AGENT, extract_og_image, load_news_data, load_priority_temple_entries,
                       save_news_data)

# 採点・投稿文・返信の仕分けすべてで使うモデル（2026-10: 費用を抑えるため Opus 5.5 → Sonnet 5.5）
MODEL = "claude-sonnet-5-5"
# 価格（USD / 100万トークン）。実行ごとの費用をログに出すために使う
PRICE_INPUT, PRICE_OUTPUT, PRICE_CACHE_READ, PRICE_CACHE_WRITE = 2.00, 10.00, 0.20, 2.50
# 軽いモデル（一次判定・公式ページ探し・展覧会カレンダーの判定）。価格は 100K トークン以下の場合
HAIKU_MODEL = "claude-haiku-5-5"
HAIKU_PRICE_INPUT, HAIKU_PRICE_OUTPUT, HAIKU_PRICE_CACHE_READ, HAIKU_PRICE_CACHE_WRITE = 0.10, 0.50, 0.01, 0.125

SCORE_WINDOW_HOURS = 48    # これより前に取り込んだ記事は採点しない（速報として扱わない）
SCORE_BATCH_SIZE = 20      # 1 回の API 呼び出しで採点する件数
MAX_SCORE_PER_RUN = 80
MAX_POSTS_PER_RUN = 8
MAX_POST_ATTEMPTS = 6
ARTICLE_BODY_CHARS = 4000  # 投稿文作成時に渡す本文の上限文字数
# 投稿文の形式・文体の版。POST_SYSTEM を変えたら上げると、既存の配信候補も作り直される
#   3: 文章 → 【仏像速報】タイトル の順、運営者の文体（ハッシュタグなし）
#   4: 冒頭の場所名をやめて入り方を毎回変える、「行くならいま」一辺倒をやめる、「！」可
#   5: 記事の読み取り状況を書かない、相対的な日付を今日に合わせる
#   6: 寺院・仏像を主役にする（まとめ記事で別の話題を書かない）、情報ページへの誘導もしない
#   7: 「〜だ」「〜である」の断定をやめ、「見てみたいなぁ」のような柔らかい口調にする
POST_FORMAT = 7
# 採点基準の版。SCORE_SYSTEM を変えたら上げると、直近の採点済み記事も採点し直す
#   2: 速報性を最重要に（終了済みの出来事・古い記事を大きく減点）
#   3: 2 の再採点で記事が自分自身の重複と判定された不具合を直して採点し直す
#   4: 公式サイトの新着に対応、公開期間（カレンダー用）の抽出を追加
#   5: 大型特別展の正式発表・寺院建造物/寺宝の新指定を高く、第一報・発表元を優先
#   6: 市町村指定の仏像を高く、@butsuzolink の実績（像が具体的な記事が強い等）を反映
#   7: 仏像の新指定は等級で差をつけない（48時間以内は 85 点以上）、指定文化財の特別公開は詳細不明でも下げない、
#      指定・特別公開の告知は 48 時間まで経過時間で減点しない
#   8: 経過時間の減点を AI からシステム（time_penalty）に移し、速報（breaking）は 12h −5・24h −10・48h −20、
#      日もちする情報（durable: 雑誌特集・展覧会告知・調査修理成果・新指定・特別公開告知）は 72h まで減点なし・以後最大 −10
#   9: 仏像が主役の公開・展示か（is_buddha_main）を答えさせ、公式サイトの第一報 × 優先寺院の下限（OFFICIAL_FIRST_FLOOR）を追加。
#      会場（place）は公式の「場所」「会場」欄から取る
#  10: 優先寺院の見直し（伏見稲荷を外し、国宝の仏像を持つ寺・関東近郊の寺を足す。一覧は config/priority_temples.json）
#  12: 独自の情報源（監視サイトの新着・観仏三昧などの展覧会カレンダー）の公開・展示と寺院の行事を、
#      仏像の有無に関わらず配信候補に上げる（own_topic と OWN_SOURCE_FLOORS）
SCORE_VERSION = 12
NEW_DESIGNATION_FLOOR = 85       # 仏像の新指定の下限点（配信から FLOOR_HOURS 時間以内・重複でない場合）
NEW_DESIGNATION_FLOOR_HOURS = 72
# 反応が特に高い寺院（config/priority_temples.json）。検索（post_news.py）・採点の加点（SCORE_SYSTEM）・下限点で同じ一覧を使う
PRIORITY_TEMPLE_ENTRIES = load_priority_temple_entries()


def priority_temples_prompt(entries: list[dict]) -> str:
    """SCORE_SYSTEM に埋め込む優先寺院の一覧（別名・地名つき）。"""
    out = []
    for t in entries:
        notes = [*t.get("aliases", []), *(f"{a}の" for a in t.get("area", [])[:1])]
        out.append(t["name"] + (f"（{'・'.join(notes)}）" if notes else ""))
    return "・".join(out)


# 公式サイトの第一報 × 優先寺院 × 仏像が主役の公開・展示は、取得から 72 時間はこの点を下回らせない
# （2026-11 東福寺の古佛特別展: 82 点だったが反応が大きかった。代表の承認済み）
OFFICIAL_FIRST_FLOOR = 90
OFFICIAL_FIRST_FLOOR_HOURS = 72
OFFICIAL_FIRST_CATEGORIES = {"秘仏・御開帳・特別公開", "展覧会"}
OFFICIAL_FIRST_MIN_AI = 70       # AI の点（経過時間の減点前）がこれ未満なら持ち上げない（終了済み・仏像が脇役などの誤判定よけ）

# 独自の情報源の下限点（2026-12-22 代表の指示）。Google ニュースの検索では拾えない一次情報は仏像リンクならではなので、
# 仏像の有無に関わらず配信候補（70 点以上）に上げる。重複・終了済み・72 時間より前のものは持ち上げない
OWN_SOURCES = {"official_site", "exhibit_calendar"}  # 監視サイトの新着、観仏三昧・館のページから入る展覧会カレンダー
OWN_TOPICS = ["公開・展示", "寺院の行事", "対象外"]
OWN_SOURCE_FLOORS = {"公開・展示": 80, "寺院の行事": 75}
OWN_BUDDHA_MAIN_FLOOR = 85       # 公開・展示のうち仏像が主役のもの（優先寺院は OFFICIAL_FIRST_FLOOR の 90 点）
OWN_SOURCE_FLOOR_HOURS = 72

PWA_URL = "https://yi1730.github.io/butsuzo-news-bot/"
TARGET_SOURCES = {"google_news", "official_site", "kaicho_info", "exhibition"}  # official_site は watch_sites.py
# 特別展の取得（scrape_exhibition.py）は、採点して会期を御開帳カレンダーに入れるだけ。投稿文はここでは作らず、
# kaicho_calendar.py がカレンダーの展覧会として採点し直して配信候補を作る（同じ展覧会を何度も流さないため）
CALENDAR_ONLY_SOURCES = {"exhibition"}
CALENDAR_ONLY_WINDOW_DAYS = 30  # 特別展は更新が少ないので、取り込みから 30 日まで採点する

CATEGORIES = [
    "秘仏・御開帳・特別公開", "展覧会", "発見・研究・新指定", "修理・保存",
    "事件・被害", "寺院の行事", "その他の仏像関連", "無関係",
]

SCORE_SYSTEM = """あなたは X アカウント「仏像リンク」のニュース編集者です。
仏像リンクは仏像好きが集まるコミュニティで、フォロワーは寺院や博物館へ実際に仏像を見に行く人たちです。
渡されたニュース記事の一覧を、仏像リンクが「いま配信すべきか」で 0〜100 点に採点してください。

# 対象（この採点で「仏像」と言うときの範囲）
- 神像は仏像と同格に扱う。神社の神像、神仏習合の像、台湾・中国など海外の廟の神像（媽祖など）も含む。
  「仏像ではなく神像」「道教の像」は減点・無関係の理由にしない
- 仏画・禅・曼荼羅・経典・寺宝・祭礼の美術など、仏教・神道の美術は仏像に準じて扱う（下の上限 60 点の例外あり）

# 高く評価する記事
- 秘仏の御開帳・特別公開（特に「◯十年ぶり」「初公開」、12 年以上の周期の開帳、公開期間が近いもの）
- 仏像が主役の展覧会の開幕・告知。とくに地域の仏像（平安仏・地方仏など）を集めた展覧会は高く。国立博物館などの大型特別展（仏教美術・寺宝展）の
  正式発表・記者発表は、開催が先でも第一報なら 80〜90 点
- 仏像の新発見、研究による新事実
- 国宝・重要文化財の新指定（文化審議会の答申を含む）
  - 仏像の新指定: 国宝・重要文化財・都道府県・市町村のどの指定でも同じ枠で 85〜95 点。
    指定の等級で差をつけない（地方仏は仏像リンクの得意分野。市町村指定でも国宝と同じく扱う）。
    配信から 72 時間以内なら、この 85〜95 点を下回らせない（重複の減点は別）
  - 寺院の建造物（本堂・法堂・塔など）や寺宝（経典・聖教・仏画・曼荼羅など）の指定: 70〜85 点
  - 城・近代建築・ホテル・民家など寺院と関係ない文化財の指定: 低く（0〜39 点）
- 寺院や地域の博物館での指定文化財の特別公開の告知: 像の詳細が記事に少なくても、本尊・寺宝など
  仏像が含まれる見込みがあり、開催日が分かれば 75〜85 点。「仏像の詳細が不明」は減点の理由にしない
  （ただし見出しや本文で絵画・書跡・庭などが主役になっている公開（「若冲に出会う」のように
  絵師や絵画が見出しの公開など）は、仏像が含まれるか分からなくても下の上限 60 点のまま）
- 仏像の修理完了・お披露目
- 仏像の盗難・損傷・被災などの事件（読者が知っておくべき情報）
- 仏像に関わる寺院の行事
- 像そのものの珍しさが主題の記事（類例のない印相・姿・持物・尊格・由来など）: 新しく造られた像・寄進・
  地域の小さな話題・公開日不明でも 75〜85 点。「現代作」「小規模」「古仏ではない」「公開日不明」は減点の理由にしない
  （「類例を見ない」「全国でも珍しい」のような像は、仏像好きの反応が特に大きい）

# 仏像リンクの実績から（反応が多い記事の特徴。点数の調整に使う）
- 加点: 像が具体的に分かる記事（像の名前・大きさ・腕や顔の数・時代・作者・何年ぶり）。
  抽象的な「仏像を公開」より、「高さ2mの准胝観音、33年ぶり」のような記事が強く反応される
- 加点（優先寺院）: {PRIORITY_TEMPLES}は
  特に反応が高い（カッコ内は別名、「◯◯の」は所在地。同じ名前のほかの寺は優先寺院として扱わない）。これらの寺院の仏像の公開・開帳・修理・指定・展示の記事は、同程度の他寺院の記事より 5〜10 点高く
  （上限・減点の理由がある記事は、その上限の範囲で）
- 加点: 大河ドラマなど、いま話題の人物・出来事とゆかりがある寺院・仏像の記事
- 上限: 仏像が出てこない寺院の話題（庭園・夜間拝観・ライトアップ・お砂踏み・本堂など建物だけの公開、
  仏教と関係の薄い絵画・書跡）は、寺院の記事でも 60 点まで（新指定の答申と、下の「公式サイトの新着」は別の基準による）

# 低く評価する記事
- 仏像と無関係なもの（神像は無関係にしない）: 「顔面重要文化財」「菩薩のような美しさ」などの比喩、芸能人・グラビア、
  城・近代建築や庭園など寺院と関係ない文化財、人名・地名・作品名にたまたま語が入っているもの、ゲーム
- 寺社の観光・グルメ・行事でも仏像に触れていないもの（寺院建造物・寺宝の新指定は除く）
- 見出しは別の話題でも、記事中に寺院・仏像の話が含まれるまとめ記事（「大阪城天守閣を重文に。
  京都・建仁寺の法堂も」など）は、寺院・仏像の部分の価値で採点する
- 商品やサービスの宣伝が主目的のもの

# 速報性（最重要。内容と同じかそれ以上に重く見る）
仏像リンクは「いち早く伝える」ことを重視しています。各記事の hours_since_published
（配信からの経過時間）と、記事に書かれた公開期間・開催日を今日の日付と比べて判断してください。
- 加点: 配信から数時間以内の第一報。公開・開催が「今日〜数日以内」に始まる、または終了間近
  （「あすから」「今週末まで」など、今知らないと行けなくなる情報）
- 加点: 発表元・一次情報（kind が「公式サイトの新着」「発表元・一次情報」の記事、記者発表、
  寺院・博物館・文化庁の発表）は、新聞の後追い記事より早いので高く評価する
- 減点（大きく）: 公開期間や開催日がすでに終わった出来事の報告（「公開された」「開帳された」
  の事後レポート）は、どれだけ珍しい内容でも 60 点以下
- 経過時間による減点は、点数（score）には**含めず**、freshness で記事の種類を答える。システムが経過時間から
  自動で引く（score は「経過時間の減点を除いた点」。終了済みの出来事・古い記事の再配信の大きな減点は score に含める）
  - freshness = "breaking"（鮮度が命の速報。新発見・盗難・災害・事件・当日始まる開帳など、他の発信者と先を争うもの）:
    システムが 12 時間で −5、24 時間で −10、48 時間で −20 引く
  - freshness = "durable"（日もちする情報。雑誌・書籍の仏像特集、展覧会の告知、調査・修理の成果、
    仏像の新指定、これから始まる・開催中の特別公開・御開帳の告知）: 配信から 72 時間までは減点せず、
    それ以降も最大 −10
- 先の予定（数か月後の御開帳の準備など、小さな話題）は内容が良くても 70 点前後まで。
  ただし大型特別展の正式発表や新指定の答申は「先の予定」として抑えない

# 点数の目安
- 90〜100: 速報価値が非常に高い（配信直後の第一報で、数十年ぶりの開帳・重大な新発見・重大な事件、
  または公開が今日〜数日以内に迫っているもの）
- 70〜89: 配信すべき（いま伝える意味がある）
- 40〜69: 仏像に関係はあるが、優先度は低い・タイミングを逃している
- 0〜39: 無関係・ノイズ

is_buddha_designation: 記事の主題が「仏像（仏像・神像・仏教彫刻）そのものの新指定・答申」
（国宝・重要文化財・都道府県・市町村のどの指定でも）なら true。建物・絵画・書跡・庭だけの指定、
指定文化財の特別公開、過去に指定された文化財の話は false。

is_buddha_main: 記事の主題が、仏像（神像を含む）が主役の公開・展示（秘仏の御開帳、本尊・仏像の特別公開、仏像が中心の展覧会）なら true。
庭園・建物・絵画・書跡・茶道具などが主役の公開、行事・講座・グッズの案内、仏像が脇役の展覧会、終了済みの報告は false。
迷ったら false。

reason では、点数に速報性がどう効いたかにも触れてください（例:「あすから公開・第一報」「公開は終了済み」）。

# 公式サイトの新着（kind が「公式サイトの新着」の記事）
- 寺院・神社・博物館・文化庁のサイトに新しく出たお知らせで、新聞より早い一次情報です
- 仏像・神像の公開・特別開帳・展覧会・文化財の新指定・修理完了なら、速報として高く評価してください
- 仏教・神道に少しでも関わる展示の情報は、仏像が主役でなくても 70〜80 点（上限 60 点の決まりより優先）:
  仏画・禅・寺宝・祭礼の美術の展覧会や特別陳列、出陳品一覧・展示替え・作品リストの公表、
  担当研究員のブログ・展覧会の解説記事（例: 東京国立博物館の大徳寺展のブログ、奈良国立博物館の
  「春日若宮おん祭の信仰と美術」の出陳品一覧）。仏像が含まれる・主役なら、上の基準でさらに高く
- 寺院・神社の行事（法要・縁日・護摩・除夜の鐘・新年行事など）の案内は、仏像に触れていなくても 75〜80 点（上限 60 点の決まりより優先）
- 営業案内、ショップ・グッズ、講座の募集、休館日、入館料・アクセスなど、展示の中身と関係のないものは低く評価してください
- 終了した公開・展覧会の報告は、公式サイトでも上の「終了済み」の基準（60 点以下）による

# 展覧会の情報（kind が「展覧会の情報」の記事）
- 博物館・美術館・寺院の展覧会の開催情報（展覧会情報サイト・プレスリリース・館の展覧会ページ）です
- 仏像が展示の主役・重要な展示か、どれだけ注目される展覧会か（国宝・重要文化財の仏像、優先寺院、
  地域の仏像を集めた展覧会、大型特別展など）で採点してください。基準は上の「仏像が主役の展覧会」と同じ
- 開幕が数週間〜数か月先でも「先の予定」として減点しない。配信からの経過時間でも減点しない
- 仏教・寺社と関係のない展覧会（一般の絵画・茶道具・建築・現代美術などだけのもの）は 0〜39 点。
  仏画・禅・寺宝など仏教・神道の美術の展覧会は、仏像が主役でなくても 60〜75 点
- 展覧会の関連講演会・グッズ・コラボ商品の告知は、展覧会そのものの情報ではないので 40 点まで

# own_topic（「公式サイトの新着」と「展覧会の情報」の記事だけ。ほかの kind は必ず「対象外」）
- 「公開・展示」: これから始まる・開催中の、秘仏の御開帳、仏像・寺宝・堂内の特別公開、展覧会・特別陳列・展示替え・出陳品の公表。
  寺院・神社のサイトと、展覧会の情報は、仏像が出るかどうかを問わない。
  博物館・美術館・自治体・観光協会のサイトは、仏教・神道・寺社・地域の文化財のどれかに関わるものだけ
- 「寺院の行事」: 寺院・神社で、これから行われる・開催中の、一般の人が参拝・参加できる行事
  （法要・縁日・護摩・除夜の鐘・修正会・新年行事・夜間拝観・巡礼の催しなど）。仏像に触れていなくてよい
- 「対象外」: 終わった行事・展示の報告、休会・休館・閉門・拝観時間・交通・天候の案内、グッズ・授与品・御朱印だけの案内、
  講座・講演会・体験の参加者募集、テレビ放送、人事・工事・寄付・申請の案内、サイトの常設の案内ページ、
  寺社と関係のない市の催し。中身が題名から分からないものも「対象外」

# 公開期間（カレンダー用）
仏像の公開・開帳・展覧会など期間のある出来事なら、記事から次を抜き出してください。
分からない項目や、期間のない記事は空文字にしてください。推測で埋めないでください。
- event_name: 出来事の短い名前（例「三方石観世音 本尊御開帳」）
- place: 寺院・博物館名と市町村（例「三方石観世音（福井県若狭町）」）。公式の「場所」「会場」の欄があれば、そこから取る。
  展覧会名に「美術館」「博物館」などが入っていても、それが会場とは限らない（例: 東福寺の「東京古禅美術館古佛特別展」の
  会場は「場所：方丈室内」なので「東福寺方丈（京都市東山区）」。東京の美術館ではない）
- start_date / end_date: YYYY-MM-DD。年が書かれていなければ今日の日付から判断する
  記事に複数の期間があるときは、実際に拝観・入館できる期間（「特別公開」「公開期間」「会期」）を取る。
  キャンペーン全体の実施期間や、スタンプラリー・プレゼント・関連イベントの期間は取らない
  （例: 「京の冬の旅」は実施期間 1/1〜3/22 ではなく、特別公開の 1/8〜3/18）

# 重複
- 一覧の中に同じ出来事を報じた記事が複数ある場合、1 件だけを通常どおり採点し、
  残りは duplicate を true にして点数を 20 点以上下げてください。
  通常どおり採点する 1 件は、発表元・一次情報があればそれ、なければ最も早く配信された記事
  （published が最も古い第一報）を選ぶ。情報量は、早さが同じくらいのときだけの判断材料にする
- 「配信済み・配信候補の記事」に同じ出来事がある場合も duplicate を true にしてください。

reason には判断理由を日本語 40 字以内で書いてください。"""
SCORE_SYSTEM = SCORE_SYSTEM.replace("{PRIORITY_TEMPLES}", priority_temples_prompt(PRIORITY_TEMPLE_ENTRIES))

SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "integer"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "duplicate": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "event_name": {"type": "string"},
                    "place": {"type": "string"},
                    "start_date": {"type": "string"},
                    "end_date": {"type": "string"},
                    "is_buddha_designation": {"type": "boolean"},
                    "is_buddha_main": {"type": "boolean"},
                    "freshness": {"type": "string", "enum": ["breaking", "durable"]},
                    "own_topic": {"type": "string", "enum": OWN_TOPICS},
                },
                "required": ["id", "score", "category", "duplicate", "reason",
                             "event_name", "place", "start_date", "end_date", "is_buddha_designation", "is_buddha_main",
                             "freshness", "own_topic"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

POST_SYSTEM = """あなたは X アカウント「仏像リンク」の中の人です。仏像好きのフォロワーに向けて、
ニュース記事を紹介する X の投稿の「文章部分」を書いてください。
投稿は「あなたの文章」→「【仏像速報】記事タイトル」→「記事 URL」の順に並ぶので、
タイトルや URL、【仏像速報】の見出しは書かないでください（システムが後ろに付けます）。

# 文体（運営者の好みに合わせる）
- 柔らかい口調で書く。運営者は「〜だ」「〜である」「〜なのだ」のような言い切りの語尾をほとんど使わないので、
  文末に「だ。」「である。」を置かない（「〜だった」「〜だろう」「〜だそう」も避ける）
  - 事実は「〜とのこと」「〜らしい」「〜そう」「〜みたい」「〜(体言止め)」でやわらかく伝える
  - 気持ちは「見てみたいなぁ」「楽しみ」「気になる」「うれしい」「〜かも」「〜たい」のように素直に
  - 悪い例: 「33年ぶりの公開だ。」「平安後期の作である。」 → 良い例: 「33年ぶりの公開とのこと。」「平安後期の作らしい。」
  - 「とのこと」ばかりにしない。1 投稿で使うのは 1 回まで。直近の投稿文と同じ語尾が続かないよう、言い方を散らす
  - 盛らない・煽らないが、淡々としすぎない。
  うれしい・驚いたニュースでは「！」を使ってよい（1 投稿に 1〜2 個まで。「！！」の連打はしない）
- 「感動」「必見」のような宣伝文句ではなく、像の姿や公開の事情など具体的な事実で伝える
- 次の語は使わない: 仏様・仏さま・仏さん（像は「◯◯像」「◯◯さん」と書く。例: 薬師如来さん、千手観音立像）、
  癒やし・癒し（仏像への感想に使わない）、感動・圧倒・驚き・最高・興奮（抽象語。光の入り方・素材の質感・
  温度・音など具体で伝える）
- 何が（仏像名）・どこで・いつ（公開期間や日付）を、記事に書かれている範囲で自然に入れる
- 最後に、仏像好きとしての短い本音や小さなオチを添えてよい（カッコ書きも可）
- ハッシュタグは使わない。絵文字も基本は使わない
- 指定された文字数以内に収める

# 毎回同じ型にしない
- 冒頭を場所名（「若狭町・三方石観世音。」のような書き出し）で始める型に固定しない。
  入り方は記事ごとに変える: 数字（「33年ぶり。」）、像の姿、公開に至った事情、発見の中身、
  素直な驚き・喜び、など。「直近の投稿文」が渡されたら、それと書き出しや締めが似ないようにする
- 「行くならいま」「会えるうちに」のような来訪を促す締めは、公開の終了が数日以内に迫っている
  ときだけ使う。それ以外は記事の種類に合った視点で書く:
  - 新発見・研究: 何が分かったのか、どこが面白いのか
  - 新指定: どこが評価されたのか、素直なお祝い
  - 修理完了: 姿がどう変わったか、戻ってきた喜び
  - 展覧会の発表・開幕: 何が来るのか、楽しみな気持ち
  - 御開帳・特別公開: 何年ぶりか、どんな像か、公開の事情
  - 事件・被害: 事実を落ち着いて伝える（「！」は使わない）

# 守ること
- 記事本文が短くても、タイトルと本文に書かれた範囲（像の名前・場所・指定や公開の事実）で、
  必ず 1〜2 文の文章を書く。空にしない
- 記事に書かれていない事実（日付、所在地、像の名前、指定区分など）を推測で書かない
- 会場は、公式の「場所」「会場」の欄に書かれた場所を使う。展覧会名に「美術館」「博物館」などが入っていても、
  それを会場と書かない。展覧会名と実際の場所が紛らわしいときは、「会場は◯◯寺の方丈」のように場所をはっきり書く
- 「記事本文が読めなかった」「詳しくは記事で」「◯◯で確認したい」「続報を待ちたい」のような、
  記事の読み取り状況や記事・情報ページへの誘導は書かない（リンクは後ろに付く）。
  分からないことは書かずに済ませる
- 主役は仏像・寺院。見出しが城や近代建築など別の話題でも、記事中に寺院・仏像の話があれば
  そちらを主役にして書く（例: 重文答申のまとめ記事なら、含まれている寺院の指定を書く）
- 記事の「あすから」「きょう」などの相対的な日付は、記事の公開日時を基準にした表現なので、
  今日の日付に合わせて書き直す（すでに始まっていれば「開帳中」「22日まで」など）
- 記事の文章をそのまま長く引用しない。自分の言葉で要約する
- 明らかにバズを狙った書き方や、ニヒル・クールすぎる書き方はしない"""

POST_SCHEMA = {
    "type": "object",
    "properties": {"post_text": {"type": "string"}},
    "required": ["post_text"],
    "additionalProperties": False,
}

class Usage:
    def __init__(self) -> None:
        self.input = self.output = self.cache_read = self.cache_write = 0
        # 軽いモデル（Haiku）の分。価格が違うので Sonnet と分けて数える
        self.light_input = self.light_output = self.light_cache_read = self.light_cache_write = 0

    def add(self, u, light: bool = False) -> None:
        prefix = "light_" if light else ""
        for attr, val in (("input", u.input_tokens or 0), ("output", u.output_tokens or 0),
                          ("cache_read", getattr(u, "cache_read_input_tokens", 0) or 0),
                          ("cache_write", getattr(u, "cache_creation_input_tokens", 0) or 0)):
            setattr(self, prefix + attr, getattr(self, prefix + attr) + val)

    def cost(self) -> float:
        return (self.input * PRICE_INPUT + self.output * PRICE_OUTPUT
                + self.cache_read * PRICE_CACHE_READ + self.cache_write * PRICE_CACHE_WRITE
                + self.light_input * HAIKU_PRICE_INPUT + self.light_output * HAIKU_PRICE_OUTPUT
                + self.light_cache_read * HAIKU_PRICE_CACHE_READ
                + self.light_cache_write * HAIKU_PRICE_CACHE_WRITE) / 1e6


def call_json(client, usage: Usage, system: str, user: str, schema: dict, effort: str,
              model: str | None = None) -> dict | None:
    """構造化出力で 1 回呼び出し、JSON を返す。拒否や形式不備のときは None。
    model を指定すると別のモデル（軽いモデルなど）で呼ぶ。"""
    import anthropic

    try:
        resp = client.beta.messages.create(
            model=model or MODEL,
            max_tokens=16000,
            # 安全分類で拒否されたときに API 側で別モデルに切り替えて続行する
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.RateLimitError as e:
        print(f"::warning::Claude API レート制限: {e.message}", file=sys.stderr)
        return None
    except anthropic.APIStatusError as e:
        print(f"::warning::Claude API エラー ({e.status_code}): {e.message}", file=sys.stderr)
        return None
    except anthropic.APIConnectionError as e:
        print(f"::warning::Claude API 接続エラー: {e}", file=sys.stderr)
        return None

    usage.add(resp.usage, light=(model or MODEL) == HAIKU_MODEL)
    if resp.stop_reason == "refusal":
        print("::warning::Claude が応答を拒否しました", file=sys.stderr)
        return None
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        print(f"::warning::JSON 解析に失敗 (stop_reason={resp.stop_reason})", file=sys.stderr)
        return None


def domain(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").removeprefix("www.")
    except Exception:
        return ""


def fetch_article_text(url: str) -> str:
    """記事本文を段落単位で抽出する（失敗時は空文字）。"""
    try:
        resp = requests.get(url, headers={"User-Agent": RESOLVE_USER_AGENT}, timeout=10)
        soup = BeautifulSoup(resp.content, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paras = [" ".join(p.get_text(" ", strip=True).split()) for p in root.find_all("p")]
        text = "\n".join(p for p in paras if len(p) >= 20)
        return text[:ARTICLE_BODY_CHARS]
    except Exception:
        return ""


# ── 展覧会の公式ページ（投稿の URL を公式ページにして、X のリンクカードに公式の OG 画像を出す） ──
# 画像そのものは保存・添付しない（主催者の権利があるため）。公式ページの OG 画像を X がカードに出すだけ
OFFICIAL_CATEGORIES = {"展覧会"}
LINK_SKIP_DOMAINS = (
    "x.com", "twitter.com", "facebook.com", "instagram.com", "line.me", "youtube.com", "youtu.be",
    "google.com", "google.co.jp", "amazon.co.jp", "amazon.com", "rakuten.co.jp", "yahoo.co.jp",
    "hatena.ne.jp", "note.com", "tiktok.com", "apple.com", "goo.gl", "bit.ly",
)

OFFICIAL_SYSTEM = """ニュース記事の中にあるリンクの一覧から、記事で紹介している展覧会の「公式ページ」
（主催の博物館・美術館・寺院・自治体などの展覧会紹介ページ）の URL を 1 つ選んでください。
展覧会そのもののページが無ければ、主催館の公式サイトのトップでもよい。
ニュースサイト・チケット販売・SNS・広告・関係ない施設のページは選ばない。該当が無ければ空文字。"""

OFFICIAL_SCHEMA = {
    "type": "object",
    "properties": {"url": {"type": "string"}},
    "required": ["url"],
    "additionalProperties": False,
}


def article_links(url: str) -> list[tuple[str, str]]:
    """記事本文中の、外部サイトへのリンク (URL, 文字列)。"""
    try:
        resp = requests.get(url, headers={"User-Agent": RESOLVE_USER_AGENT}, timeout=10)
        soup = BeautifulSoup(resp.content, "html.parser")
    except Exception:
        return []
    own = domain(resp.url)
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    out, seen = [], set()
    for a in root.find_all("a", href=True):
        href = urldefrag(urljoin(resp.url, a["href"]))[0]
        d = domain(href)
        if not href.startswith("http") or not d or d == own or href in seen:
            continue
        if any(d == x or d.endswith("." + x) for x in LINK_SKIP_DOMAINS):
            continue
        seen.add(href)
        out.append((href, " ".join(a.get_text(" ", strip=True).split())[:60]))
    return out[:25]


SEARCH_MODEL = HAIKU_MODEL   # 公式ページ探しは軽いモデルで十分（検索結果の読み込みが費用の大半）
SEARCH_OFFICIAL_PROMPT = """次の展覧会の公式ページを Web 検索で探し、その URL だけを 1 行で答えてください。
優先順: ①主催の博物館・美術館・寺院の、この展覧会の紹介ページ ②主催者や自治体の公式発表
（記者発表・お知らせ）のページ。サイトのトップページ・催しの一覧ページ・ニュースサイト・
チケット販売・SNS・まとめサイトは不可。見つからなければ NONE とだけ答えてください。

記事タイトル: {title}
展覧会: {event} / 会場: {place}"""


def search_official_page(client, usage: "Usage", item: dict) -> str:
    """記事にリンクが無いとき、Claude の Web 検索で公式ページを探す（1 件 数セント）。"""
    import re

    ev = (item.get("ai") or {}).get("event") or {}
    prompt = SEARCH_OFFICIAL_PROMPT.format(title=item.get("title", ""), event=ev.get("event_name", ""),
                                           place=ev.get("place", ""))
    for tool_type in ("web_search_20260209", "web_search_20250305"):
        try:
            resp = client.messages.create(
                model=SEARCH_MODEL, max_tokens=1000,
                tools=[{"type": tool_type, "name": "web_search", "max_uses": 2}],
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as e:
            print(f"::warning::公式ページの検索に失敗（{tool_type}）: {type(e).__name__}", file=sys.stderr)
            continue
        usage.add(resp.usage, light=True)
        text = " ".join(b.text for b in resp.content if b.type == "text")
        if os.environ.get("DEBUG_OFFICIAL"):
            print(f"   [検索の回答] {text[:300]}")
        m = re.findall(r"https?://[^\s)」）>\]]+", text)
        return m[-1].rstrip(".,。、") if m else ""
    return ""


def find_official_page(client, usage: "Usage", item: dict) -> tuple[str, str]:
    """展覧会の公式ページの (URL, OG 画像)。見つからなければ空。
    まず記事中のリンクから選び、無ければ Web 検索で探す。"""
    links = article_links(item["url"])
    url = ""
    if links:
        ev = (item.get("ai") or {}).get("event") or {}
        user = (f"記事タイトル: {item.get('title', '')}\n"
                f"展覧会: {ev.get('event_name', '')} / 会場: {ev.get('place', '')}\n\n"
                "リンク一覧:\n" + "\n".join(f"- {u}  （{t}）" for u, t in links))
        res = call_json(client, usage, OFFICIAL_SYSTEM, user, OFFICIAL_SCHEMA, effort="low")
        url = ((res or {}).get("url") or "").strip()
        if url not in {u for u, _ in links}:
            url = ""
    if not url:
        url = search_official_page(client, usage, item)
    d = domain(url)
    if not url or any(d == x or d.endswith("." + x) for x in LINK_SKIP_DOMAINS) or d == domain(item["url"]):
        return "", ""
    try:
        r = requests.get(url, headers={"User-Agent": RESOLVE_USER_AGENT}, timeout=10)
        image = extract_og_image(r.content) if r.status_code == 200 else ""
    except Exception:
        image = ""
    # OG 画像が無いページだとリンクカードに画像が出ず、記事の URL より見劣りするので使わない
    return (url, image) if image else ("", "")


def time_penalty(freshness: str, hours: int | None) -> int:
    """経過時間による減点。速報（breaking）は 12h −5・24h −10・48h −20。
    日もちする情報（durable）は 72 時間まで減点せず、それ以降も最大 −10。"""
    if hours is None:
        return 0
    if freshness == "durable":
        return 10 if hours > 72 else 0
    if hours >= 48:
        return 20
    if hours >= 24:
        return 10
    if hours >= 12:
        return 5
    return 0


def priority_temple_of(it: dict, place: str = "", entries: list[dict] | None = None) -> str | None:
    """記事のタイトル（公式サイトの新着は「寺院名｜お知らせ」）か会場に出てくる優先寺院の名前。
    area のある寺（同じ名前の寺がほかにもある）は、地名も出てくるときだけ。別名は地名なしでよい。"""
    text = f"{it.get('title', '')} {place}"
    site = it.get("title", "").split("｜")[0] if it.get("source") == "official_site" else ""
    for t in PRIORITY_TEMPLE_ENTRIES if entries is None else entries:
        if site and (site == t["name"] or site in t.get("aliases", [])):
            return t["name"]   # その寺の公式サイトの新着（「東寺｜お知らせ」）は地名がなくてよい
        if t["name"] in text and (not t.get("area") or any(a in text for a in t["area"])):
            return t["name"]
        if any(a in text for a in t.get("aliases", [])):
            return t["name"]
    return None


def official_first_floor_applies(it: dict, r: dict, ai_score: int, hours: int | None) -> bool:
    """公式サイトの第一報 × 優先寺院 × 仏像が主役の公開・展示で、OFFICIAL_FIRST_FLOOR を当てるか。
    r は採点結果（AI の答え）、ai_score は経過時間の減点前の AI の点。誤判定よけに次をすべて満たすときだけ:
    - 取得元が寺院・博物館の公式サイトの新着（official_site）で、重複でない
    - 分類が御開帳・特別公開か展覧会で、AI が「仏像が主役」（is_buddha_main）と答えた
    - タイトルか会場に優先寺院の名前がある
    - 取得から OFFICIAL_FIRST_FLOOR_HOURS 時間以内、AI の点が OFFICIAL_FIRST_MIN_AI 以上（終了済み・脇役は 60 点以下になる）
    - 古い記事の再配信と分かっていない"""
    return (it.get("source") == "official_site" and not r.get("duplicate")
            and r.get("category") in OFFICIAL_FIRST_CATEGORIES and bool(r.get("is_buddha_main"))
            and priority_temple_of(it, r.get("place", "")) is not None
            and hours is not None and hours <= OFFICIAL_FIRST_FLOOR_HOURS
            and ai_score >= OFFICIAL_FIRST_MIN_AI and not (it.get("ai") or {}).get("stale"))


def own_source_floor(it: dict, r: dict, hours: int | None) -> int:
    """独自の情報源（監視サイトの新着・展覧会カレンダー）の公開・展示と寺院の行事の下限点。当てないときは 0。"""
    if (it.get("source") not in OWN_SOURCES or r.get("duplicate") or (it.get("ai") or {}).get("stale")
            or hours is None or hours > OWN_SOURCE_FLOOR_HOURS):
        return 0
    end = (r.get("end_date") or "").strip()
    if end and end < datetime.now(JST).strftime("%Y-%m-%d"):
        return 0   # 終わった公開・行事
    topic = r.get("own_topic")
    if topic == "公開・展示" and r.get("is_buddha_main"):
        return OWN_BUDDHA_MAIN_FLOOR
    return OWN_SOURCE_FLOORS.get(topic, 0)


def hours_since(iso: str | None) -> int | None:
    """配信からの経過時間（時間単位、不明なら None）。"""
    try:
        return int((datetime.now(JST) - datetime.fromisoformat(iso)).total_seconds() // 3600)
    except (TypeError, ValueError):
        return None


# 記者発表・プレスリリースを出す発表元（新聞より先に出る一次情報）
PRIMARY_DOMAINS = (
    "prtimes.jp", "atpress.ne.jp", "digitalpr.jp", "kyodonewsprwire.jp", "value-press.com",
    "bunka.go.jp", "emuseum.nich.go.jp", "tnm.jp", "narahaku.go.jp", "kyohaku.go.jp", "kyuhaku.jp",
)


def article_kind(it: dict) -> str:
    if it.get("source") == "official_site":
        return "公式サイトの新着"
    if it.get("source") in ("exhibition", "exhibit_calendar"):
        return "展覧会の情報"
    d = domain(it.get("url", ""))
    if any(d == p or d.endswith("." + p) for p in PRIMARY_DOMAINS) or "記者発表" in it.get("title", ""):
        return "発表元・一次情報"
    return "ニュース記事"


# ── 一次判定（Haiku）──────────────────────────────────────────────
# Google ニュースには「大仏」「寺」の字だけを含む無関係な記事が多い（採点の約 4 割が 0〜9 点）。
# 採点（Sonnet）の前に軽いモデルで「明らかに無関係」だけを落とし、費用を抑える。迷うものは必ず残す。
PREFILTER_BATCH_SIZE = 30
PREFILTER_SOURCES = {"google_news"}   # 一次判定にかけるのは Google ニュースだけ（公式サイト・特別展などは素通し）
PREFILTER_FILE = Path(__file__).parent / "docs" / "data" / "prefiltered.json"
PREFILTER_KEEP_DAYS = 14              # 落とした記事の一覧（PWA の確認用）を残す日数
# 仏像・文化財・展覧会・公開・修復の語を含む記事は、一次判定を通さず必ず採点に回す（Haiku に頼らない）
PREFILTER_BYPASS_RE = re.compile(
    r"国宝|重要文化財|重文|文化財|仏像|如来|菩薩|観音|明王|天部|立像|坐像|座像|造像|仏頭|仏教美術"
    r"|寺宝|宝物|秘宝|展覧会|特別展|企画展|公開|拝観|御開帳|開帳|秘仏|運慶|快慶"
    r"|修復|修理|落慶|大仏|大佛|五重塔|三重塔|仏画|曼荼羅|曼陀羅|厨子|伽藍"
)

PREFILTER_SYSTEM = """あなたは X アカウント「仏像リンク」のニュースの一次選別担当です。
このアカウントは、日本の仏像・寺院・仏教美術の話題を発信します。
- 仏像、寺院の宝物・建造物、仏教美術の展覧会、御開帳・特別公開、文化財の指定、修理・修復、盗難・被害、研究・発見
- 神像（神社の神像、台湾など海外の廟の神像を含む）は仏像と同じく扱う

渡された記事ごとに、そのどれかに関わる可能性が少しでもあれば relevant を true、
明らかに無関係なときだけ false にしてください。
false にしてよい例:
- 「大仏」「寺」が人名・地名・店名・商品名・比喩にすぎない（「大仏」というあだ名の選手、「○○寺駅」周辺の不動産など）
- 仏像や寺院と関係のない経済・スポーツ・政治・事件・芸能・グルメ
- 寺院は会場にすぎず、仏像・寺宝・建造物・仏教美術の話が全く出てこないイベント（フリーマーケット、コンサート、物産展など）
- 仏像と関係のない一般的な観光・旅行の宣伝
迷ったら必ず true にしてください（誤って落とすほうが、残すより損失が大きい）。
reason は、false のときは落とす理由、true のときは残す理由を 30 文字以内で書いてください。"""

PREFILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "relevant": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "relevant", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}


def prefilter_bypass(it: dict) -> bool:
    """一次判定を通さず、そのまま採点に回す記事か。
    Google ニュース以外（公式サイト・特別展など）、以前に採点した記事（採点基準の更新による再採点）、
    仏像・文化財・展覧会の語を含む記事。"""
    if it.get("source") not in PREFILTER_SOURCES or it.get("source") in CALENDAR_ONLY_SOURCES:
        return True
    if it.get("ai"):
        return True
    return bool(PREFILTER_BYPASS_RE.search(f"{it.get('title', '')} {it.get('description', '')}"))


def prefilter_items(client, usage: Usage, items: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """採点の前に、明らかに無関係な記事を軽いモデル（Haiku）で落とす。
    (残す記事, [(落とす記事, 理由), ...]) を返す。応答が無い・形式不備・id の欠けは全部「残す」側に倒す。"""
    verdict: dict[str, str] = {}   # id → 落とす理由
    todo = [it for it in items if not prefilter_bypass(it)]
    for i in range(0, len(todo), PREFILTER_BATCH_SIZE):
        batch = todo[i:i + PREFILTER_BATCH_SIZE]
        articles = [
            {"id": it["id"], "title": it.get("title", ""),
             "description": (it.get("description") or "")[:200], "source": domain(it.get("url", ""))}
            for it in batch
        ]
        user = "## 選別する記事\n" + json.dumps(articles, ensure_ascii=False, indent=1)
        data = call_json(client, usage, PREFILTER_SYSTEM, user, PREFILTER_SCHEMA, effort="low", model=HAIKU_MODEL)
        if not isinstance(data, dict):
            continue
        ids = {it["id"] for it in batch}
        for r in data.get("results") or []:
            if isinstance(r, dict) and r.get("id") in ids and r.get("relevant") is False:
                verdict[r["id"]] = " ".join(str(r.get("reason") or "").split())[:60]
    keep = [it for it in items if it["id"] not in verdict]
    dropped = [(it, verdict[it["id"]]) for it in items if it["id"] in verdict]
    return keep, dropped


def mark_prefiltered(it: dict, reason: str) -> None:
    """一次判定で落とした記事の "ai"。ほかの処理からはノイズ（0 点・無関係）として扱われる。"""
    kept = {k: v for k, v in (it.get("ai") or {}).items()
            if k in ("post_text", "post_format", "notified", "post_attempts", "page_checked", "page_date", "stale")}
    it["ai"] = {
        **kept,
        "score": 0,
        "category": "無関係",
        "duplicate": False,
        "reason": f"一次判定（Haiku）で対象外: {reason}" if reason else "一次判定（Haiku）で対象外",
        "event": {"event_name": "", "place": "", "start_date": "", "end_date": ""},
        "buddha_designation": False,
        "freshness": "breaking",
        "model": HAIKU_MODEL,
        "prefiltered": True,
        "scored_at": datetime.now(JST).isoformat(timespec="seconds"),
        "score_version": SCORE_VERSION,
    }


def record_prefiltered(dropped: list[tuple[dict, str]], path: Path | None = None) -> None:
    """落とした記事を、直近 PREFILTER_KEEP_DAYS 日分の一覧として保存する（PWA で誤って落としていないか確認する用）。"""
    path = path or PREFILTER_FILE
    now = datetime.now(JST)
    try:
        old = json.loads(path.read_text(encoding="utf-8")).get("items", []) if path.exists() else []
    except (OSError, ValueError):
        old = []
    merged = {x["id"]: x for x in old if isinstance(x, dict) and x.get("id")}
    for it, reason in dropped:
        merged[it["id"]] = {"id": it["id"], "title": it.get("title", ""), "url": it.get("url", ""),
                            "reason": reason, "dropped_at": now.isoformat(timespec="seconds")}
    cutoff = (now - timedelta(days=PREFILTER_KEEP_DAYS)).isoformat(timespec="seconds")
    items = sorted((x for x in merged.values() if x.get("dropped_at", "") >= cutoff),
                   key=lambda x: x["dropped_at"], reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def score_items(client, usage: Usage, items: list[dict], recent_candidates: list[dict]) -> int:
    """items を SCORE_BATCH_SIZE 件ずつ採点し、各記事の "ai" に書き込む。採点件数を返す。"""
    known = list(recent_candidates)  # 重複判定用。採点が進むたびに新しい候補を足していく
    scored = 0
    for i in range(0, len(items), SCORE_BATCH_SIZE):
        batch = items[i:i + SCORE_BATCH_SIZE]
        # 前のまとまりで候補になった記事も渡す（まとまりをまたいだ重複を見逃さないため）
        context = "\n".join(f"- {c['title']}" for c in known) or "（なし）"
        articles = [
            {
                "id": it["id"],
                "title": it.get("title", ""),
                "description": it.get("description", ""),
                "source": domain(it.get("url", "")),
                "kind": article_kind(it),
                "published": (it.get("published_at") or "")[:16],
                "hours_since_published": hours_since(it.get("published_at")),
            }
            for it in batch
        ]
        user = (
            f"## 今日\n{datetime.now(JST):%Y年%m月%d日}（{'月火水木金土日'[datetime.now(JST).weekday()]}）"
            f"{datetime.now(JST):%H}時\n\n"
            "## 配信済み・配信候補の記事（直近）\n" + context
            + "\n\n## 採点する記事\n" + json.dumps(articles, ensure_ascii=False, indent=1)
        )
        data = call_json(client, usage, SCORE_SYSTEM, user, SCORE_SCHEMA, effort="low")
        if not data:
            continue
        by_id = {it["id"]: it for it in batch}
        now = datetime.now(JST).isoformat(timespec="seconds")
        for r in data.get("results", []):
            it = by_id.get(r.get("id"))
            if not it:
                continue
            # 再採点のときも、作成済みの投稿文と通知済みフラグは引き継ぐ（再通知・再作成を防ぐ）
            kept = {k: v for k, v in it.get("ai", {}).items()
                    if k in ("post_text", "post_format", "notified", "post_attempts",
                             "page_checked", "page_date", "stale")}
            score = max(0, min(100, int(r["score"])))
            ai_score = score
            hours = hours_since(it.get("published_at"))
            freshness = r.get("freshness", "breaking")
            if r["duplicate"] is False:   # 重複の減点は AI が済ませているので、時間の減点は重複でないものだけ
                score = max(0, score - time_penalty(freshness, hours))
            if (r.get("is_buddha_designation") and not r["duplicate"] and hours is not None
                    and hours <= NEW_DESIGNATION_FLOOR_HOURS and score < NEW_DESIGNATION_FLOOR):
                score = NEW_DESIGNATION_FLOOR  # AI の点数のぶれで、仏像の新指定が下がりすぎないようにする
            if score < OFFICIAL_FIRST_FLOOR and official_first_floor_applies(it, r, ai_score, hours):
                score = OFFICIAL_FIRST_FLOOR   # 優先寺院の公式サイトの第一報は、上限 85 点の枠に埋もれさせない
            score = max(score, own_source_floor(it, r, hours))   # 仏像リンクならではの一次情報を埋もれさせない
            if kept.get("stale"):
                score = min(score, STALE_SCORE_CAP)  # 古い記事の再配信と分かっているものは、再採点でも低いまま
            it["ai"] = {
                **kept,
                "score": score,
                "category": r["category"],
                "duplicate": bool(r["duplicate"]),
                "reason": r["reason"],
                "event": {k: r[k].strip() for k in ("event_name", "place", "start_date", "end_date")},
                "buddha_designation": bool(r.get("is_buddha_designation")),
                "buddha_main": bool(r.get("is_buddha_main")),
                "own_topic": r.get("own_topic", "対象外"),
                "freshness": freshness,
                "model": MODEL,
                "scored_at": now,
                "score_version": SCORE_VERSION,
            }
            scored += 1
            if it["ai"]["score"] >= CANDIDATE_THRESHOLD and not it["ai"]["duplicate"]:
                known.append(it)
    return scored


STALE_SCORE_CAP = 10
MAX_STALE_CHECKS_PER_RUN = 40


def check_stale(news: list[dict]) -> int:
    """配信候補になりうる記事（50 点以上）のページを開き、記事自身の日付が配信日より大きく古ければ
    「古い記事の再配信」として点数を下げる。一度調べた記事は調べ直さない。下げた件数を返す。"""
    todo = [it for it in news
            if (it.get("ai") or {}).get("score", 0) >= 50 and not it["ai"].get("page_checked")
            and it.get("source") == "google_news"][:MAX_STALE_CHECKS_PER_RUN]
    hit = 0
    for it in todo:
        ai = it["ai"]
        ai["page_checked"] = True
        try:
            resp = requests.get(it["url"], headers={"User-Agent": RESOLVE_USER_AGENT}, timeout=10)
            page_date = detect_page_date(resp.content)
        except Exception:
            continue
        if page_date:
            ai["page_date"] = page_date.isoformat()
        if is_stale(page_date, it.get("published_at")):
            ai["stale"] = True
            ai["score"] = min(ai["score"], STALE_SCORE_CAP)
            ai["reason"] = f"古い記事の再配信（記事の日付 {page_date:%Y-%m-%d}）"
            hit += 1
            print(f"古い記事の再配信: {it['title'][:50]}（記事の日付 {page_date}）")
    return hit


ASSERTIVE_RE = re.compile(r"(?:だ|である|のだ|だった|だろう)(?=[。！!？?\n」）)]|$)")


def assertive_ending(text: str) -> str | None:
    """「〜だ。」「〜である。」のような言い切りの語尾があれば、書き直させる理由を返す。"""
    hits = sorted({m.group(0) for m in ASSERTIVE_RE.finditer(text)})
    if not hits:
        return None
    return ("「" + "」「".join(hits) + "」で言い切る語尾が入っていました。運営者は断定する言い方を使わないので、"
            "「〜とのこと」「〜らしい」「〜そう」「〜みたい」、体言止め、「見てみたいなぁ」「楽しみ」のような"
            "柔らかい言い方に書き換えてください")


# ── 会場の正確さ ─────────────────────────────────────────────
# 公式の告知の「場所：」「会場：」欄。会場は展覧会名からではなく、ここから取る
# （2026-11 東福寺「東京古禅美術館古佛特別展」を「会場は東京古禅美術館」と誤って投稿した。正しくは「場所：方丈室内」）
VENUE_RE = re.compile(r"(?:開催場所|会\s*場|場\s*所)\s*[：:]\s*([^\s、。※（(／/｜|]{1,40})")
FACILITY_NAME_RE = re.compile(
    r"[一-龥々ぁ-んァ-ヶーA-Za-zＡ-Ｚａ-ｚ0-9０-９・]{1,15}?"
    r"(?:美術館|博物館|ミュージアム|記念館|資料館|ギャラリー|会館|ホール|文化センター)")


def official_venue(text: str) -> str:
    """告知文の「場所：」「会場：」欄の値（無ければ空文字）。"""
    m = VENUE_RE.search(text or "")
    return m.group(1).strip() if m else ""


def venue_core(venue: str) -> str:
    """投稿文に出ているかを確かめるための会場の語（「方丈室内」→「方丈」）。"""
    return re.sub(r"(?:室内|内|前|ほか|他|にて)$", "", venue) or venue


def misleading_facility_names(item: dict, venue: str) -> list[str]:
    """展覧会名・タイトルに入っている「◯◯美術館」などのうち、実際の会場（公式の場所欄・採点時の place）と違うもの。"""
    if not venue:
        return []
    ev = (item.get("ai") or {}).get("event") or {}
    real = f"{venue} {ev.get('place', '')}"
    names = []
    for src in (ev.get("event_name", ""), item.get("title", "")):
        for m in FACILITY_NAME_RE.finditer(src or ""):
            n = m.group(0)
            if n not in real and n not in names:
                names.append(n)
    return names


def venue_guidance(item: dict, body: str) -> tuple[str, list[str], str]:
    """投稿文の指示に足す会場の注意書き・紛らわしい施設名・公式の会場。"""
    venue = official_venue(body) or official_venue(item.get("description", ""))
    if not venue:
        return "", [], ""
    ev = (item.get("ai") or {}).get("event") or {}
    note = f"会場（公式の「場所」「会場」欄の記載）: {venue}" + (f"（{ev['place']}）" if ev.get("place") else "")
    names = misleading_facility_names(item, venue)
    if names:
        note += ("\n展覧会名・タイトルに入っている「" + "」「".join(names) + "」は名前の一部で、会場ではありません。"
                 f"会場を書くときは「{venue_core(venue)}」のように実際の場所をはっきり書き、"
                 "「会場は" + names[0] + "」のような書き方はしないでください")
    return note, names, venue


def venue_mistake(text: str, names: list[str], venue: str) -> str | None:
    """投稿文が展覧会名の施設を会場のように書いていれば、書き直させる理由を返す。"""
    for n in names:
        if n not in text:
            continue
        as_venue = re.search(rf"(?:会場|場所)\s*(?:は|：|:)?[^。！!\n]{{0,8}}{re.escape(n)}"
                             rf"|{re.escape(n)}(?:で|にて)(?:開|行|展|公開|披露)", text)
        if as_venue or venue_core(venue) not in text:
            return (f"展覧会名の一部の「{n}」を会場のように書いています。実際の会場は「{venue}」なので、"
                    f"会場を書くなら「{venue_core(venue)}」とはっきり書いてください")
    return None


def write_post(client, usage: Usage, item: dict, header: str = NEWS_POST_HEADER,
               extra: str = "", recent_posts: list[str] | None = None, fetch_body: bool = True,
               max_chars: int | None = None, system: str | None = None, tail_extra: str = "",
               reject=None) -> str | None:
    """記事を読んで投稿の文章部分を作る。system は別の指示文（既定は POST_SYSTEM）、tail_extra は
    題名の後ろに付く行（ハッシュタグ）で文字数の計算に入れる、reject(text) は書き直させる理由（文字列）か None を返す関数。
    記事を読んで投稿の文章部分を作る。extra は追加の指示（リマインド時の公開日など）。
    recent_posts は直近に作った投稿文（書き出し・締めが似ないようにするため）。"""
    body = (fetch_article_text(item["url"]) if fetch_body else "") or item.get("description", "")
    venue_note, venue_names, venue = venue_guidance(item, body)
    if venue_note:
        extra = f"{extra}\n{venue_note}".strip()
    user = (
        f"今日: {datetime.now(JST):%Y-%m-%d %H時}\n"
        f"記事タイトル: {item.get('title', '')}\n"
        f"配信元: {domain(item['url'])}\n"
        f"公開日時: {(item.get('published_at') or '')[:16]}\n\n"
        f"記事本文:\n{body or '（本文を取得できませんでした。タイトルの範囲で書いてください）'}"
        + (f"\n\n## 追加の指示\n{extra}" if extra else "")
        + ("\n\n## 直近の投稿文（これと書き出し・締めが似ないように）\n"
           + "\n".join(f"- {t.replace(chr(10), ' ')}" for t in recent_posts[:6])
           if recent_posts else "")
    )
    # 後ろに付く「【仏像速報】タイトル」と URL の分を差し引いた残りが文章に使える
    fixed = x_weighted_length(compose_news_post("", item.get("title", ""), header, NEWS_TITLE_MAX) + tail_extra) + 1 + X_URL_WEIGHT
    budget_chars = max(40, (X_LIMIT - fixed) // 2 - 3)
    if max_chars:
        budget_chars = min(budget_chars, max_chars)   # 書籍など、短めに書かせたいとき
    user += f"\n\n文章は全角 {budget_chars} 字以内（ハッシュタグ込み）で書いてください。"
    last = ""
    for _ in range(3):
        data = call_json(client, usage, system or POST_SYSTEM, user, POST_SCHEMA, effort="medium")
        if not data:
            break
        text = data["post_text"].strip()
        banned = find_banned_words(text)
        if banned:
            # 禁止語（仏様・癒やし・感動 など）を含む案は採用しない。言い換えて書き直させる
            print(f"::warning::投稿文に禁止語 {banned} → 書き直し: {item.get('title', '')[:30]}", file=sys.stderr)
            user += (f"\n\n（前回の案に使えない語 {'・'.join(banned)} が入っていました。"
                     "「◯◯像」「◯◯さん」と書く、抽象語を使わず具体で書く、のルールで書き直してください）")
            continue
        why = reject(text) if (reject and text) else None
        if not why and text and venue_names:
            why = venue_mistake(text, venue_names, venue)
        if not why and system is None and text:
            why = assertive_ending(text)
            if why:
                last = text   # 3 回とも直らなければ、この案を使う（投稿文なしよりはよい）
        if why:
            print(f"::warning::投稿文を書き直し（{why}）: {item.get('title', '')[:30]}", file=sys.stderr)
            user += f"\n\n（前回の案は書き直しが必要です: {why}）"
            continue
        last = text or last
        if not text:
            user += "\n\n（前回の案は空でした。本文が短くても、タイトルと記事の範囲で必ず 1〜2 文書いてください）"
            continue
        total = x_weighted_length(compose_news_post(text, item.get("title", ""), header, NEWS_TITLE_MAX) + tail_extra) + 1 + X_URL_WEIGHT
        if total <= X_LIMIT:
            return text
        budget_chars = max(30, budget_chars - 20)
        user += (
            f"\n\n（前回の案は X の文字数制限を超えました: {total}/{X_LIMIT}。"
            f"全角 {budget_chars} 字以内で書き直してください）"
        )
    # 禁止語が 3 回とも消えなかったときは last が空のままなので、None（投稿文なし）を返す。
    # 3 回とも収まらなかったときは、削らずに最後の案をそのまま返す（運営者が X で最終調整する。
    # 文字数超過より、紹介文が無くてスキップされるほうが困るため）
    return last or None


def notify(topic: str, item: dict) -> None:
    ai = item["ai"]
    link = ai.get("official_url") or item.get("url", "")
    body = (compose_news_post(ai["post_text"], item.get("title", ""), ai.get("post_header", NEWS_POST_HEADER),
                              NEWS_TITLE_MAX)
            if ai.get("post_text") else item.get("title", ""))
    if ai.get("post_text"):
        # 文字数超過で投稿画面が開けなくならないよう、文章部分だけを縮める
        tail = body[len(ai["post_text"].strip()):]
        body = fit_x_post("", ai["post_text"].strip(), tail, link)
    # 通知の「Xに投稿」から、管理画面を開かずに投稿文入りの X を開けるようにする
    intent = "https://x.com/intent/post?" + urlencode({"text": body, "url": link})
    hour = datetime.now(JST).hour
    note = "" if 9 <= hour < 21 else "\n\n（投稿は9時以降がおすすめ。反応が多いのは9〜17時）"
    try:
        requests.post(
            "https://ntfy.sh/",
            json={
                "topic": topic,
                "title": f"⭐ 配信候補 {ai['score']}点（{ai['category']}）",
                "message": body + note,
                "click": PWA_URL,
                "actions": [
                    {"action": "view", "label": "Xに投稿", "url": intent},
                    {"action": "view", "label": "管理画面", "url": PWA_URL},
                ],
                "tags": ["star"],
                "priority": 5 if ai["score"] >= 90 else 4,
            },
            timeout=10,
        )
    except Exception as e:
        print(f"::warning::通知の送信に失敗: {e}", file=sys.stderr)


def main() -> int:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("::warning::ANTHROPIC_API_KEY が未設定のため AI 採点をスキップ", file=sys.stderr)
        return 0
    import anthropic

    from kaicho_calendar import EXHIBIT_HEADERS_ALL

    client = anthropic.Anthropic()
    usage = Usage()
    data = load_news_data()
    now = datetime.now(JST)
    window = now - timedelta(hours=SCORE_WINDOW_HOURS)

    def recent(it: dict) -> bool:
        w = now - timedelta(days=CALENDAR_ONLY_WINDOW_DAYS) if it.get("source") in CALENDAR_ONLY_SOURCES else window
        try:
            return datetime.fromisoformat(it.get("fetched_at", "")) >= w
        except ValueError:
            return False

    news = [it for it in data["items"] if it.get("source") in TARGET_SOURCES and recent(it)]
    # 新しい記事から採点する（採点基準の更新で採点し直す記事が多いときも、新着を先に）
    unscored = sorted(
        (it for it in news
         if it.get("ai", {}).get("score_version", 1 if "ai" in it else 0) < SCORE_VERSION),
        key=lambda it: it.get("fetched_at", ""), reverse=True,
    )[:MAX_SCORE_PER_RUN]
    # 重複判定の材料（配信済み・配信候補）。いまから採点する記事自体は含めない
    # （含めると、再採点時に記事が「自分自身の重複」と判定されてしまう）
    scoring_ids = {it["id"] for it in unscored}
    recent_candidates = [
        it for it in news
        if it["id"] not in scoring_ids and it.get("source") not in CALENDAR_ONLY_SOURCES
        and it.get("ai", {}).get("score", 0) >= CANDIDATE_THRESHOLD and not it["ai"].get("duplicate")
    ] + [
        # 配信候補にした展覧会（kaicho_calendar.py）。同じ展覧会のニュースを重複として扱う
        it for it in data["items"]
        if it.get("source") == "reminder" and recent(it)
        and it.get("ai", {}).get("post_header") in EXHIBIT_HEADERS_ALL
    ]
    # 一次判定: 明らかに無関係な記事を Haiku で落とし、残りだけを Sonnet で採点する（PREFILTER=off で無効）
    prefiltered = 0
    if unscored and os.environ.get("PREFILTER", "").strip().lower() != "off":
        unscored, dropped = prefilter_items(client, usage, unscored)
        for it, reason in dropped:
            mark_prefiltered(it, reason)
            print(f"一次判定で除外: {it.get('title', '')[:60]}（{reason}）")
        if dropped:
            record_prefiltered(dropped)
        prefiltered = len(dropped)
    print(f"採点対象: {len(unscored)}件・一次判定で除外 {prefiltered}件（直近{SCORE_WINDOW_HOURS}時間のニュース {len(news)}件中）")

    scored = score_items(client, usage, unscored, recent_candidates) if unscored else 0
    stale = check_stale(news)
    if stale:
        print(f"::notice::古い記事の再配信 {stale}件を除外（点数を下げた）")

    # 投稿文が未作成の配信候補（新しい順）。PWA でスキップした記事は作らない・通知しない
    skipped_ids, skipped_urls = load_skipped()
    candidates = [
        it for it in news
        if it["id"] not in skipped_ids and it.get("url") not in skipped_urls
        and it.get("ai", {}).get("score", 0) >= CANDIDATE_THRESHOLD
        and not it["ai"].get("duplicate") and it.get("source") not in CALENDAR_ONLY_SOURCES
        # 投稿文が無いもの、または古い文体（POST_FORMAT 未満）のものを作り直す
        and (it["ai"].get("post_format", 0) < POST_FORMAT
             # 以前に作成に失敗して空のままのものも、最大 MAX_POST_ATTEMPTS 回までやり直す
             or (not it["ai"].get("post_text") and it["ai"].get("post_attempts", 1) < MAX_POST_ATTEMPTS))
    ][:MAX_POSTS_PER_RUN]
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    written = 0
    # 直近に作った投稿文（新しい順）。書き出し・締めの型が続かないように渡す
    recent_posts = [
        x["ai"]["post_text"] for x in sorted(
            (x for x in data["items"]
             if x.get("ai", {}).get("post_text") and x["ai"].get("post_format", 0) >= POST_FORMAT),
            key=lambda x: x.get("fetched_at", ""), reverse=True)
    ]
    for it in candidates:
        if it["ai"].get("category") in OFFICIAL_CATEGORIES and "official_url" not in it["ai"]:
            if it.get("source") == "official_site":
                off_url, off_img = it["url"], it.get("image_url", "")
            else:
                off_url, off_img = find_official_page(client, usage, it)
            it["ai"]["official_url"], it["ai"]["official_image"] = off_url, off_img
            if off_url:
                print(f"   公式ページ: {off_url}")
        text = write_post(client, usage, it, recent_posts=recent_posts)
        it["ai"]["post_text"] = text or ""
        it["ai"]["post_attempts"] = it["ai"].get("post_attempts", 0) + 1
        it["ai"]["post_format"] = POST_FORMAT
        if text:
            recent_posts.insert(0, text)
            written += 1
            print(f"⭐ {it['ai']['score']}点 {it['title'][:40]}\n   {text}")
        if topic and not it["ai"].get("notified"):
            notify(topic, it)
            it["ai"]["notified"] = True

    save_news_data(data)
    noise = sum(1 for it in news if it.get("ai", {}).get("score", 100) < NOISE_THRESHOLD)
    print(
        f"採点 {scored}件 / 配信候補の投稿文 {written}件 / ノイズ判定（直近）{noise}件\n"
        f"トークン: 入力 {usage.input:,} / 出力 {usage.output:,} / "
        f"キャッシュ読込 {usage.cache_read:,} / キャッシュ書込 {usage.cache_write:,} "
        f"→ 約 ${usage.cost():.4f}"
    )
    print(f"::notice::AI採点 {scored}件・一次判定で除外 {prefiltered}件・投稿文 {written}件・費用 約${usage.cost():.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
