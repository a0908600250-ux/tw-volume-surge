import urllib.request, urllib.parse, os, sys, time, json
OUT = "probe_out"; os.makedirs(OUT, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.tpex.org.tw/"}
def get(name, url, data=None):
    try:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers=H)
        with urllib.request.urlopen(req, timeout=90) as r:
            b = r.read()
        open(os.path.join(OUT, name), "wb").write(b)
        print(name, "OK", len(b))
    except Exception as e:
        print(name, "FAIL", e)
    time.sleep(2)
T = "https://www.tpex.org.tw"
get("issbd5.csv", T + "/storage/bond_publish/ISSBD5_data.csv")
get("cbdaily_idx.json", T + "/www/zh-tw/bond/cbDaily", {"date": "2026/12/26", "fileCode": "rsta0113", "id": "", "response": "json"})
for d in ("20261226", "20261224", "20261228"):
    get(f"rsta0113_{d}.csv", f"{T}/storage/bond_zone/tradeinfo/cb/{d[:4]}/{d[:6]}/RSta0113.{d}-C.csv")
for ep in ("convSearch", "convDelist", "putProvision", "cbMode", "cbSuspend"):
    get(ep + ".json", T + "/www/zh-tw/bond/" + ep, {"response": "json"})
get("swagger.json", T + "/openapi/swagger.json")
get("mops_t120sb02.html", "https://mopsov.twse.com.tw/mops/web/ajax_t120sb02",
    {"encodeURIComponent": "1", "firstin": "true", "step": "11", "TYPEK": "all", "bond_kind": "5", "nh": "n",
     "issuer_stock_code_1": "1000", "issuer_stock_code_2": "9999"})
get("rsta0211.json", T + "/www/zh-tw/bond/cbDaily", {"date": "2026/12/26", "fileCode": "rsta0211", "id": "", "response": "json"})
