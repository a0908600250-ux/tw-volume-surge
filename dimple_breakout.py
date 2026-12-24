#!/usr/bin/env python3
"""凹洞量後「旱地拔蔥第一根」選股：讀 update.py 存在 data/ 的每日行情，不另外抓資料。

條件（全部可用參數調整，「均量」都是指那天之前 N 個交易日的日均量，不含當天）：
  旱地拔蔥第一根（看當天）
    1. 收盤比前一個交易日漲 ≥ 5%                        --up 5
    2. 成交量 ≥ 前 20 日均量的 2 倍                      --vol-mult 2 --base 20
    3. 前 20 個交易日收盤最高 ÷ 最低 ≤ 1.10（盤整的平地）  --range 10
    4. 前 20 個交易日裡沒有別天也「漲 ≥ 5% 且量 ≥ 2 倍」，所以是第一根
  凹洞量（看當天之前）
    5. 前 20 個交易日裡至少一天的量 ≤ 它自己前 20 日均量的 40%   --dimple 40 --dimple-window 20
       （量是 0 的日子視為停牌，不算凹洞）
資料天數不夠（前 20 日有交易的天數不到九成、或計算均量的天數不足）的股票不列入。

輸出：data/hits_dimple/日期.csv 與 site/dimple.json（網頁第二個分頁用）。
每次執行會把資料夠的最近幾個交易日都重算一次，所以網頁也有前幾天的名單。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import json
import os
import sys

from update import MARKETS, TW_TZ, Store

FIELDS = ["code", "name", "market", "close", "change_pct", "volume_lots", "vol_ratio",
          "base_range_pct", "dimple_date", "dimple_ratio"]


def load_full(st: Store, d: str, market: str):
    """{代號: (名稱, 收盤, 成交股數)}；收盤空白（沒成交）的不列。"""
    path = st._day_path(d, market)
    if not os.path.exists(path):
        return {}
    out = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            try:
                close = float(r["close"]) if r["close"] else None
            except ValueError:
                close = None
            out[r["code"]] = (r["name"], close, float(r["volume"] or 0))
    return out


def screen_day(series, i, p):
    """series：某檔股票依交易日排好的 [(日期, 收盤, 量) 或 None]；i 是要看的那天。"""
    base, dw = p.base, p.dimple_window
    if i < 1 or series[i] is None or series[i - 1] is None:
        return None
    day, close, vol = series[i]
    prev_close = series[i - 1][1]
    if close is None or not prev_close:
        return None

    def avg_before(j):
        past = [x[2] for x in series[max(0, j - base):j] if x is not None]
        if len(past) < base * p.coverage:
            return None
        return sum(past) / len(past)

    def is_pop(j):  # 漲 ≥ up% 且量 ≥ vol_mult 倍
        if j < 1 or series[j] is None or series[j - 1] is None:
            return False
        c, pc, v = series[j][1], series[j - 1][1], series[j][2]
        a = avg_before(j)
        return bool(c and pc and a and c / pc - 1 >= p.up / 100 and v >= p.vol_mult * a)

    avg = avg_before(i)
    if avg is None or avg <= 0:
        return None
    chg = close / prev_close - 1
    if chg < p.up / 100 or vol < p.vol_mult * avg:
        return None
    window = [x for x in series[i - base:i] if x is not None and x[1]]
    if len(window) < base * p.coverage:
        return None
    hi, lo = max(x[1] for x in window), min(x[1] for x in window)
    if hi / lo - 1 > p.range / 100:
        return None
    if any(is_pop(j) for j in range(i - base, i)):
        return None
    dimple = None  # 最近的一個凹洞
    for j in range(i - 1, i - dw - 1, -1):
        if j < 0 or series[j] is None or series[j][2] <= 0:
            continue
        a = avg_before(j)
        if a and series[j][2] <= p.dimple / 100 * a:
            dimple = (series[j][0], series[j][2] / a)
            break
    if dimple is None:
        return None
    return {"close": close, "change_pct": round(chg * 100, 2),
            "volume_lots": round(vol / 1000, 1), "vol_ratio": round(vol / avg, 2),
            "base_range_pct": round((hi / lo - 1) * 100, 2),
            "dimple_date": dimple[0], "dimple_ratio": round(dimple[1], 2)}


def run(st: Store, end: dt.date, p, keep_runs: int):
    need = 2 * max(p.base, p.dimple_window) + 1  # 最早的凹洞日也要有自己的前 20 日均量
    days = st.trading_days(end, need + keep_runs - 1)
    data = [{m: load_full(st, d, m) for m in MARKETS} for d in days]
    names = {}
    for mk in data:
        for m, rows in mk.items():
            for code, (name, _, _) in rows.items():
                names[(m, code)] = name
    results = {}
    for i in range(need - 1, len(days)):
        hits = []
        for (m, code), name in names.items():
            series = [(days[k], *data[k][m][code][1:]) if code in data[k][m] else None
                      for k in range(len(days))]
            h = screen_day(series, i, p)
            if h:
                hits.append({"code": code, "name": data[i][m][code][0], "market": m, **h})
        hits.sort(key=lambda x: -x["vol_ratio"])
        results[days[i]] = hits
    return days, results


def main(argv=None):
    ap = argparse.ArgumentParser(description="凹洞量後旱地拔蔥第一根選股")
    ap.add_argument("--end", help="最後一天 YYYY-MM-DD（預設台灣時間今天）")
    ap.add_argument("--up", type=float, default=5.0, help="當天漲幅下限 %%（預設 5）")
    ap.add_argument("--vol-mult", type=float, default=2.0, help="當天量 ÷ 前期均量下限（預設 2）")
    ap.add_argument("--base", type=int, default=20, help="盤整與均量看幾個交易日（預設 20）")
    ap.add_argument("--range", type=float, default=10.0, help="盤整期收盤高低差上限 %%（預設 10）")
    ap.add_argument("--dimple", type=float, default=40.0, help="凹洞量：量 ≤ 均量幾 %%（預設 40）")
    ap.add_argument("--dimple-window", type=int, default=20, help="凹洞要在前幾個交易日內（預設 20）")
    ap.add_argument("--coverage", type=float, default=0.9, help="有交易天數至少幾成（預設 0.9）")
    ap.add_argument("--keep-runs", type=int, default=30, help="網頁保留幾天的結果")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    a = ap.parse_args(argv)

    end = dt.date.fromisoformat(a.end) if a.end else dt.datetime.now(TW_TZ).date()
    st = Store(a.data)
    days, results = run(st, end, a, a.keep_runs)
    if not results:
        need = 2 * max(a.base, a.dimple_window) + 1
        print(f"凹洞量選股：只有 {len(days)} 個交易日的資料，需要 {need} 個，這次先跳過。")
        return 0  # 不讓整個排程失敗，資料補齊後就會有結果

    folder = os.path.join(a.data, "hits_dimple")
    os.makedirs(folder, exist_ok=True)
    for d, hits in results.items():
        with open(os.path.join(folder, f"{d}.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(hits)

    run_date = max(results)
    os.makedirs(a.site, exist_ok=True)
    payload = {"run_date": run_date, "params": {
                   "up": a.up, "vol_mult": a.vol_mult, "base": a.base, "range": a.range,
                   "dimple": a.dimple, "dimple_window": a.dimple_window},
               "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes"),
               "runs": {d: results[d] for d in sorted(results)[-a.keep_runs:]}}
    with open(os.path.join(a.site, "dimple.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    hits = results[run_date]
    print(f"凹洞量後旱地拔蔥第一根（{run_date}）：{len(hits)} 檔"
          f"（另重算 {len(results) - 1} 個較早的交易日）")
    for h in hits:
        print(f"  {h['code']} {h['name']} {h['market']}  收 {h['close']}  +{h['change_pct']}%"
              f"  量 {h['volume_lots']:,.1f} 張 ×{h['vol_ratio']}  凹洞 {h['dimple_date']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
