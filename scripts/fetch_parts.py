#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
メモリ・SSD相場（parts.json）の自動取得スクリプト（GitHub Actions / ローカル兼用）

金額表の本体は parts.json（このスクリプトが更新する別ファイル）です。index.html には金額データを入れていないので、プログラムをコピペで更新しても金額表は消えません。このスクリプトが触るのは parts.json だけです。

やること:
  parts.json の各項目について、買取サイトの公開価格表を取得し、
  取れた金額だけを parts.json に反映する。スマホ価格の fetch_prices.py と
  同じ GitHub Actions（15分ごと）から実行される。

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
  - マトリクスの販売価格（2026-12-08から自動更新）: AKIBA PC Hotline! の
    相場調査（メモリ／SSD／HDD の月2回記事）の最新記事を取得し、
    規格・容量ごとの代表価格から販売価格を計算して matrices の sale を
    更新する。計算式は下の SALE_RULE（parts.json の sale_auto と同じ）:
      メモリ = 調査の「平均値」を1枚あたりに直した額 × 0.6
      SSD    = 容量ごとのモデル別「平均値」の中央値 × 0.6
               （最安モデルの2倍を超える高額モデルは外れ値として除外）
      HDD    = 容量ごとのモデル別「平均値」の中央値 × 0.4
    いずれも100円単位（1,000円未満は50円単位）に丸める。
    調査に対象が無いセル（DDR3、M.2 SATA、2.5 HDD、メモリ4GB、
    64GBの一部、SSD/HDDの小容量など）は前回の販売価格をそのまま保持する。
    斜線セル（sale=null）は自動で埋めない。
    安全装置: 計算値が前回値の ±50% を超えるセルは自動反映せず保持し、
    ログと parts.json の sale_auto.held に記録する（相場の急変や
    記事側の表記変更で店の価格表が一夜で激変しないようにするため）。
  - マトリクスの買取価格: 販売価格が動いたら、店の掛率（BUY_RATES）で
    全セルを自動で計算し直す（買取 ＝ 販売 × 掛率）。手計算は不要。
  - 参考リスト（items）の販売相場: 中古ショップの掲載は型番・状態・
    SSD健康度で大きくバラつくため、金額は作らず画面のリンク
    （オフモール／ドスパラ中古／価格.com）で確認する運用のまま。

設計方針（スマホ側と同じ）:
  - 取れた分だけ更新する。失敗した項目は前回の金額・日付をそのまま残す
    （推測で金額を作ることは絶対にしない）。
  - このスクリプトが触るのは items の buy、マトリクスの sale（AKIBA調査
    から計算できたセルだけ）と buy（掛率で再計算した全セル）、
    sale_auto（自動更新の記録）、updated_at、matrix_updated_at だけ。
    notes と buy_rates（店の掛率表）は絶対に書き換えない。
  - マトリクスの買取価格の算出方式（手で matrices を直すときの正本）:
    買取 ＝ 販売価格 × 店の掛率。掛率は元のExcel表（2026/04/24）の
    同セルの「買取÷販売」から算出したもので、下の BUY_RATES が正本
    （parts.json の buy_rates と同じ値）。丸めは100円単位
    （1,000円未満は50円単位、四捨五入）。元表で斜線のセルは
    掛率 None ＝買取も斜線のまま。一律4〜5割やパソコン工房の
    買取上限は店の掛率とズレるため、マトリクスの買取には使わない
    （パソコン工房の取得値は items の参考リスト専用）。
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

# ---------------------------------------------------------------------------
# 店の買取掛率（元Excel表 2026/04/24 の「買取÷販売」から算出。parts.json の
# buy_rates と同じ値が正本）。行＝容量区分（matrices の rows と同じ順）、
# 列＝matrices の columns と同じ順。None は元表で斜線＝買取も斜線。
# マトリクスの販売価格を手で変えたら、calc_buy_price() で買取も計算し直すこと。
# ---------------------------------------------------------------------------
STORAGE_BUY_RATES = [
    [0.33, 0.40, 0.30, None, None],   # 64GB
    [0.32, 0.53, 0.36, 0.17, 0.20],   # 120GB〜128GB
    [0.40, 0.33, 0.33, 0.20, 0.25],   # 240GB〜256GB
    [None, None, 0.40, 0.25, 0.30],   # 257GB〜499GB
    [0.41, 0.38, 0.40, 0.30, 0.27],   # 500GB〜512GB
    [None, None, None, 0.33, 0.30],   # 513GB〜959GB
    [0.43, 0.36, 0.38, 0.40, 0.40],   # 960GB〜1TB
    [0.43, 0.33, 0.38, 0.50, 0.43],   # 2TB
    [0.50, 0.33, 0.40, 0.43, 0.47],   # 3TB
    [0.56, 0.43, 0.43, 0.40, 0.46],   # 4TB
]
MEMORY_BUY_RATES = [
    [0.20, 0.13, 0.40, 0.40, None, None],  # 4GB
    [0.20, 0.17, 0.45, 0.44, 0.46, 0.50],  # 8GB
    [0.17, 0.17, 0.50, 0.45, 0.43, 0.50],  # 16GB
    [0.16, 0.16, 0.50, 0.50, 0.44, 0.45],  # 32GB
    [None, None, 0.51, 0.53, 0.56, 0.53],  # 64GB
]
BUY_RATES = {"storage": STORAGE_BUY_RATES, "memory": MEMORY_BUY_RATES}


def calc_buy_price(sale, rate):
    """店の掛率で買取価格を算出する。sale/rate が None なら None（斜線）。

    丸め: 1,000円未満は50円単位、それ以外は100円単位（いずれも四捨五入）。
    """
    if sale is None or rate is None:
        return None
    import math

    raw = sale * rate
    unit = 50 if raw < 1000 else 100
    return int(math.floor(raw / unit + 0.5) * unit)


def recalc_matrix_buy(matrix, rates):
    """matrices の1グループについて、sale と掛率から buy を再計算した rows を返す。"""
    rows = []
    for i, row in enumerate(matrix.get("rows", [])):
        new_row = dict(row)
        new_row["buy"] = [
            calc_buy_price(sale, rates[i][j] if i < len(rates) and j < len(rates[i]) else None)
            for j, sale in enumerate(row.get("sale", []))
        ]
        rows.append(new_row)
    return rows



# ---------------------------------------------------------------------------
# マトリクス販売価格の自動更新（AKIBA PC Hotline! 相場調査）
# ---------------------------------------------------------------------------
AKIBA_INDEX = "https://akiba-pc.watch.impress.co.jp/docs/price/monthly_repo/index.html"
# 販売価格の計算ルール（parts.json の sale_auto にも同じ内容を記録する）
SALE_RULE = {
    "memory_factor": 0.6,   # 調査の平均値（1枚あたり）× 0.6
    "ssd_factor": 0.6,      # 容量ごとのモデル平均値の中央値 × 0.6
    "hdd_factor": 0.4,      # 容量ごとのモデル平均値の中央値 × 0.4
    "outlier_ratio": 2.0,   # SSD/HDD: 最安モデルの平均値×この倍率を超えるモデルは除外
    "guard_ratio": 0.5,     # 前回値の ±50% を超える計算値は自動反映しない
}
# 調査記事のカテゴリ名 -> 取得キー
AKIBA_CATEGORIES = {"メモリ価格": "memory", "SSD価格": "ssd", "HDD価格": "hdd"}


def round_price(value):
    """販売価格の丸め（買取と同じ: 1,000円未満は50円単位、それ以外は100円単位）。"""
    import math

    unit = 50 if value < 1000 else 100
    return int(math.floor(value / unit + 0.5) * unit)


def find_latest_akiba_articles(index_html):
    """相場調査の一覧ページから、カテゴリごとの最新記事 (url, title, date) を返す。"""
    pat = re.compile(
        r'<p class="title"><a href="(https://akiba-pc\.watch\.impress\.co\.jp/docs/price/monthly_repo/\d+\.html)">'
        r"([\s\S]*?)</a></p><p class=\"date\">\((\d{4}/\d{2}/\d{2})\)</p>"
    )
    latest = {}
    for url, title, date in pat.findall(index_html):
        title = re.sub(r"<[^>]+>", "", title).strip()
        for label, key in AKIBA_CATEGORIES.items():
            if label in title and (key not in latest or date > latest[key][2]):
                latest[key] = (url, title, date)
    return latest


def parse_akiba_tables(article_html):
    """記事HTMLを (見出し, [(モデル, 最安値, 平均値), ...]) のリストにする。"""
    text = article_html
    sections = []
    parts = re.split(r"(<h3[^>]*>[\s\S]*?</h3>|<table[\s\S]*?</table>)", text)
    current = ""
    for part in parts:
        if part.startswith("<h3"):
            current = strip_tags(part).strip()
        elif part.startswith("<table"):
            rows = []
            for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", part):
                cells = [
                    strip_tags(c)
                    for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", tr)
                ]
                if len(cells) < 5 or cells[0] == "モデル":
                    continue
                def num(s):
                    s = s.replace(",", "").strip()
                    return int(s) if re.fullmatch(r"\d+", s) else None
                lo, avg = num(cells[2]), num(cells[4])
                if lo is not None and avg is not None:
                    rows.append((cells[0], lo, avg))
            if rows:
                sections.append((current, rows))
    return sections


def akiba_survey_period(article_html):
    m = re.search(r"調査日[：:]\s*([0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日[（(][^）)]*[）)]\s*[～〜-]\s*(?:[0-9]{4}年)?[0-9]{1,2}月[0-9]{1,2}日[（(][^）)]*[）)])", strip_tags(article_html))
    return m.group(1) if m else None


def median(values):
    vs = sorted(values)
    n = len(vs)
    if n == 0:
        return None
    return vs[n // 2] if n % 2 == 1 else (vs[n // 2 - 1] + vs[n // 2]) / 2


def capacity_bucket(gb):
    """モデル容量(GB) -> matrices storage の行インデックス。対応が無ければ None。"""
    ranges = [(64, 64), (120, 128), (240, 256), (257, 499), (500, 512),
              (513, 959), (960, 1024), (2000, 2048), (3000, 3072), (4000, 4096)]
    for i, (lo, hi) in enumerate(ranges):
        if lo <= gb <= hi:
            return i
    return None


def model_capacity_gb(model_name):
    m = re.search(r"\((\d+(?:\.\d+)?)(GB|TB)", model_name)
    if not m:
        m = re.search(r"\s(\d+(?:\.\d+)?)(GB|TB)\(", model_name)
    if not m:
        return None
    v = float(m.group(1))
    return int(v * 1000) if m.group(2) == "TB" else int(v)


def compute_matrix_sale(data, survey):
    """AKIBA調査データから新しい sale を計算する。

    survey = {"memory": sections, "ssd": sections, "hdd": sections}
    戻り値: (new_sale_map, held, kept_count)
      new_sale_map = {"storage": {row: {col: price}}, "memory": {...}}
      held = ±50%ガードで保持したセルの説明リスト
    """
    new_sale = {"storage": {}, "memory": {}}
    held = []

    def propose(group, row_i, col_i, value, why):
        rows = data["matrices"][group]["rows"]
        old = rows[row_i]["sale"][col_i]
        if old is None:
            return  # 斜線セルは自動で埋めない
        new = round_price(value)
        ratio = SALE_RULE["guard_ratio"]
        if new > old * (1 + ratio) or new < old * (1 - ratio):
            held.append(
                f"{group} {rows[row_i]['capacity']} 列{col_i}: 計算値 ¥{new:,} が前回 ¥{old:,} の±50%超のため保持（{why}）"
            )
            return
        new_sale[group].setdefault(row_i, {})[col_i] = new

    # --- メモリ: DIMM->DSP列 / SO-DIMM->Note列、DDR4/DDR5 のみ ---
    mem_sections = dict(survey.get("memory") or [])
    col_of = {}  # (ddr, form) -> 列インデックス
    for ci, name in enumerate(data["matrices"]["memory"]["columns"]):
        m = re.match(r"(DDR\d) (DSP|Note)", name)
        if m:
            col_of[(m.group(1), m.group(2))] = ci
    row_of_cap = {r["capacity"]: i for i, r in enumerate(data["matrices"]["memory"]["rows"])}
    for section, form in (("DIMM", "DSP"), ("SO-DIMM", "Note")):
        rows = mem_sections.get(section) or []
        # (ddr, 1枚容量GB) -> [(速度, 1枚あたり平均値)]
        per_stick = {}
        for model, _lo, avg in rows:
            m = re.match(r"(DDR\d)-(\d+)\s+(\d+)GB(?:\(1枚\)|×2枚組)", model)
            if not m:
                continue
            ddr, speed, cap = m.group(1), int(m.group(2)), int(m.group(3))
            count = 2 if "×2枚組" in model else 1
            per_stick.setdefault((ddr, cap), []).append((speed, avg / count))
        for (ddr, cap), cands in per_stick.items():
            ci = col_of.get((ddr, form))
            ri = row_of_cap.get(f"{cap}GB")
            if ci is None or ri is None:
                continue
            main_speed = 5600 if ddr == "DDR5" else 3200
            chosen = [c for c in cands if c[0] == main_speed] or cands
            unit_avg = min(c[1] for c in chosen)
            propose("memory", ri, ci, unit_avg * SALE_RULE["memory_factor"],
                    f"AKIBAメモリ調査 {ddr} {form} {cap}GB 平均値（1枚あたり）¥{int(unit_avg):,}")

    # --- ストレージ: NVMe列 / 2.5 SSD列 / 3.5 HDD列 ---
    ssd_sections = dict(survey.get("ssd") or [])
    hdd_sections = dict(survey.get("hdd") or [])
    storage_cols = {name: i for i, name in enumerate(data["matrices"]["storage"]["columns"])}
    targets = [
        (ssd_sections.get("M.2 SSD (NVMe)") or [], "M.2 NVMe", SALE_RULE["ssd_factor"]),
        (ssd_sections.get("2.5インチ SSD") or [], "2.5 SSD", SALE_RULE["ssd_factor"]),
        (hdd_sections.get("3.5インチHDD") or [], "3.5 HDD", SALE_RULE["hdd_factor"]),
    ]
    for models, col_name, factor in targets:
        ci = storage_cols.get(col_name)
        if ci is None:
            continue
        buckets = {}
        for model, _lo, avg in models:
            gb = model_capacity_gb(model)
            if gb is None:
                continue
            bi = capacity_bucket(gb)
            if bi is not None:
                buckets.setdefault(bi, []).append(avg)
        for bi, avgs in buckets.items():
            cheapest = min(avgs)
            kept = [a for a in avgs if a <= cheapest * SALE_RULE["outlier_ratio"]] or avgs
            med = median(kept)
            propose("storage", bi, ci, med * factor,
                    f"AKIBA調査 {col_name} 容量帯のモデル平均値の中央値 ¥{int(med):,}")
    return new_sale, held


def update_matrix_from_survey(data, dry_run=False):
    """AKIBA相場調査を取得し、マトリクスの sale と buy を更新する。

    戻り値: (変更セル数のリスト説明, sale_auto記録dict or None)
    取得に失敗した場合は (None, None) を返し、既存データを保持する。
    """
    index = fetch_text(AKIBA_INDEX)
    if index is None:
        log("  WARN AKIBA相場調査の一覧が取得できませんでした（マトリクスは前回のまま保持）")
        return None, None
    latest = find_latest_akiba_articles(index)
    if not latest:
        log("  WARN AKIBA相場調査の最新記事が見つかりませんでした（マトリクスは前回のまま保持）")
        return None, None
    survey = {}
    periods = {}
    for key, (url, title, date) in sorted(latest.items()):
        log(f"- AKIBA {key}: {title}（{date}） {url}")
        page = fetch_text(url)
        if page is None:
            log(f"  WARN {key} の記事が取得できませんでした（このカテゴリは前回のまま保持）")
            continue
        survey[key] = parse_akiba_tables(page)
        periods[key] = akiba_survey_period(page)
        time.sleep(REQUEST_INTERVAL_SEC)
    if not survey:
        return None, None

    new_sale, held = compute_matrix_sale(data, survey)
    changed = []
    for group, rows_map in new_sale.items():
        rates_key = group
        for ri, cols in rows_map.items():
            row = data["matrices"][group]["rows"][ri]
            for ci, price in cols.items():
                if row["sale"][ci] != price:
                    changed.append(
                        f"{group} {row['capacity']} 列{ci}: 販売 ¥{row['sale'][ci]:,} -> ¥{price:,}"
                    )
                    if not dry_run:
                        row["sale"][ci] = price
    # 買取は販売×店の掛率で全セル再計算（販売が動かなくても整合性は保たれる）
    if not dry_run:
        for group in ("storage", "memory"):
            rates = data.get("buy_rates", {}).get(group, {}).get("rates") or BUY_RATES[group]
            data["matrices"][group]["rows"] = recalc_matrix_buy(data["matrices"][group], rates)
    for h in held:
        log(f"  HOLD {h}")
    record = {
        "source": "AKIBA PC Hotline! 相場調査（メモリ／SSD／HDD）",
        "articles": {k: {"title": v[1], "date": v[2], "url": v[0]} for k, v in latest.items()},
        "survey_periods": periods,
        "updated_at": now_jst(),
        "rule": SALE_RULE,
        "changed_cells": changed,
        "held": held,
    }
    return changed, record


def today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


def now_jst() -> str:
    """最終更新日時として記録する現在時刻（日本時間・分まで）。"""
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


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

    # --- マトリクス販売価格の自動更新（AKIBA相場調査）＋買取の掛率再計算 ---
    matrix_changed, sale_record = update_matrix_from_survey(data, dry_run=args.dry_run)
    if sale_record is not None:
        log(f"マトリクス販売価格の変更: {len(matrix_changed)} 件")
        for c in matrix_changed:
            log(f"  SALE {c}")
        if not args.dry_run and matrix_changed:
            data["sale_auto"] = sale_record
            data["matrix_updated_at"] = now_jst()
            data["updated_at"] = now_jst()
        elif not args.dry_run:
            # 変更が無くても取得記録（記事・調査日）だけは残す。
            # ただし「最終自動更新日時」は金額が実際に変わった時刻を
            # 指すので、前回の updated_at を引き継ぐ（取得しただけの
            # 時刻で上書きしない）。
            prev = (data.get("sale_auto") or {}).get("updated_at")
            if prev:
                sale_record["updated_at"] = prev
            data["sale_auto"] = sale_record
    else:
        log("マトリクス販売価格: 取得できなかったため前回の金額を保持します")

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
                "date": now_jst(),
            }
            old_buy = it.get("buy") or {}
            if (old_buy.get("site"), old_buy.get("price"), old_buy.get("note")) != \
                    (new_buy["site"], new_buy["price"], new_buy["note"]):
                it["buy"] = new_buy
                updated.append(it["id"])
                log(f"  OK {it['id']} -> {new_buy['price']}")
            else:
                log(f"  OK {it['id']} -> 変化なし")
        time.sleep(REQUEST_INTERVAL_SEC)

    if updated:
        data["updated_at"] = now_jst()
        log(f"更新: {len(updated)} 件 -> {', '.join(updated)}")
    else:
        log("更新: 0 件（取得できなかった分は前回の金額・日付のまま保持します）")
    if skipped:
        log(f"スキップ/失敗: {len(skipped)} 件 -> {', '.join(skipped)}")

    if args.dry_run:
        log("--dry-run のため parts.json は書き込みませんでした。")
        return 0
    if updated or matrix_changed:
        PARTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"parts.json を書き込みました（updated_at = {data['updated_at']}）")
    else:
        log("変更がないため parts.json は書き込みませんでした。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
