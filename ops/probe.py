"""暫時探測（2026-12-27，Vin 核准）：日本、美國、台灣官方的航行警告與飛航公告。只存回應。用完刪掉。"""
import json, os, re, sys, time
import requests
OUT = sys.argv[1]; os.makedirs(OUT, exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8,ja;q=0.7"}
idx = []
def grab(tag, url, ext="html", keep=700_000):
    rec = {"tag": tag, "url": url}
    try:
        r = requests.get(url, headers=UA, timeout=30)
        rec.update(status=r.status_code, len=len(r.content), ctype=r.headers.get("content-type", "")[:40], head=re.sub(r"\s+", " ", r.content[:200].decode("utf-8", "replace"))[:120])
        open(os.path.join(OUT, f"{tag}.{ext}"), "wb").write(r.content[:keep])
    except Exception as e:  # noqa: BLE001
        rec["err"] = repr(e)[:160]
    idx.append(rec); time.sleep(1.0)
B = "https://www1.kaiho.mlit.go.jp/TUHO/keiho/"
seen = set()
for f in ("js/warnings.js", "js/AjaxLib.js", "navarea11.html", "navtex_en.html"):
    grab("jcg_" + re.sub(r"\W", "_", f), B + f, "txt")
    try:
        t = open(os.path.join(OUT, "jcg_" + re.sub(r"\W", "_", f) + ".txt"), encoding="utf-8", errors="replace").read()
    except Exception:
        t = ""
    for m in re.findall(r"""["']([\w./-]+\.(?:txt|json|xml|csv|cgi|php|html?)(?:\?[^"']*)?)["']""", t):
        if m in seen or m.startswith("http") or "css" in m or len(seen) > 25:
            continue
        seen.add(m)
        u = ("https://www1.kaiho.mlit.go.jp" + m) if m.startswith("/") else B + m
        grab("jcgx_" + re.sub(r"\W", "_", m)[:40], u, "txt")
for t, u in (("nga1", "https://msi.nga.mil/api/publications/broadcast-warn?navArea=P&status=A&output=json"), ("nga2", "https://msi.geo.nga.mil/api/publications/broadcast-warn?navArea=P&status=active&output=json"),
             ("mpb_nav", "https://www.motcmpb.gov.tw/Information?SiteId=1&NodeId=103"), ("mpb_search", "https://www.motcmpb.gov.tw/Search?SiteId=1&q=%E5%B0%84%E6%93%8A"),
             ("navy_tw", "https://navy.mnd.gov.tw/"), ("cga_tw", "https://www.cga.gov.tw/GipOpen/wSite/lp?ctNode=650&mp=999")):
    grab(t, u, "html")
json.dump(idx, open(os.path.join(OUT, "index.json"), "w"), ensure_ascii=False, indent=1)
