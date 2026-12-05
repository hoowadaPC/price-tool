#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
スマホ買取価格の自動取得スクリプト（GitHub Actions / ローカル兼用）

やること:
  scripts/targets.json の対象機種について、買取サイトの価格表ページを
  サーバー側から取得し、取れた金額だけを prices.json に反映する。

設計方針（重要）:
  - 取れた分だけ更新する。取得に失敗した機種・サイトは、前回の金額と
    日付をそのまま残す（推測で金額を作ることは絶対にしない）。
  - 1回の実行で各ページに1回だけアクセスし、間隔を空ける（負荷配慮）。
  - サイトの構造変更・ bot 対策（403等）で取れなくなることがある。
    その場合はログに WARN を出して終了コード 0 で終わる
    （Actions が毎日赤くなるだけ、では運用が続かないため）。

使い方:
  python3 scripts/fetch_prices.py            # 取得して prices.json を更新
  python3 scripts/fetch_prices.py --dry-run  # 取得だけして、書き込まず差分表示
  python3 scripts/fetch_prices.py --only iosys   # 取得元を限定

依存: Python 3.9+ の標準ライブラリのみ（pip install 不要）。
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRICES_PATH = ROOT / "prices.json"
TARGETS_PATH = ROOT / "scripts" / "targets.json"

JST = timezone(timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_INTERVAL_SEC = 3.0  # サイトへの配慮: リクエスト間隔
TIMEOUT_SEC = 25

# 取得元の有効/無効。サイト構造が変わって壊れたらここで止められる。
SOURCES_ENABLED = {
    "iosys": True,     # イオシス買取価格表（サーバー描画の表。第一候補）
    "janpara": False,  # じゃんぱら買取検索は JavaScript 描画のため既定OFF（下記参照）
    "geo": False,      # ゲオ買取一覧は検索式＋ページ数が膨大なため既定OFF（下記参照）
}


def today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


def log(msg: str) -> None:
    print(f"[{datetime.now(JST).strftime('%H:%M:%S')}] {msg}", flush=True)


def fetch_text(url: str) -> str | None:
    """URL を取得してテキストを返す。失敗したら None（例外で落とさない）。"""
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
    except Exception as e:  # noqa: BLE001 - 1サイトの失敗で全体を止めない
        log(f"  WARN 取得失敗 {type(e).__name__}: {url} ({e})")
        return None
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def strip_tags(html_text: str) -> str:
    """HTML をプレーンテキスト化する（表の読み取り用）。"""
    text = re.sub(r"<script[\s\S]*?</script>", " ", html_text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text)


def yen(n: int) -> str:
    return f"¥{n:,}"


# ---------------------------------------------------------------------------
# イオシス買取（https://k-tai-iosys.com/pricelist/...）
# 価格表ページはサーバー描画で、本文テキストに
#   「国内版SIMフリー iPhone17 256GB 未使用品買取価格131,000円 中古買取価格115,000円～92,000円」
# のような行が並ぶ。キャリア別に同価格の行が複数あるため、
# SoftBank版（キャンペーン等で価格が異なる場合がある）と海外版を除外し、
# 最初に見つかった行（docomo版＝国内版と同額）を採用する。
# ※ データセンターIP等では 403 になる場合がある。その日は更新されず、
#    前回の金額・日付が残る（Actions のログに WARN が出る）。
# ---------------------------------------------------------------------------

def fetch_iosys_price(model: str, storage: str, slug: str, family: str) -> dict | None:
    url = f"https://k-tai-iosys.com/pricelist/smartphone/{family}/{slug}/"
    log(f"  イオシス: {url}")
    page = fetch_text(url)
    if page is None:
        return None
    text = strip_tags(page)
    # 例: "iPhone17  256GB 未使用品買取価格131,000円 中古買取価格115,000円～92,000円"
    model_pat = re.escape(model.replace(" ", ""))
    text_nospace = text.replace(" ", "")
    pattern = re.compile(
        model_pat + re.escape(storage)
        + r"(?:版SIMフリー|SIMフリー)?[^0-9]{0,12}?"
        + r"未使用品買取価格([\d,]+)円中古買取価格([\d,]+)円[～~\-]([\d,]+)円"
    )
    # SoftBank版・海外版の行を避けるため、行単位で候補を拾って選別する
    row_pat = re.compile(
        r"([^\s]{0,10}版SIMフリー|国内版SIMフリー|海外版SIMフリー)\s*"
        + model_pat + r"\s*" + re.escape(storage)
        + r"\s*未使用品買取価格([\d,]+)円\s*中古買取価格([\d,]+)円[～~]\s*([\d,]+)円"
    )
    candidates = row_pat.findall(text)
    chosen = None
    for label, unused, hi, lo in candidates:
        if "海外" in label or "SoftBank" in label:
            continue
        chosen = (int(unused.replace(",", "")), int(hi.replace(",", "")), int(lo.replace(",", "")))
        break
    if chosen is None:
        # 行パターンで拾えない場合のフォールバック（空白除去テキストで素朴に検索）
        m = pattern.search(text_nospace)
        if not m:
            log(f"  WARN イオシス: {model} {storage} の価格行が見つかりませんでした（構造変更の可能性）")
            return None
        chosen = tuple(int(g.replace(",", "")) for g in m.groups())
    unused, hi, lo = chosen
    today = today_jst()
    return {
        "site": "イオシス買取",
        "price": f"{yen(hi)}〜{yen(lo)}",
        "note": f"中古（上限〜下限）・自動取得 {today}／未使用 {yen(unused)}",
    }


# ---------------------------------------------------------------------------
# じゃんぱら / ゲオについて（正直な現状）
# - じゃんぱら買取検索（buy.janpara.co.jp）は JavaScript で価格を描画する
#   ため、単純な HTTP 取得では金額が取れない。SOURCES_ENABLED で既定OFF。
#   将来 API や静的価格表が見つかったら、ここに取得関数を足して ON にする。
# - ゲオ買取（buymobile.geo-online.co.jp）は全15,000件超の一覧＋検索式で、
#   全件巡回は先方への負荷が大きいため既定OFF。必要な機種だけ手動で
#   prices.json に追記する運用を README に記載している。
# どちらも「取れないものを取れたことにはしない」ため、無効のままでは
# 既存スナップショットが保持される。
# ---------------------------------------------------------------------------

def upsert_buy(entry: dict, new_item: dict) -> bool:
    """entry['buy'] 内の同サイト行を置き換える。変化があれば True。"""
    buy = entry.setdefault("buy", [])
    for i, b in enumerate(buy):
        if b.get("site") == new_item["site"]:
            if b.get("price") == new_item["price"] and b.get("note") == new_item["note"]:
                return False
            buy[i] = new_item
            return True
    buy.insert(0, new_item)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="買取価格を自動取得して prices.json を更新する")
    ap.add_argument("--dry-run", action="store_true", help="書き込まず、差分だけ表示する")
    ap.add_argument("--only", choices=["iosys"], default=None, help="取得元を限定する")
    args = ap.parse_args()

    if not PRICES_PATH.exists():
        log("ERROR prices.json が見つかりません。リポジトリのルートで実行してください。")
        return 1
    if not TARGETS_PATH.exists():
        log("ERROR scripts/targets.json が見つかりません。")
        return 1

    data = json.loads(PRICES_PATH.read_text(encoding="utf-8"))
    targets_doc = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
    targets = targets_doc.get("targets", [])
    prices = data.setdefault("prices", {})

    log(f"対象 {len(targets)} 件 / prices.json 収録 {len(prices)} 件")
    updated_keys: list[str] = []
    skipped: list[str] = []

    use_iosys = SOURCES_ENABLED["iosys"] and (args.only in (None, "iosys"))

    for t in targets:
        key = t["key"]
        model, storage = t["model"], t["storage"]
        log(f"- {key}")
        entry = prices.get(key)
        if entry is None:
            log("  WARN prices.json に受け皿がありません。先に prices.json へ空エントリを追加してください。スキップします。")
            skipped.append(key)
            continue

        changed = False
        if use_iosys and t.get("iosys_slug"):
            item = fetch_iosys_price(model, storage, t["iosys_slug"], t.get("iosys_family") or "iphone")
            if item is not None:
                if upsert_buy(entry, item):
                    changed = True
                    log(f"  OK イオシス買取 -> {item['price']}")
                else:
                    log("  OK イオシス買取 -> 変化なし")
            else:
                skipped.append(key + " (iosys)")
            time.sleep(REQUEST_INTERVAL_SEC)
        else:
            log("  自動取得対象外（既存スナップショットを保持）")

        if changed:
            entry["date"] = f"{today_jst()} 自動取得"
            updated_keys.append(key)

    if updated_keys:
        data["updated_at"] = today_jst()
        log(f"更新: {len(updated_keys)} 件 -> {', '.join(updated_keys)}")
    else:
        log("更新: 0 件（取得できなかった分は前回の金額・日付のまま保持します）")
    if skipped:
        log(f"スキップ/失敗: {len(skipped)} 件 -> {', '.join(skipped)}")

    if args.dry_run:
        log("--dry-run のため prices.json は書き込みませんでした。")
        return 0

    if updated_keys:
        PRICES_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        log(f"prices.json を書き込みました（updated_at = {data['updated_at']}）")
    else:
        log("変更がないため prices.json は書き込みませんでした。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
