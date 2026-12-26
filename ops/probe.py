"""暫時探測（2026-12-27，Vin 核准）：台海徵候的公開來源讀不讀得到。只存回應、不動正式資料。用完刪掉。"""
import json, os, re, sys, time, datetime as dt
import requests

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"}
idx = []


def grab(tag, url, ext="html", keep=600_000, method="GET", **kw):
    rec = {"tag": tag, "url": url}
    try:
        r = requests.request(method, url, headers={**UA, **kw.pop("hdr", {})}, timeout=30, **kw)
        rec.update(status=r.status_code, len=len(r.content), ctype=r.headers.get("content-type", "")[:40])
        t = r.content[:300].decode("utf-8", "replace")
        rec["head"] = re.sub(r"\s+", " ", t)[:160]
        open(os.path.join(OUT, f"{tag}.{ext}"), "wb").write(r.content[:keep])
    except Exception as e:  # noqa: BLE001
        rec["err"] = repr(e)[:160]
    idx.append(rec)
    time.sleep(1.0)


# 1) 各國旅遊警示
grab("adv_us_rss", "https://travel.state.gov/_res/rss/TAsTWs.xml", "xml")
grab("adv_us_tw", "https://travel.state.gov/content/travel/en/traveladvisories/traveladvisories/taiwan-travel-advisory.html")
grab("adv_uk", "https://www.gov.uk/api/content/foreign-travel-advice/taiwan", "json")
grab("adv_au", "https://www.smartraveller.gov.au/destinations/asia/taiwan")
grab("adv_au_api", "https://www.smartraveller.gov.au/destinations-export", "json")
grab("adv_jp", "https://www.anzen.mofa.go.jp/info/pcinfectionspothazardinfo_011.html")
grab("adv_jp_od", "https://www.ezairyu.mofa.go.jp/opendata/country/0886A.xml", "xml")
grab("adv_ca", "https://data.international.gc.ca/travel-voyage/index-alpha-eng.json", "json", keep=900_000)
grab("ait_alerts", "https://www.ait.org.tw/category/alert/")
# 2) 日本統合幕僚監部
grab("jso_press", "https://www.mod.go.jp/js/press/index.html")
grab("jso_top", "https://www.mod.go.jp/js/")
y = dt.date.today().year
grab("jso_year", f"https://www.mod.go.jp/js/press/{y}.html")
# 3) 飛航公告
grab("notam_faa", "https://notams.aim.faa.gov/notamSearch/search", "json", method="POST",
     data={"searchType": 0, "designatorsForLocation": "ZSHA,RCAA,ZGZU", "notamsOnly": "false", "offset": 0, "sortColumns": "5 false", "sortDirection": "true"})
grab("notam_tw", "https://ais.caa.gov.tw/eaip/")
# 4) 預測市場
grab("pm_search", "https://gamma-api.polymarket.com/public-search?q=taiwan&limit_per_type=30", "json")
grab("pm_events", "https://gamma-api.polymarket.com/events?closed=false&limit=50&tag_slug=taiwan", "json")
grab("kalshi", "https://api.elections.kalshi.com/trade-api/v2/events?limit=100&status=open&series_ticker=KXTAIWAN", "json")
grab("metaculus", "https://www.metaculus.com/api/posts/?search=taiwan&statuses=open&limit=20", "json")
grab("manifold", "https://api.manifold.markets/v0/search-markets?term=china%20taiwan%20invade&limit=20&filter=open&sort=liquidity", "json")
# 5) 禁航區：中國海事局航行警告
for t, u in (("msa_cn", "https://www.msa.gov.cn/page/outter/weather.jsp"), ("msa_hxjg", "https://www.msa.gov.cn/html/hxaq/aqxx/hxjg/index.html"),
             ("msa_fj", "https://www.fj.msa.gov.cn/fjmsacms/cms/html/fjhsjwwwz/hxjg/index.html"), ("msa_zj", "https://www.zj.msa.gov.cn/ZJ/hxaq/hxjg/"),
             ("msa_gd", "https://www.gd.msa.gov.cn/gdmsa/hxjg/")):
    grab(t, u)
# 6) 東部戰區、國防部、海警、國台辦；美國對台軍售
for t, u in (("cn_mod", "http://www.mod.gov.cn/gfbw/qwfb/index.html"), ("cn_81", "http://www.81.cn/yw_208727/index.html"), ("cn_ccg", "https://www.ccg.gov.cn/wqzf/"),
             ("cn_tao", "http://www.gwytb.gov.cn/xwdt/xwfb/wyly/"), ("dsca", "https://www.dsca.mil/Press-Media/Major-Arms-Sales"),
             ("dsca_rss", "https://www.dsca.mil/DesktopModules/ArticleCS/RSS.ashx?ContentType=700&Site=1509&max=20")):
    grab(t, u)
# 7) 附帶：衛星定位干擾、網路中斷
d = dt.date.today() - dt.timedelta(days=2)
grab("gpsjam", f"https://gpsjam.org/data/{d}-h3_4.csv", "csv", keep=200_000)
now = int(time.time())
grab("ioda", f"https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/country/TW?from={now-86400}&until={now}", "json")
grab("usni", "https://news.usni.org/category/fleet-tracker")
json.dump(idx, open(os.path.join(OUT, "index.json"), "w"), ensure_ascii=False, indent=1)
