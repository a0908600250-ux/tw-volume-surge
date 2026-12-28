import urllib.request, urllib.parse, os, time
OUT = "probe_out"; os.makedirs(OUT, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.tpex.org.tw/"}
def get(name, url, data=None, ref=None):
    try:
        h = dict(H)
        if ref: h["Referer"] = ref
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers=h)
        with urllib.request.urlopen(req, timeout=120) as r:
            b = r.read(); ct = r.headers.get("Content-Type")
        open(os.path.join(OUT, name), "wb").write(b)
        print(name, "OK", len(b), ct)
    except Exception as e:
        print(name, "FAIL", e)
    time.sleep(2)
T = "https://www.tpex.org.tw"
M = "https://mopsov.twse.com.tw/mops/web/ajax_t120sb02"
base = {"encodeURIComponent": "1", "firstin": "true", "TYPEK": "all", "bond_kind": "5", "nh": "n",
        "issuer_stock_code_1": "1000", "issuer_stock_code_2": "9999"}
get("mops12.bin", M, dict(base, step="12"), ref="https://mopsov.twse.com.tw/mops/web/t120sb02")
get("mops12b.bin", M, dict(base, step="12", bond_kind="5,7"), ref="https://mopsov.twse.com.tw/mops/web/t120sb02")
get("rsta0211_20261228.csv", T + "/storage/bond_zone/tradeinfo/cb/2026/202612/RSta0211.20261228-C.csv")
get("rsdrs002_20261228.csv", T + "/storage/bond_zone/tradeinfo/cb/2026/202612/RSdrs002.20261228-C.csv")
get("rsta0113_20261120.csv", T + "/storage/bond_zone/tradeinfo/cb/2026/202611/RSta0113.20261120-C.csv")
get("cbdaily_idx_202611.json", T + "/www/zh-tw/bond/cbDaily", {"date": "2026/11/01", "fileCode": "rsta0113", "id": "", "response": "json"})
for fc in ("rsrdp010", "rsta0215", "rsta0163", "cbdrs001"):
    get(f"idx_{fc}.json", T + "/www/zh-tw/bond/cbDaily", {"date": "2026/12/28", "fileCode": fc, "id": "", "response": "json"})
