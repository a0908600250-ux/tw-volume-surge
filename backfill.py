#!/usr/bin/env python3
"""分批往回補歷史資料（預設補到 10 年前），給 K 線的週線、月線用。

每次執行最多跑 --minutes 分鐘（預設 150），從目前最舊的那天往前一天一天抓，
抓過的日子記在 data/calendar.csv，下次接著補；補到目標日期後，之後的執行幾秒就結束。
沿用 update.py 的下載與存檔方式（請求間隔 3 秒，避免被證交所暫時封鎖）；
上市和上櫃是不同網站，同一天的兩邊同時抓，省一半時間。

    python backfill.py                  # 補到 10 年前，最多跑 80 分鐘
    python backfill.py --years 3 --minutes 30
    python backfill.py --since 2007-01-01   # 補到 2007 年
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import update
from update import TW_TZ, Store

HOLIDAY_WORDS = ("沒有符合條件", "查無資料", "無資料")


def fetch_twse(day: dt.date):
    """回傳 (rows, 是否休市)。抓不到或格式看不懂時丟 RuntimeError。"""
    data = update._get_json(update.TWSE_URL.format(ymd=day.strftime("%Y%m%d")))
    time.sleep(update.REQUEST_GAP_SEC)
    rows = update.parse_rows(data)
    if rows:
        return rows, False
    stat = str((data or {}).get("stat", ""))
    if any(w in stat for w in HOLIDAY_WORDS):
        return {}, True
    raise RuntimeError(f"{day} 上市資料格式看不懂（stat={stat[:40]!r}），先停下來")


def main(argv=None):
    ap = argparse.ArgumentParser(description="分批往回補歷史資料")
    ap.add_argument("--years", type=float, default=10)
    ap.add_argument("--since", help="補到這一天（YYYY-MM-DD），有給就不看 --years")
    ap.add_argument("--minutes", type=float, default=150, help="這次最多跑幾分鐘")
    ap.add_argument("--data", default="data")
    a = ap.parse_args(argv)

    t0 = time.monotonic()
    today = dt.datetime.now(TW_TZ).date()
    target = (dt.date.fromisoformat(a.since) if a.since
              else today - dt.timedelta(days=round(365.25 * a.years)))
    st = Store(a.data)
    known = sorted(d for (d, m) in st.cal if m == "上市")
    if not known:
        print("還沒有任何資料，先讓每日排程跑一次。")
        return 0
    oldest = dt.date.fromisoformat(known[0])
    left = lambda: a.minutes * 60 - (time.monotonic() - t0)  # noqa: E731

    # 1) 先補之前上市有、上櫃沒抓到的日子（最多 20 天）
    gaps = [d for (d, m), (n, _) in sorted(st.cal.items())
            if m == "上市" and n > 0 and st.rows(dt.date.fromisoformat(d), "上櫃") is None][:20]
    for d in gaps:
        if left() < 60:
            break
        try:
            tp = update.download("上櫃", dt.date.fromisoformat(d))
        except RuntimeError as e:
            print(f"  {d} 上櫃仍抓不到：{e}")
            continue
        if tp:
            st.save_day(dt.date.fromisoformat(d), "上櫃", tp)
            print(f"  {d} 補上櫃 {len(tp)} 檔")

    # 2) 從最舊的一天往前補
    d, done, tp_miss, secs = oldest - dt.timedelta(days=1), 0, 0, []
    pool = ThreadPoolExecutor(max_workers=2)
    print(f"目前最舊 {oldest}，目標 {target}，這次最多 {a.minutes:.0f} 分鐘。")
    while d >= target and left() > 60:
        if d.weekday() < 5 and st.rows(d, "上市") is None:
            t1 = time.monotonic()
            f_tw, f_tp = pool.submit(fetch_twse, d), pool.submit(update.download, "上櫃", d)
            try:
                tw, holiday = f_tw.result()
            except RuntimeError as e:
                print(f"停止：{e}")
                break
            try:
                tp = f_tp.result()
            except RuntimeError as e:
                print(f"  {d} 上櫃抓取失敗，之後再補：{e}")
                tp = {}
            st.save_day(d, "上市", tw)  # 休市也記下來（0 筆），不再重抓
            secs.append(time.monotonic() - t1)
            if tw:
                if tp:
                    st.save_day(d, "上櫃", tp)
                else:
                    tp_miss += 1
                done += 1
                if done % 10 == 0:
                    print(f"  已補到 {d}（這次 {done} 個交易日，平均每天 {sum(secs) / len(secs):.0f} 秒）")
        d -= dt.timedelta(days=1)

    pool.shutdown(wait=False, cancel_futures=True)
    now_oldest = min(x for (x, m) in st.cal if m == "上市")
    total = sum(1 for (x, m), (n, _) in st.cal.items() if m == "上市" and n > 0)
    print(f"這次補了 {done} 個交易日（上櫃缺 {tp_miss} 天），現在最舊 {now_oldest}，共 {total} 個交易日。"
          + ("已補到目標。" if now_oldest <= target.isoformat() else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
