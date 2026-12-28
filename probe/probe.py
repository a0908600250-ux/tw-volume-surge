import urllib.request, urllib.parse, os, time
OUT = "probe_out"; os.makedirs(OUT, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.tpex.org.tw/"}
def get(name, url, data=None):
    try:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers=H)
        with urllib.request.urlopen(req, timeout=120) as r:
            b = r.read()
        open(os.path.join(OUT, name), "wb").write(b); print(name, "OK", len(b))
    except Exception as e:
        print(name, "FAIL", e)
    time.sleep(2)
B = "https://www.tpex.org.tw/storage/bond_zone/tradeinfo/cb/2026/202612/"
for f in ("rsrdp010.20261228-C.csv", "rsta0215.20261228-C.csv", "rsta0163.20261228-C.csv", "RSdrs001.20261228-C.csv"):
    get(f, B + f)
get("cbdaily_idx_202611.json", "https://www.tpex.org.tw/www/zh-tw/bond/cbDaily", {"date": "2026/11/02", "fileCode": "rsta0113", "id": "", "response": "json"})
