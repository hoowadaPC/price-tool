#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
メモリ・SSD相場（parts.json）の自動取得スクリプト（GitHub Actions / ローカル兼用）

やること:
  parts.json の各項目について、買取サイトの公開価格表を取得し、
  取れた金額だけを parts.json に反映する。スマホ価格の fetch_prices.py と
  同じ GitHub Actions（毎日 12:17 / 17:45 JST）から実行される。

取得元（2026-12-08 に実ページで確認）:
  - メモリ買取: パソコン工房 買取の検索結果ページ
    https://www.pc-koubou.jp/kaitori/re/search.html?SearchWord=<規格>
    メモリはメーカーではなく「規格・速度・容量・形状（デスクトップ／ノート）」
    ごとの買取上限価格がサーバー描画で公開されているため、規格表の項目と
    そのまま対応付けられる。本文テキストの行形式は
      「メモリ デスクトップPC用 DDR4 3200 16GB SPD 16GB 6,000円 詳しくみる」
      「… 32GB 9,900円(中古の日適用) 9,000円 …」（増額価格が先・通常価格が後）
    のようになっており、通常価格（後ろ）を採用する。
  - SSD買取: パソコン工房の公開リストに単体SSDの掲載が無いことを実測で
    確認したため、自動収録はしていない（parts.json の SSD 項目は buy=null の
    まま。画面では じゃんぱら買取 等へのリンクで確認する）。
  - 販売相場: 中古ショップの掲載は型番・状態・SSD健康度で大きくバラつき、
    スマホのユーズドラボのような集計元がパーツには無いため、金額は作らず
    画面のリンク（オフモール／ドスパラ中古／価格.com）で確認する運用。

設計方針（スマホ側と同じ）:
  - 取れた分だけ更新する。失敗した項目は前回の金額・日付をそのまま残す
    （推測で金額を作ることは絶対にしない）。
  - parts.json の matrices（店の価格表＝Excelが正本のマトリクス表）と
    notes は絶対に書き換えない。このスクリプトが触るのは items の
    buy と、自動取得データの最終更新日 updated_at だけ。
  - 403 等で取れない日は WARN を出して終了コード 0 で終わる。
  - 同じ検索ページは1回の実行で1回だけ取得し、間隔を空ける。

使い方:
  python3 scripts/fetch_parts.py            # 取得して parts.json を更新
  python3 scripts/fetch_parts.py --dry-run  # 取得だけして差分表示

依存: Python 3.9+ の標準ライブラリのみ。
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS_PATH = ROOT / "parts.json"

JST = timezone(timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_INTERVAL_SEC = 3.0
TIMEOUT_SEC = 25

PCK_SEARCH = "https://www.pc-koubou.jp/kaitori/re/search.html?SearchWord="


def today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


def log(msg: str) -> None:
    print(f"[{datetime.now(JST).strftime('%H:%M:%S')}] {msg}", flush=True)


def fetch_text(url: str) -> str | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            raw = res.read()
            charset = res.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as e:
        log(f"  WARN 取得失敗 HTTP {e.code}: {url}")
        return None
    except Exception as e:  # noqa: BLE001
        log(f"  WARN 取得失敗 {type(e).__name__}: {url} ({e})")
        return None
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def strip_tags(html_text: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>", " ", html_text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text)


# パソコン工房のメモリ買取行:
#   メモリ <形状> <DDR世代> <速度> <容量> <プロファイル等> <容量> [増額価格円(中古の日適用) ]<通常価格>円
ROW_RE = re.compile(
    r"メモリ\s+(デスクトップPC用|ノートPC用)\s+(DDR\d)\s+(\d{3,5})\s+(\d+(?:GB|TB))\s+"
    r"(.+?)\s+\d+(?:GB|TB)\s+(?:([\d,]+)円\(中古の日適用\)\s*)?([\d,]+)円"
)


def parse_pck_memory(html_text: str) -> list:
    """検索結果ページからメモリ買取行を全部抜く。"""
    text = strip_tags(html_text)
    rows = []
    for m in ROW_RE.finditer(text):
        form, ddr, speed, cap, profile, campaign, price = m.groups()
        profile = profile.strip()
        is_spd = ("SPD" in profile) and ("XMP" not in profile) and ("EXPO" not in profile)
        rows.append({
            "form": form,
            "ddr": ddr,
            "speed": int(speed),
            "capacity": cap.upper(),
            "profile": profile,
            "is_spd": is_spd,
            "price": int(price.replace(",", "")),
            "campaign_price": int(campaign.replace(",", "")) if campaign else None,
        })
    return rows


def pick_row(rows: list, pck: dict) -> dict | None:
    """parts.json 項目の pck 条件に合う行を選ぶ。合わなければ None（金額を作らない）。"""
    cands = [
        r for r in rows
        if r["form"] == pck.get("form")
        and r["ddr"] == pck.get("ddr")
        and r["capacity"] == str(pck.get("capacity", "")).upper()
    ]
    if pck.get("profile") == "SPD":
        cands = [r for r in cands if r["is_spd"]]
    if pck.get("speed"):
        cands = [r for r in cands if r["speed"] == int(pck["speed"])]
    if not cands:
        return None
    # 速度指定が無い項目は、SPD行が複数あれば一番安い行ではなく代表として
    # 最初に見つかった行を使う（DDR4は速度違いでも同額であることを実測済み。
    # ただし金額がバラつく場合は安全側で最小値を採用する）
    prices = {r["price"] for r in cands}
    if len(prices) > 1:
        return min(cands, key=lambda r: r["price"])
    return cands[0]


def main() -> int:
    ap = argparse.ArgumentParser(description="メモリ・SSD相場を自動取得して parts.json を更新する")
    ap.add_argument("--dry-run", action="store_true", help="書き込まず、差分だけ表示する")
    args = ap.parse_args()

    if not PARTS_PATH.exists():
        log("ERROR parts.json が見つかりません。リポジトリのルートで実行してください。")
        return 1

    data = json.loads(PARTS_PATH.read_text(encoding="utf-8"))
    items = data.get("items", [])
    targets = [it for it in items if it.get("pck")]
    log(f"parts.json 収録 {len(items)} 件 / 自動取得対象（メモリ） {len(targets)} 件")

    # 検索クエリごとにグループ化（同じページは1回だけ取る）
    by_query: dict = {}
    for it in targets:
        by_query.setdefault(it.get("search") or it["name"], []).append(it)

    updated: list = []
    skipped: list = []
    for query, group in by_query.items():
        url = PCK_SEARCH + urllib.parse.quote(query)
        log(f"- パソコン工房: {url}（{len(group)} 件分）")
        page = fetch_text(url)
        if page is None:
            for it in group:
                skipped.append(it["id"])
            time.sleep(REQUEST_INTERVAL_SEC)
            continue
        rows = parse_pck_memory(page)
        if not rows:
            log("  WARN メモリ買取行が抽出できませんでした（構造変更・対象外の可能性）")
            for it in group:
                skipped.append(it["id"])
            time.sleep(REQUEST_INTERVAL_SEC)
            continue
        for it in group:
            row = pick_row(rows, it["pck"])
            if row is None:
                log(f"  ― {it['id']}: 条件に合う行なし（金額は作りません）")
                skipped.append(it["id"])
                continue
            note = "買取上限・自動取得"
            if row["campaign_price"]:
                note += f"（中古の日適用 ¥{row['campaign_price']:,} は含まない通常上限）"
            if not it["pck"].get("speed"):
                note += "・速度違いの代表値"
            new_buy = {
                "site": "パソコン工房 買取",
                "price": f"¥{row['price']:,}",
                "note": note,
                "date": today_jst(),
            }
            if it.get("buy") != new_buy:
                it["buy"] = new_buy
                updated.append(it["id"])
                log(f"  OK {it['id']} -> {new_buy['price']}")
            else:
                log(f"  OK {it['id']} -> 変化なし")
        time.sleep(REQUEST_INTERVAL_SEC)

    if updated:
        data["updated_at"] = today_jst()
        log(f"更新: {len(updated)} 件 -> {', '.join(updated)}")
    else:
        log("更新: 0 件（取得できなかった分は前回の金額・日付のまま保持します）")
    if skipped:
        log(f"スキップ/失敗: {len(skipped)} 件 -> {', '.join(skipped)}")

    if args.dry_run:
        log("--dry-run のため parts.json は書き込みませんでした。")
        return 0
    if updated:
        PARTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"parts.json を書き込みました（updated_at = {data['updated_at']}）")
    else:
        log("変更がないため parts.json は書き込みませんでした。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
