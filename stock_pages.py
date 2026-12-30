#!/usr/bin/env python3
"""個股籌碼頁的資料：每檔上市、上櫃普通股寫一個 site/stock/data/代號.json，加一份搜尋用的 site/stock/list.json。

每檔放（欄位用陣列，日線約三年）：
  k   日線 t（YYYYMMDD）、o、h、l、c、v（張）
  f/i/d   外資、投信、自營商買賣超（張），和日線同一個位置；沒資料是 null
  mb/sb   融資餘額、融券餘額（張）
  tdcc    集保每週 [日期, 股東人數, 400張以上%, 1000張以上%]
  rev     月營收 [年月, 營收(千元), 月增%, 年增%]（最近 5 年）
  ts      庫藏股每次買回
  cb      還在交易的可轉債
價格是當天實際成交價，沒有除權息還原。
分點（主力、買賣超前 15 名、地緣分點、勝率最高分點）要付費資料，這裡沒有；
以後有分點資料時，寫進 br 欄位（格式見 BRANCH_NOTE），網頁會自動顯示。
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

BRANCH_NOTE = "br: {日期: [[分點名稱, 買進張, 賣出張], ...]}（尚未接資料）"
FILE_TAG = {"上市": "twse", "上櫃": "tpex"}


def _f(x):
    try:
        return float(x) if x not in ("", None) else None
    except ValueError:
        return None


def _i(x, div=1):
    v = _f(x)
    return None if v is None else int(round(v / div))


def _gz(path):
    if not os.path.exists(path):
        return []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _ok(c):
    return len(c) == 4 and c.isdigit() and c[0] != "0"


def main(argv=None):
    ap = argparse.ArgumentParser(description="寫個股籌碼頁的資料")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    ap.add_argument("--days", type=int, default=750)
    ap.add_argument("--months", type=int, default=60)
    a = ap.parse_args(argv)

    st = Store(a.data)
    days = st.trading_days(dt.date(2100, 1, 1), a.days)
    if not days:
        print("個股頁：沒有行情資料。")
        return 1
    last = days[-1]
    info = {}
    if os.path.exists(os.path.join(a.data, "industry.csv")):
        with open(os.path.join(a.data, "industry.csv"), encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                info[r["code"]] = r

    codes = {}
    for m in MARKETS:
        for r in _gz(st._day_path(last, m)):
            if _ok(r["code"]):
                codes[r["code"]] = (m, r["name"])
    S = {c: {"t": [], "o": [], "h": [], "l": [], "c": [], "v": [], "f": [], "i": [], "d": [], "mb": [], "sb": []}
         for c in codes}

    for d in days:
        ymd = int(d.replace("-", ""))
        for m in MARKETS:
            rows = [r for r in _gz(st._day_path(d, m)) if r["code"] in S and codes[r["code"]][0] == m]
            if not rows:
                continue
            ins = {r["code"]: r for r in _gz(os.path.join(a.data, "insti", d[:4], f"{d}_{FILE_TAG[m]}.csv.gz"))}
            mar = {r["code"]: r for r in _gz(os.path.join(a.data, "margin", d[:4], f"{d}_{FILE_TAG[m]}.csv.gz"))}
            for r in rows:
                cl = _f(r["close"])
                if cl is None:
                    continue
                s = S[r["code"]]
                s["t"].append(ymd)
                for k in ("open", "high", "low"):
                    s[k[0]].append(round(_f(r[k]) or cl, 2))
                s["c"].append(round(cl, 2))
                s["v"].append(_i(r["volume"], 1000) or 0)
                q = ins.get(r["code"], {})
                s["f"].append(_i(q.get("foreign"), 1000))
                s["i"].append(_i(q.get("trust"), 1000))
                s["d"].append(_i(q.get("dealer"), 1000))
                g = mar.get(r["code"], {})
                s["mb"].append(_i(g.get("mbal")))
                s["sb"].append(_i(g.get("sbal")))

    # 集保（每週）
    tdcc = {c: [] for c in codes}
    troot = os.path.join(a.data, "tdcc")
    files = sorted(os.path.join(dp, fn) for dp, _, fs in os.walk(troot) for fn in fs if fn.endswith(".csv.gz"))
    for p in files:
        ymd = int(os.path.basename(p)[:8])
        for r in _gz(p):
            if r["code"] in tdcc:
                tdcc[r["code"]].append([ymd, _i(r["holders"]), _f(r["p400"]), _f(r["p1000"]), _i(r["shares"])])

    # 月營收
    rev = {c: [] for c in codes}
    rroot = os.path.join(a.data, "revenue")
    months = sorted(fn[:7] for fn in os.listdir(rroot) if fn.endswith(".csv"))[-a.months:] \
        if os.path.isdir(rroot) else []
    for ym in months:
        with open(os.path.join(rroot, f"{ym}.csv"), encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["code"] in rev:
                    rev[r["code"]].append([int(ym.replace("-", "")), _i(r["rev"]), _f(r["mom"]), _f(r["yoy"])])

    # 庫藏股
    ts = {}
    tp = os.path.join(a.data, "treasury.csv")
    if os.path.exists(tp):
        with open(tp, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                ts.setdefault(r["code"], []).append(
                    [r["board_date"], r["purpose"], _i(r["plan_shares"]), _f(r["price_lo"]), _f(r["price_hi"]),
                     r["start"], r["end"], r["finished"], _i(r["bought"]), _f(r["pct_plan"]), _f(r["avg_price"])])

    # 可轉債：最新一天的資訊看板，還沒到期、沒終止櫃買的
    cbs = {}
    broot = os.path.join(a.data, "cb", "board")
    issue = {}
    ip = os.path.join(a.data, "cb", "issue.csv")
    if os.path.exists(ip):
        with open(ip, encoding="utf-8", newline="") as f:
            issue = {r["code"]: r for r in csv.DictReader(f)}
    bfiles = sorted(os.path.join(dp, fn) for dp, _, fs in os.walk(broot) for fn in fs if fn.endswith(".csv.gz")) \
        if os.path.isdir(broot) else []
    if bfiles:
        today = dt.date.today().isoformat()
        for r in _gz(bfiles[-1]):
            iss = issue.get(r["code"], {})
            stock = iss.get("issuer") or r["code"][:4]
            mat = iss.get("maturity") or r.get("conv_end") or ""
            if stock not in codes or (r.get("end_date") and r["end_date"] <= today) or (mat and mat < today):
                continue
            cbs.setdefault(stock, []).append([r["code"], r["name"], _f(r["conv_price"]), _i(r.get("balance")),
                                              iss.get("list_date") or iss.get("issue_date") or "", mat,
                                              iss.get("put_date", ""), r.get("call_start", "")])

    out = os.path.join(a.site, "stock", "data")
    os.makedirs(out, exist_ok=True)
    lst = []
    for c, (m, name) in sorted(codes.items()):
        s = S[c]
        if not s["t"]:
            continue
        inf = info.get(c, {})
        cap = _f(inf.get("capital"))
        doc = {"code": c, "name": name, "market": m, "industry": inf.get("industry", ""),
               "shares": int(cap / 10) if cap else None, "updated": last,
               "k": {k: s[k] for k in ("t", "o", "h", "l", "c", "v")},
               "f": s["f"], "i": s["i"], "d": s["d"], "mb": s["mb"], "sb": s["sb"],
               "tdcc": tdcc.get(c, []), "rev": rev.get(c, []), "ts": ts.get(c, []), "cb": cbs.get(c, [])}
        for k in ("f", "i", "d", "mb", "sb"):  # 整段都沒資料就不放
            if all(v is None for v in doc[k]):
                doc[k] = []
        with open(os.path.join(out, f"{c}.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        lst.append([c, name, m, inf.get("industry", "")])
    with open(os.path.join(a.site, "stock", "list.json"), "w", encoding="utf-8") as f:
        json.dump({"updated": last, "stocks": lst}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"個股頁：寫了 {len(lst)} 檔（日線 {days[0]}～{last}）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
