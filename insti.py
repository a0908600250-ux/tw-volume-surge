#!/usr/bin/env python3
"""三大法人每日買賣超：抓上市（證交所 T86）、上櫃（櫃買）每檔股票的外資、投信、自營商買賣超股數，
存成 data/insti/年/日期_twse.csv.gz、日期_tpex.csv.gz（欄位 code, foreign, trust, dealer, total，單位：股）。

只抓 data/calendar.csv 裡有行情的交易日，所以不用另外判斷休市。抓過的日子記在
data/insti/calendar.csv，不會重抓。

    python insti.py                     # 每日：補最近 15 個交易日缺的
    python insti.py --backfill --minutes 140   # 往回補，最舊補到行情資料的第一天
    python insti.py --probe 2026-12-29 2017-06-01   # 印出原始欄位，看格式用
外資＝外資及陸資（不含外資自營商）；自營商＝自行買賣＋避險合計。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import update
from update import TW_TZ, Store, _get_json, _num, _tables

T86_URL = ("https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999"
           "&response=json")
TPEX_URLS = [
    "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={y}/{m:02d}/{d:02d}"
    "&id=&response=json",
    "https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php"
    "?l=zh-tw&o=json&se=EW&t=D&d={roc}/{m:02d}/{d:02d}",
]
FIELDS = ["code", "foreign", "trust", "dealer", "total"]
TAG = {"上市": "twse", "上櫃": "tpex"}
# 櫃買舊網址的 aaData 沒有欄位名稱，照欄數對應位置（代號、名稱之後的欄位）
TPEX_POS = {
    24: {"foreign": 4, "trust": 13, "dealer": 22, "total": 23},   # 2018 起：外資分不含/含外資自營商
    16: {"foreign": 4, "trust": 7, "dealer": 8, "total": 15},     # 2018 前：外資、投信、自營合計、自行、避險
}


def _clean(s):
    return (str(s).replace(" ", "").replace("\u3000", "").replace("<br>", "")
            .replace("淨買", "買賣超"))  # 櫃買舊格式叫「淨買股數」


def _pick(fields):
    """依欄位名稱找出 外資/投信/自營商/合計 的買賣超欄。找不到回傳 None。"""
    f = [_clean(x) for x in fields]

    def find(cond):
        for i, n in enumerate(f):
            if "買賣超" in n and cond(n):
                return i
        return None

    idx = {
        "foreign": find(lambda n: ("外資" in n or "外陸資" in n) and "不含" in n)
        if any("不含" in n for n in f) else
        find(lambda n: ("外資" in n or "外陸資" in n) and "自營商" not in n),
        "trust": find(lambda n: "投信" in n),
        "dealer": find(lambda n: n.startswith("自營商") and "自行" not in n and "避險" not in n
                       and "外資" not in n),
        "total": find(lambda n: "三大法人" in n),
    }
    if idx["dealer"] is None:  # 只有分開的自行買賣、避險
        a = find(lambda n: "自營商" in n and "自行" in n)
        b = find(lambda n: "自營商" in n and "避險" in n)
        if a is not None and b is not None:
            idx["dealer"] = (a, b)
    if idx["foreign"] is None or idx["trust"] is None:
        return None
    return idx


def _val(r, i):
    if i is None:
        return None
    if isinstance(i, tuple):
        xs = [_val(r, j) for j in i]
        return None if any(x is None for x in xs) else sum(xs)
    return _num(r[i]) if i < len(r) else None


def parse(data, code_keys=("證券代號", "代號")):
    out = {}
    for fields, rows in _tables(data or {}):
        f = [_clean(x) for x in fields]
        ci = next((i for i, n in enumerate(f) if any(k == n or n.startswith(k) for k in code_keys)), None)
        idx = _pick(fields)
        if ci is None or idx is None:
            continue
        for r in rows:
            code = str(r[ci]).strip().strip('="') if ci < len(r) else ""
            if not (len(code) == 4 and code.isdigit() and code[0] != "0"):
                continue
            rec = {k: _val(r, i) for k, i in idx.items()}
            if rec["total"] is None and None not in (rec["foreign"], rec["trust"], rec["dealer"]):
                rec["total"] = rec["foreign"] + rec["trust"] + rec["dealer"]
            out[code] = rec
    if out:
        return out
    rows = (data or {}).get("aaData")
    if not rows:
        for t in (data or {}).get("tables") or []:
            if isinstance(t, dict) and t.get("data"):
                rows = t["data"]
                break
    if rows:
        pos = TPEX_POS.get(len(rows[0]))
        if pos:
            for r in rows:
                code = str(r[0]).strip()
                if not (len(code) == 4 and code.isdigit() and code[0] != "0"):
                    continue
                out[code] = {k: _num(r[i]) for k, i in pos.items()}
    return out


def fetch(market, day: dt.date):
    if market == "上市":
        data = _get_json(T86_URL.format(ymd=day.strftime("%Y%m%d")))
        time.sleep(update.REQUEST_GAP_SEC)
        return parse(data)
    for u in TPEX_URLS:
        data = _get_json(u.format(y=day.year, m=day.month, d=day.day, roc=day.year - 1911))
        time.sleep(update.REQUEST_GAP_SEC)
        rows = parse(data)
        if rows:
            return rows
    return {}


class InstiStore:
    def __init__(self, root="data"):
        self.root = os.path.join(root, "insti")
        self.cal_path = os.path.join(self.root, "calendar.csv")
        self.cal = {}
        if os.path.exists(self.cal_path):
            with open(self.cal_path, encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    self.cal[(r["date"], r["market"])] = (int(r["rows"]), r["fetched_at"])

    def path(self, d, market):
        return os.path.join(self.root, d[:4], f"{d}_{TAG[market]}.csv.gz")

    def has(self, d, market):
        return (d, market) in self.cal

    def save(self, d, market, rows):
        if rows:
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(FIELDS)
            for code in sorted(rows):
                r = rows[code]
                w.writerow([code] + ["" if r.get(k) is None else int(r[k]) for k in FIELDS[1:]])
            p = self.path(d, market)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
                    gz.write(buf.getvalue().encode("utf-8"))
        self.cal[(d, market)] = (len(rows), dt.datetime.now(TW_TZ).isoformat(timespec="seconds"))
        os.makedirs(self.root, exist_ok=True)
        tmp = self.cal_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["date", "market", "rows", "fetched_at"])
            for (dd, m), (n, at) in sorted(self.cal.items()):
                w.writerow([dd, m, n, at])
        os.replace(tmp, self.cal_path)

    def load(self, d, market):
        p = self.path(d, market)
        if not os.path.exists(p):
            return {}
        with gzip.open(p, "rt", encoding="utf-8", newline="") as f:
            return {r["code"]: r for r in csv.DictReader(f)}


def todo(st: Store, ist: InstiStore):
    """行情有、法人還沒抓的 (日期, 市場)，新的在前。"""
    out = []
    for (d, m), (n, _) in st.cal.items():
        if n > 0 and not ist.has(d, m):
            out.append((d, m))
    out.sort(reverse=True)
    return out


def run(a):
    t0 = time.monotonic()
    st, ist = Store(a.data), InstiStore(a.data)
    items = todo(st, ist)
    if a.since:
        items = [x for x in items if x[0] >= a.since]
    if a.until:
        items = [x for x in items if x[0] <= a.until]
    if not a.backfill:
        recent = set(st.trading_days(dt.date(2100, 1, 1), 15))
        items = [x for x in items if x[0] in recent]
    days = sorted({d for d, _ in items}, reverse=True)
    print(f"要抓 {len(items)} 筆（{len(days)} 天）" + (f"，從 {days[0]} 往回" if days else ""), flush=True)
    pool = ThreadPoolExecutor(max_workers=2)
    done, empty_streak, secs = 0, 0, []
    for d in days:
        if time.monotonic() - t0 > a.minutes * 60:
            print("時間到，下次接著補。")
            break
        day = dt.date.fromisoformat(d)
        t1 = time.monotonic()
        futs = {m: pool.submit(fetch, m, day) for m in ("上市", "上櫃") if (d, m) in items}
        got = {}
        for m, fu in futs.items():
            try:
                got[m] = fu.result()
            except RuntimeError as e:
                print(f"  {d} {m} 抓不到，下次再試：{e}", flush=True)
        for m, rows in got.items():
            if rows:
                ist.save(d, m, rows)
            elif day < dt.datetime.now(TW_TZ).date() - dt.timedelta(days=7):
                ist.save(d, m, {})  # 一週前還沒有資料，記 0 筆，不再重抓
                print(f"  {d} {m} 沒有資料（記 0 筆）", flush=True)
            else:
                print(f"  {d} {m} 還沒有資料，下次再試", flush=True)
        if got and not any(got.values()):
            empty_streak += 1
            if empty_streak >= 10:
                print("連續 10 天都沒資料，可能是網址或格式變了，先停下來。")
                break
        else:
            empty_streak = 0
        done += 1
        secs.append(time.monotonic() - t1)
        if done % 20 == 0 or not a.backfill:
            print(f"  {d}  上市 {len(got.get('上市') or {})}  上櫃 {len(got.get('上櫃') or {})}"
                  f"（平均每天 {sum(secs) / len(secs):.0f} 秒）", flush=True)
    pool.shutdown(wait=False, cancel_futures=True)
    have = sorted(d for (d, m), (n, _) in ist.cal.items() if m == "上市" and n > 0)
    print(f"這次抓了 {done} 天。法人資料共 {len(have)} 天"
          + (f"（{have[0]}～{have[-1]}）" if have else "") + "。")
    return 0


def probe(dates):
    for s in dates:
        day = dt.date.fromisoformat(s)
        urls = [("上市", T86_URL.format(ymd=day.strftime("%Y%m%d")))] + \
            [("上櫃", u.format(y=day.year, m=day.month, d=day.day, roc=day.year - 1911))
             for u in TPEX_URLS]
        for m, u in urls:
            try:
                data = _get_json(u, retries=2)
            except RuntimeError as e:
                print(f"== {s} {m} 失敗 {e}")
                continue
            time.sleep(update.REQUEST_GAP_SEC)
            print(f"== {s} {m} {u}")
            print("  keys:", list((data or {}).keys())[:20])
            for fields, rows in _tables(data or {}):
                print("  fields:", json.dumps(fields, ensure_ascii=False))
                for r in rows[:2]:
                    print("  row:", json.dumps(r, ensure_ascii=False))
            if (data or {}).get("tables"):
                for t in data["tables"]:
                    if isinstance(t, dict):
                        print("  table keys:", list(t.keys()), "title:", t.get("title"),
                              "groups:", json.dumps(t.get("groups"), ensure_ascii=False)[:300])
            rows = parse(data)
            sample = next(iter(rows.items())) if rows else None
            print(f"  parsed {len(rows)} 檔  例：{sample}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="三大法人每日買賣超")
    ap.add_argument("--data", default="data")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--since", help="只補這天以後（含）YYYY-MM-DD")
    ap.add_argument("--until", help="只補這天以前（含）YYYY-MM-DD")
    ap.add_argument("--probe", nargs="*")
    a = ap.parse_args(argv)
    if a.probe is not None:
        probe(a.probe)
        return 0
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
