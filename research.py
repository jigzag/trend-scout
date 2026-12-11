"""参考記事の取得（Ver.1）。Tavily で関連記事を探し、本文を取り出す。
Tavily が使えないときは、候補の元記事だけを requests で直接取得して続行する。
"""
from __future__ import annotations

import html
import os
import re
from urllib.parse import urljoin, urlsplit

import requests

from sources import UA

TAVILY_SEARCH = "https://api.tavily.com/search"
TAVILY_EXTRACT = "https://api.tavily.com/extract"
MIN_TEXT = 600       # これより短い本文は参考記事として使わない（一覧ページやエラーページ対策）


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _tavily_key() -> str:
    return os.environ.get("TAVILY_API_KEY", "").strip()


def _tavily(url: str, body: dict) -> dict:
    r = requests.post(url, headers={"Authorization": f"Bearer {_tavily_key()}"}, json=body, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f"Tavily API error {r.status_code}: {r.text[:300]}")
    return r.json()


def html_to_text(raw: str) -> str:
    """requests で取ったHTMLから本文らしきテキストを取り出す簡易版（Tavily が使えないときの予備）。"""
    raw = re.sub(r"(?is)<(script|style|nav|header|footer|aside|form|noscript)[^>]*>.*?</\1>", " ", raw)
    m = re.search(r"(?is)<(article|main)[^>]*>(.*?)</\1>", raw)
    if m:
        raw = m.group(2)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    lines = [re.sub(r"[ \t　]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if len(ln) >= 2)


# 公式サイトの候補にしないリンク（SNS・共有ボタン・ブックマーク）
SKIP_DOMAIN = re.compile(r"(^|\.)(twitter\.com|x\.com|facebook\.com|instagram\.com|threads\.net|linkedin\.com|"
                         r"youtube\.com|youtu\.be|b\.hatena\.ne\.jp|line\.me|getpocket\.com|reddit\.com)$")


def page_links(url: str, limit: int = 40) -> list[dict]:
    """元記事の本文に貼られた、別サイトへのリンク [{url, text}]（公式サイト・ダウンロードページの候補）。"""
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or r.encoding
    raw = re.sub(r"(?is)<(script|style|nav|header|footer|aside)[^>]*>.*?</\1>", " ", r.text)
    out, seen = [], set()
    for href, inner in re.findall(r"""(?is)<a\s[^>]*?href=["']([^"']+)["'][^>]*>(.*?)</a>""", raw):
        link = urljoin(url, html.unescape(href).strip()).split("#")[0]
        dom = _domain(link)
        if not link.startswith(("http://", "https://")) or dom == _domain(url) or SKIP_DOMAIN.search(dom) or link in seen:
            continue
        seen.add(link)
        out.append({"url": link, "text": re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()[:60]})
        if len(out) >= limit:
            break
    return out


def link_candidates(main_url: str, sources: list[dict]) -> list[dict]:
    """公式サイト・ダウンロードページの候補。参考記事そのもの＋元記事の中のリンク。
    AI には番号で選ばせるので、ここにないURLが記事に出ることはない。"""
    cands = [{"url": s["url"], "text": s.get("title", "")} for s in sources]
    for s in sources:   # 参考記事が公式のブログ・料金ページのことがあるので、そのサイトのトップも候補に入れる
        p = urlsplit(s["url"])   # 11-05 OpusClip：opus.pro/blog を参考にしたのに公式サイトのリンクが付かなかった
        cands.append({"url": f"{p.scheme}://{p.netloc}/",
                      "text": "料金ページのサイトのトップ" if s.get("pricing") else f"参考記事「{s.get('title', '')}」のサイトのトップ"})
    try:
        cands += page_links(main_url)
    except Exception as e:  # noqa: BLE001  リンクが取れなくても記事は書ける
        print(f"[research] 元記事のリンクを取れなかった: {e}")
    seen, out = set(), []
    for c in cands:
        if c["url"] not in seen:
            seen.add(c["url"])
            out.append(c)
    return out


def fetch_direct(url: str) -> str:
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or r.encoding
    return html_to_text(r.text)


def extract(urls: list[str]) -> dict[str, str]:
    """URL → 本文。Tavily Extract → 失敗分は requests で直接取得。"""
    out: dict[str, str] = {}
    if _tavily_key() and urls:
        try:
            js = _tavily(TAVILY_EXTRACT, {"urls": urls, "format": "text"})
            for r in js.get("results", []):
                out[r["url"]] = r.get("raw_content") or ""
        except Exception as e:  # noqa: BLE001
            print(f"[research] Tavily extract 失敗 {e}")
    for u in urls:
        if len(out.get(u, "")) < MIN_TEXT:
            try:
                out[u] = fetch_direct(u)
            except Exception as e:  # noqa: BLE001
                print(f"[research] 直接取得失敗 {u}: {e}")
    return out


def search(query: str, opt: dict) -> list[dict]:
    """関連記事を探す。[{title, url, text}]。キーがなければ空。"""
    if not _tavily_key():
        print("[research] TAVILY_API_KEY が空のため、関連記事の検索は省略（元記事だけで書く）")
        return []
    body = {"query": query, "search_depth": "basic", "max_results": opt.get("max_results", 8),
            "include_raw_content": "text"}
    if opt.get("time_range", "month"):
        body["time_range"] = opt.get("time_range", "month")
    if opt.get("country"):
        body["country"] = opt["country"]
    js = _tavily(TAVILY_SEARCH, body)
    return [{"title": r.get("title", ""), "url": r["url"], "text": r.get("raw_content") or r.get("content") or ""}
            for r in js.get("results", [])]


def usable(r: dict, opt: dict) -> bool:
    """関連記事として使えるか。一覧ページ・まとめページ・SNSは使わない（config の article.exclude_*）。"""
    dom = _domain(r["url"])
    if any(dom == d or dom.endswith("." + d) for d in opt.get("exclude_domains", [])):
        return False
    return not any(w in (r.get("title") or "") for w in opt.get("exclude_title_words", []))


PRICE = re.compile(r"[$＄€£]\s?\d|¥\s?\d|\d[\d,]*\s?円|/\s?mo\b|per month|月額|年額")


def find_pricing(query: str, opt: dict, used: set[str]) -> dict | None:
    """料金が書かれたページ（公式の料金ページが多い）を1件探す。ニュースに料金がないことが多いため
    （11-03 Riverside の記事で料金が書けなかった）。見つからなければ None。"""
    try:
        # 料金ページは何か月も更新されないことが多いので、期間で絞らない（11-03 「1か月以内」に絞って見つからなかった）
        found = search(f"{query} pricing plans", {**opt, "time_range": None})
    except Exception as e:  # noqa: BLE001
        print(f"[research] 料金ページの検索失敗 {e}")
        return None
    for r in found:
        if _domain(r["url"]) not in used and usable(r, opt) and len(PRICE.findall(r["text"])) >= 2:
            return r
    return None


def source_kind(url: str, opt: dict, official: bool = False) -> str:
    """参考記事の種類（12-12〜 数字は公式・報道から取らせ、まとめサイトは使わないため）。"""
    dom = _domain(url)
    match = lambda ds: any(dom == d or dom.endswith("." + d) for d in ds)  # noqa: E731
    if official or match(opt.get("official_domains", [])):
        return "公式"
    if match(opt.get("news_domains", [])):
        return "報道"
    if dom == "note.com":
        return "ブログ・その他（note）"
    return "ブログ・その他"


def _label(sources: list[dict], opt: dict, official_first: bool = False) -> list[dict]:
    for i, s in enumerate(sources):
        if not s.get("kind"):
            s["kind"] = "公式" if s.get("pricing") else source_kind(s["url"], opt, official_first and i == 0)
        s["text"] = s["text"][:opt.get("max_chars", 6000)]
    return sources


def gather(candidate: dict, opt: dict) -> list[dict]:
    """候補の元記事 + 別ドメインの関連記事で、最大 max_sources 件の参考記事を返す。
    返り値: [{title, url, text}]（text は max_chars で切る）"""
    item = candidate["item"]
    max_sources = opt.get("max_sources", 3)
    sources = []
    main_text = extract([item["url"]]).get(item["url"], "")
    if len(main_text) >= MIN_TEXT:
        sources.append({"title": item["title"], "url": item["url"], "text": main_text})
    else:
        print(f"[research] 元記事の本文が取れなかった: {item['url']}")

    query = candidate.get("topic") or item["title"]
    if candidate.get("topic") and candidate["topic"] not in item["title"]:
        query = f"{candidate['topic']} {item['title']}"
    try:
        found = search(query, opt)
    except Exception as e:  # noqa: BLE001  検索の失敗では止めない
        print(f"[research] 検索失敗 {e}")
        found = []
    used = {_domain(s["url"]) for s in sources}
    for r in found:
        if len(sources) >= max_sources:
            break
        if _domain(r["url"]) in used or len(r["text"]) < MIN_TEXT or not usable(r, opt):
            continue
        sources.append(r)
        used.add(_domain(r["url"]))
    if opt.get("pricing_search", True):   # 11-03 ニュースの「$〇億の資金調達」などで料金ありと誤判定したので、毎回探す
        r = find_pricing(candidate.get("topic") or item["title"], opt, used)
        if r:
            print(f"[research] 料金のページを追加: {r['url']}")
            sources.append({**r, "pricing": True})
    # 公式の発表（Google・OpenAI などの RSS）から来た候補は、元記事が「公式」
    return _label(sources, opt, official_first=item.get("source") in opt.get("official_sources", []))


def gather_note(candidate: dict, opt: dict) -> list[dict]:
    """note の延長記事の参考：人気 note（無料部分）＋ 関係するニュース ＋ 同じ題材の新しい情報。
    note は「読者が知っている話」として渡し、中身は写させない（類似度チェックにも入れる）。"""
    import notes   # 循環 import を避ける
    note, news = candidate["note"], candidate.get("news") or {}
    sources = []
    text = notes.body(note["key"])
    if len(text) >= 300:   # 有料 note は無料部分が短いことがある
        sources.append({"title": note["title"], "url": note["url"], "text": text, "kind": "人気note"})
    else:
        sources.append({"title": note["title"], "url": note["url"], "kind": "人気note",
                        "text": f"（無料部分が短いため題名だけ）{note['title']}"})
    used = {_domain(note["url"])}
    if news.get("url"):
        t = extract([news["url"]]).get(news["url"], "")
        if len(t) >= MIN_TEXT:
            sources.append({"title": news.get("title", ""), "url": news["url"], "text": t})
            used.add(_domain(news["url"]))
    query = candidate.get("detail", {}).get("query") or note["title"]
    try:
        found = search(query, opt)
    except Exception as e:  # noqa: BLE001
        print(f"[research] 検索失敗 {e}")
        found = []
    for r in found:
        if len(sources) >= opt.get("max_sources", 4):
            break
        if _domain(r["url"]) in used or len(r["text"]) < MIN_TEXT or not usable(r, opt):
            continue
        sources.append(r)
        used.add(_domain(r["url"]))
    return _label(sources, opt)
