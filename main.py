"""話題検知 Ver.0
  取得 → 重複除去 → 既出除外 → AI採点 → 上位N件の詳細 → LINE通知 → 記録

使い方:
  python main.py            # 本番（LINEに送信し、履歴を更新）
  python main.py --dry-run  # 送信せず、通知文を画面に表示（履歴も更新しない）
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

import notes
from history import History, dedupe
from notifier import build_message, send_line
from planner import pick_note, vet
from scorer import add_details, judge_sales, keyword_hit, pick_diverse, score_all, topic_key
from sources import FETCHERS, Item, fetch_rss

BASE = Path(__file__).parent
JST = timezone(timedelta(hours=9))


def fetch_all(sources: dict) -> tuple[list, list]:
    items, failed = [], []
    for name, opt in sources.items():
        if not opt.get("enabled", True):
            continue
        try:
            if opt.get("url"):
                got = fetch_rss(opt["url"], opt.get("label", name), opt.get("limit", 20))
            else:
                got = FETCHERS[name](opt.get("limit", 20))
            for idx, it in enumerate(got):  # ソース内の順位 → 話題度 0〜10
                it.extra["buzz"] = round(10 * (1 - idx / max(len(got), 1)), 1)
            items += got
            print(f"[fetch] {name}: {len(got)}件")
        except Exception as e:  # noqa: BLE001
            failed.append(name)
            print(f"[fetch] {name}: 失敗 {e}", file=sys.stderr)
    return items, failed


def run(dry_run: bool = False, config_path: Path = BASE / "config.yaml") -> str:
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    today = datetime.now(JST).date()

    # 1. 取得（1ソース落ちても続行）
    items, failed = fetch_all(cfg["sources"])
    fetched = len(items)

    all_items = list(items)

    # 2. 重複除去・既出除外
    history = History(BASE / "data" / "seen.json", cfg.get("recheck_days", 14))
    items = history.filter_new(dedupe(items), today)
    stats = {"fetched": fetched, "new": len(items), "failed": failed}
    print(f"[filter] 新規 {len(items)}件")

    # 3. 採点（1段目：題名と要約だけ） → 材料の確認（2段目：12-12〜） → 上位の詳細
    top_n, plan = cfg.get("top_n", 3), cfg.get("planner") or {}
    nopt = cfg.get("note_extend") or {}
    n_news = top_n - 1 if nopt.get("enabled") else top_n   # note の延長記事に1枠使う（見つからなければニュースで埋める）
    top, news_pool = [], []
    if items:
        scored = score_all(items, cfg["genre"], cfg["weights"], cfg["llm"])
        news_pool = pick_diverse(scored, top_n + plan.get("extra", 3), cfg.get("min_relevance", 5), history.recent_topics(today))
        if plan.get("vet", True) and news_pool:
            news_pool = vet(news_pool, cfg["genre"], cfg["llm"], {**cfg.get("article", {}), **plan}, top_n)
        top = news_pool[:top_n]

    # 3a. note の延長記事（12-12〜 KJ「売れてるnoteを参考にそのnoteの延長、で記事を書くか」）
    note_cand = None
    if nopt.get("enabled"):
        try:
            pool = notes.popular(nopt, today)
            fresh = {it.url for it in history.filter_new([Item("note", n["title"], n["url"]) for n in pool], today)}
            note_cand = pick_note([n for n in pool if n["url"] in fresh], top, cfg["genre"], cfg["llm"])
        except Exception as e:  # noqa: BLE001  note が落ちてもニュースだけで続ける
            stats["failed"].append("note")
            print(f"[note] 失敗 {e}", file=sys.stderr)
    if note_cand:
        top = top[:n_news]
    if top:
        top = add_details(top, cfg["genre"], cfg["llm"])
    if note_cand:
        top.append(note_cand)

    # 3b. セール検知（別枠）
    sales = []
    sw = cfg.get("sale_watch") or {}
    if sw.get("enabled"):
        sale_items, sale_failed = fetch_all(sw.get("sources", {}))
        stats["failed"] += sale_failed
        top_urls = {r["item"].url for r in top}
        pool = [it for it in history.filter_new(dedupe(all_items + sale_items), today)
                if it.url not in top_urls and keyword_hit(it, sw.get("keywords", []))]
        print(f"[sale] キーワード一致 {len(pool)}件")
        try:
            sales = judge_sales(pool[:80], cfg["genre"], sw.get("focus", ""),
                                sw.get("max_items", 3), cfg["llm"])
        except Exception as e:  # noqa: BLE001  セール判定の失敗で本体を止めない
            stats["failed"].append("sale_judge")
            print(f"[sale] 判定失敗 {e}", file=sys.stderr)

    # 4. 通知
    text = build_message(today, top, stats, sales)
    if dry_run:
        print("\n" + text)
        return text
    send_line(text)
    print("[notify] LINE送信完了")

    # 5. 記録（次工程=記事生成の入力にもなる）
    history.mark([r["item"] for r in top] + [x["item"] for x in sales], today)
    history.mark_topics([topic_key(r.get("topic", "")) for r in top], today)
    history.save()
    out = BASE / "data" / "candidates" / f"{today.isoformat()}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(
        [{**{k: v for k, v in r.items() if k != "item"}, "item": r["item"].to_dict()} for r in top],
        ensure_ascii=False, indent=2), encoding="utf-8")
    return text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-line", action="store_true", help="LINEにテスト送信だけ行う")
    args = ap.parse_args()
    if args.test_line:
        send_line("【話題検知】テスト送信です。これが届けばLINE設定はOKです。")
        print("[notify] テスト送信OK")
        return
    try:
        run(dry_run=args.dry_run)
    except Exception:  # 失敗したこと自体をLINEで知らせる
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        if not args.dry_run:
            try:
                send_line("【話題検知】実行エラー\n" + err[-1500:])
            except Exception as e:  # noqa: BLE001
                print(f"[notify] LINEへのエラー通知も失敗: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
