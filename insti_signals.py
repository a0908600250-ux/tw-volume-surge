#!/usr/bin/env python3
"""三大法人買超訊號：回測勝率，並列出最近幾天符合的股票，寫成網頁用的 site/insti/data.json。

資料：data/daily（行情）＋ data/insti（insti.py 抓的外資、投信、自營商買賣超股數）。
訊號（都只在「第一天」符合時進場，連續好幾天符合只算一次；訊號日成交量要 ≥ 100 張）：
  投信連買3天、投信連買5天        投信連續 N 個交易日買超
  投信20天來首次買超              今天投信買超，前 20 個交易日投信都沒有買超
  外資連買5天                     外資（不含外資自營商）連續 5 個交易日買超
  外資投信同步連買3天             外資和投信連續 3 個交易日都買超
  三大法人同步買超                外資、投信、自營商同一天都買超
  法人買超≥成交量30%              三大法人合計買超股數 ÷ 當天成交股數 ≥ 30%
進出場和成本跟 backtest.py 一樣：訊號隔天開盤買，持有 N 個交易日收盤賣；手續費各 0.1425%、
證交稅 0.3%；排除一字漲停買不到、持有期間跳動超過 ±10.5%（沒還原的減資、分割）。
「停利+20%」跟 exit_rules.py 一樣：收盤 ≥ 買進價 ×1.2 就賣，最多抱 250 天。
對照組「全市場」：法人資料同一段期間，當天成交量 ≥ 100 張的每檔每天都照同樣規則買。價格沒有還原除權息。

    python insti_signals.py --site site          # 回測＋今天名單（約 1～2 分鐘）
    python insti_signals.py --site site --md backtest/insti.md
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import json
import os
import sys

import numpy as np

from backtest import JUMP, ffill, first_days, load, market_baseline, trades_for
from exit_rules import simulate
from insti import InstiStore
from update import MARKETS, TW_TZ, Store

HOLDS = [5, 10, 20, 60, 120, 250]
TP_RULE = {"cap": 250, "tp": 0.20}
MIN_LOTS = 100          # 訊號日成交量下限（張）
RATIO = 0.30            # 法人買超 ÷ 成交量
SIGNALS = [
    ("trust3", "投信連買3天", "投信連續 3 個交易日買超，第 3 天收盤後選出"),
    ("trust5", "投信連買5天", "投信連續 5 個交易日買超，第 5 天收盤後選出"),
    ("trust_first", "投信20天來首次買超", "今天投信買超，前 20 個交易日投信都沒有買超"),
    ("foreign5", "外資連買5天", "外資（不含外資自營商）連續 5 個交易日買超"),
    ("ft3", "外資投信同步連買3天", "外資和投信連續 3 個交易日都買超"),
    ("all3", "三大法人同步買超", "外資、投信、自營商同一天都買超"),
    ("ratio", "法人買超≥成交量30%", "三大法人合計買超股數 ÷ 當天成交股數 ≥ 30%"),
]


def load_insti(data_dir, days, keys):
    """回傳 F, TR, DE, TOT（股數，沒抓到的日子是 nan；有抓到但沒上榜的股票當 0）與每天每市場有沒有資料。"""
    ist = InstiStore(data_dir)
    idx = {k: i for i, k in enumerate(keys)}
    T, K = len(days), len(keys)
    arr = {n: np.full((T, K), np.nan) for n in ("foreign", "trust", "dealer", "total")}
    mk = np.array([MARKETS.index(m) for m, _ in keys])
    have = np.zeros((T, len(MARKETS)), dtype=bool)
    for t, d in enumerate(days):
        for mi, m in enumerate(MARKETS):
            v = ist.cal.get((d, m))
            if not v or v[0] <= 0:
                continue
            have[t, mi] = True
            cols = mk == mi
            for a in arr.values():
                a[t, cols] = 0.0
            for code, r in ist.load(d, m).items():
                k = idx.get((m, code))
                if k is None:
                    continue
                for n, a in arr.items():
                    x = r.get(n)
                    if x not in ("", None):
                        a[t, k] = float(x)
    return arr["foreign"], arr["trust"], arr["dealer"], arr["total"], have, mk


def streak(pos):
    """每天往回數連續為 True 的天數。"""
    out = np.zeros(pos.shape, dtype=np.int32)
    for t in range(len(pos)):
        out[t] = np.where(pos[t], (out[t - 1] if t else 0) + 1, 0)
    return out


def signals(F, TR, DE, TOT, V, P):
    with np.errstate(invalid="ignore", divide="ignore"):
        fpos, tpos, dpos = F > 0, TR > 0, DE > 0
        liquid = P & (V >= MIN_LOTS * 1000)
        ts, fs, fts = streak(tpos), streak(fpos), streak(fpos & tpos)
        # 前 20 天投信都沒買超：用「前 20 天裡投信有資料且買超的天數 = 0」，而且 20 天都有資料
        known = ~np.isnan(TR)
        c_pos = np.cumsum(np.vstack([np.zeros((1, TR.shape[1])), tpos]), axis=0)
        c_known = np.cumsum(np.vstack([np.zeros((1, TR.shape[1])), known]), axis=0)
        prior_pos = np.full(TR.shape, np.nan)
        prior_known = np.zeros(TR.shape)
        prior_pos[20:] = c_pos[20:-1] - c_pos[:-21]
        prior_known[20:] = c_known[20:-1] - c_known[:-21]
        ratio = np.where(V > 0, TOT / np.where(V > 0, V, 1), np.nan)
        sig = {
            "trust3": first_days(ts >= 3),
            "trust5": first_days(ts >= 5),
            "trust_first": tpos & (prior_pos == 0) & (prior_known == 20),
            "foreign5": first_days(fs >= 5),
            "ft3": first_days(fts >= 3),
            "all3": first_days(fpos & tpos & dpos),
            "ratio": first_days(ratio >= RATIO),
        }
    for k in sig:
        sig[k] = sig[k] & liquid
    return sig, {"ts": ts, "fs": fs, "ratio": ratio}


def summarize(r, years):
    if r.size == 0:
        return {"n": 0, "win": None, "avg": None, "med": None}
    out = {"n": int(r.size), "win": round(float((r > 0).mean()), 4),
           "avg": round(float(r.mean()), 4), "med": round(float(np.median(r)), 4)}
    if years is not None:
        by = {}
        for y in np.unique(years):
            m = years == y
            by[str(y)] = {"n": int(m.sum()), "win": round(float((r[m] > 0).mean()), 4),
                          "avg": round(float(r[m].mean()), 4)}
        out["years"] = by
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="三大法人買超訊號回測與名單")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    ap.add_argument("--md", help="另存回測表格（Markdown）")
    ap.add_argument("--keep", type=int, default=7, help="網頁保留最近幾天的名單")
    a = ap.parse_args(argv)

    st = Store(a.data)
    ist = InstiStore(a.data)
    insti_days = sorted(d for (d, m), (n, _) in ist.cal.items() if m == "上市" and n > 0)
    if len(insti_days) < 30:
        print(f"法人資料只有 {len(insti_days)} 天，先不算。")
        return 0
    start = insti_days[0]
    # 往前多讀 30 天行情，讓訊號第一天前面有資料
    all_days = st.trading_days(dt.date(2100, 1, 1), 10 ** 6)
    i0 = max(0, all_days.index(start) - 30) if start in all_days else 0
    print("讀取行情…", flush=True)
    days, keys, names, O, H, L, C, V, P = load(st, all_days[i0])
    T = len(days)
    print(f"行情 {T} 天（{days[0]}～{days[-1]}），法人 {len(insti_days)} 天（{start}～{insti_days[-1]}）",
          flush=True)
    F, TR, DE, TOT, have, mk = load_insti(a.data, days, keys)
    start_t = days.index(start)

    Cf = ffill(C)
    with np.errstate(divide="ignore", invalid="ignore"):
        jump = np.zeros(C.shape)
        both = ~np.isnan(C[1:]) & ~np.isnan(Cf[:-1])
        jump[1:] = (both & (np.abs(C[1:] / Cf[:-1] - 1) > JUMP)).astype(float)
        op_jump = ~np.isnan(O[1:]) & ~np.isnan(Cf[:-1]) & (np.abs(O[1:] / Cf[:-1] - 1) > JUMP)
        jump[1:] = np.maximum(jump[1:], op_jump)
    jump_cs = np.cumsum(jump, axis=0)
    year_of = np.array([int(d[:4]) for d in days])

    print("算訊號…", flush=True)
    sig, extra = signals(F, TR, DE, TOT, V, P)
    liquid = P & (V >= MIN_LOTS * 1000)   # 對照組也只算當天成交量 ≥ 100 張的，和訊號條件一樣

    stats = {}
    for N in HOLDS:
        res = {}
        for sid, _, _ in SIGNALS:
            tr, _sk = trades_for(sig[sid], N, O, H, L, C, Cf, jump_cs)
            r = np.array([x[2] for x in tr])
            yrs = np.array([year_of[x[0]] for x in tr]) if tr else None
            res[sid] = summarize(r, yrs)
        b = market_baseline(N, O, H, L, C, Cf, liquid, jump_cs, start_t)
        res["market"] = {"n": b["signals"], "win": round(b["win_rate"], 4), "avg": round(b["avg"], 4),
                         "med": round(b["median"], 4)} if b and b["signals"] else None
        stats[str(N)] = res
        print(f"持有 {N} 天完成", flush=True)

    sim = simulate(TP_RULE, O, H, L, C, Cf, jump_cs, None)
    if sim is not None:
        ret, eh, ok = sim
        n = ret.shape[0]
        res = {}
        for sid, _, _ in SIGNALS:
            m = sig[sid][:n] & ok
            r = ret[m].astype(np.float64)
            yrs = np.repeat(year_of[:n, None], m.shape[1], axis=1)[m]
            res[sid] = summarize(r, yrs)
            res[sid]["days"] = round(float(eh[m].mean()), 1) if r.size else None
        base = ok & liquid[:n]
        base[:start_t] = False
        rb = ret[base].astype(np.float64)
        res["market"] = summarize(rb, None)
        res["market"]["days"] = round(float(eh[base].mean()), 1) if rb.size else None
        stats["tp20"] = res
        print("停利+20% 完成", flush=True)

    # 最近幾天的名單
    ind = {}
    ip = os.path.join(a.data, "industry.csv")
    if os.path.exists(ip):
        with open(ip, encoding="utf-8", newline="") as f:
            ind = {r["code"]: r["industry"] for r in csv.DictReader(f)}
    lot = lambda x: None if np.isnan(x) else int(round(x / 1000))  # noqa: E731
    run_ts = [t for t in range(T) if have[t].all()][-a.keep:]
    runs = {}
    for t in run_ts:
        day = {}
        for sid, _, _ in SIGNALS:
            hits = []
            for k in np.where(sig[sid][t])[0]:
                m, code = keys[k]
                prev = Cf[t - 1, k] if t else np.nan
                chg = None if np.isnan(prev) or np.isnan(C[t, k]) else round((C[t, k] / prev - 1) * 100, 2)
                lo = max(0, t - 9)
                hits.append({
                    "code": code, "name": names[keys[k]], "market": m, "industry": ind.get(code, ""),
                    "close": None if np.isnan(C[t, k]) else float(C[t, k]), "chg": chg,
                    "vol": int(V[t, k] // 1000),
                    "f": lot(F[t, k]), "t": lot(TR[t, k]), "d": lot(DE[t, k]), "tot": lot(TOT[t, k]),
                    "ts": int(extra["ts"][t, k]), "fs": int(extra["fs"][t, k]),
                    "ratio": None if np.isnan(extra["ratio"][t, k]) else round(float(extra["ratio"][t, k]) * 100, 1),
                    "h": [[days[j][5:], lot(F[j, k]), lot(TR[j, k]), lot(DE[j, k])] for j in range(lo, t + 1)],
                })
            hits.sort(key=lambda h: -(h["tot"] or 0))
            day[sid] = hits
        runs[days[t]] = day

    meta = {"generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes"),
            "insti_range": [start, insti_days[-1]], "insti_days": len(insti_days),
            "price_last": days[-1], "min_lots": MIN_LOTS, "holds": HOLDS}
    out = {"meta": meta, "signals": [{"id": s, "name": n, "rule": r} for s, n, r in SIGNALS],
           "stats": stats, "runs": runs}
    os.makedirs(os.path.join(a.site, "insti"), exist_ok=True)
    with open(os.path.join(a.site, "insti", "data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    pct = lambda x: "—" if x is None else f"{x * 100:.1f}%"  # noqa: E731
    lines = [f"# 三大法人買超訊號回測（法人資料 {start}～{insti_days[-1]}，{len(insti_days)} 個交易日）", "",
             f"產生時間：{meta['generated_at']}。訊號隔天開盤買；手續費各 0.1425%、證交稅 0.3%；"
             f"訊號日成交量 ≥ {MIN_LOTS} 張；價格未還原除權息。", ""]
    for N, res in stats.items():
        title = "停利+20%（最多抱 250 天）" if N == "tp20" else f"持有 {N} 個交易日"
        lines += [f"## {title}", "", "| 訊號 | 筆數 | 勝率 | 平均報酬 | 中位數 |", "|---|---:|---:|---:|---:|"]
        for sid, name, _ in SIGNALS + [("market", "全市場(同期間)", "")]:
            r = res.get(sid)
            if r:
                lines.append(f"| {name} | {r['n']:,} | {pct(r['win'])} | {pct(r['avg'])} | {pct(r['med'])} |")
        lines.append("")
    text = "\n".join(lines)
    if a.md:
        os.makedirs(os.path.dirname(a.md) or ".", exist_ok=True)
        with open(a.md, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)
    last = runs[max(runs)] if runs else {}
    print("最近一天名單：" + "、".join(f"{n} {len(last.get(s, []))} 檔" for s, n, _ in SIGNALS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
