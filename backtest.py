#!/usr/bin/env python3
"""選股策略的歷史回測：讀 data/daily 已存的每日行情，不另外抓資料。

策略（和每天的選股用同一套定義）：
  爆量         update.py：近 10 日均量 ÷ 前 40 日均量 > 3。名單會連續好幾天出現同一檔，
               回測只在「第一天上名單」（前一天還不符合）時進場。
  爆量≥100張   同上，再加前 40 日均量 ≥ 100 張。
  凹洞量拔蔥   dimple_breakout.py 的 screen_day，原封不動拿來用。
  月量三年新高 monthly_high.py：當月到訊號日為止的成交量 > 前 35 個月每個月的量。同一個月
               只在第一天符合時進場。資料最前面那個月可能不完整，不拿來比。
               「全市場(月量同期間)」是同一段期間的不挑股對照組，因為這個策略要三年歷史才開始。

進出場：訊號日收盤後選出 → 隔一個交易日「開盤價」買進 → 持有 N 個交易日後「收盤價」賣出
        （買進那天算第 1 天）。成本：買賣手續費各 0.1425%、賣出證交稅 0.3%。
排除：隔天開盤就一字漲停買不到的；持有期間股價跳動超過 ±10.5%（漲跌停之外，多半是減資、
      分割等沒還原的價格）的；隔天沒開盤價的。資料最後幾天還沒持有滿 N 天的訊號不算。
      持有到期那天沒成交就用之前最後一個收盤價；下市的同理。
價格沒有還原除權息：配息配股那天的下跌會算成虧損，持有越久越吃虧，兩個策略都一樣。

組合最大回檔：每天把資金平均分給當天持有中的所有訊號，算出淨值曲線的最大跌幅。
「全市場」那一列：每一檔、每一天都照同樣規則買進，當作不挑股的對照組。

用法：
    python backtest.py                    # 持有 5、10、20、250 天
    python backtest.py --hold 5 10 20 60 250 --start 2019-01-01
結果寫到 backtest/summary.md、backtest/summary.json；加 --trades 另存交易明細。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import json
import os
import sys
from types import SimpleNamespace

import numpy as np

from dimple_breakout import screen_day
from update import MARKETS, TW_TZ, Store

BUY_FEE, SELL_FEE, SELL_TAX = 0.001425, 0.001425, 0.003
JUMP = 0.105          # 單日漲跌超過這個比例，視為沒還原的除權、減資或分割
DIMPLE_PARAMS = SimpleNamespace(up=5.0, vol_mult=2.0, base=20, range=10.0, dimple=40.0,
                                dimple_window=20, coverage=0.9)


def load(st: Store, start: str):
    days = [d for d in st.trading_days(dt.date(2100, 1, 1), 10 ** 6) if d >= start]
    keys, idx, names = [], {}, {}
    rows_by_day = []
    for d in days:
        day = {}
        for m in MARKETS:
            path = st._day_path(d, m)
            if not os.path.exists(path):
                continue
            with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    k = (m, r["code"])
                    if k not in idx:
                        idx[k] = len(keys)
                        keys.append(k)
                    names[k] = r["name"]
                    day[idx[k]] = r
        rows_by_day.append(day)
    T, K = len(days), len(keys)
    O, H, L, C = (np.full((T, K), np.nan) for _ in range(4))
    V = np.zeros((T, K))
    P = np.zeros((T, K), dtype=bool)

    def num(s):
        try:
            return float(s) if s not in ("", None) else np.nan
        except ValueError:
            return np.nan

    for t, day in enumerate(rows_by_day):
        for k, r in day.items():
            P[t, k] = True
            V[t, k] = num(r["volume"]) if r["volume"] else 0.0
            O[t, k], H[t, k], L[t, k], C[t, k] = (num(r[x]) for x in ("open", "high", "low", "close"))
    for a in (O, H, L, C):
        a[a <= 0] = np.nan
    return days, keys, names, O, H, L, C, V, P


def ffill(a):
    out = a.copy()
    for t in range(1, len(out)):
        m = np.isnan(out[t])
        out[t, m] = out[t - 1, m]
    return out


def rolling_sum(a, n):
    cs = np.cumsum(np.vstack([np.zeros((1, a.shape[1])), a]), axis=0)
    out = np.full(a.shape, np.nan)
    out[n - 1:] = cs[n:] - cs[:-n]
    return out


def surge_signals(V, P, recent=10, prior=40, threshold=3.0, min_prior_lots=0.0, cov=0.9):
    """和 update.screen 一樣的條件；回傳每天每檔是否符合。"""
    Vp = np.where(P, V, 0.0)
    Pf = P.astype(float)
    rs, rc = rolling_sum(Vp, recent), rolling_sum(Pf, recent)
    ps, pc = rolling_sum(Vp, prior), rolling_sum(Pf, prior)
    T = len(V)
    ok = np.zeros(V.shape, dtype=bool)
    for t in range(recent + prior - 1, T):
        r_s, r_c = rs[t], rc[t]
        p_s, p_c = ps[t - recent], pc[t - recent]
        with np.errstate(divide="ignore", invalid="ignore"):
            p_avg, r_avg = p_s / p_c, r_s / r_c
            ok[t] = ((r_c >= recent * cov) & (p_c >= prior * cov) & (p_avg > 0)
                     & (p_avg / 1000 >= min_prior_lots) & (r_avg / p_avg > threshold))
    return ok


def first_days(ok):
    first = ok.copy()
    first[1:] &= ~ok[:-1]
    return first


def dimple_signals(days, C, V, P):
    ok = np.zeros(C.shape, dtype=bool)
    p = DIMPLE_PARAMS
    need = 2 * max(p.base, p.dimple_window) + 1
    with np.errstate(divide="ignore", invalid="ignore"):
        chg = np.full(C.shape, np.nan)
        chg[1:] = C[1:] / C[:-1] - 1
    cand = (chg >= p.up / 100 - 1e-6)
    cand[:need - 1] = False
    for k in np.where(cand.any(axis=0))[0]:
        series = [(days[t], None if np.isnan(C[t, k]) else float(C[t, k]), float(V[t, k]))
                  if P[t, k] else None for t in range(len(days))]
        for t in np.where(cand[:, k])[0]:
            if screen_day(series, int(t), p):
                ok[t, k] = True
    return ok


def monthly_signals(days, V, P, months=36):
    """和 monthly_high.py 一樣的條件；回傳每天每檔是否符合。"""
    mi = np.array([int(d[:4]) * 12 + int(d[5:7]) - 1 for d in days])
    mi -= mi[0]
    M, (T, K) = int(mi[-1]) + 1, V.shape
    Vp = np.where(P, V, 0.0)
    Mt = np.zeros((M, K))
    np.add.at(Mt, mi, Vp)
    prevmax = np.full((M, K), np.inf)
    for j in range(months, M):          # 前 35 個月從第 1 個月起算（第 0 個月可能不完整）
        prevmax[j] = Mt[j - (months - 1):j].max(axis=0)
    cs = np.cumsum(Vp, axis=0)
    start = np.searchsorted(mi, mi)      # 每天所在月份的第一天
    mtd = cs - np.where(start[:, None] > 0, cs[np.maximum(start - 1, 0)], 0.0)
    has = P.any(axis=0)
    first_m = np.where(has, mi[np.argmax(P, axis=0)], M)
    lo = mi - (months - 1)
    ok = (mtd > prevmax[mi]) & (mtd > 0) & (first_m[None, :] <= lo[:, None])
    first = ok.copy()
    first[1:] &= ~(ok[:-1] & (mi[1:] == mi[:-1])[:, None])
    return first, int(np.searchsorted(mi, months))


def trades_for(sig, N, O, H, L, C, Cf, jump_cs):
    """sig：(T,K) 布林，訊號日。回傳每筆交易 (t, k, 淨報酬)，以及排除的筆數。"""
    T = len(C)
    out, skipped = [], {"一字漲停買不到": 0, "隔天沒開盤價": 0, "價格沒還原(跳動>10.5%)": 0,
                        "還沒持有滿": 0}
    cost_in, cost_out = 1 + BUY_FEE, 1 - SELL_FEE - SELL_TAX
    for t, k in zip(*np.where(sig)):
        e = t + N
        if e >= T:
            skipped["還沒持有滿"] += 1
            continue
        o = O[t + 1, k]
        if np.isnan(o):
            skipped["隔天沒開盤價"] += 1
            continue
        prev = Cf[t, k]
        if o == H[t + 1, k] == L[t + 1, k] and prev and o / prev - 1 >= 0.095:
            skipped["一字漲停買不到"] += 1
            continue
        if jump_cs[e, k] - jump_cs[t, k] > 0:
            skipped["價格沒還原(跳動>10.5%)"] += 1
            continue
        out.append((int(t), int(k), Cf[e, k] * cost_out / (o * cost_in) - 1))
    return out, skipped


def portfolio_mdd(trades, N, O, Cf, T):
    """每天平均分配資金給持有中的訊號；回傳 (最大回檔, 總報酬)。"""
    s, n = np.zeros(T), np.zeros(T)
    for t, k, _ in trades:
        o = O[t + 1, k]
        path = Cf[t + 1:t + N + 1, k].copy()
        prev = np.concatenate([[o * (1 + BUY_FEE)], path[:-1]])
        r = path / prev - 1
        r[-1] = path[-1] * (1 - SELL_FEE - SELL_TAX) / prev[-1] - 1
        s[t + 1:t + N + 1] += r
        n[t + 1:t + N + 1] += 1
    daily = np.where(n > 0, s / np.maximum(n, 1), 0.0)
    eq = np.cumprod(1 + daily)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return float((eq / peak - 1).min()), float(eq[-1] - 1)


def market_baseline(N, O, H, L, C, Cf, P, jump_cs, start_t):
    T = len(C)
    if T <= N + 1:
        return None
    t = np.arange(start_t, T - N)
    o, prev = O[t + 1], Cf[t]
    exitc = Cf[t + N]
    locked = (o == H[t + 1]) & (o == L[t + 1]) & (o / prev - 1 >= 0.095)
    jumped = (jump_cs[t + N] - jump_cs[t]) > 0
    valid = P[t] & ~np.isnan(o) & ~np.isnan(exitc) & ~locked & ~jumped
    r = exitc * (1 - SELL_FEE - SELL_TAX) / (o * (1 + BUY_FEE)) - 1
    r = r[valid]
    return {"signals": int(r.size), "win_rate": float((r > 0).mean()),
            "avg": float(r.mean()), "median": float(np.median(r))}


def main(argv=None):
    ap = argparse.ArgumentParser(description="選股策略的歷史回測")
    ap.add_argument("--hold", type=int, nargs="+", default=[5, 10, 20, 60, 120, 250])
    ap.add_argument("--start", default="1900-01-01", help="只用這天以後的資料")
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="backtest")
    ap.add_argument("--trades", action="store_true", help="另存每筆交易明細 trades.csv.gz（約 4 MB）")
    a = ap.parse_args(argv)

    st = Store(a.data)
    print("讀取資料…", flush=True)
    days, keys, names, O, H, L, C, V, P = load(st, a.start)
    T = len(days)
    print(f"{T} 個交易日（{days[0]}～{days[-1]}），{len(keys)} 檔", flush=True)
    Cf = ffill(C)
    with np.errstate(divide="ignore", invalid="ignore"):
        jump = np.zeros(C.shape)
        both = ~np.isnan(C[1:]) & ~np.isnan(Cf[:-1])
        jump[1:] = (both & (np.abs(C[1:] / Cf[:-1] - 1) > JUMP)).astype(float)
        op_jump = ~np.isnan(O[1:]) & ~np.isnan(Cf[:-1]) & (np.abs(O[1:] / Cf[:-1] - 1) > JUMP)
        jump[1:] = np.maximum(jump[1:], op_jump)
    jump_cs = np.cumsum(jump, axis=0)

    print("算訊號…", flush=True)
    strategies = {
        "爆量": first_days(surge_signals(V, P)),
        "爆量(前期均量≥100張)": first_days(surge_signals(V, P, min_prior_lots=100)),
        "凹洞量+旱地拔蔥第一根": dimple_signals(days, C, V, P),
    }
    monthly, monthly_t = monthly_signals(days, V, P)
    strategies["月量三年新高"] = monthly
    first_sig_t = 2 * 20 + 1 - 1

    results, all_trades = {}, []
    for N in a.hold:
        res = {}
        for name, sig in strategies.items():
            tr, skipped = trades_for(sig, N, O, H, L, C, Cf, jump_cs)
            r = np.array([x[2] for x in tr])
            mdd, total = portfolio_mdd(tr, N, O, Cf, T) if tr else (0.0, 0.0)
            res[name] = {"signals": len(tr), "win_rate": float((r > 0).mean()) if len(r) else None,
                         "avg": float(r.mean()) if len(r) else None,
                         "median": float(np.median(r)) if len(r) else None,
                         "mdd": mdd, "portfolio_total": total, "skipped": skipped,
                         "first_signal": days[tr[0][0]] if tr else None,
                         "last_signal": days[max(x[0] for x in tr)] if tr else None,
                         "by_year": {}}
            years = {}
            for t, k, x in tr:
                years.setdefault(days[t][:4], []).append(x)
            res[name]["by_year"] = {y: {"n": len(v), "win_rate": float(np.mean(np.array(v) > 0)),
                                        "avg": float(np.mean(v))} for y, v in sorted(years.items())}
            for t, k, x in tr:
                all_trades.append([name, N, days[t], keys[k][0], keys[k][1], names[keys[k]],
                                   days[t + 1], days[t + N], round(x * 100, 2)])
        res["全市場(不挑股)"] = market_baseline(N, O, H, L, C, Cf, P, jump_cs, first_sig_t)
        if monthly_t < T - N - 1:
            res["全市場(月量同期間)"] = market_baseline(N, O, H, L, C, Cf, P, jump_cs, monthly_t)
        results[N] = res
        print(f"持有 {N} 天完成", flush=True)

    os.makedirs(a.out, exist_ok=True)
    meta = {"data_range": [days[0], days[-1]], "trading_days": T,
            "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes"),
            "rules": "訊號隔天開盤買、持有 N 個交易日收盤賣；手續費各 0.1425%、證交稅 0.3%；"
                     "價格未還原除權息"}
    with open(os.path.join(a.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": results}, f, ensure_ascii=False, indent=1)
    if a.trades:
        with gzip.open(os.path.join(a.out, "trades.csv.gz"), "wt", encoding="utf-8",
                       newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["strategy", "hold", "signal_date", "market", "code", "name",
                        "buy_date", "sell_date", "net_return_pct"])
            w.writerows(all_trades)

    pct = lambda x: "—" if x is None else f"{x * 100:.1f}%"
    lines = [f"# 回測結果（資料 {days[0]}～{days[-1]}，{T} 個交易日）", "",
             f"產生時間：{meta['generated_at']}。{meta['rules']}。",
             "爆量只在第一天上名單時進場；排除隔天一字漲停買不到、持有期間跳動超過 ±10.5%（沒還原的減資、分割）的交易。",
             "組合最大回檔：每天把資金平均分給持有中的訊號。全市場＝每檔每天都照同規則買，當對照組。", ""]
    for N, res in results.items():
        lines += [f"## 持有 {N} 個交易日", "",
                  "| 策略 | 筆數 | 勝率 | 平均報酬 | 中位數 | 組合最大回檔 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for name, r in res.items():
            if r is None:
                continue
            lines.append(f"| {name} | {r['signals']:,} | {pct(r['win_rate'])} | {pct(r['avg'])} | "
                         f"{pct(r['median'])} | {pct(r.get('mdd')) if 'mdd' in r else '—'} |")
        lines.append("")
    with open(os.path.join(a.out, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
