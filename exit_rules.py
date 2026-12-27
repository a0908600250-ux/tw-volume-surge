#!/usr/bin/env python3
"""賣出條件的回測：同樣的三個策略、同樣的進場（訊號隔天開盤買）與成本，比較不同的賣法。

賣法（每天收盤檢查一次，碰到就用當天收盤價賣；漲跌幅用收盤價比買進價，不含成本）：
  抱滿60天        買進後第 60 個交易日收盤賣
  停利+20%        收盤 ≥ 買進價 ×1.20 就賣，最多抱 250 天
  停損-8%         收盤 ≤ 買進價 ×0.92 就賣，最多抱 250 天
  跌破20日線      收盤 < 20 日均線（含當天）就賣，最多抱 250 天
  四個一起        停利+20%、停損-8%、跌破20日線、抱滿60天，哪個先碰到先賣
「最多抱 250 天」是為了讓每筆交易都有結束；資料最後還沒到上限的訊號不算。
排除規則和 backtest.py 一樣（一字漲停買不到、隔天沒開盤價、持有期間股價跳動超過 ±10.5%）。
價格沒有還原除權息：除息那天的下跌也可能讓停損或跌破均線提早出場。
全市場＝每檔每天都照同樣規則買賣，當不挑股的對照組。

用法：python exit_rules.py        結果寫到 backtest/exit_rules.md、backtest/exit_rules.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

import numpy as np

from backtest import (BUY_FEE, JUMP, SELL_FEE, SELL_TAX, dimple_signals, ffill, first_days, load,
                      monthly_signals, surge_signals)
from update import TW_TZ, Store

RULES = {
    "抱滿60天": dict(cap=60),
    "停利+20%": dict(cap=250, tp=0.20),
    "停損-8%": dict(cap=250, sl=0.08),
    "跌破20日線": dict(cap=250, ma=20),
    "四個一起(先碰到先賣)": dict(cap=60, tp=0.20, sl=0.08, ma=20),
}


def simulate(rule, O, H, L, C, Cf, jump_cs, MA):
    """每個 (進場前一天 t, 股票 k) 都算一次；回傳淨報酬、持有天數、是否可用。"""
    T, K = C.shape
    cap = rule["cap"]
    n = T - 1 - cap  # 訊號日 t = 0..n-1，t+cap 一定在資料內
    if n <= 0:
        return None
    E = O[1:n + 1]
    prev = Cf[:n]
    with np.errstate(invalid="ignore", divide="ignore"):
        locked = (E == H[1:n + 1]) & (E == L[1:n + 1]) & (E / prev - 1 >= 0.095)
    valid = ~np.isnan(E) & ~locked
    done = np.zeros((n, K), dtype=bool)
    exit_px = np.full((n, K), np.nan)
    exit_h = np.zeros((n, K), dtype=np.int16)
    jumped = np.zeros((n, K), dtype=bool)
    with np.errstate(invalid="ignore"):
        for h in range(1, cap + 1):
            c = Cf[h:n + h]
            hit = np.zeros((n, K), dtype=bool) if h < cap else np.ones((n, K), dtype=bool)
            if "tp" in rule:
                hit |= c >= E * (1 + rule["tp"])
            if "sl" in rule:
                hit |= c <= E * (1 - rule["sl"])
            if "ma" in rule:
                hit |= C[h:n + h] < MA[h:n + h]
            new = hit & ~done
            exit_px[new] = c[new]
            exit_h[new] = h
            jumped[new] = (jump_cs[h:n + h] - jump_cs[:n])[new] > 0
            done |= new
    ret = exit_px * (1 - SELL_FEE - SELL_TAX) / (E * (1 + BUY_FEE)) - 1
    ok = valid & ~jumped & ~np.isnan(ret)
    return ret, exit_h, ok


def portfolio_mdd(ts, ks, hs, O, Cf, T):
    s, cnt = np.zeros(T), np.zeros(T)
    for t, k, h in zip(ts, ks, hs):
        o = O[t + 1, k]
        path = Cf[t + 1:t + h + 1, k]
        prevp = np.concatenate([[o * (1 + BUY_FEE)], path[:-1]])
        r = path / prevp - 1
        r[-1] = path[-1] * (1 - SELL_FEE - SELL_TAX) / prevp[-1] - 1
        s[t + 1:t + h + 1] += r
        cnt[t + 1:t + h + 1] += 1
    daily = np.where(cnt > 0, s / np.maximum(cnt, 1), 0.0)
    eq = np.cumprod(1 + daily)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return float((eq / peak - 1).min())


def stats(r, h):
    return {"signals": int(r.size), "win_rate": float((r > 0).mean()) if r.size else None,
            "avg": float(r.mean()) if r.size else None,
            "median": float(np.median(r)) if r.size else None,
            "avg_days": float(h.mean()) if h.size else None}


def main(argv=None):
    ap = argparse.ArgumentParser(description="賣出條件回測")
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="backtest")
    a = ap.parse_args(argv)

    st = Store(a.data)
    print("讀取資料…", flush=True)
    days, keys, names, O, H, L, C, V, P = load(st, "1900-01-01")
    T = len(days)
    O, H, L, C = (x.astype(np.float32) for x in (O, H, L, C))
    Cf = ffill(C)
    with np.errstate(divide="ignore", invalid="ignore"):
        jump = np.zeros(C.shape, dtype=np.float32)
        both = ~np.isnan(C[1:]) & ~np.isnan(Cf[:-1])
        jump[1:] = both & (np.abs(C[1:] / Cf[:-1] - 1) > JUMP)
        opj = ~np.isnan(O[1:]) & ~np.isnan(Cf[:-1]) & (np.abs(O[1:] / Cf[:-1] - 1) > JUMP)
        jump[1:] = np.maximum(jump[1:], opj)
    jump_cs = np.cumsum(jump, axis=0)
    cs = np.cumsum(np.vstack([np.zeros((1, Cf.shape[1]), np.float64), np.nan_to_num(Cf)]), axis=0)
    MA = np.full(Cf.shape, np.nan, dtype=np.float32)
    MA[19:] = (cs[20:] - cs[:-20]) / 20
    MA[np.isnan(Cf)] = np.nan
    print("算訊號…", flush=True)
    monthly, monthly_t = monthly_signals(days, V, P)
    strategies = {
        "爆量": first_days(surge_signals(V, P)),
        "爆量(前期均量≥100張)": first_days(surge_signals(V, P, min_prior_lots=100)),
        "凹洞量+旱地拔蔥第一根": dimple_signals(days, C, V, P),
        "月量三年新高": monthly,
    }
    start_t = 2 * 20 + 1 - 1
    results = {}
    for rname, rule in RULES.items():
        sim = simulate(rule, O, H, L, C, Cf, jump_cs, MA)
        ret, eh, ok = sim
        n = ret.shape[0]
        res = {}
        for sname, sig in strategies.items():
            m = sig[:n] & ok
            ts, ks = np.where(m)
            r, h = ret[m].astype(np.float64), eh[m].astype(np.int64)
            res[sname] = stats(r, h)
            res[sname]["mdd"] = portfolio_mdd(ts, ks, h, O, Cf, T) if r.size else None
        base = ok.copy()
        base[:start_t] = False
        res["全市場(不挑股)"] = stats(ret[base].astype(np.float64), eh[base].astype(np.int64))
        base2 = ok.copy()
        base2[:monthly_t] = False
        res["全市場(月量同期間)"] = stats(ret[base2].astype(np.float64), eh[base2].astype(np.int64))
        results[rname] = res
        print(f"{rname} 完成", flush=True)

    os.makedirs(a.out, exist_ok=True)
    meta = {"data_range": [days[0], days[-1]], "trading_days": T,
            "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes")}
    with open(os.path.join(a.out, "exit_rules.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "rules": {k: v for k, v in RULES.items()},
                   "results": results}, f, ensure_ascii=False, indent=1)
    pct = lambda x: "—" if x is None else f"{x * 100:.1f}%"
    lines = [f"# 賣出條件回測（資料 {days[0]}～{days[-1]}，{T} 個交易日）", "",
             f"產生時間：{meta['generated_at']}。訊號隔天開盤買；每天收盤檢查，碰到條件用當天收盤賣；"
             "手續費各 0.1425%、證交稅 0.3%；價格未還原除權息。",
             "停利、停損、跌破均線單獨測時最多抱 250 天；「四個一起」最多抱 60 天。", ""]
    for rname, res in results.items():
        lines += [f"## {rname}", "",
                  "| 策略 | 筆數 | 勝率 | 平均報酬 | 中位數 | 平均抱幾天 | 組合最大回檔 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for sname, r in res.items():
            lines.append(f"| {sname} | {r['signals']:,} | {pct(r['win_rate'])} | {pct(r['avg'])} | "
                         f"{pct(r['median'])} | {r['avg_days']:.0f} | {pct(r.get('mdd'))} |")
        lines.append("")
    with open(os.path.join(a.out, "exit_rules.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
