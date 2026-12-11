"""note の人気記事（スキ順）を集める。記事の「題材の手がかり」に使う（2026-12-12 KJ「売れてるnoteを参考にそのnoteの延長で記事を書くか」）。

使い方：
- popular(opt) … 直近 days 日以内・スキ min_likes 以上の AI 記事を、スキの多い順に返す（無料。APIキー不要）
- body(key)    … 記事の本文（無料部分だけ）をテキストで返す

note の中身を言い換えて記事にはしない（著作権と重複コンテンツの両方で危険）。
人気の題材は「読者が読みたい話題」の証拠として使い、記事では note をリンク付きで紹介して、その先を書く。
"""
from __future__ import annotations

import time
from datetime import date, timedelta

import requests

from research import html_to_text

SEARCH = "https://note.com/api/v3/searches"
DETAIL = "https://note.com/api/v3/notes/{key}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; trend-scout)"}   # 既定の UA だと空の応答が返ることがある（12-12 確認）

# うちの読者（AIを仕事に使う非エンジニア）とずれる題材。有料で売れている note はこの手が多い（12-12 調査）
DEFAULT_EXCLUDE = ["副業", "収益化", "月10万", "月5万", "稼ぐ", "PV", "フォロワー", "note運用", "コンテンツ販売",
                   "コンテスト", "審査結果", "メンバーシップ", "マガジン購読", "部突破", "部達成"]


def _get(url: str, params: dict | None = None) -> dict:
    r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def note_url(n: dict) -> str:
    user = (n.get("user") or {}).get("urlname", "")
    return f"https://note.com/{user}/n/{n['key']}" if user else f"https://note.com/n/{n['key']}"


def popular(opt: dict, today: date | None = None) -> list[dict]:
    """[{title, url, key, likes, price, date, user}]。スキの多い順。
    スキ順の検索は数年前の記事が上に来るので、日付で絞る（12-12 調査で上位10件中9件が2023〜2025年だった）。"""
    today = today or date.today()
    cutoff = today - timedelta(days=opt.get("days", 90))
    exclude = opt.get("exclude_words", DEFAULT_EXCLUDE)
    found: dict[str, dict] = {}
    for q in opt.get("queries", ["ChatGPT", "Claude", "Gemini", "生成AI 仕事", "AI 活用"]):
        for start in range(0, opt.get("per_query", 120), 40):
            try:
                js = _get(SEARCH, {"context": "note", "q": q, "size": 40, "start": start, "sort": "like"})
            except Exception as e:  # noqa: BLE001  1つの検索語が落ちても続ける
                print(f"[notes] 検索失敗 {q}: {e}")
                break
            notes = (js.get("data") or {}).get("notes") or []
            notes = notes.get("contents", []) if isinstance(notes, dict) else notes
            for n in notes:
                pub = (n.get("publish_at") or "")[:10]
                title = n.get("name") or ""
                if not pub or date.fromisoformat(pub) < cutoff or any(w in title for w in exclude):
                    continue
                if (n.get("like_count") or 0) < opt.get("min_likes", 100):
                    continue
                found[n["key"]] = {"title": title, "url": note_url(n), "key": n["key"], "likes": n.get("like_count") or 0,
                                   "price": n.get("price") or 0, "date": pub,
                                   "user": (n.get("user") or {}).get("nickname", "")}
            if not notes:
                break
            time.sleep(opt.get("sleep", 1.0))   # note に負担をかけない
    return sorted(found.values(), key=lambda x: -x["likes"])[: opt.get("max_notes", 30)]


def body(key: str, limit: int = 6000) -> str:
    """本文（有料記事は無料部分だけ）。取れなければ空文字。"""
    try:
        data = _get(DETAIL.format(key=key)).get("data") or {}
    except Exception as e:  # noqa: BLE001
        print(f"[notes] 本文を取れなかった {key}: {e}")
        return ""
    return html_to_text(data.get("body") or "")[:limit]
