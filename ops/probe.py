"""暫時探測（2026-12-23，Vin 核准）：美股類股預估本益比來源（道富 SPDR 類股 ETF、FactSet 每週 PDF）讀不讀得到。只存回應、不動正式資料。用完刪掉。"""
import json, os, re, sys, time
import requests

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}
idx = []


def grab(tag, url, ext="html", keep=1_500_000, hdr=None):
    rec = {"tag": tag, "url": url}
    try:
        r = requests.get(url, headers={**UA, **(hdr or {})}, timeout=40)
        rec.update(status=r.status_code, len=len(r.content), ctype=r.headers.get("content-type", ""))
        t = r.text if ext in ("html", "json") else ""
        rec["pe_hits"] = [re.sub(r"\s+", " ", m)[:160] for m in re.findall(r"(?is)(?:price\s*/?\s*earnings|P/E|peRatio|forwardPE|fy1)[^<]{0,40}(?:<[^>]+>\s*){0,8}[^<]{0,40}", t)][:8]
        open(os.path.join(OUT, f"{tag}.{ext}"), "wb").write(r.content[:keep])
        return r
    except Exception as e:  # noqa: BLE001
        rec["err"] = repr(e)[:200]
    finally:
        idx.append(rec)
        time.sleep(1.5)


SL = {"xlk": "the-technology-select-sector-spdr-fund-xlk", "xle": "the-energy-select-sector-spdr-fund-xle", "spy": "spdr-sp-500-etf-trust-spy"}
for s, slug in SL.items():
    grab(f"ssga_im_{s}", f"https://www.ssga.com/us/en/intermediary/etfs/{slug}")
    grab(f"ssga_in_{s}", f"https://www.ssga.com/us/en/individual/etfs/{slug}")
grab("ssga_xlsx_xlk", "https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/holdings-daily-us-en-xlk.xlsx", ext="xlsx")
grab("ssga_fs_xlk", "https://www.ssga.com/library-content/products/factsheets/etfs/us/factsheet-us-en-xlk.pdf", ext="pdf", keep=6_000_000)
for t, u in (("sspdr_home", "https://www.sectorspdrs.com/"), ("sspdr_xlk", "https://www.sectorspdrs.com/mainfund/XLK"),
             ("sspdr_api1", "https://www.sectorspdrs.com/api/fund/XLK"), ("sspdr_tracker", "https://www.sectorspdrs.com/sectortracker"),
             ("sspdr_idx", "https://www.sectorspdrs.com/api/indexholdings?symbol=XLK")):
    grab(t, u)
for s in ("XLK", "SPY"):
    grab(f"yh_{s}", f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={s}", ext="json")
    grab(f"stockan_{s}", f"https://stockanalysis.com/etf/{s.lower()}/")
# FactSet 每週 PDF：網址規則 EarningsInsight_MMDDYY.pdf，試最近三個週五
import datetime as dt
d = dt.date.today()
while d.weekday() != 4:
    d -= dt.timedelta(days=1)
for k in range(3):
    x = d - dt.timedelta(days=7 * k)
    grab(f"factset_{x:%m%d%y}", f"https://advantage.factset.com/hubfs/Website/Resources%20Section/Research%20Desk/Earnings%20Insight/EarningsInsight_{x:%m%d%y}.pdf", ext="pdf", keep=8_000_000)
grab("factset_home", "https://www.factset.com/earningsinsight")
json.dump(idx, open(os.path.join(OUT, "index.json"), "w"), ensure_ascii=False, indent=1)
