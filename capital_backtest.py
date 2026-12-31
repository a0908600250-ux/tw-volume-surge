#!/usr/bin/env python3
"""月量三年新高，依公司實收資本額分組的回測。

訊號、進出場、成本、排除規則都和 backtest.py（持有 N 天）、exit_rules.py（停利+20%）一樣：
訊號隔天開盤買；手續費各 0.1425%、證交稅 0.3%；排除一字漲停買不到、持有期間跳動超過 ±10.5%；
價格沒還原除權息。

資本額：data/industry.csv 的實收資本額（證交所、櫃買中心開放資料，是「現在」的資本額，
不是訊號當時的）。已下市、現在查不到資本額的股票不列入任何一組。
對照組：同一組資本額的股票，在月量策略同一段期間每天都照同規則買（不挑股）。

用法：python capital_backtest.py      結果寫到 backtest/capital.md、backtest/capital.json
      python capital_backtest.py --hold 250 500 750 --no-tp --name capital_long   抱 1～3 年
      python capital_backtest.py --months 60 --hold 250 500 750 --name capital_5y   月量五年新高
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys

import numpy as np

from backtest import JUMP, BUY_FEE, SELL_FEE, SELL_TAX, ffill, load, monthly_signals, trades_for
from exit_rules import RULES, simulate
from update import TW_TZ, Store

# 億元
BUCKETS = [(0, 5, "5億以下"), (5, 10, "5～10億"), (10, 20, "10～20億"), (20, 50, "20～50億"),
           (50, 100, "50～100億"), (100, 1e9, "100億以上")]


def stats(r):
    r = np.asarray(r, dtype=np.float64)
    return {"signals": int(r.size), "win_rate": float((r > 0).mean()) if r.size else None,
            "avg": float(r.mean()) if r.size else None,
            "median": float(np.median(r)) if r.size else None}


def main(argv=None):
    ap = argparse.ArgumentParser(description="月量三年新高依資本額分組回測")
    ap.add_argument("--hold", type=int, nargs="+", default=[20, 60, 120, 250])
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="backtest")
    ap.add_argument("--months", type=int, default=36, help="月量幾個月新高（36=三年、60=五年）")
    ap.add_argument("--name", default="capital", help="輸出檔名 backtest/<name>.md/.json")
    ap.add_argument("--no-tp", action="store_true", help="不跑停利+20%%")
    a = ap.parse_args(argv)

    cap = {}
    with open(os.path.join(a.data, "industry.csv"), encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("capital"):
                cap[r["code"]] = float(r["capital"]) / 1e8

    st = Store(a.data)
    print("讀取資料…", flush=True)
    days, keys, names, O, H, L, C, V, P = load(st, "1900-01-01")
    T, K = C.shape
    print(f"{T} 個交易日（{days[0]}～{days[-1]}），{K} 檔", flush=True)
    capk = np.array([cap.get(k[1], np.nan) for k in keys])
    group = np.full(K, -1)
    for gi, (lo, hi, _) in enumerate(BUCKETS):
        group[(capk >= lo) & (capk < hi)] = gi

    Cf = ffill(C)
    with np.errstate(divide="ignore", invalid="ignore"):
        jump = np.zeros(C.shape)
        both = ~np.isnan(C[1:]) & ~np.isnan(Cf[:-1])
        jump[1:] = (both & (np.abs(C[1:] / Cf[:-1] - 1) > JUMP)).astype(float)
        op_jump = ~np.isnan(O[1:]) & ~np.isnan(Cf[:-1]) & (np.abs(O[1:] / Cf[:-1] - 1) > JUMP)
        jump[1:] = np.maximum(jump[1:], op_jump)
    jump_cs = np.cumsum(jump, axis=0)

    sig, mt = monthly_signals(days, V, P, months=a.months)
    if mt >= T:
        print(f"資料不夠：要 {a.months} 個月的歷史", flush=True)
        return 1
    print(f"月量訊號 {int(sig.sum())} 個，從 {days[mt]} 起", flush=True)
    labels = [b[2] for b in BUCKETS]
    results = {}

    # 持有 N 天
    for N in a.hold:
        tr, _ = trades_for(sig, N, O, H, L, C, Cf, jump_cs)
        by = {g: [] for g in range(-1, len(BUCKETS))}
        for t, k, x in tr:
            by[int(group[k])].append(x)
        t = np.arange(mt, T - N)
        o, prev, exitc = O[t + 1], Cf[t], Cf[t + N]
        with np.errstate(divide="ignore", invalid="ignore"):
            locked = (o == H[t + 1]) & (o == L[t + 1]) & (o / prev - 1 >= 0.095)
            r = exitc * (1 - SELL_FEE - SELL_TAX) / (o * (1 + BUY_FEE)) - 1
        valid = P[t] & ~np.isnan(o) & ~np.isnan(exitc) & ~locked & ((jump_cs[t + N] - jump_cs[t]) <= 0)
        res = {"全部": {"策略": stats([x[2] for x in tr]), "全市場": stats(r[valid])}}
        for gi, lab in enumerate(labels):
            cols = group == gi
            res[lab] = {"策略": stats(by[gi]), "全市場": stats(r[:, cols][valid[:, cols]])}
        res["查不到資本額"] = {"策略": stats(by[-1])}
        results[f"持有{N}天"] = res
        print(f"持有 {N} 天完成", flush=True)

    # 停利+20%（最多抱 250 天）
    if a.no_tp:
        return write(a, days, mt, T, K, group, results)
    O32, H32, L32, C32 = (x.astype(np.float32) for x in (O, H, L, C))
    Cf32 = ffill(C32)
    ret, eh, ok = simulate(RULES["停利+20%"], O32, H32, L32, C32, Cf32, jump_cs, None)
    n = ret.shape[0]
    m = sig[:n] & ok
    base = ok.copy()
    base[:mt] = False
    res = {"全部": {"策略": stats(ret[m]), "全市場": stats(ret[base])}}
    for gi, lab in enumerate(labels):
        cols = group == gi
        res[lab] = {"策略": stats(ret[:, cols][m[:, cols]]), "全市場": stats(ret[:, cols][base[:, cols]])}
    res["查不到資本額"] = {"策略": stats(ret[:, group == -1][m[:, group == -1]])}
    results["停利+20%"] = res
    print("停利+20% 完成", flush=True)
    return write(a, days, mt, T, K, group, results)


def write(a, days, mt, T, K, group, results):
    os.makedirs(a.out, exist_ok=True)
    meta = {"data_range": [days[0], days[-1]], "signal_from": days[mt], "trading_days": T,
            "stocks_with_capital": int((group >= 0).sum()), "stocks": K,
            "buckets_e8": [[b[0], b[1], b[2]] for b in BUCKETS],
            "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes")}
    with open(os.path.join(a.out, a.name + ".json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": results}, f, ensure_ascii=False, indent=1)

    pct = lambda x: "—" if x is None else f"{x * 100:.1f}%"
    lines = [f"# 月量{a.months}個月新高：依資本額分組（資料 {days[0]}～{days[-1]}，訊號從 {days[mt]} 起）", "",
             f"產生時間：{meta['generated_at']}。進出場、成本、排除規則同 backtest.py / exit_rules.py；"
             "價格未還原除權息。",
             "資本額用現在的實收資本額（data/industry.csv），不是訊號當時的；已下市、查不到資本額的股票不分組。",
             "全市場＝同一組的股票、同一段期間每天都照同規則買（不挑股）。", ""]
    for hname, res in results.items():
        lines += [f"## {hname}", "",
                  "| 資本額 | 訊號筆數 | 策略勝率 | 策略平均 | 全市場勝率 | 全市場平均 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for g, v in res.items():
            s, b = v["策略"], v.get("全市場", {})
            lines.append(f"| {g} | {s['signals']:,} | {pct(s['win_rate'])} | {pct(s['avg'])} | "
                         f"{pct(b.get('win_rate'))} | {pct(b.get('avg'))} |")
        lines.append("")
    with open(os.path.join(a.out, a.name + ".md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
