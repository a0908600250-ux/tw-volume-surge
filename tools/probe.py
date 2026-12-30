#!/usr/bin/env python3
"""暫時用：從 GitHub 主機看各資料來源的原始格式。"""
import sys, urllib.request, json, ssl, re
H = {"User-Agent": "Mozilla/5.0 (tw-volume-surge screener)"}
def get(u, data=None, hdr=None, n=1500):
    try:
        req = urllib.request.Request(u, data=data, headers={**H, **(hdr or {})})
        with urllib.request.urlopen(req, timeout=40) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type")
        for enc in ("utf-8", "cp950"):
            try:
                t = raw.decode(enc); break
            except UnicodeDecodeError:
                t = raw.decode(enc, errors="replace")
        print(f"== {u}\n  {ct} len={len(raw)}\n{t[:n]}\n", flush=True)
        return t
    except Exception as e:
        print(f"== {u}\n  失敗 {e}\n", flush=True)
for u in sys.argv[1:]:
    if u.startswith("SWAG:"):
        t = get(u[5:], n=0)
        if t:
            try:
                j = json.loads(t)
                for p, v in j.get("paths", {}).items():
                    for m, o in v.items():
                        print(" ", p, o.get("summary") or o.get("description", "")[:80])
            except Exception as e:
                print("swagger parse fail", e)
    elif u.startswith("GREP:"):
        url, rx = u[5:].split("|", 1)
        t = get(url, n=0) or ""
        for m in re.finditer(rx, t):
            a = max(0, m.start() - 200)
            print("  ..", t[a:m.end() + 400].replace("\n", " "))
    elif u.startswith("FORM:"):
        url, body = u[5:].split("|", 1)
        get(url, data=body.encode(), hdr={"Content-Type": "application/x-www-form-urlencoded"}, n=4000)
    elif u.startswith("POST:"):
        url, body = u[5:].split("|", 1)
        get(url, data=body.encode(), hdr={"Content-Type": "application/json"}, n=3000)
    else:
        get(u, n=2500)
