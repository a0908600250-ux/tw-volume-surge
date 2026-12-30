#!/usr/bin/env python3
"""個股籌碼頁要用的免費資料：融資融券、集保股權分散、月營收、庫藏股。

    python chips.py margin                       # 融資融券：補最近 15 個交易日缺的
    python chips.py margin --backfill --years 3 --minutes 60
    python chips.py tdcc                         # 集保：抓最新一週（集保結算所開放資料，每週五更新）
    python chips.py tdcc-hist --weeks 52 --minutes 60   # 集保：往回補（每檔每週查一次，很慢，分批）
    python chips.py revenue                      # 月營收：重抓最近 2 個月（公司到 10 號前陸續公布）
    python chips.py revenue --months 60          # 月營收：補最近 5 年缺的月份
    python chips.py treasury                     # 庫藏股：近 3 年董事會決議的買回（整份重抓）

存放位置：
    data/margin/年/日期_twse.csv.gz  code, mbuy, msell, mbal, sbuy, ssell, sbal   （單位：張）
    data/margin/calendar.csv
    data/tdcc/年/日期.csv.gz         code, holders, p400, p1000, shares          （p400：持股 400 張以上的比例 %）
    data/revenue/年-月.csv           code, rev, mom, yoy                          （rev 單位：千元）
    data/treasury.csv                庫藏股每一次買回

證交所、櫃買、公開資訊觀測站、集保都只從 GitHub 主機抓，請求之間停 3 秒。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import html
import http.cookiejar
import io
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import update
from update import HEADERS, TW_TZ, Store, _get_json, _num, _tables

GAP = update.REQUEST_GAP_SEC


def _ok_code(c):
    c = str(c).strip()
    return len(c) == 4 and c.isdigit() and c[0] != "0"


def _write_gz(path, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
            gz.write(buf.getvalue().encode("utf-8"))


def _read_gz(path):
    if not os.path.exists(path):
        return {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return {r["code"]: r for r in csv.DictReader(f)}


def _get_text(url, data=None, enc="utf-8", retries=4, opener=None, timeout=60):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=HEADERS)
            with (opener.open(req, timeout=timeout) if opener else
                  urllib.request.urlopen(req, timeout=timeout)) as r:
                return r.read().decode(enc, errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(GAP * (i + 2))
    raise RuntimeError(f"下載失敗：{url}：{last}")


def _cells(tr):
    out = []
    for m in re.finditer(r"<t[dh][^>]*>(.*?)(?=<t[dh][\s>]|</tr|$)", tr, re.S | re.I):
        s = re.sub(r"<[^>]+>", " ", m.group(1))
        out.append(html.unescape(s).replace("\xa0", " ").strip())
    return out


def _rows(page):
    return [_cells(tr) for tr in re.split(r"<tr[^>]*>", page, flags=re.I)[1:]]


# ---------------------------------------------------------------- 融資融券
MARGIN_TWSE = ("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={ymd}"
               "&selectType=ALL&response=json")
MARGIN_TPEX = ("https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php"
               "?l=zh-tw&o=json&d={roc}/{m:02d}/{d:02d}")
M_FIELDS = ["code", "mbuy", "msell", "mbal", "sbuy", "ssell", "sbal"]
TAG = {"上市": "twse", "上櫃": "tpex"}


def parse_margin(data, market):
    out = {}
    for fields, rows in _tables(data or {}):
        f = [str(x).replace(" ", "") for x in fields]
        if not f or f[0] != "代號":
            continue
        if market == "上市" and len(f) >= 13:
            pos = {"mbuy": 2, "msell": 3, "mbal": 6, "sbuy": 8, "ssell": 9, "sbal": 12}
        elif market == "上櫃" and "資餘額" in f and "券餘額" in f:
            pos = {"mbuy": f.index("資買"), "msell": f.index("資賣"), "mbal": f.index("資餘額"),
                   "sbuy": f.index("券買"), "ssell": f.index("券賣"), "sbal": f.index("券餘額")}
        else:
            continue
        for r in rows:
            if not _ok_code(r[0]):
                continue
            out[str(r[0]).strip()] = {k: _num(r[i]) for k, i in pos.items()}
    return out


def fetch_margin(market, day):
    if market == "上市":
        data = _get_json(MARGIN_TWSE.format(ymd=day.strftime("%Y%m%d")))
    else:
        data = _get_json(MARGIN_TPEX.format(roc=day.year - 1911, m=day.month, d=day.day))
    time.sleep(GAP)
    return parse_margin(data, market)


class DayStore:
    """一天一個檔、加一份 calendar.csv 記抓過哪些天（跟三大法人的做法一樣）。"""

    def __init__(self, root, fields):
        self.root, self.fields = root, fields
        self.cal_path = os.path.join(root, "calendar.csv")
        self.cal = {}
        if os.path.exists(self.cal_path):
            with open(self.cal_path, encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    self.cal[(r["date"], r["market"])] = int(r["rows"])

    def path(self, d, market):
        return os.path.join(self.root, d[:4], f"{d}_{TAG[market]}.csv.gz")

    def save(self, d, market, rows):
        if rows:
            _write_gz(self.path(d, market), self.fields,
                      [[c] + ["" if rows[c].get(k) is None else int(rows[c][k]) for k in self.fields[1:]]
                       for c in sorted(rows)])
        self.cal[(d, market)] = len(rows)
        tmp = self.cal_path + ".tmp"
        os.makedirs(self.root, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["date", "market", "rows"])
            for (dd, m), n in sorted(self.cal.items()):
                w.writerow([dd, m, n])
        os.replace(tmp, self.cal_path)

    def load(self, d, market):
        return _read_gz(self.path(d, market))


def run_margin(a):
    t0 = time.monotonic()
    st = Store(a.data)
    ms = DayStore(os.path.join(a.data, "margin"), M_FIELDS)
    if a.backfill:
        since = (dt.date.today() - dt.timedelta(days=int(365.25 * a.years))).isoformat()
        days = [d for d in st.trading_days(dt.date(2100, 1, 1), 100000) if d >= since]
    else:
        days = st.trading_days(dt.date(2100, 1, 1), 15)
    items = sorted({(d, m) for d in days for m in ("上市", "上櫃")
                    if (d, m) not in ms.cal and st.cal.get((d, m), (0,))[0] > 0}, reverse=True)
    dl = sorted({d for d, _ in items}, reverse=True)
    print(f"融資融券：要抓 {len(items)} 筆（{len(dl)} 天）", flush=True)
    pool = ThreadPoolExecutor(max_workers=2)
    done, empty = 0, 0
    for d in dl:
        if time.monotonic() - t0 > a.minutes * 60:
            print("時間到，下次接著補。")
            break
        day = dt.date.fromisoformat(d)
        futs = {m: pool.submit(fetch_margin, m, day) for m in ("上市", "上櫃") if (d, m) in items}
        got = {}
        for m, fu in futs.items():
            try:
                got[m] = fu.result()
            except RuntimeError as e:
                print(f"  {d} {m} 抓不到，下次再試：{e}", flush=True)
        for m, rows in got.items():
            if rows or day < dt.datetime.now(TW_TZ).date() - dt.timedelta(days=7):
                ms.save(d, m, rows)
        empty = empty + 1 if got and not any(got.values()) else 0
        if empty >= 10:
            print("連續 10 天都沒資料，可能是網址或格式變了，先停下來。")
            break
        done += 1
        if done % 20 == 0 or not a.backfill:
            print(f"  {d}  上市 {len(got.get('上市') or {})}  上櫃 {len(got.get('上櫃') or {})}", flush=True)
    pool.shutdown(wait=False, cancel_futures=True)
    have = sorted(d for (d, m), n in ms.cal.items() if m == "上市" and n > 0)
    print(f"融資融券：這次抓了 {done} 天，共 {len(have)} 天" + (f"（{have[0]}～{have[-1]}）" if have else ""))
    return 0


# ---------------------------------------------------------------- 集保股權分散
TDCC_OPEN = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
TDCC_QRY = "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock"
T_FIELDS = ["code", "holders", "p400", "p1000", "shares"]


def tdcc_path(root, ymd):
    return os.path.join(root, "tdcc", ymd[:4], f"{ymd}.csv.gz")


def summarize_levels(levels):
    """levels：{分級: (人數, 股數, 比例)}。分級 12～15 是 400 張以上，15 是 1000 張以上，17 是合計。"""
    tot = levels.get(17)
    if not tot:
        return None
    p400 = sum(levels.get(k, (0, 0, 0))[2] for k in (12, 13, 14, 15))
    return {"holders": int(tot[0]), "p400": round(p400, 2), "p1000": round(levels.get(15, (0, 0, 0))[2], 2),
            "shares": int(tot[1])}


def save_tdcc(root, ymd, by_code):
    _write_gz(tdcc_path(root, ymd), T_FIELDS,
              [[c, r["holders"], r["p400"], r["p1000"], r["shares"]] for c, r in sorted(by_code.items())])


def run_tdcc(a):
    text = _get_text(TDCC_OPEN, timeout=120)
    if not text:
        print("集保：開放資料抓不到。")
        return 2
    lv, ymd = {}, None
    for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))):
        if len(r) < 6 or not r[0].strip().isdigit():
            continue
        ymd, code = r[0].strip(), r[1].strip()
        if not _ok_code(code):
            continue
        try:
            lv.setdefault(code, {})[int(r[2])] = (float(r[3]), float(r[4]), float(r[5]))
        except ValueError:
            continue
    out = {c: s for c, s in ((c, summarize_levels(x)) for c, x in lv.items()) if s}
    if not ymd or len(out) < 500:
        print(f"集保：資料看起來不完整（{len(out)} 檔），先不存。")
        return 2
    path = tdcc_path(a.data, ymd)
    existed = os.path.exists(path)
    save_tdcc(a.data, ymd, out)
    print(f"集保：{ymd} 共 {len(out)} 檔" + ("（已有，覆蓋）" if existed else "（新的一週）"))
    return 0


class TdccSession:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.token, self.dates = None, []
        self.refresh()

    def refresh(self):
        page = _get_text(TDCC_QRY, opener=self.op)
        m = re.search(r'name="SYNCHRONIZER_TOKEN" value="([^"]+)"', page or "")
        self.token = m.group(1) if m else None
        self.dates = re.findall(r'<option value="(\d{8})"', page or "")
        if not self.token:
            raise RuntimeError("集保查詢頁格式看不懂（找不到 token）")

    def query(self, code, ymd):
        body = urllib.parse.urlencode({
            "SYNCHRONIZER_TOKEN": self.token, "SYNCHRONIZER_URI": "/portal/zh/smWeb/qryStock",
            "method": "submit", "firDate": self.dates[0] if self.dates else ymd, "scaDate": ymd,
            "sqlMethod": "StockNo", "stockNo": code, "stockName": ""}).encode()
        page = _get_text(TDCC_QRY, data=body, opener=self.op) or ""
        m = re.search(r'name="SYNCHRONIZER_TOKEN" value="([^"]+)"', page)
        if m:
            self.token = m.group(1)
        levels = {}
        for c in _rows(page):
            if len(c) >= 5 and c[0].isdigit() and 1 <= int(c[0]) <= 17:
                n = [_num(x) for x in c[2:5]]
                if None not in n:
                    levels[int(c[0])] = tuple(n)
        if 17 not in levels and len(levels) >= 15:  # 有的版本合計列沒有序號
            pass
        if 17 not in levels:
            for c in _rows(page):
                if c and c[0] in ("合計", "合　計") or (len(c) > 1 and c[1] in ("合計", "合　計")):
                    n = [_num(x) for x in c[-3:]]
                    if None not in n:
                        levels[17] = tuple(n)
        return summarize_levels(levels), page


def run_tdcc_hist(a):
    """往回補集保：查詢頁一次只能查一檔一週，所以從最近的週往回、每週把缺的股票補齊。"""
    t0 = time.monotonic()
    ses = TdccSession()
    weeks = ses.dates[: a.weeks]
    st = Store(a.data)
    last = st.trading_days(dt.date(2100, 1, 1), 1)
    codes = sorted({c for m in ("上市", "上櫃") for c in st.load_day(last[0], m) if _ok_code(c)}) if last else []
    if a.codes:
        codes = a.codes.split(",")
    print(f"集保補歷史：查詢頁有 {len(ses.dates)} 週，補最近 {len(weeks)} 週，{len(codes)} 檔", flush=True)
    n_req, n_ok, fails = 0, 0, 0
    for ymd in weeks:
        path = tdcc_path(a.data, ymd)
        have = {c: {k: r[k] for k in T_FIELDS[1:]} for c, r in _read_gz(path).items()}
        miss = [c for c in codes if c not in have]
        if not miss:
            continue
        print(f"  {ymd}：已有 {len(have)} 檔，缺 {len(miss)} 檔", flush=True)
        added = 0
        for code in miss:
            if time.monotonic() - t0 > a.minutes * 60:
                break
            try:
                s, page = ses.query(code, ymd)
            except RuntimeError as e:
                fails += 1
                print(f"    {code} 失敗：{e}", flush=True)
                if fails >= 20:
                    break
                ses.refresh()
                continue
            n_req += 1
            time.sleep(GAP)
            if s:
                have[code] = s
                added += 1
                n_ok += 1
            elif a.debug:
                print(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", page))[-3000:])
            if added and added % 200 == 0:
                save_tdcc(a.data, ymd, have)
                print(f"    {ymd} 已補 {added} 檔（共 {n_req} 次查詢）", flush=True)
        if added:
            save_tdcc(a.data, ymd, have)
        print(f"  {ymd}：這次補 {added} 檔", flush=True)
        if fails >= 20 or time.monotonic() - t0 > a.minutes * 60:
            break
        if n_req >= 30 and n_ok == 0:
            print("查了 30 次都沒有資料，可能是格式變了，先停下來。")
            break
    print(f"集保補歷史：查 {n_req} 次、成功 {n_ok} 次。")
    return 0


# ---------------------------------------------------------------- 月營收
REV_URL = "https://mopsov.twse.com.tw/nas/t21/{mk}/t21sc03_{roc}_{m}_{k}.html"
R_FIELDS = ["code", "rev", "mom", "yoy"]


def fetch_revenue(y, m):
    out = {}
    for mk in ("sii", "otc"):
        for k in (0, 1):  # 0：國內公司，1：外國公司（KY）
            page = _get_text(REV_URL.format(mk=mk, roc=y - 1911, m=m, k=k), enc="cp950")
            time.sleep(GAP)
            for c in _rows(page or ""):
                if len(c) >= 7 and _ok_code(c[0]):
                    rev = _num(c[2])
                    if rev is None:
                        continue
                    out[c[0]] = {"rev": int(rev), "mom": _num(c[5]), "yoy": _num(c[6])}
    return out


def run_revenue(a):
    root = os.path.join(a.data, "revenue")
    today = dt.datetime.now(TW_TZ).date()
    months = []
    y, m = today.year, today.month
    for i in range(a.months):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        months.append((y, m))
    got = 0
    for i, (y, m) in enumerate(months):
        path = os.path.join(root, f"{y}-{m:02d}.csv")
        recent = i < 2  # 最近兩個月：公司陸續公布，每天重抓
        if os.path.exists(path) and not recent:
            continue
        try:
            rows = fetch_revenue(y, m)
        except RuntimeError as e:
            print(f"  {y}-{m:02d} 抓不到：{e}", flush=True)
            continue
        if not rows:
            print(f"  {y}-{m:02d} 還沒有資料", flush=True)
            continue
        os.makedirs(root, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(R_FIELDS)
            for c in sorted(rows):
                r = rows[c]
                w.writerow([c, r["rev"], "" if r["mom"] is None else r["mom"],
                            "" if r["yoy"] is None else r["yoy"]])
        got += 1
        print(f"  {y}-{m:02d}：{len(rows)} 家", flush=True)
    print(f"月營收：更新 {got} 個月。")
    return 0


# ---------------------------------------------------------------- 庫藏股
TS_URL = "https://mopsov.twse.com.tw/mops/web/ajax_t35sc09"
TS_FIELDS = ["code", "name", "board_date", "purpose", "plan_shares", "price_lo", "price_hi",
             "start", "end", "finished", "bought", "cancelled", "pct_plan", "amount", "avg_price"]
PURPOSE = {"1": "轉讓股份予員工", "2": "股權轉換", "3": "維護公司信用及股東權益"}


def _roc(s):
    m = re.match(r"(\d{2,3})/(\d{1,2})/(\d{1,2})", s or "")
    if not m:
        return ""
    return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def run_treasury(a):
    today = dt.datetime.now(TW_TZ).date()
    start = today - dt.timedelta(days=int(365.25 * a.years))
    f = lambda d: f"{d.year - 1911}{d.month:02d}{d.day:02d}"  # noqa: E731
    body = (f"encodeURIComponent=1&step=1&firstin=1&off=1&TYPEK=all&d1={f(start)}&d2={f(today)}&RD=1"
            ).encode()
    page = _get_text(TS_URL, data=body, timeout=120)
    rows = []
    for c in _rows(page or ""):
        if len(c) < 17 or not c[0].isdigit() or not _ok_code(c[1]):
            continue
        n = lambda x: "" if _num(x) is None else _num(x)  # noqa: E731
        rows.append([c[1], c[2], _roc(c[3]), c[4], n(c[6]), n(c[7]), n(c[8]), _roc(c[9]), _roc(c[10]),
                     c[11], n(c[13]), n(c[14]), n(c[15]), n(c[16]), n(c[17]) if len(c) > 17 else ""])
    if not rows:
        print("庫藏股：沒有抓到資料（格式可能變了），保留舊檔。")
        return 2
    path = os.path.join(a.data, "treasury.csv")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(TS_FIELDS)
        w.writerows(sorted(rows, key=lambda r: (r[0], r[2])))
    print(f"庫藏股：{start}～{today} 決議的買回共 {len(rows)} 筆。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="個股籌碼頁的免費資料")
    ap.add_argument("what", choices=["margin", "tdcc", "tdcc-hist", "revenue", "treasury"])
    ap.add_argument("--data", default="data")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--years", type=float, default=3)
    ap.add_argument("--months", type=int, default=2)
    ap.add_argument("--weeks", type=int, default=52)
    ap.add_argument("--minutes", type=float, default=20)
    ap.add_argument("--codes", default="")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args(argv)
    fn = {"margin": run_margin, "tdcc": run_tdcc, "tdcc-hist": run_tdcc_hist,
          "revenue": run_revenue, "treasury": run_treasury}[a.what]
    return fn(a)


if __name__ == "__main__":
    sys.exit(main())
