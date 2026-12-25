#!/usr/bin/env python3
"""給網頁的個股 K 線資料：把兩個策略選出過的股票，各寫一個小檔 site/stocks/代號.json。

每檔放三組 [日期, 開, 高, 低, 收, 成交張數]：
  d：最近 --bars 個交易日（預設 250，約一年）的日線
  w：所有歷史的週線（日期是那週最後一個交易日）
  m：所有歷史的月線（日期是那月最後一個交易日）
週線、月線用日線合成：開盤取第一天、最高取最高、最低取最低、收盤取最後一天、量相加。
價格是當天的實際成交價，沒有做除權息還原。十年資料一檔約 50 KB，只在網頁點開時才下載。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import json
import os
import sys

from update import MARKETS, Store


def _f(x):
    try:
        return float(x) if x not in ("", None) else None
    except ValueError:
        return None


def group(bars, key):
    """把日線合成週線或月線。"""
    out, cur = [], None
    for d, o, h, l, c, v in bars:
        k = key(d)
        if cur and cur[0] == k:
            b = cur[1]
            b[0], b[2], b[3], b[4], b[5] = d, max(b[2], h), min(b[3], l), c, round(b[5] + v, 1)
        else:
            cur = (k, [d, o, h, l, c, v])
            out.append(cur[1])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="寫網頁用的個股 K 線資料")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    ap.add_argument("--bars", type=int, default=250)
    a = ap.parse_args(argv)

    wanted = {}  # 代號 -> 市場
    for fn in ("data.json", "dimple.json", "monthly.json"):
        path = os.path.join(a.site, fn)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for hits in json.load(f).get("runs", {}).values():
                    for h in hits:
                        wanted[h["code"]] = h["market"]
    if not wanted:
        print("個股 K 線：還沒有選出的股票。")
        return 0

    st = Store(a.data)
    bars = {c: [] for c in wanted}
    names = {}
    for d in st.trading_days(dt.date.max, 100000):
        for m in MARKETS:
            path = st._day_path(d, m)
            if not os.path.exists(path):
                continue
            with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    c = r["code"]
                    if wanted.get(c) != m:
                        continue
                    o, h, l, cl = (_f(r[k]) for k in ("open", "high", "low", "close"))
                    if cl is None:  # 當天沒成交
                        continue
                    names[c] = r["name"]
                    bars[c].append([d, *(round(v, 2) for v in (o or cl, h or cl, l or cl, cl)),
                                    round((_f(r["volume"]) or 0) / 1000, 1)])

    out = os.path.join(a.site, "stocks")
    os.makedirs(out, exist_ok=True)
    for c, b in bars.items():
        if not b:
            continue
        week = lambda d: dt.date.fromisoformat(d).isocalendar()[:2]  # noqa: E731
        with open(os.path.join(out, f"{c}.json"), "w", encoding="utf-8") as f:
            json.dump({"code": c, "name": names.get(c, ""), "market": wanted[c], "d": b[-a.bars:],
                       "w": group(b, week), "m": group(b, lambda d: d[:7])},
                      f, ensure_ascii=False, separators=(",", ":"))
    print(f"個股 K 線：寫了 {sum(1 for b in bars.values() if b)} 檔。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
