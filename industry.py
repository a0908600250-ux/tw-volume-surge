#!/usr/bin/env python3
"""每家公司的產業別和實收資本額，存成 data/industry.csv，再加進網頁用的 site/data.json、site/dimple.json。

產業別：證交所「本國上市、上櫃證券國際證券辨識號碼一覽表」。
資本額：證交所、櫃買中心開放資料的上市、上櫃公司基本資料（實收資本額，元）。
一週更新一次（--max-age-days 7）；抓不到時沿用上次存的檔案，不會讓排程失敗。

    python industry.py --site site
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.request

from update import HEADERS, TW_TZ

PAGES = {"上市": "https://isin.twse.com.tw/isin/C_public.jsp?strMode=2",
         "上櫃": "https://isin.twse.com.tw/isin/C_public.jsp?strMode=4"}
CAPITAL = {"上市": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
           "上櫃": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"}
ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
TAG = re.compile(r"<[^>]+>")


def _text(s: str) -> str:
    return html.unescape(TAG.sub("", s)).replace("\u3000", " ").strip()


def parse(page: str):
    """{代號: (名稱, 產業別)}；只留 4 碼、非 0 開頭的普通股，和選股程式一致。"""
    out, head = {}, None
    for row in ROW.findall(page):
        cells = [_text(c) for c in CELL.findall(row)]
        if not cells:
            continue
        if head is None:
            if any("產業別" in c for c in cells):
                head = {name: i for i, name in enumerate(cells)}
            continue
        ind_i = next((i for n, i in head.items() if "產業別" in n), None)
        if ind_i is None or len(cells) <= ind_i:
            continue
        first = cells[0].split(None, 1)
        if len(first) != 2:
            continue
        code, name = first
        if len(code) == 4 and code.isdigit() and code[0] != "0" and cells[ind_i]:
            out[code] = (name.strip(), cells[ind_i])
    return out


def parse_capital(text: str):
    """{代號: 實收資本額(元)}；欄位名稱中英文都試。"""
    out = {}
    for r in json.loads(text or "[]"):
        if not isinstance(r, dict):
            continue
        code = next((str(v).strip() for k, v in r.items()
                     if k in ("公司代號", "SecuritiesCompanyCode", "CompanyCode", "Code")), "")
        cap = next((v for k, v in r.items() if "實收資本額" in k or "paidin" in k.lower().replace("-", "")
                    or k.lower() in ("capital", "paidincapital")), None)
        try:
            cap = float(str(cap).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if code and cap > 0:
            out[code] = cap
    return out


def fetch(url: str, retries: int = 3) -> str:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
            for enc in ("cp950", "big5", "utf-8"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("cp950", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"下載失敗：{url}：{last}")


def load(path: str):
    """{代號: (產業別, 資本額元或 None)}、更新日期；舊檔沒有資本額欄時日期回 None，下次會重抓。"""
    if not os.path.exists(path):
        return {}, None
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    when = rows[0]["updated"] if rows and "capital" in rows[0] else None
    return {r["code"]: (r["industry"], float(r["capital"]) if r.get("capital") else None) for r in rows}, when


def refresh(path: str, max_age_days: float, fetcher=fetch, log=print):
    table, when = load(path)
    today = dt.datetime.now(TW_TZ).date()
    if when and (today - dt.date.fromisoformat(when)).days < max_age_days and table:
        return table
    new = {}
    try:
        for market, url in PAGES.items():
            rows = parse(fetcher(url))
            if len(rows) < 100:  # 格式變了或沒抓到，不要蓋掉舊資料
                raise RuntimeError(f"{market} 只讀到 {len(rows)} 家，格式可能變了")
            for code, (name, ind) in rows.items():
                new[code] = [name, market, ind, ""]
            time.sleep(3)
    except RuntimeError as e:
        log(f"產業別：這次沒更新（{e}），沿用 {when or '舊'} 的資料。")
        return table
    caps = {}
    for market, url in CAPITAL.items():
        try:
            got = parse_capital(fetcher(url))
        except (RuntimeError, ValueError) as e:
            log(f"資本額：{market} 沒抓到（{e}）")
            got = {}
        log(f"資本額：{market} 讀到 {len(got)} 家")
        caps.update(got)
        time.sleep(3)
    for code, row in new.items():
        cap = caps.get(code) or (table.get(code, (None, None))[1])  # 沒抓到就沿用舊值
        row[3] = "" if cap is None else f"{cap:.0f}"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["code", "name", "market", "industry", "capital", "updated"])
        for code in sorted(new):
            w.writerow([code, *new[code], today.isoformat()])
    os.replace(path + ".tmp", path)
    log(f"產業別：更新 {len(new)} 家，其中 {sum(1 for v in new.values() if v[3])} 家有資本額。")
    return {c: (v[2], float(v[3]) if v[3] else None) for c, v in new.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description="把產業別加進網頁資料")
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site")
    ap.add_argument("--max-age-days", type=float, default=7)
    a = ap.parse_args(argv)
    table = refresh(os.path.join(a.data, "industry.csv"), a.max_age_days)
    for fn in ("data.json", "dimple.json", "monthly.json"):
        path = os.path.join(a.site, fn)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        for hits in d.get("runs", {}).values():
            for h in hits:
                ind, cap = table.get(h["code"], ("", None))
                h["industry"] = ind
                h["capital_e"] = None if cap is None else round(cap / 1e8, 2)  # 億元
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
