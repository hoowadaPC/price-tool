#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
スマホ買取価格の自動取得スクリプト（GitHub Actions / ローカル兼用）

やること:
  scripts/targets.json の対象機種について、買取サイトの価格表ページを
  サーバー側から取得し、取れた金額だけを prices.json に反映する。
  あわせて scripts/usedlab_map.json の対応表にある機種は、ユーズドラボ
  （イオシス・ゲオ・じゃんぱら・にこスマの販売価格を毎日集計する相場サイト）
  の機種ページを1機種1回だけ取得し、全容量分の中古販売相場を反映する。
  ブラウザ側のライブ取得（公開プロキシ経由）は不安定なため、金額表示の
  本命はこのサーバー側収集であり、ライブ取得は補助という位置づけ。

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
  python3 scripts/fetch_prices.py --only usedlab # ユーズドラボのみ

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
USEDLAB_MAP_PATH = ROOT / "scripts" / "usedlab_map.json"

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
    "usedlab": True,   # ユーズドラボ相場（販売価格集計。対応表の機種のみ）
    "janpara": False,  # じゃんぱら買取検索は JavaScript 描画のため既定OFF（下記参照）
    "geo": False,      # ゲオ買取一覧は検索式＋ページ数が膨大なため既定OFF（下記参照）
}
USEDLAB_INTERVAL_SEC = 1.2  # ユーズドラボ取得時のリクエスト間隔


def today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


def now_jst() -> str:
    """最終更新日時として記録する現在時刻（日本時間・分まで）。"""
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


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


# ---------------------------------------------------------------------------
# ユーズドラボ（https://used-lab.jp/）— 中古販売相場の自動取得
# イオシス・ゲオ・じゃんぱら・にこスマの販売価格を毎日集計した相場ページが
# 機種ごとにあり、本文テキストに
#   「12月5日の相場（税込） ¥59,180 最安値¥44,980〜最高値¥66,980
#     Galaxy S23 256GB／128件から算出」
# のような見出し（代表容量の中央値）と、容量ごとの「月別平均価格」がある。
# ページが実在する機種だけを scripts/usedlab_map.json に対応表として持ち、
# 1ページを1回だけ取得して全容量分を prices.json の market に反映する。
# ページが無い機種・容量が無い容量については金額を作らない。
# ---------------------------------------------------------------------------

USEDLAB_SOURCE_LABEL = "ユーズドラボ（イオシス・ゲオ・じゃんぱら・にこスマ販売価格集計）"


def _norm_label(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[\s　]+", "", s)
    for ch in "（）()・･":
        s = s.replace(ch, "")
    return s


def _model_variants(model: str) -> list:
    base = re.sub(r"（[^）]*）\s*$", "", model).strip()
    variants = [base]
    if base.startswith("Google "):
        variants.append(base[len("Google "):])
    v = re.sub(r"[()（）]", "", base)
    if v not in variants:
        variants.append(v)
    # キャリア型番つきの機種名（例: AQUOS sense6s SHG07）は、型番を落とした
    # 表記でも照合する（相場ページの見出しには型番が付かないため）
    toks = base.split(" ")
    if len(toks) > 1 and re.match(r"^([A-Z]{1,4}-?[A-Z0-9]{1,3}\d[A-Z0-9]*|\d{3}[A-Z]{2})$", toks[-1]):
        v2 = " ".join(toks[:-1])
        if v2 not in variants:
            variants.append(v2)
    return variants


def _label_matches(label: str, model: str) -> bool:
    ln = _norm_label(label)
    for v in _model_variants(model):
        vn = _norm_label(v)
        if not vn:
            continue
        i = ln.find(vn)
        if i < 0:
            continue
        nxt = ln[i + len(vn): i + len(vn) + 1]
        if nxt and re.match(r"[a-z+]", nxt):
            continue  # 後ろに英字が続く = 別モデル（Pro Max / Ultra 等）
        return True
    return False


def parse_usedlab_page(html_text: str, model: str) -> dict | None:
    """ユーズドラボの機種ページHTMLから相場データを抽出する。取れなければ None。"""
    text = re.sub(r"\s+", " ", strip_tags(html_text))
    head = re.search(
        r"(\d{1,2})月(\d{1,2})日\s*の?相場（税込）\s*¥\s*([\d,]+)\s*"
        r"最安値\s*¥\s*([\d,]+)\s*[〜~]\s*最高値\s*¥\s*([\d,]+)\s*"
        r"(.+?)\s*[／/]\s*([\d,]+)\s*件から算出",
        text,
    )
    if not head:
        return None
    label = head.group(6).strip()
    if not _label_matches(label, model):
        log(f"  WARN ユーズドラボ: 見出しの機種名が一致しません（{label}）")
        return None
    sm = re.search(r"(\d+(?:GB|TB))", label, flags=re.I)
    head_storage = sm.group(1).upper() if sm else ""
    year = datetime.now(JST).year
    di = text.find("日別価格データ")
    if di > -1:
        ym = re.search(r"(\d{4})/\d{1,2}/\d{1,2}", text[di:di + 400])
        if ym:
            year = int(ym.group(1))
    monthly: dict = {}
    sections = []
    # 実ページでは「128GBの 月別平均価格」のように間に空白が入ることがある
    for smatch in re.finditer(r"(?:(\d+(?:GB|TB))の\s*)?月別平均価格", text, flags=re.I):
        sections.append(((smatch.group(1) or head_storage).upper(), smatch.start()))
    for i, (stg, start) in enumerate(sections):
        if not stg or stg in monthly:
            continue  # 最初に見つかった（容量明記ありの）セクションを優先
        end = sections[i + 1][1] if i + 1 < len(sections) else len(text)
        seg = text[start:min(end, start + 200)]  # 見出し直後の行だけを見る
        rm = re.search(
            r"(\d{4})年(\d{1,2})月\s*¥\s*([\d,]+)\s*¥\s*([\d,]+)\s*[〜~]\s*¥\s*([\d,]+)",
            seg,
        )
        if rm:
            monthly[stg] = {
                "ym": f"{rm.group(1)}年{int(rm.group(2))}月",
                "avg": int(rm.group(3).replace(",", "")),
                "low": int(rm.group(4).replace(",", "")),
                "high": int(rm.group(5).replace(",", "")),
            }

    def num(s: str) -> int:
        return int(s.replace(",", ""))

    return {
        "median": num(head.group(3)),
        "low": num(head.group(4)),
        "high": num(head.group(5)),
        "count": num(head.group(7)),
        "date_label": f"{year}年{int(head.group(1))}月{int(head.group(2))}日",
        "head_storage": head_storage,
        "monthly": monthly,
    }


def usedlab_market_item(parsed: dict, storage: str) -> dict | None:
    """容量に対応する market エントリを作る。データが無い容量は None。"""
    st = storage.upper()
    if parsed["head_storage"] and st == parsed["head_storage"]:
        return {
            "label": "中古販売相場（中央値）",
            "price": yen(parsed["median"]),
            "note": f"{parsed['date_label']}時点・{parsed['count']}件集計",
            "source": USEDLAB_SOURCE_LABEL,
        }
    mo = parsed["monthly"].get(st)
    if mo:
        return {
            "label": "中古販売相場（月別平均）",
            "price": yen(mo["avg"]),
            "note": f"{mo['ym']}の平均・範囲 {yen(mo['low'])}〜{yen(mo['high'])}",
            "source": USEDLAB_SOURCE_LABEL,
        }
    return None


def run_usedlab(prices: dict, updated_keys: list, skipped: list) -> None:
    """usedlab_map.json の全機種について相場を取得し prices に反映する。"""
    if not USEDLAB_MAP_PATH.exists():
        log("ユーズドラボ: scripts/usedlab_map.json が無いためスキップします。")
        return
    doc = json.loads(USEDLAB_MAP_PATH.read_text(encoding="utf-8"))
    targets = doc.get("targets", [])
    by_slug: dict = {}
    for t in targets:
        by_slug.setdefault(t["slug"], []).append(t)
    log(f"ユーズドラボ対象: {len(targets)} 機種 / {len(by_slug)} ページ")
    for slug, group in by_slug.items():
        url = f"https://used-lab.jp/{slug}"
        log(f"- ユーズドラボ: {url}（{len(group)} 機種分）")
        page = fetch_text(url)
        if page is None:
            for t in group:
                skipped.append(t["model"] + " (usedlab)")
            time.sleep(USEDLAB_INTERVAL_SEC)
            continue
        parsed = parse_usedlab_page(page, group[0]["model"])
        if parsed is None:
            log("  WARN ユーズドラボ: 相場データが抽出できませんでした（構造変更の可能性）")
            for t in group:
                skipped.append(t["model"] + " (usedlab)")
            time.sleep(USEDLAB_INTERVAL_SEC)
            continue
        for t in group:
            for storage in t.get("storages", []):
                key = f"{t['model']}|{storage}"
                item = usedlab_market_item(parsed, storage)
                if item is None:
                    # ページにその容量の集計自体が無い（代表容量のみ集計の機種）。
                    # 金額は作らない。画面側では「その容量のデータなし」と明示される。
                    log(f"  ― {key} はページに容量別データなし（代表容量のみ集計のためスキップ）")
                    continue
                entry = prices.get(key)
                if entry is None:
                    entry = {"date": f"{now_jst()} 自動取得"}
                    prices[key] = entry
                if entry.get("market") != item:
                    entry["market"] = item
                    entry["date"] = f"{now_jst()} 自動取得"
                    if key not in updated_keys:
                        updated_keys.append(key)
                    log(f"  OK {key} -> {item['price']}（{item['label']}）")
        time.sleep(USEDLAB_INTERVAL_SEC)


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
    ap.add_argument("--only", choices=["iosys", "usedlab"], default=None, help="取得元を限定する")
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
    use_usedlab = SOURCES_ENABLED["usedlab"] and (args.only in (None, "usedlab"))
    if use_usedlab:
        run_usedlab(prices, updated_keys, skipped)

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
            entry["date"] = f"{now_jst()} 自動取得"
            updated_keys.append(key)

    if updated_keys:
        data["updated_at"] = now_jst()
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
