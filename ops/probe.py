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
C = "https://www1.kaiho.mlit.go.jp/TUHO/keiho/cgi/"
for ty in ("NAVAREA11",):
    for lg in ("EG",):
        rec = {"tag": f"jcgp_{ty}_{lg}", "url": C + "warnings.cgi"}
        try:
            r = requests.post(C + "warnings.cgi", data=f"YEAR=2026&TYPE={ty}&LANG={lg}", headers={**UA, "Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
            rec.update(status=r.status_code, len=len(r.content), head=re.sub(r"\s+", " ", r.content[:300].decode("utf-8", "replace"))[:200])
            open(os.path.join(OUT, rec["tag"] + ".xml"), "wb").write(r.content[:900000])
            m = re.search(r"<tana>([^<]+)</tana>", r.text)
            if m and len(r.content) > 300 and not os.path.exists(os.path.join(OUT, "jcg_one.html")):
                ts = re.findall(r"<tana>([^<]+)</tana>", r.text)[-6:]
                d = requests.get(C + f"disp_warnings.cgi?TYPE={ty}&TANA={':'.join(ts)}:&LANG={lg}", headers=UA, timeout=30)
                open(os.path.join(OUT, "jcg_one.html"), "wb").write(d.content[:400000])
        except Exception as e:  # noqa: BLE001
            rec["err"] = repr(e)[:160]
        idx.append(rec); time.sleep(0.8)
json.dump(idx, open(os.path.join(OUT, "index.json"), "w"), ensure_ascii=False, indent=1)
