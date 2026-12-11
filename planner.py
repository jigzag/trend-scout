"""ネタ選びの2段目（2026-12-12〜 作り直し。docs/REDESIGN.md）。
  vet()       … 採点の上位だけ、関連記事を軽く探してから「書ける材料があるか」「読者に関係あるか」を判定する
                （1段目は題名と要約しか見ていないため、開発者向けの話や材料のない話が混ざっていた。12-07 Gemini の記事）
  pick_note() … note の人気記事から「延長記事」の候補を1つ選ぶ（題材×足せるもの）。合うものが無ければ None
どちらも安いモデル（llm）で動かす。失敗しても全体は止めない（vet は元の順のまま返す）。
"""
from __future__ import annotations

import research
from scorer import INT, STR, arr, call_llm, extract_json, obj_schema, unwrap
from sources import Item

VET_PROMPT = """あなたはブログ編集長です。次のブログの記事候補について、書く前に「本当に記事にできるか」を判定してください。

# ブログ
{genre}

# 候補と、検索で見つかった関連記事（題名と抜粋）
{items}

# 判定（候補ごと）
- material: 記事を書ける材料の量（0〜10）。何ができるか・前との違い・料金や提供時期・反応・具体例が、関連記事から集まりそうか。
  発表が1本だけで中身が薄い、小さな製品で紹介ページしかない、なら3以下
- reader: 読者（ChatGPT などを仕事で使う、プログラミングをしない人）に関係あるか（0〜10）。
  開発者向けのAPI・SDKの機能、研究段階でまだ使えない、法人契約が前提、なら3以下
- reason: 判定の理由（1文）
{{"items": [{{"id": 0, "material": 0, "reader": 0, "reason": ""}}]}}
"""
VET_SCHEMA = obj_schema({"items": arr(obj_schema({"id": INT, "material": INT, "reader": INT, "reason": STR}))})


def _snippets(r: dict, opt: dict) -> str:
    it = r["item"]
    query = r.get("topic") or it.title
    try:
        found = research.search(query, {**opt, "max_results": opt.get("vet_results", 5), "time_range": "month"})
    except Exception as e:  # noqa: BLE001
        print(f"[vet] 検索失敗 {query}: {e}")
        found = []
    lines = [f"  - ({research._domain(x['url'])}) {x['title']}: {x['text'][:200].replace(chr(10), ' ')}" for x in found[:5]]
    return "\n".join(lines) or "  （見つからなかった）"


def vet(cands: list[dict], genre: str, llm: dict, opt: dict, n: int) -> list[dict]:
    """cands（採点の上位、多めに）から、材料と読者の両方が min_vet 以上のものを順に n 件返す。
    検索できない（Tavily キーなし）・判定に失敗したときは、元の順の先頭 n 件を返す。"""
    if not research._tavily_key():
        print("[vet] TAVILY_API_KEY が空なので、材料の確認は省略")
        return cands[:n]
    blocks = []
    for i, r in enumerate(cands):
        it = r["item"]
        blocks.append(f"[{i}] ({it.source}) {it.title}\n概要: {(it.summary or '')[:200]}\n関連記事:\n{_snippets(r, opt)}")
    try:
        got = unwrap(extract_json(call_llm(VET_PROMPT.format(genre=genre.strip(), items="\n\n".join(blocks)),
                                           llm, 4000, VET_SCHEMA, "vet")), "items")
    except Exception as e:  # noqa: BLE001
        print(f"[vet] 判定失敗 {e}")
        return cands[:n]
    judged = {int(d["id"]): d for d in got if isinstance(d, dict) and "id" in d}
    keep, low = opt.get("min_vet", 5), []
    out = []
    for i, r in enumerate(cands):
        d = judged.get(i)
        if d is None:
            continue
        r["vet"] = {k: d.get(k) for k in ("material", "reader", "reason")}
        if int(d.get("material", 0)) >= keep and int(d.get("reader", 0)) >= keep:
            out.append(r)
        else:
            low.append(f"{r['item'].title[:30]}（材料{d.get('material')} 読者{d.get('reader')}）")
    if low:
        print("[vet] 見送り: " + " / ".join(low))
    return out[:n]


NOTE_PROMPT = """あなたはブログ編集長です。note で人気の記事を手がかりに、このブログで「その先」を書く延長記事の題材を1つ選んでください。

# ブログ
{genre}

# note の人気記事（直近。スキの多い順）
{notes}

# 今週のニュース（このブログの候補）
{news}

# 選び方
- 人気 note の題材は「読者が読みたい話」の証拠。その note の中身を言い換えるのではなく、note に書いていない「その先」を書ける題材を選ぶ
- 「その先」は次のどれか。どれも無い題材は選ばない
  1. new_fact: note の後に出た新機能・値段の変更・今週のニュース（上のニュースと関係があれば最優先）
  2. compare: 同じことを別の道具でやるとどうなるか（公式情報で比べられる範囲）
- 個人の体験談・日記（「〜してくれた件」）、副業・収益化・note運用の話、イベントの告知は選ばない
- 合うものが無ければ pick を -1 にする（無理に選ばない）

# 出力（JSONだけ）
- pick: 選んだ note の番号（無ければ -1）
- news: 関係するニュースの番号（無ければ -1）
- add: "new_fact" か "compare"
- add_what: 記事で足すこと（1〜2文。具体的に）
- angle: 記事タイトル案（32文字前後）
- query: 新しい情報を探す検索語（英語か日本語。製品名を入れる）
- why: この題材を選んだ理由（1文）
{{"pick": -1, "news": -1, "add": "new_fact", "add_what": "", "angle": "", "query": "", "why": ""}}
"""
NOTE_SCHEMA = obj_schema({"pick": INT, "news": INT, "add": {"type": "string", "enum": ["new_fact", "compare"]},
                          "add_what": STR, "angle": STR, "query": STR, "why": STR})


def pick_note(notes_list: list[dict], news: list[dict], genre: str, llm: dict) -> dict | None:
    """延長記事の候補（main.py の候補と同じ形）。合うものが無ければ None。"""
    if not notes_list:
        return None
    nl = "\n".join(f"[{i}] スキ{n['likes']}{' 有料' if n['price'] else ''} {n['date']} {n['title']}"
                   for i, n in enumerate(notes_list))
    wl = "\n".join(f"[{i}] {r['item'].title}" for i, r in enumerate(news)) or "（なし）"
    try:
        d = extract_json(call_llm(NOTE_PROMPT.format(genre=genre.strip(), notes=nl, news=wl), llm, 3000, NOTE_SCHEMA, "note"))
    except Exception as e:  # noqa: BLE001
        print(f"[note] 選択失敗 {e}")
        return None
    i = d.get("pick", -1)
    if not isinstance(i, int) or not 0 <= i < len(notes_list) or not (d.get("add_what") or "").strip():
        print(f"[note] 延長記事にできる題材なし: {d.get('why', '')}")
        return None
    note = notes_list[i]
    j = d.get("news", -1)
    rel = news[j]["item"] if isinstance(j, int) and 0 <= j < len(news) else None
    item = Item(source="note", title=note["title"], url=note["url"], signal=note["likes"],
                signal_label=f"スキ{note['likes']}", extra={"kind": "note"})
    add_label = {"new_fact": "新しい事実", "compare": "ほかの道具との比較"}.get(d.get("add"), "")
    return {"kind": "note", "topic": f"note-{note['key']}", "item": item,
            "note": note, "news": {"title": rel.title, "url": rel.url} if rel else None,
            "detail": {"summary": f"note の人気記事（スキ{note['likes']}）の延長", "why": d.get("why", ""),
                       "add": f"{add_label}：{d.get('add_what', '')}", "angle": d.get("angle", ""),
                       "query": d.get("query", "")}}
