"""記事の執筆。
  事実抽出 → 編集会議（構成） → 執筆（お手本つき） → 校閲（事実だけ） → 段落だけの直し（逃げの表現・分かりにくい言葉・似すぎ）
  → 編集長チェック（不合格なら自動公開しない）
方針（SPEC §7・§14・§16）：参考記事は事実の材料にとどめる。運営者が試していないことを「試した」と書かない。
2026-12-12〜 作り直し（docs/REDESIGN.md）：ルールを約15個に絞り、お手本（exemplar.md）を見せて書かせる。
全文の書き直しをやめ、直すのは問題のある段落だけにする。記事は「ニュース」と「note の延長」の2種類。
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

from scorer import BOOL, INT, STR, arr, call_llm, extract_json, obj_schema, unwrap

PR_NOTE = '<p class="pr-note">※本記事にはプロモーション（広告）が含まれる場合があります。</p>'
NOTE_CLASS = "operator-note"   # 運営者メモの囲み。この中だけは「試した」表現を許す
EASY_CLASS = "easy-box"        # 冒頭の「ざっくり言うと」の囲み（Cocoon の memo-box の見た目を借りる）
EASY_DIV = f'<div class="{EASY_CLASS} memo-box common-icon-box block-box">'

# 運営者が試していない記事で使ってはいけない表現（運営者メモの囲みの外）
# 11-08〜 「触ってみたい」「試してみてください」は使ってよいので、体験した形（〜てみた・〜てみると・実際に使うと）だけを見る
EXPERIENCE_WORDS = re.compile(r"(?:試して|使って|触って|検証して|やって)み(?:た(?![いくかけ])|ると|ました)|実際に(?:試し|使っ)た|実際に使うと(?!き)")
# 読者に調べ物を押し付ける逃げの表現（記事全体で1回まで）
HEDGE_WORDS = re.compile(r"公式(?:サイト|情報|発表|案内|ページ|ヘルプ)[^。]{0,20}?(?:確認|ご確認|参照|チェック)"
                         r"|明らかにされていません|明示されていません|記載(?:が|は)ありません|公表されていません")

RULES = """# 守ること（2026-12-12 作り直し。約50個あったものを、ぶつからないように絞った）
- 書き手は運営者の zag。一人称は「自分」。やわらかい です・ます調。AIにくわしい友だちが「これ、何が大事なのか」を話す感じ
- 読者は ChatGPT などを仕事で使っている、プログラミングをしない人。API・トークン・モデルのような言葉は説明しない。
  かっこ書きの説明は、話の理解に欠かせない言葉だけ・記事全体で3つまで
- 製品の数字・料金・日付・提供地域・仕様は、事実メモにあるものだけ書く。推測で足さない
- 一般的な知識（仕事の進め方、業界のよくある話、考え方の整理）と、「例えば〇〇なら」のような例は書いてよい。
  架空の例を書くときは「※説明のための例です」と1回添える。架空の人物（「Aさん」）は作らない
- 切り口（記事の主張）をはっきり言うのは、冒頭とまとめの2回だけ。各節は前の節を言い直さず、新しい事実か見方を1つ足す
- 情報に重みの差をつける。大事な事実1〜2個に一番字数を使い、小さな事実は1文か、書かない
- 反対の見方・落とし穴・向いていない人を1つは入れて、話を一方的にしない
- 運営者が試していないことを「使ってみた」「試したら」のように体験したかのように書かない。「まだ試せていない」とも書かない
- 「公式サイトで確認してください」「明らかにされていません」のような逃げの表現と、予防線（「もちろん完璧ではありません」）は、それぞれ記事全体で1回まで
- 「〜ではないでしょうか」「〜ですね」「非常に重要です」のような、どの記事にも書ける締めの一文を繰り返さない（それぞれ2回まで）
- 「この」「その」「同機能」のような指す言葉は、指す先がすぐ前の文にあるときだけ使う
- 参考記事の文章を写さない・訳さない。出典のサイト名は本文で1回までにする
- 料金は元の通貨のまま書く。製品名・機能名は原文の表記のまま。日付は「9月30日」の形
- 「あなた」と書かない。「事実メモ」「参考記事」「構成」など、この指示の言葉を本文に出さない"""


def _join_sources(sources: list[dict]) -> str:
    """参考記事を種類つきで並べる（公式・報道・人気note・ブログなど。12-12〜 数字は公式と報道から取らせるため）。"""
    return "\n\n".join(f"## 参考{i + 1}（{s.get('kind') or 'その他'}）: {s['title']}\nURL: {s['url']}\n{s['text']}"
                         for i, s in enumerate(sources))


# ---------- 1. 事実抽出 ----------
FACTS_PROMPT = """あなたは調査担当の編集者です。次の話題について、参考記事から「事実」だけを抜き出してください。

# 話題
{topic}

# 参考記事
{sources}

# リンク候補（参考記事と、元記事に貼られていたリンク）
{links}

# 出力（JSONオブジェクトだけ）
- summary: 何が起きたか（2文）
- facts: 事実の一覧。[{{"fact": "日本語で言い換えた1文", "src": 参考番号}}]。数字・料金・日付・対象（無料/有料、対応OS、提供地域）を優先。
  料金・回数・容量・台数などは、**金額や数値をそのまま**入れる（「$49（買い切り）」「最大3台」など。「価格の案内がある」のようにぼかさない）。
  参考記事が英語でも、facts は日本語で書く。日本語に対応しているか、日本から使えるか、対応OS・ブラウザ・アプリが書かれていれば必ず入れる
- tool_type: ツールの種類。"app"=パソコンやスマホにダウンロードして入れるアプリ／"web"=ブラウザで使うWebサービス／
  "feature"=ChatGPT・Canva など既存のアプリやサービスに加わった新機能
- requirements: 動作環境・必要なもの（対応OS・必要なメモリ・空き容量・必要なアカウントや有料プランなど。数値はそのまま）
- compare: 似たツールや、これまでのやり方との違いとして書かれていること（「〇〇より安い」「これまでは△△が必要だった」など。
  書かれていなければ空配列。参考記事にない比較を推測で作らない）
- cautions: 制限・注意点・未確定の点
- history: これまでの流れ（前のバージョン・前の製品・これまでのやり方）。「Genie 3（2025年8月）：720p・数分間の操作に」のように、
  日付と、そのとき何ができたか（何が足りなかったか）を1行ずつ。参考記事に書かれていなければ空配列
- concept: この話題を理解するのに必要な新しい仕組み・言葉の説明（「ワールドモデル：操作に合わせて次の景色を予測して作り続けるAI」など）。なければ空配列
- reactions: 参考記事に書かれている反応・評価（ユーザー・専門家・メディア・株価など）。だれの反応かを付けて短く言い換える。なければ空配列
- availability: いつ・だれが・どこで使えるか（今すぐ使える／一部の人だけ／予定、対象の国・プラン、日本で使えるか）。なければ空配列
- relevant_sources: この話題について実際に書かれていた参考番号の一覧（話題と関係ない記事の番号は入れない）
- reader_fit: 個人が一人でアカウントを作れば使い始められるなら true。特定の業務システム（HubSpot・Salesforce・会計ソフト等）が前提、
  専門職（マーケター・経理など）向けの分析/管理ツール、法人契約が前提なら false
- fit_reason: reader_fit が false の理由（1文。true なら空文字）
- official_link: リンク候補のうち、このツールの公式サイト（トップページ・製品ページ）の番号。ニュース・ブログ・まとめ記事・
  別の製品のページは選ばない。当てはまるものがない・自信がないなら 0
- download_link: リンク候補のうち、このツールのダウンロードページ（Webサービスならアカウント登録・ログインのページ）の番号。
  公式のもの（公式サイトや開発元のGitHubなど）だけ。ない・自信がないなら 0
- needs_coding: 読者がこの話題を試すのに、プログラムを書く・コマンドを打つ・設定ファイル（JSON等）を編集する必要があるなら true
- coding_reason: needs_coding が true の理由（1文。false なら空文字）
- note_summary: 参考の中に「人気note」があれば、その note が何を言っているか（題材と主な主張を2〜3文。中身を写さない）。なければ空文字
参考の種類が付いている。料金・数字・日付・提供地域は「公式」か「報道」の参考を優先し、「ブログ・その他」や「人気note」だけにある数字は
「〜という報告がある」のように出どころが分かる形で facts に入れる。
文章をそのまま写さず、短く言い換えること。推測は入れないこと。
**この話題に直接関係する事実だけ**を入れること。会社や製品全般の紹介、別の製品・別の機能の話、書籍やイベントの宣伝など、
この話題を説明するのに不要なものは、参考記事に書かれていても入れない。
{{"summary": "", "facts": [], "tool_type": "web", "requirements": [], "compare": [], "cautions": [], "history": [], "concept": [], "reactions": [], "availability": [], "relevant_sources": [], "reader_fit": true, "fit_reason": "", "official_link": 0, "download_link": 0, "needs_coding": false, "coding_reason": "", "note_summary": ""}}
"""

# ---------- 2. 編集会議（構成） ----------
# 12-12〜 書く前に「何を持ち帰ってもらうか・一番大事な事実・書かないこと・意見を書く価値があるか」を決める。
# 意見の節は必須にしない（言うことが無いのに型を埋めると「〜が広がると面白いと思います」のような感想になる。12-07 Gemini の記事）
OUTLINE_PROMPT = """あなたはブログ編集長です。次のブログに載せる記事の編集会議をして、構成を決めてください。

# ブログ
{genre}

# 記事の種類
{kind_note}

# 事実メモ
{facts}

# 運営者メモ（空なら運営者は試していない）
{memo}

{rules}

# 読まれる記事の共通点（note でスキの多いAI記事を調べた結果。2026-11-08・12-12）
- 読まれているのは、ニュースの言い直しではなく「やってみた話」「考え方の整理」「それで仕事がどう変わるか」
- 機能の一覧ではなく「切り口」が1つある。書き出しは読者のあるあるや驚きから入り、すぐ切り口を言う
- 見出しは「料金」「特徴」のような札ではなく、それだけ読んでも話が分かる一言の主張か、読者が気になる問い

# 決めること（JSONオブジェクトだけ）
- takeaway: 読者が読み終えて持ち帰ること（1文。「〇〇のときは△△すればいい」「〇〇は□□の話だった」の形）
- angle: 記事の切り口（1〜2文）。「〇〇が発表されました」のような事実の言い直しではなく、「すごいのは□□ではなく△△だ」の形
- key_facts: 一番字数を使う事実（1〜2個。事実メモから）
- skip: 事実メモにあるが書かないこと（細かい仕様・個人のSNSコメント・切り口に関係ない機能など）
- opinion: 運営者として言う価値のある意見（1〜2文）。次のどれかに当てはまるときだけ書き、なければ空文字。
  ・多くの人が注目している点とは別の、本当に大きい点 ・だれが得をして、だれが困るか ・時期と中身が具体的な予想
  「〜が広がると面白い」「〜に注目したい」のような、だれでも言える感想なら空文字にする
- title: 記事タイトル（32文字前後）。切り口が分かる話し言葉。「試してみた」「使い方ガイド」「徹底解説」「まとめ」系は禁止。
  最近の記事のタイトルと同じ型にしない。最近の記事のタイトル：{recent_titles}
- slug: URL用の英小文字とハイフン
- excerpt: 検索結果に出る説明文（80〜120文字）
- category: 次の中から1つ: {categories}
- sections: 見出し(h2)の配列。[{{"h2": "", "points": ["この節で書くこと"]}}]。4〜7個。
  流れの目安：問い・あるある → 何が起きたか（短く） → 分解・仕組み・前との違い → 具体例（ラベル付き） → 反対の見方・落とし穴 →
  （opinion があれば）立場をはっきり言う節 → 読者が次にやること → まとめ。
  順番に縛られなくてよい。事実メモに材料がない節は作らない。「いつ・どこで使えるか・料金」は材料があれば1つの節に短くまとめる。
  opinion が空なら意見の節は作らない。見出しに「ここからは自分の意見」は使わない（主張そのものを見出しにする）
- image_featured: アイキャッチ画像の内容（英語1〜2文）。記事のテーマを象徴する場面や物のイラスト
- image_body: 本文の画像の内容（英語1〜2文）。この話題が役に立つ場面のイラスト
  どちらも、文字・ロゴ・実在のアプリ画面・実在の人物は入れない
{{"takeaway": "", "angle": "", "key_facts": [], "skip": [], "opinion": "", "title": "", "slug": "", "excerpt": "", "category": "", "sections": [], "image_featured": "", "image_body": ""}}
"""

KIND_NEWS = "ニュース記事：今出た新しい道具・機能の話。読者にとって何が変わるかを中心にする"
KIND_NOTE = ("note の延長記事：note で人気の記事（事実メモの note_summary）と同じ題材で、その先を書く。"
             "人気 note は冒頭近くでリンク付きで1回紹介し（「〇〇さんのnoteが話題です」）、中身を言い換えて書かない。"
             "読者はその note を読んだか、同じ関心を持っている前提。記事の中心は note に書いていない新しいこと"
             "（新しい事実・ほかの道具との比較・運営者メモ）にする。足すことの案：{add}")

# ---------- 3. 執筆 ----------
WRITE_PROMPT = """あなたはブログライターです。編集会議で決めた構成と事実メモに沿って記事本文を書いてください。

# ブログ
{genre}

# 記事の種類
{kind_note}

# 編集会議で決めたこと（構成）
{outline}

# 事実メモ
{facts}

# 運営者メモ
{memo}

{rules}

# お手本（動きだけを真似する。言い回しと中身は真似しない）
{exemplar}

# 書き方
- 本文は {min_chars}〜{max_chars} 文字。材料が少なければ短くてよい。同じことを言い直す水増しはしない
- HTMLだけを出力する。使ってよいタグは h2, h3, p, ul, ol, li, strong, table, tr, th, td のみ（h1・タイトル・コードフェンスは出さない。div は「ざっくり言うと」と「運営者のひとこと」の囲みだけ）
- 冒頭（最初のh2の前）は「こんにちは、zagです。」で始め、読者のあるあるや驚きから入る。3〜5文以内に切り口を言う。見出しに「導入」「はじめに」は使わない
- そのすぐ後（最初のh2の前）に、次の形で「ざっくり言うと」の囲みを必ず入れる。
  {easy_div}<p><strong>ざっくり言うと</strong></p><ul><li>…</li><li>…</li><li>…</li></ul></div>
  中身は3〜4項目。takeaway と key_facts が分かるように、ひと目で分かる言葉で書く
- key_facts には「なぜそれが大きいのか」まで書いて一番字数を使う。skip に挙がったことは書かない
- opinion があれば、その節で立場をはっきり言い、具体的な場面（だれが・どんなときに・どう変わるか）を添える。opinion が空なら意見の節は作らない
- 最後のほうで、読者が次にやれること（待つ・登録する・〇〇のときに使ってみる・考え方の手順）を書く。ボタンの押し方のような操作手順は書かない
- 「まとめ」では切り口をもう一度一言で言う
- 運営者メモがあるときだけ、<div class="{note_class}"><h2>運営者のひとこと</h2>…</div> を「まとめ」の前に入れ、メモの内容を運営者の言葉として書く（メモにないことは足さない）
- 参考記事の一覧や出典リンクは書かない（あとで自動で付ける）。人気 note を紹介するときだけ <a href="URL">題名</a> でリンクしてよい
"""

# ---------- 4. 校閲（12-12〜 事実の間違いだけ。文体は直さない。何度も書き直すと文が平らになり、壊れるため） ----------
REVIEW_PROMPT = """あなたは校閲者です。記事を事実メモと照らし合わせ、事実の間違いだけを直した完成版のHTMLを出力してください。

# 事実メモ
{facts}

# 運営者メモ
{memo}

# 直すこと（これ以外は1文字も変えない。言い回し・口調・構成・長さは直さない）
1. 事実メモにない製品の数字・料金・日付・提供地域・仕様を断定している文は、その文ごと消す
   （一般的な知識や「例えば〇〇なら」の例、運営者の意見・予想は消さない）
2. 事実メモと食い違う数字・日付・名前は、事実メモに合わせて直す
3. 記事の中で提供地域・時期・料金が食い違っていたら、新しい情報だけを残す
4. 体験したかのような表現（「使ってみた」「試したら」。運営者のひとこと の囲みの外）は、体験でない言い方に直す

# 記事
{article}

# 出力
直したHTMLだけを出力する（説明やコードフェンスは不要）。問題がなければそのまま出力する。
"""

# ---------- 5. 書き直し（類似度） ----------
REWRITE_PROMPT = """次の段落は、参考記事と言い回しが似すぎています。意味と事実は変えずに、語順・言葉選び・文の区切りを変えて書き直してください。
HTMLタグの種類はそのまま保ち、書き直した段落だけを、入力と同じ順番・同じ数で出力してください。

# 段落（JSON配列）
{blocks}

# 出力
次の形式のJSONだけ: {{"blocks": ["書き直した段落", ...]}}
"""

FACTS_SCHEMA = obj_schema({"summary": STR, "facts": arr(obj_schema({"fact": STR, "src": INT})),
                           "tool_type": {"type": "string", "enum": ["app", "web", "feature"]}, "requirements": arr(STR),
                           "compare": arr(STR), "cautions": arr(STR), "history": arr(STR), "concept": arr(STR),
                           "reactions": arr(STR), "availability": arr(STR),
                           "relevant_sources": arr(INT), "reader_fit": BOOL, "fit_reason": STR,
                           "official_link": INT, "download_link": INT,
                           "needs_coding": BOOL, "coding_reason": STR, "note_summary": STR})
OUTLINE_SCHEMA = obj_schema({"takeaway": STR, "angle": STR, "key_facts": arr(STR), "skip": arr(STR),
                             "opinion": STR, "title": STR, "slug": STR, "excerpt": STR, "category": STR,
                             "sections": arr(obj_schema({"h2": STR, "points": arr(STR)})),
                             "image_featured": STR, "image_body": STR})
REWRITE_SCHEMA = obj_schema({"blocks": arr(STR)})


def strip_fence(text: str) -> str:
    text = re.sub(r"^\s*```(?:html)?\s*", "", text.strip())
    return re.sub(r"\s*```\s*$", "", text)


def extract_facts(topic: str, sources: list[dict], cfg: dict, links: list[dict] | None = None) -> dict:
    """links（[{url, text}]）を渡すと、公式サイト・ダウンロードページを番号で選ばせ、
    facts["official_url"] / facts["download_url"] に入れる（候補にないURLは入らない）。"""
    links = links or []
    listed = "\n".join(f"{i}. {c['url']}（{c['text']}）" for i, c in enumerate(links, 1)) or "（なし）"
    raw = call_llm(FACTS_PROMPT.format(topic=topic, sources=_join_sources(sources), links=listed),
                   cfg, 8000, FACTS_SCHEMA, "facts")
    facts = extract_json(raw)
    facts = facts if isinstance(facts, dict) else {"facts": facts}
    for key in ("official", "download"):
        n = facts.pop(f"{key}_link", 0)
        facts[f"{key}_url"] = links[n - 1]["url"] if isinstance(n, int) and 1 <= n <= len(links) else ""
    return facts


# ---------- 公式サイト・ダウンロードページへのリンク ----------
LINK_CLASS = "official-link"


def link_p(label: str, url: str) -> str:
    shown = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
    shown = shown if len(shown) <= 50 else shown[:48] + "…"
    return (f'<p class="{LINK_CLASS}">{label}：<a href="{html.escape(url)}" target="_blank" rel="noopener">'
            f"{html.escape(shown)}</a></p>")


def add_links(body: str, official: str, download: str, tool_type: str = "") -> str:
    """公式サイトとダウンロード（登録）ページのリンクを「ざっくり言うと」の下に入れる。
    URLは事実抽出で候補から番号で選ばれたものだけ（AIに本文へ書かせると、存在しないURLになりうるため）。"""
    ps = [link_p("公式サイト", official)] if official else []
    if download and download != official:
        ps.append(link_p("ダウンロードページ" if tool_type == "app" else "登録ページ", download))
    if not ps:
        return body
    block = "\n".join(ps)
    i = body.find(EASY_CLASS)
    end = body.find("</div>", i) if i != -1 else -1
    if end != -1:
        return body[:end + 6] + "\n" + block + body[end + 6:]
    j = body.find("<h2")
    return body[:j] + block + "\n" + body[j:] if j != -1 else block + body


EXEMPLAR_PATH = Path(__file__).parent / "exemplar.md"


def exemplar() -> str:
    try:
        return EXEMPLAR_PATH.read_text(encoding="utf-8")
    except OSError:
        return "（なし）"


def kind_note(kind: str = "news", add: str = "") -> str:
    return KIND_NOTE.format(add=add or "（なし）") if kind == "note" else KIND_NEWS


def make_outline(genre: str, facts: dict, memo: str, cfg: dict, categories: list[str] | None = None,
                 recent_titles: list[str] | None = None, kind: str = "news", add: str = "") -> dict:
    cats = categories or ["その他"]
    schema = json.loads(json.dumps(OUTLINE_SCHEMA))
    schema["properties"]["category"] = {"type": "string", "enum": cats}  # 決めたカテゴリ以外は選ばせない
    raw = call_llm(OUTLINE_PROMPT.format(genre=genre.strip(), facts=json.dumps(facts, ensure_ascii=False),
                                         memo=memo or "（なし）", rules=RULES, categories="、".join(cats),
                                         kind_note=kind_note(kind, add),
                                         recent_titles="／".join(recent_titles or []) or "（なし）"),
                   cfg, 4000, schema, "outline")
    out = extract_json(raw)
    if out.get("category") not in cats:  # Anthropic など形式を保証しない場合
        out["category"] = cats[-1]
    return out


def write_body(genre: str, outline: dict, facts: dict, memo: str, opt: dict, cfg: dict,
               kind: str = "news", add: str = "") -> str:
    raw = call_llm(WRITE_PROMPT.format(
        genre=genre.strip(), outline=json.dumps(outline, ensure_ascii=False), kind_note=kind_note(kind, add),
        facts=json.dumps(facts, ensure_ascii=False), memo=memo or "（なし）", rules=RULES, exemplar=exemplar(),
        min_chars=opt.get("min_chars", 2500), max_chars=opt.get("max_chars_body", 4000), note_class=NOTE_CLASS,
        easy_div=EASY_DIV),
        cfg, 16000)
    return strip_fence(raw)


def review(article: str, facts: dict, memo: str, cfg: dict) -> str:
    raw = call_llm(REVIEW_PROMPT.format(facts=json.dumps(facts, ensure_ascii=False), memo=memo or "（なし）",
                                        article=article), cfg, 16000)
    out = strip_fence(raw)
    # 校閲で極端に短くなったら（途中で切れた等）元の記事を使う
    return out if len(plain(out)) >= len(plain(article)) * 0.6 else article


# ---------- 4b. 段落だけの直し（12-12〜） ----------
# 全文を書き直させると、文が平らになったり壊れたりする（12-07「その指示は、AIに渡す仕事のルールのようなもの」＝
# 「システム指示」を言い換えの工程が消した跡）。直すのは問題のある段落だけにする。
FIX_BLOCKS_PROMPT = """次の段落だけを直してください。
# 直すこと
{task}
# 守ること
- 入力と同じ順番・同じ数で返す。HTMLタグの種類はそのまま。直す必要のない段落は入力のまま返す
- 段落をまるごと消すときは空文字 "" を返す
- 言葉を言い換えるとき、「その〇〇」「この仕組み」「同機能」のような指す先のない言葉に置き換えない。うまく言い換えられない言葉はそのまま残す
- 事実（数字・料金・日付・機能）は変えない・足さない。説明を足して長くしない

# 段落（JSON配列）
{blocks}

# 出力
次の形式のJSONだけ: {{"blocks": ["直した段落", ...]}}
"""
FIX_SCHEMA = obj_schema({"blocks": arr(STR)})


def fix_blocks(article: str, blocks: list[str], task: str, cfg: dict) -> str:
    """blocks（記事の中の段落HTML）だけを直して差し替える。失敗したら元のまま。"""
    if not blocks:
        return article
    try:
        new = unwrap(extract_json(call_llm(FIX_BLOCKS_PROMPT.format(task=task, blocks=json.dumps(blocks, ensure_ascii=False)),
                                           cfg, 8000, FIX_SCHEMA, "fix")), "blocks")
    except Exception as e:  # noqa: BLE001
        print(f"[writer] 段落の直しに失敗 {e}")
        return article
    if len(new) != len(blocks):
        print(f"[writer] 段落の数が合わないので直さない（{len(blocks)}→{len(new)}）")
        return article
    for old, nb in zip(blocks, new):
        if isinstance(nb, str):
            article = article.replace(old, nb.strip(), 1)
    return article


HEDGE_TASK = ("「公式サイトで確認してください」「明らかにされていません」のような、読者に調べ物を押し付ける表現を、文ごと削る。"
              "「〜と案内されています」「〜と説明されています」は言い切りの形にする。削って中身がなくなった段落は空文字にする")


def trim_hedges(article: str, cfg: dict) -> str:
    """逃げの表現が2回以上なら、2回目以降を含む段落だけ直す（最初の1回は残す）。"""
    hits = [m.group(0) for m in BLOCK_RE.finditer(article) if HEDGE_WORDS.search(plain(m.group(0)))]
    if len(HEDGE_WORDS.findall(plain(article))) <= 1 or len(hits) <= 1:
        return article
    return fix_blocks(article, hits[1:], HEDGE_TASK, cfg)


# ---------- 4c. 分かりやすさチェック ----------
CLARITY_PROMPT = """あなたは、ChatGPT などのAIを普段使っている、プログラミングをしない読者です。
AI・API・モデル・トークン・無料枠・アプリ・SNS・ダウンロード・ログイン・プランのような言葉は分かります（挙げない）。
話の筋を追うのに困る言葉だけを挙げてください。製品名やサービス名は、話の筋が分かれば挙げない。
次の記事を読んで、説明なしでは意味が分からない言葉と、読んでも意味が分からない文を挙げてください。
「その〇〇」「この仕組み」のように、何を指しているか分からない言葉がある文も挙げてください。

# 記事
{text}

# 出力（JSONだけ）
- words: 説明なしでは話の筋が追えない言葉（記事に出てくる表記のまま。最大3個。なければ空配列）
- sentences: 意味が分からない文・何を指すか分からない文（記事からそのまま抜き出す。最大5個）
{{"words": [], "sentences": []}}
"""
CLARITY_SCHEMA = obj_schema({"words": arr(STR), "sentences": arr(STR)})

CLARITY_TASK = ("次の言葉と文が、AIにくわしくない読者には分からない。分かるように直す。"
                "言葉は、ふつうの言葉に言い換えるか、初めて出た段落にだけかっこで短い説明を足す（2回目以降は付けない）。"
                "文は意味が通るように書き直す。何を指すか分からない「その〇〇」は、指しているものの名前に戻す。\n"
                "分からない言葉：{words}\n分からない文：\n{sentences}")


def clarify(article: str, cfg: dict) -> tuple[str, dict]:
    """読者の立場で読ませ、分からない言葉・文を挙げさせて、その段落だけ直す。返り値: (記事, {"words": [...], "sentences": [...]})"""
    found = extract_json(call_llm(CLARITY_PROMPT.format(text=plain_text(article)), cfg, 8000, CLARITY_SCHEMA, "clarity"))
    words, sentences = found.get("words") or [], found.get("sentences") or []
    report = {"words": words, "sentences": sentences}
    if not words and not sentences:
        return article, report
    keys = [re.sub(r"\s+", "", w) for w in words] + [re.sub(r"\s+", "", x)[:20] for x in sentences]
    targets, seen_words = [], set()
    for m in BLOCK_RE.finditer(article):
        text = plain(m.group(0))
        hit = [k for k in keys if k and k in text]
        new_words = [k for k in hit if k in words and k not in seen_words]
        if new_words or any(k not in words for k in hit):   # 言葉は初めて出た段落だけ、文はその段落
            targets.append(m.group(0))
            seen_words.update(new_words)
    task = CLARITY_TASK.format(words="、".join(words) or "（なし）", sentences="\n".join(f"- {x}" for x in sentences) or "（なし）")
    return fix_blocks(article, targets[:8], task, cfg), report


# ---------- 4d. 編集長チェック（12-12〜。ルール違反がなくても、読んで面白くなければ自動公開しない） ----------
EDITOR_PROMPT = """あなたは、AIを仕事で使う非エンジニア向けブログの編集長です。公開前の記事を読んで、読者の立場で採点してください。

# この記事で読者に持ち帰ってほしいこと
{takeaway}

# 記事
{text}

# 採点（0〜10）
- relevant: 読者（ChatGPT などを仕事で使う、プログラミングをしない人）が「自分に関係ある」と思えるか。開発者向けの話なら低い
- insight: ニュースの言い直しではなく、読んで新しく分かること（見方・比較・具体例・次にやること）があるか
- focus: 同じことの繰り返しや水増しがなく、話が切り口に絞られているか
- readable: 文がつながっていて読みやすいか

# 書き出すもの
- broken: 壊れた文（何を指すか分からない「その〇〇」、主語と述語が合わない文、途中で切れた文）。記事からそのまま抜き出す。なければ空配列
- repeats: 2回以上言い直している主張（短く）。なければ空配列
- comment: 編集長として一番直したい点（1文）
{{"relevant": 0, "insight": 0, "focus": 0, "readable": 0, "broken": [], "repeats": [], "comment": ""}}
"""
EDITOR_SCHEMA = obj_schema({"relevant": INT, "insight": INT, "focus": INT, "readable": INT,
                            "broken": arr(STR), "repeats": arr(STR), "comment": STR})


def editor_check(article: str, takeaway: str, cfg: dict, min_score: int = 6) -> dict:
    """返り値: 採点 ＋ ok（すべて min_score 以上で、壊れた文がない）＋ problems（LINE に出す理由）。
    失敗したら ok=True（チェックの失敗で記事を止めない）。"""
    try:
        r = extract_json(call_llm(EDITOR_PROMPT.format(takeaway=takeaway or "（なし）", text=plain_text(article)),
                                  cfg, 6000, EDITOR_SCHEMA, "editor"))
    except Exception as e:  # noqa: BLE001
        print(f"[writer] 編集長チェックに失敗 {e}")
        return {"ok": True, "problems": [], "error": str(e)[:200]}
    names = {"relevant": "読者に関係ある", "insight": "新しく分かること", "focus": "話の絞り込み", "readable": "読みやすさ"}
    problems = [f"{names[k]} {r.get(k, 0)}点" for k in names if int(r.get(k, 0) or 0) < min_score]
    broken = [b for b in r.get("broken") or [] if b]
    if broken:
        problems.append("壊れた文: " + " / ".join(b[:40] for b in broken[:3]))
    return {**r, "ok": not problems, "problems": problems}


def plain_text(article: str) -> str:
    """読者が読む形（タグを外し、段落ごとに改行）。"""
    return re.sub(r"\n{2,}", "\n", re.sub(r"<[^>]+>", "\n", article)).strip()


# ---------- 類似度チェック ----------
BLOCK_RE = re.compile(r"<(p|li|h2|h3|td|th)\b[^>]*>.*?</\1>", re.S)


def plain(s: str) -> str:
    return re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", s))


def _norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", plain(s).lower())


def _grams(s: str, k: int) -> set[str]:
    return {s[i:i + k] for i in range(len(s) - k + 1)}


def similarity(article: str, sources: list[dict], k: int = 12) -> dict:
    """文字 k-gram の一致で、参考記事とどれだけ似ているかを測る。
    ratio: 記事の k-gram のうち参考記事にもある割合 / longest: 連続して一致した最長の文字数（概算）
    flagged: longest_run 以上に一致が続く段落のHTML"""
    src = set()
    for s in sources:
        src |= _grams(_norm(s["text"]), k)
    a = _norm(article)
    hits = [a[i:i + k] in src for i in range(max(len(a) - k + 1, 0))]
    ratio = sum(hits) / len(hits) if hits else 0.0
    longest = run = 0
    for h in hits:
        run = run + 1 if h else 0
        longest = max(longest, run)
    return {"ratio": round(ratio, 3), "longest": longest + k - 1 if longest else 0, "_src": src, "_k": k}


def flagged_blocks(article: str, sim: dict, max_run: int) -> list[str]:
    src, k = sim["_src"], sim["_k"]
    out = []
    for m in BLOCK_RE.finditer(article):
        b = _norm(m.group(0))
        run = longest = 0
        for i in range(len(b) - k + 1):
            run = run + 1 if b[i:i + k] in src else 0
            longest = max(longest, run)
        if longest and longest + k - 1 >= max_run:
            out.append(m.group(0))
    return out


def fix_similarity(article: str, sources: list[dict], opt: dict, cfg: dict) -> tuple[str, dict]:
    max_run, max_ratio = opt.get("max_run", 40), opt.get("max_ratio", 0.08)
    sim = similarity(article, sources)
    for _ in range(opt.get("rewrite_rounds", 2)):
        blocks = flagged_blocks(article, sim, max_run)
        if not blocks and sim["ratio"] <= max_ratio:
            break
        if not blocks:
            break  # 全体の割合だけ高い（固有名詞が多いなど）。段落単位では直せないので警告で返す
        try:
            new = unwrap(extract_json(call_llm(REWRITE_PROMPT.format(blocks=json.dumps(blocks, ensure_ascii=False)),
                                               cfg, 8000, REWRITE_SCHEMA, "rewrite")), "blocks")
        except Exception as e:  # noqa: BLE001
            print(f"[writer] 書き直し失敗 {e}")
            break
        for old, nb in zip(blocks, new):
            if isinstance(nb, str) and nb.strip():
                article = article.replace(old, nb.strip(), 1)
        sim = similarity(article, sources)
    result = {"ratio": sim["ratio"], "longest": sim["longest"],
              "ok": sim["longest"] < max_run and sim["ratio"] <= max_ratio}
    return article, result


# ---------- 機械的な後始末 ----------
LEAK_PAREN = re.compile(r"[（(][^（）()]*(?:事実メモ|参考記事|運営者メモ)[^（）()]*[）)]")
GLOSS = re.compile(r"([^\s<>（）。、「」]{1,20})（([^（）<>]{2,40})）")


def tidy(article: str) -> str:
    """「よくある疑問（事実メモで答えられる範囲）」のような指示の言葉のかっこ書きを消し、
    「クリップ（短い動画）」のような言葉の説明は、最初の1回だけ残す（11-03 Riverside の記事で同じ説明が何度も出た）。"""
    article = LEAK_PAREN.sub("", article)
    seen: set[str] = set()

    def once(m: re.Match) -> str:   # 説明の文が同じなら同じ言葉の説明とみなす（前の語の切れ目は揺れるため）
        if m.group(2) in seen:
            return m.group(1)
        seen.add(m.group(2))
        return m.group(0)
    head, sep, body = article.partition(f"</div>") if EASY_CLASS in article else ("", "", article)
    return head + sep + GLOSS.sub(once, body)   # 「ざっくり言うと」の囲みの中は数えない（本文でも1回説明する）


# ---------- 機械チェック ----------
def check_rules(article: str, memo: str, min_chars: int = 2500, tool_type: str = "") -> list[str]:
    warnings = []
    if re.search(r"<h3[^>]*>[^<]*ステップ", article):
        warnings.append("使い方の手順（ステップ）が書かれている（試していないので書かない方針）")
    if re.search(r"[A-ZＡ-Ｚ]さんの場合|想定シナリオ", article):
        warnings.append("架空の人物の例が書かれている")
    outside = re.sub(rf'(?s)<div class="{NOTE_CLASS}">.*?</div>', "", article)
    words = sorted(set(EXPERIENCE_WORDS.findall(outside)))
    if words:
        warnings.append("体験したかのような表現: " + "、".join(words))
    if EASY_CLASS not in article:
        warnings.append("「ざっくり言うと」の囲みがない")
    hedges = len(HEDGE_WORDS.findall(plain(article)))
    if hedges > 1:
        warnings.append(f"「公式で確認」「明らかにされていない」系の表現が{hedges}回（1回までにしたい）")
    leaked = sorted(set(re.findall(r"事実メモ|参考記事|運営者メモ", outside)))
    if leaked:
        warnings.append("指示の言葉が本文に出ている: " + "、".join(leaked))
    if not memo and NOTE_CLASS in article:
        warnings.append("運営者メモがないのに『運営者のひとこと』がある")
    n = len(plain(article))
    if n < min_chars * 0.8:
        warnings.append(f"本文が短い（{n}字）")
    return warnings


def sources_html(sources: list[dict]) -> str:
    items = "".join(f'<li><a href="{html.escape(s["url"])}" target="_blank" rel="noopener">'
                    f'{html.escape(s["title"] or s["url"])}</a></li>' for s in sources)
    return f"<h2>参考にした情報</h2><ul>{items}</ul>"


def assemble(body: str, sources: list[dict]) -> str:
    return f"{PR_NOTE}\n{body}\n{sources_html(sources)}"
