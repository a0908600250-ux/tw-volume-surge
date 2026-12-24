#!/usr/bin/env python3
"""台股爆量選股（GitHub 版）：抓資料 → 存進專案的 data/ 資料夾 → 選股 → 輸出網頁用的 data.json。

不需要資料庫或任何密碼，資料就是專案裡的檔案：
    data/calendar.csv                     抓過的日子（休市日記 0 筆，不會重抓）
    data/daily/年/日期_twse.csv.gz        上市每日行情（開高低收、成交股數、金額、筆數）
    data/daily/年/日期_tpex.csv.gz        上櫃每日行情
    data/hits/日期.csv                    當天選出的股票
每個交易日只新增兩個約 40 KB 的壓縮檔，寫好就不再改，一年約 20 MB，專案不會變得太大。

條件：近 10 個交易日的日均量 ÷ 再往前 40 個交易日的日均量 > 3，
只看上市、上櫃普通股；兩段期間交易日不到九成、或前期日均量為 0 的不列入。

用法：
    python update.py                       # 補資料、選股、寫 site/data.json
    python update.py --history-days 250    # 想多存一點歷史
    python update.py --no-update           # 不抓新資料，只重新選股
結束代碼：0 成功；1 資料天數不夠；2 抓資料失敗。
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
import urllib.request

TW_TZ = dt.timezone(dt.timedelta(hours=8))

TWSE_URL = ("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
            "?date={ymd}&type=ALLBUT0999&response=json")
TPEX_URL = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
            "?date={y}/{m:02d}/{d:02d}&id=&response=json")
TPEX_URL_OLD = ("https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/"
                "stk_quote_result.php?l=zh-tw&d={roc}/{m:02d}/{d:02d}&o=json")
HEADERS = {"User-Agent": "Mozilla/5.0 (tw-volume-surge screener)"}
REQUEST_GAP_SEC = 3.0  # 證交所對太頻繁的請求會暫時封鎖 IP
MARKETS = ("上市", "上櫃")
FILE_TAG = {"上市": "twse", "上櫃": "tpex"}
FIELDS = ["code", "name", "open", "high", "low", "close", "volume", "value", "trades"]


# ---------------------------------------------------------------- 檔案儲存
class Store:
    def __init__(self, root: str):
        self.root = root
        self.cal_path = os.path.join(root, "calendar.csv")
        self.cal = {}  # (date, market) -> (rows, fetched_at)
        if os.path.exists(self.cal_path):
            with open(self.cal_path, encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    self.cal[(r["date"], r["market"])] = (int(r["rows"]), r["fetched_at"])

    def rows(self, day: dt.date, market: str):
        v = self.cal.get((day.isoformat(), market))
        return None if v is None else v[0]

    def _day_path(self, d: str, market: str) -> str:
        return os.path.join(self.root, "daily", d[:4], f"{d}_{FILE_TAG[market]}.csv.gz")

    def save_day(self, day: dt.date, market: str, rows: dict):
        d = day.isoformat()
        if rows:
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(FIELDS)
            for code in sorted(rows):
                r = rows[code]
                w.writerow([code] + ["" if r[k] is None else r[k] for k in FIELDS[1:]])
            path = self._day_path(d, market)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:  # mtime=0：內容一樣時檔案也一樣，git 不會多存
                with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
                    gz.write(buf.getvalue().encode("utf-8"))
        self.cal[(d, market)] = (len(rows), dt.datetime.now(TW_TZ).isoformat(timespec="seconds"))
        self._write_cal()

    def _write_cal(self):
        os.makedirs(self.root, exist_ok=True)
        tmp = self.cal_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["date", "market", "rows", "fetched_at"])
            for (d, m), (n, at) in sorted(self.cal.items()):
                w.writerow([d, m, n, at])
        os.replace(tmp, self.cal_path)

    def count(self, lo: dt.date, hi: dt.date) -> int:
        a, b = lo.isoformat(), hi.isoformat()
        return sum(1 for (d, m), (n, _) in self.cal.items()
                   if m == "上市" and n > 0 and a <= d <= b)

    def trading_days(self, end: dt.date, n: int):
        e = end.isoformat()
        return sorted(d for (d, m), (rows, _) in self.cal.items()
                      if m == "上市" and rows > 0 and d <= e)[-n:]

    def load_day(self, d: str, market: str):
        path = self._day_path(d, market)
        if not os.path.exists(path):
            return {}
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            return {r["code"]: (r["name"], float(r["volume"] or 0)) for r in csv.DictReader(f)}

    def save_hits(self, run_date: str, hits):
        path = os.path.join(self.root, "hits", f"{run_date}.csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["code", "name", "market", "recent_lots", "prior_lots", "ratio"])
            for h in hits:
                w.writerow([h["code"], h["name"], h["market"], h["recent_lots"],
                            h["prior_lots"], h["ratio"]])

    def history(self, runs: int):
        folder = os.path.join(self.root, "hits")
        if not os.path.isdir(folder):
            return {}
        out = {}
        for fn in sorted(os.listdir(folder))[-runs:]:
            with open(os.path.join(folder, fn), encoding="utf-8", newline="") as f:
                out[fn[:-4]] = [{"code": r["code"], "name": r["name"], "market": r["market"],
                                 "recent_lots": float(r["recent_lots"]),
                                 "prior_lots": float(r["prior_lots"]),
                                 "ratio": float(r["ratio"])} for r in csv.DictReader(f)]
        return out


# ---------------------------------------------------------------- 下載與解析
def _get_json(url: str, retries: int = 5):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(REQUEST_GAP_SEC * (i + 2))
    raise RuntimeError(f"下載失敗：{url}：{last}")


def download(market: str, day: dt.date):
    if market == "上市":
        data = _get_json(TWSE_URL.format(ymd=day.strftime("%Y%m%d")))
        time.sleep(REQUEST_GAP_SEC)
        return parse_rows(data)
    data = _get_json(TPEX_URL.format(y=day.year, m=day.month, d=day.day))
    time.sleep(REQUEST_GAP_SEC)
    rows = parse_rows(data)
    if not rows:
        data = _get_json(TPEX_URL_OLD.format(roc=day.year - 1911, m=day.month, d=day.day))
        time.sleep(REQUEST_GAP_SEC)
        rows = parse_rows(data)
    return rows


def _num(s):
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "---", "-", "除權息", "除權", "除息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _tables(data: dict):
    out = []
    for t in data.get("tables") or []:
        if isinstance(t, dict) and t.get("fields") and t.get("data") is not None:
            out.append((t["fields"], t["data"]))
    for k, v in data.items():  # 舊版證交所：fields9 / data9
        if k.startswith("fields") and isinstance(v, list):
            rows = data.get("data" + k[len("fields"):])
            if isinstance(rows, list):
                out.append((v, rows))
    if data.get("aaData") is not None:  # 舊版櫃買：固定欄位順序
        out.append((["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價",
                     "成交股數", "成交金額", "成交筆數"], data["aaData"]))
    return out


def _col(fields, *keys):
    for i, f in enumerate(fields):
        name = str(f).replace(" ", "")
        if any(k in name for k in keys):
            return i
    return None


def parse_rows(data: dict):
    """{代號: {...}}；只保留 4 碼數字、非 0 開頭的普通股（排除 ETF、權證、特別股）。"""
    result = {}
    for fields, rows in _tables(data or {}):
        ci, ni, vi = _col(fields, "證券代號", "代號"), _col(fields, "證券名稱", "名稱"), \
            _col(fields, "成交股數")
        if ci is None or ni is None or vi is None:
            continue
        idx = {"open": _col(fields, "開盤"), "high": _col(fields, "最高"),
               "low": _col(fields, "最低"), "close": _col(fields, "收盤"),
               "value": _col(fields, "成交金額"), "trades": _col(fields, "成交筆數")}
        for r in rows:
            if len(r) <= max(ci, ni, vi):
                continue
            code = str(r[ci]).strip().strip('="')
            if not (len(code) == 4 and code.isdigit() and code[0] != "0"):
                continue
            rec = {"name": str(r[ni]).strip(), "volume": _num(r[vi]) or 0.0}
            for k, i in idx.items():
                rec[k] = _num(r[i]) if i is not None and i < len(r) else None
            result[code] = rec
    return result


# ---------------------------------------------------------------- 更新
def update(st: Store, end: dt.date, min_days: int, today: dt.date, log=print, fetch=download):
    """從 end 往回走到 [那天, end] 之間有 min_days 個交易日；抓過的日子直接跳過。"""
    d, misses, new = end, 0, 0
    while st.count(d, end) < min_days:
        if d.weekday() < 5:
            tw_rows = st.rows(d, "上市")
            if tw_rows is None:
                try:
                    tw = fetch("上市", d)
                except RuntimeError as e:
                    log(f"  {d}  上市抓取逾時，下次再補：{e}")
                    misses += 1
                    if misses > 15:
                        raise RuntimeError("連續 15 個工作日抓不到資料，請檢查資料來源。")
                    d -= dt.timedelta(days=1)
                    continue
                if tw:
                    st.save_day(d, "上市", tw)
                    tw_rows, misses, new = len(tw), 0, new + 1
                else:
                    if d < today:  # 已經過去的工作日沒資料 = 休市，記下來不再重抓
                        st.save_day(d, "上市", {})
                    misses += 1
                    if misses > 15:
                        raise RuntimeError("連續 15 個工作日抓不到資料，請檢查資料來源。")
            if tw_rows and st.rows(d, "上櫃") is None:
                try:
                    tp = fetch("上櫃", d)
                except RuntimeError as e:
                    log(f"  {d}  上櫃抓取逾時，下次再補：{e}")
                    tp = {}
                if tp:
                    st.save_day(d, "上櫃", tp)
                log(f"  {d}  上市 {tw_rows} 檔  上櫃 {len(tp)} 檔"
                    + ("" if tp else "（上櫃抓不到，下次再補）"))
        d -= dt.timedelta(days=1)
    return new


# ---------------------------------------------------------------- 選股
def load_days(st: Store, n: int, end: dt.date):
    return [(dt.date.fromisoformat(d), {m: st.load_day(d, m) for m in MARKETS})
            for d in st.trading_days(end, n)]


def screen(days, recent_n=10, prior_n=40, threshold=3.0, min_prior_lots=0.0,
           min_coverage=0.9):
    days = days[-(recent_n + prior_n):]
    prior, recent = days[:prior_n], days[prior_n:]
    stocks = {}
    for _, mk in days:
        for market, rows in mk.items():
            for code, (name, _) in rows.items():
                stocks[(market, code)] = name

    def series(part, market, code):
        return [mk[market][code][1] for _, mk in part if code in mk.get(market, {})]

    hits, skipped = [], {"資料天數不足": 0, "前期均量為 0": 0, "低於量能下限": 0}
    for (market, code), name in stocks.items():
        p, r = series(prior, market, code), series(recent, market, code)
        if len(p) < prior_n * min_coverage or len(r) < recent_n * min_coverage:
            skipped["資料天數不足"] += 1
            continue
        p_avg, r_avg = sum(p) / len(p), sum(r) / len(r)
        if p_avg <= 0:
            skipped["前期均量為 0"] += 1
            continue
        if p_avg / 1000 < min_prior_lots:
            skipped["低於量能下限"] += 1
            continue
        if r_avg / p_avg > threshold:
            hits.append({"code": code, "name": name, "market": market,
                         "recent_lots": round(r_avg / 1000, 1),
                         "prior_lots": round(p_avg / 1000, 1),
                         "ratio": round(r_avg / p_avg, 2)})
    hits.sort(key=lambda x: -x["ratio"])
    info = {"recent_range": [recent[0][0].isoformat(), recent[-1][0].isoformat()],
            "prior_range": [prior[0][0].isoformat(), prior[-1][0].isoformat()],
            "checked": len(stocks), "skipped": skipped}
    return hits, info


# ---------------------------------------------------------------- 主程式
def main(argv=None):
    ap = argparse.ArgumentParser(description="台股爆量選股（GitHub 版）")
    ap.add_argument("--end", help="最後一天 YYYY-MM-DD（預設台灣時間今天）")
    ap.add_argument("--recent", type=int, default=10)
    ap.add_argument("--prior", type=int, default=40)
    ap.add_argument("--threshold", type=float, default=3.0)
    ap.add_argument("--min-prior-lots", type=float, default=0)
    ap.add_argument("--history-days", type=int, default=60,
                    help="至少保留幾個交易日（預設 60）")
    ap.add_argument("--no-update", action="store_true")
    ap.add_argument("--data", default="data", help="資料資料夾")
    ap.add_argument("--site", default="site", help="data.json 輸出資料夾")
    ap.add_argument("--keep-runs", type=int, default=30, help="網頁保留幾天的結果")
    a = ap.parse_args(argv)

    today = dt.datetime.now(TW_TZ).date()
    end = dt.date.fromisoformat(a.end) if a.end else today
    need = a.recent + a.prior
    st = Store(a.data)
    if not a.no_update:
        print(f"更新資料（至少 {max(need, a.history_days)} 個交易日，結束於 {end}）…")
        try:
            new = update(st, end, max(need, a.history_days), today)
        except Exception as e:  # noqa: BLE001  排程看得懂的一行錯誤
            print(f"失敗：{e}")
            return 2
        print(f"新增 {new} 個交易日。")
    days = load_days(st, need, end)
    if len(days) < need:
        print(f"失敗：只有 {len(days)} 個交易日的資料，需要 {need} 個。")
        return 1

    hits, info = screen(days, a.recent, a.prior, a.threshold, a.min_prior_lots)
    run_date = days[-1][0].isoformat()
    st.save_hits(run_date, hits)

    os.makedirs(a.site, exist_ok=True)
    payload = {"run_date": run_date, "threshold": a.threshold,
               "recent_days": a.recent, "prior_days": a.prior,
               "generated_at": dt.datetime.now(TW_TZ).isoformat(timespec="minutes"),
               **info, "runs": st.history(a.keep_runs)}
    with open(os.path.join(a.site, "data.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    print(f"近期 {info['recent_range'][0]}~{info['recent_range'][1]}，"
          f"前期 {info['prior_range'][0]}~{info['prior_range'][1]}，檢查 {info['checked']} 檔")
    print(f"量比 > {a.threshold}：{len(hits)} 檔")
    for h in hits:
        print(f"  {h['code']} {h['name']} {h['market']}  近 {h['recent_lots']:,.1f} 張"
              f"  前 {h['prior_lots']:,.1f} 張  ×{h['ratio']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
