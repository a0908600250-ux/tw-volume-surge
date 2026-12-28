#!/usr/bin/env python3
"""可轉債（CB）資料與每日兩份 CB 名單。

資料來源（櫃買中心，都是公開檔案）：
    每日行情   /storage/bond_zone/tradeinfo/cb/年/年月/RSta0113.日期-C.csv
               收市、開高低、筆數、單位（張）、金額；分「等價」「議價」兩列
    資訊看板   /storage/bond_zone/tradeinfo/cb/年/年月/RSdrs001.日期-C.csv
               轉換價格、賣回權、強制贖回、終止櫃檯買賣日、發行餘額、標的股價
    發行資料   /storage/bond_publish/ISSBD5_data.csv
               發行公司代號、發行日、到期日、掛牌日期、發行總額、目前餘額
存到專案：
    data/cb/quotes/年/日期.csv.gz   每日行情（每天一個，寫好不改）
    data/cb/board/年/日期.csv.gz    資訊看板
    data/cb/issue.csv               發行資料（每天覆蓋成最新）
    data/cb/hits/日期.csv           當天兩份名單
網頁：site/cb/cb.json

名單（成交量只算「等價」交易，單位是張）：
    1. 收盤創 20 日新高：今天收盤高於前 19 個交易日每一天有成交的收盤，今天量 ≥ 30 張，
       20 個交易日前就已掛牌。
    2. 溢價率排行：近 10 個交易日日均量 > 30 張，依溢價率由低到高。
    兩份都排除「即將下市」：終止櫃檯買賣日或到期日在 60 天內，或已公告強制贖回。
溢價率 = CB 價格 ÷ 轉換價值 − 1，轉換價值 = 標的股價 ÷ 轉換價格 × 100。
CB 價格用當天收盤；當天沒成交就用櫃買的參考價（標示「未成交」）。

用法：
    python cb.py --site site            # 補最近 40 個交易日的行情、選股、寫網頁資料
    python cb.py --no-update --site site
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import html
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

TW_TZ = dt.timezone(dt.timedelta(hours=8))
BASE = "https://www.tpex.org.tw"
QUOTE_URL = BASE + "/storage/bond_zone/tradeinfo/cb/{y}/{y}{m:02d}/RSta0113.{ymd}-C.csv"
BOARD_URL = BASE + "/storage/bond_zone/tradeinfo/cb/{y}/{y}{m:02d}/RSdrs001.{ymd}-C.csv"
ISSUE_URL = BASE + "/storage/bond_publish/ISSBD5_data.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (tw-volume-surge CB)", "Referer": BASE + "/"}
GAP = 1.5
ROOT = os.path.join("data", "cb")
KEEP_DAYS = 40          # 每日行情至少保留這麼多個交易日（20 日新高、10 日均量用）
HIGH_DAYS = 20
AVG_DAYS = 10
MIN_LOTS = 30
DELIST_DAYS = 60

Q_FIELDS = ["code", "name", "close", "change", "open", "high", "low", "trades", "lots", "amount",
            "avg", "ref", "nego_lots", "nego_amount"]
B_FIELDS = ["code", "name", "conv_start", "conv_end", "conv_price", "conv_price_eff",
            "put_start", "put_end", "put_price", "call_start", "call_end", "call_price",
            "end_date", "orig_amount", "balance", "ref_price", "stock_price",
            "halt_start", "halt_end", "coupon"]
I_FIELDS = ["code", "issuer", "issuer_name", "short_name", "issue_date", "maturity", "list_date",
            "issue_amount", "balance", "put_date", "put_price", "conv_price_at_issue", "secured"]


# ---------------------------------------------------------------- 下載與解析
class NotFound(Exception):
    pass


def http_get(url: str, retries: int = 4) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=60) as r:
                b = r.read()
            time.sleep(GAP)
            return b
        except urllib.error.HTTPError as e:
            if e.code == 404:
                time.sleep(GAP)
                raise NotFound(url) from e
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(GAP * (i + 2))
    raise RuntimeError(f"下載失敗：{url}：{last}")


def _s(x: str) -> str:
    return html.unescape(x).strip()


def _n(x: str):
    x = _s(x).replace(",", "").replace("+", "")
    if x in ("", "-", "--", "---", "除息", "除權"):
        return None
    try:
        return float(x)
    except ValueError:
        return None


def _d(x: str):
    """2026/12/28 → 2026-12-28；空白 → ''"""
    x = _s(x)
    if len(x) == 10 and x[4] == "/":
        return x.replace("/", "-")
    if len(x) == 8 and x.isdigit():
        return f"{x[:4]}-{x[4:6]}-{x[6:]}"
    return ""


def tpex_rows(raw: bytes):
    """櫃買 RS*.csv：每列開頭是 TITLE/DATADATE/HEADER/BODY…，只取 BODY。"""
    if raw.lstrip()[:1] == b"<":
        raise NotFound("拿到網頁不是資料檔")
    text = raw.decode("cp950", errors="replace")
    date, header, body = "", None, []
    for r in csv.reader(io.StringIO(text)):
        if not r:
            continue
        if r[0] == "DATADATE":
            date = r[1]
        elif r[0] == "HEADER":
            header = [_s(x) for x in r[1:]]
        elif r[0] == "BODY":
            body.append(r[1:])
    return date, header, body


def _check_date(date_text: str, day: dt.date):
    want = f"{day.year - 1911}年{day.month:02d}月{day.day:02d}日"
    if want not in date_text.replace(" ", ""):
        raise NotFound(f"檔案日期不對：{date_text}")


def parse_quotes(raw: bytes, day: dt.date):
    date, header, body = tpex_rows(raw)
    _check_date(date, day)
    if header[:4] != ["代號", "名稱", "交易", "收市"]:
        raise RuntimeError(f"行情表欄位變了：{header}")
    out, cur = {}, None
    for r in body:
        if len(r) < 15:
            continue
        code = _s(r[0])
        if code:
            cur = code
            out[cur] = {"code": cur, "name": _s(r[1]), "close": None, "change": None, "open": None,
                        "high": None, "low": None, "trades": 0, "lots": 0, "amount": 0, "avg": None,
                        "ref": None, "nego_lots": 0, "nego_amount": 0}
        if cur is None:
            continue
        o = out[cur]
        kind = _s(r[2])
        if kind == "等價":
            o.update(close=_n(r[3]), change=_n(r[4]), open=_n(r[5]), high=_n(r[6]), low=_n(r[7]),
                     trades=int(_n(r[8]) or 0), lots=int(_n(r[9]) or 0), amount=int(_n(r[10]) or 0),
                     avg=_n(r[11]), ref=_n(r[12]))
        elif kind == "議價":
            o.update(nego_lots=int(_n(r[9]) or 0), nego_amount=int(_n(r[10]) or 0))
    return out


def parse_board(raw: bytes, day: dt.date):
    date, header, body = tpex_rows(raw)
    _check_date(date, day)
    if not header or header[0] != "債券代碼" or "轉換價格" not in header:
        raise RuntimeError(f"資訊看板欄位變了：{header}")
    out = {}
    for r in body:
        if len(r) < 20 or not _s(r[0]):
            continue
        v = {"code": _s(r[0]), "name": _s(r[1]), "conv_start": _d(r[2]), "conv_end": _d(r[3]),
             "conv_price": _n(r[4]), "conv_price_eff": _d(r[5]), "put_start": _d(r[6]),
             "put_end": _d(r[7]), "put_price": _n(r[8]), "call_start": _d(r[9]), "call_end": _d(r[10]),
             "call_price": _n(r[11]), "end_date": _d(r[12]), "orig_amount": _n(r[13]),
             "balance": _n(r[14]), "ref_price": _n(r[15]), "stock_price": _n(r[16]),
             "halt_start": _d(r[17]), "halt_end": _d(r[18]), "coupon": _n(r[19])}
        out[v["code"]] = v
    return out


def parse_issue(raw: bytes):
    text = raw.decode("utf-8-sig", errors="replace")
    rd = csv.DictReader(io.StringIO(text))
    out = {}
    for r in rd:
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        code = r.get("債券代碼", "")
        if not code:
            continue
        out[code] = {"code": code, "issuer": r.get("機構代碼", ""), "issuer_name": r.get("機構名稱", ""),
                     "short_name": r.get("債券簡稱", ""), "issue_date": _d(r.get("發行日期", "")),
                     "maturity": _d(r.get("到期日期", "")), "list_date": _d(r.get("掛牌日期", "")),
                     "issue_amount": r.get("發行總額", ""), "balance": r.get("目前餘額", ""),
                     "put_date": _d(r.get("賣回權日期", "")), "put_price": r.get("賣回權價格", ""),
                     "conv_price_at_issue": r.get("發行時轉換價格", ""), "secured": r.get("有無擔保", "")}
    if len(out) < 50:
        raise RuntimeError(f"發行資料只有 {len(out)} 筆，可能格式變了")
    return out


# ---------------------------------------------------------------- 存檔
def _path(kind: str, d: str) -> str:
    return os.path.join(ROOT, kind, d[:4], f"{d}.csv.gz")


def save_table(path: str, fields, rows: dict):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(fields)
    for k in sorted(rows):
        w.writerow(["" if rows[k].get(f) is None else rows[k].get(f) for f in fields])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = buf.getvalue().encode("utf-8")
    if path.endswith(".gz"):
        with open(path, "wb") as f:
            with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
                gz.write(data)
    else:
        with open(path, "wb") as f:
            f.write(data)


def load_table(path: str):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8", newline="") as f:
        return {r["code"]: r for r in csv.DictReader(f)}


def stock_trading_days():
    """用股票資料的 calendar.csv 當交易日曆（上市有資料的日子）。"""
    days = set()
    p = os.path.join("data", "calendar.csv")
    if os.path.exists(p):
        with open(p, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["market"] == "上市" and int(r["rows"]) > 0:
                    days.add(r["date"])
    return sorted(days)


def update(keep: int):
    today = dt.datetime.now(TW_TZ).date()
    days = [d for d in stock_trading_days() if d <= today.isoformat()]
    # 今天如果股票還沒抓到，也試著抓（週末除外）
    if today.weekday() < 5 and today.isoformat() not in days:
        days.append(today.isoformat())
    want = days[-keep:]
    got = fail = 0
    for d in want:
        day = dt.date.fromisoformat(d)
        y, m, ymd = day.year, day.month, day.strftime("%Y%m%d")
        for kind, url, parse, fields in (("quotes", QUOTE_URL, parse_quotes, Q_FIELDS),
                                          ("board", BOARD_URL, parse_board, B_FIELDS)):
            p = _path(kind, d)
            if os.path.exists(p):
                continue
            if kind == "board" and d != want[-1] and d < days[-5]:
                continue  # 看板只要最近幾天
            try:
                rows = parse(http_get(url.format(y=y, m=m, ymd=ymd)), day)
                save_table(p, fields, rows)
                got += 1
                print(f"{d} {kind} {len(rows)} 筆")
            except NotFound as e:
                print(f"{d} {kind} 還沒有檔案（{e}）")
            except Exception as e:  # noqa: BLE001
                fail += 1
                print(f"{d} {kind} 失敗：{e}")
    try:
        rows = parse_issue(http_get(ISSUE_URL))
        save_table(os.path.join(ROOT, "issue.csv"), I_FIELDS, rows)
        print(f"發行資料 {len(rows)} 筆")
    except Exception as e:  # noqa: BLE001
        fail += 1
        print(f"發行資料失敗：{e}（沿用舊檔）")
    print(f"下載 {got} 個檔案，失敗 {fail} 個")
    return fail


# ---------------------------------------------------------------- 計算
def _f(x):
    try:
        return float(x) if x not in (None, "") else None
    except ValueError:
        return None


def _i(x):
    v = _f(x)
    return int(v) if v is not None else 0


def latest(kind: str):
    files = []
    base = os.path.join(ROOT, kind)
    if os.path.isdir(base):
        for y in os.listdir(base):
            for fn in os.listdir(os.path.join(base, y)):
                if fn.endswith(".csv.gz"):
                    files.append(fn[:10])
    return sorted(files)


def delist_reason(b: dict, iss: dict, asof: dt.date):
    lim = (asof + dt.timedelta(days=DELIST_DAYS)).isoformat()
    a = asof.isoformat()
    if b.get("call_end") and b["call_end"] >= a:
        return f"已公告強制贖回（{b['call_start']}～{b['call_end']}）"
    end = b.get("end_date") or ""
    if end and end <= lim:
        return f"{end} 終止櫃買"
    mat = iss.get("maturity") or b.get("conv_end") or ""
    if mat and mat <= lim:
        return f"{mat} 到期"
    return ""


def compute(asof_day: str | None = None):
    qdays = latest("quotes")
    if not qdays:
        raise SystemExit("還沒有任何 CB 行情")
    if asof_day:
        qdays = [d for d in qdays if d <= asof_day]
    asof = qdays[-1]
    bdays = [d for d in latest("board") if d <= asof]
    if not bdays:
        raise SystemExit("還沒有資訊看板")
    board = load_table(_path("board", bdays[-1]))
    ip = os.path.join(ROOT, "issue.csv")
    issue = load_table(ip) if os.path.exists(ip) else {}
    window = qdays[-HIGH_DAYS:]
    hist = {d: load_table(_path("quotes", d)) for d in window}
    today = hist[asof]
    asof_d = dt.date.fromisoformat(asof)

    rows = []
    for code, b in board.items():
        q = today.get(code, {})
        iss = issue.get(code, {})
        cp = _f(b.get("conv_price"))
        sp = _f(b.get("stock_price"))
        close = _f(q.get("close"))
        lots = _i(q.get("lots"))
        traded = close is not None and lots > 0
        price = close if traded else (_f(q.get("ref")) or _f(b.get("ref_price")))
        parity = sp / cp * 100 if cp and sp else None
        prem = (price / parity - 1) * 100 if price and parity else None
        vols = [_i(hist[d].get(code, {}).get("lots")) for d in qdays[-AVG_DAYS:] if d in hist]
        avg10 = sum(vols) / AVG_DAYS if len(vols) == AVG_DAYS else None
        # 20 日新高（收盤）
        new_high = False
        listed_long = len(window) == HIGH_DAYS and code in hist[window[0]]
        if traded and listed_long:
            prev = [_f(hist[d][code].get("close")) for d in window[:-1]
                    if code in hist[d] and _i(hist[d][code].get("lots")) > 0]
            prev = [x for x in prev if x is not None]
            new_high = bool(prev) and close > max(prev)
        reason = delist_reason(b, iss, asof_d)
        bal = _f(b.get("balance"))
        orig = _f(b.get("orig_amount"))
        rows.append({
            "code": code, "name": b.get("name") or q.get("name") or iss.get("short_name", ""),
            "stock": iss.get("issuer") or code[:4], "stock_name": iss.get("issuer_name", ""),
            "price": price, "traded": traded, "change": (_f(q.get("change")) or 0.0) if traded else None,
            "high": _f(q.get("high")), "low": _f(q.get("low")),
            "lots": lots, "nego_lots": _i(q.get("nego_lots")), "avg10": avg10,
            "conv_price": cp, "stock_price": sp, "parity": parity, "premium": prem,
            "list_date": iss.get("list_date", ""), "issue_date": iss.get("issue_date", ""),
            "maturity": iss.get("maturity") or b.get("conv_end", ""),
            "put_date": b.get("put_start") or iss.get("put_date", ""),
            "put_price": _f(b.get("put_price")) or _f(iss.get("put_price")) or None,
            "call_start": b.get("call_start", ""), "call_end": b.get("call_end", ""),
            "end_date": b.get("end_date", ""), "conv_start": b.get("conv_start", ""),
            "halt": (b.get("halt_start", "") + "～" + b.get("halt_end", "")) if b.get("halt_start") else "",
            "balance_e": round(bal / 1e8, 2) if bal else None,
            "balance_pct": round(bal / orig * 100, 1) if bal and orig else None,
            "new_high": new_high, "delist": reason,
        })
    for r in rows:
        for k in ("parity", "premium", "avg10"):
            if r[k] is not None:
                r[k] = round(r[k], 2)
    high = [r["code"] for r in rows if r["new_high"] and r["lots"] >= MIN_LOTS and not r["delist"]]
    prem = [r for r in rows if r["avg10"] is not None and r["avg10"] > MIN_LOTS
            and r["premium"] is not None and not r["delist"]]
    prem.sort(key=lambda r: r["premium"])
    return {"date": asof, "board_date": bdays[-1], "window": [window[0], asof],
            "quote_days": len(qdays), "rows": rows, "high": high, "premium": [r["code"] for r in prem],
            "rules": {"high_days": HIGH_DAYS, "avg_days": AVG_DAYS, "min_lots": MIN_LOTS,
                      "delist_days": DELIST_DAYS}}


def save_hits(res):
    by = {r["code"]: r for r in res["rows"]}
    p = os.path.join(ROOT, "hits", f"{res['date']}.csv")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["list", "rank", "code", "name", "price", "lots", "avg10", "premium", "conv_price", "stock_price"])
        for name, codes in (("20日新高", res["high"]), ("溢價排行", res["premium"])):
            for i, c in enumerate(codes, 1):
                r = by[c]
                w.writerow([name, i, c, r["name"], r["price"], r["lots"], r["avg10"], r["premium"],
                            r["conv_price"], r["stock_price"]])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="site")
    ap.add_argument("--no-update", action="store_true")
    ap.add_argument("--keep", type=int, default=KEEP_DAYS)
    a = ap.parse_args(argv)
    fail = 0 if a.no_update else update(a.keep)
    res = compute()
    save_hits(res)
    os.makedirs(os.path.join(a.site, "cb"), exist_ok=True)
    res["generated_at"] = dt.datetime.now(TW_TZ).isoformat(timespec="minutes")
    with open(os.path.join(a.site, "cb", "cb.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{res['date']}：CB {len(res['rows'])} 檔，20日新高 {len(res['high'])} 檔，溢價排行 {len(res['premium'])} 檔"
          f"（行情 {res['quote_days']} 天）")
    return 2 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
