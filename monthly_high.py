#!/usr/bin/env python3
"""月成交量創三年新高選股：讀 update.py 存在 data/ 的每日行情，不另外抓資料。

條件（「月成交量」是那個月每天成交股數加總，當月算到選股那天為止）：
  1. 這個月到目前為止的成交量，超過前 35 個月每一個月的成交量
     （也就是近 36 個月、三年裡最高的一個月）            --months 36
  2. 股票至少已經交易滿三年（35 個月前那個月就有資料），新上市的不列入
  3. 這個月有成交（量大於 0）
前 35 個月裡只要有一個月整個沒有行情資料（歷史還沒補到），那天就不算。

輸出：data/hits_monthly/日期.csv 與 site/monthly.json（網頁第三個分頁用）。
每次執行會把最近幾個交易日都重算一次，所以網頁也有前幾天的名單。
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

FIELDS = ["code", "name", "market", "close", "month_chg_pct", "month", "month_days",
          "month_lots", "prev_high_lots", "prev_high_month", "ratio", "avg_ratio"]


def ym(d: str) -> int:
    return int(d[:4]) * 12 + int(d[5:7]) - 1


def ym_str(k: int) -> str:
    return f"{k // 12}-{k % 12 + 1:02d}"


def load_day(st: Store, d: str, market: str):
    """{代號: (名稱, 收盤或 None, 成交股數)}"""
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


def run(st: Store, end: dt.date, months: int, keep_runs: int):
    """回傳 {選股日: [命中...]}；歷史不夠的日子不列。"""
    all_days = st.trading_days(end, 10 ** 6)
    run_days = all_days[-keep_runs:]
    if not run_days:
        return {}
    start = ym(run_days[0]) - (months - 1)
    days = [d for d in all_days if ym(d) >= start]
    have_months = {ym(d) for d in days}
    run_set = set(run_days)

    tot = {}     # (市場, 代號) -> {月: 量}
    first = {}   # (市場, 代號) -> 第一次出現的月
    last_close = {}  # (市場, 代號) -> {月: 該月最後收盤}
    names = {}
    results = {}
    for d in days:
        k = ym(d)
        for m in MARKETS:
            for code, (name, close, vol) in load_day(st, d, m).items():
                key = (m, code)
                names[key] = name
                first.setdefault(key, k)
                mt = tot.setdefault(key, {})
                mt[k] = mt.get(k, 0.0) + vol
                if close:
                    last_close.setdefault(key, {})[k] = close
        if d not in run_set:
            continue
        lo = k - (months - 1)
        if any(x not in have_months for x in range(lo, k)):
            continue  # 前 35 個月有月份還沒資料
        hits = []
        for key, mt in tot.items():
            cur = mt.get(k, 0.0)
            if cur <= 0 or first[key] > lo:
                continue
            prev = [(mt.get(x, 0.0), x) for x in range(lo, k)]
            hi, hi_m = max(prev)
            if cur <= hi:
                continue
            avg = sum(v for v, _ in prev) / len(prev)
            lc = last_close.get(key, {})
            close = lc.get(k)
            before = [lc[x] for x in range(k - 1, lo - 1, -1) if x in lc][:1]
            chg = round((close / before[0] - 1) * 100, 2) if close and before else None
            hits.append({"code": key[1], "name": names[key], "market": key[0],
                         "close": close, "month_chg_pct": chg, "month": ym_str(k),
                         "month_days": sum(1 for x in days if ym(x) == k and x <= d),
                         "month_lots": round(cur / 1000, 1),
                         "prev_high_lots": round(hi / 1000, 1), "prev_high_month": ym_str(hi_m),
                         "ratio": round(cur / hi, 2) if hi > 0 else None,
                         "avg_ratio": round(cur / avg, 2) if avg > 0 else None})
        hits.sort(key=lambda x: -(x["avg_ratio"] or 0))
        results[d] = hits
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="月成交量創三年新高選股")
    ap.add_argument("--end", help="最後一天 YYYY-MM-DD（預設台灣時間今天）")
    ap.add_argument("--months", type=int, default=36, help="看幾個月內最高（預設 36 = 三年）")
    ap.add_argument("--keep-runs", type=int, default=30, help="網頁保留幾天的結果")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    a = ap.parse_args(argv)

    end = dt.date.fromisoformat(a.end) if a.end else dt.datetime.now(TW_TZ).date()
    st = Store(a.data)
    results = run(st, end, a.months, a.keep_runs)
    if not results:
        print(f"月量三年新高：歷史資料還不到 {a.months} 個月，這次先跳過。")
        return 0

    folder = os.path.join(a.data, "hits_monthly")
    os.makedirs(folder, exist_ok=True)
    for d, hits in results.items():
        with open(os.path.join(folder, f"{d}.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(hits)

    run_date = max(results)
    os.makedirs(a.site, exist_ok=True)
    payload = {"run_date": run_date, "params": {"months": a.months},
               "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes"),
               "runs": {d: results[d] for d in sorted(results)[-a.keep_runs:]}}
    with open(os.path.join(a.site, "monthly.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    hits = results[run_date]
    print(f"月成交量創 {a.months} 個月新高（{run_date}）：{len(hits)} 檔")
    for h in hits[:30]:
        print(f"  {h['code']} {h['name']} {h['market']}  本月 {h['month_lots']:,.0f} 張"
              f"（前高 {h['prev_high_month']} {h['prev_high_lots']:,.0f} 張）"
              f"  月均量 ×{h['avg_ratio']}  收 {h['close']}  月漲跌 {h['month_chg_pct']}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
