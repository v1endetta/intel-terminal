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
for t, u, e in (
    ("jcg_nav11", "https://www1.kaiho.mlit.go.jp/TUHO/keiho/navarea11_en.html", "html"),
    ("jcg_nav11_txt", "https://www1.kaiho.mlit.go.jp/TUHO/keiho/navarea11.txt", "txt"),
    ("jcg_keiho", "https://www1.kaiho.mlit.go.jp/TUHO/keiho/keiho_en.html", "html"),
    ("jcg_top", "https://www1.kaiho.mlit.go.jp/TUHO/tuho/tuho_en.html", "html"),
    ("jcg_navtex", "https://www1.kaiho.mlit.go.jp/TUHO/keiho/navtex_en.html", "html"),
    ("nga_hydropac", "https://msi.nga.mil/api/publications/broadcast-warn?navArea=P&status=active&output=json", "json"),
    ("nga_navarea12", "https://msi.nga.mil/api/publications/broadcast-warn?navArea=12&status=active&output=json", "json"),
    ("tw_mpb", "https://www.motcmpb.gov.tw/Information?SiteId=1&NodeId=483", "html"),
    ("tw_mpb2", "https://www.motcmpb.gov.tw/Information/Notice?SiteId=1&NodeId=483", "html"),
    ("tw_navy_nav", "https://navy.mnd.gov.tw/Publish.aspx?cnid=3003", "html"),
    ("tw_caa_notam", "https://ais.caa.gov.tw/eaip/NOTAM/", "html"),
    ("tw_caa_eaip", "https://ais.caa.gov.tw/eaip/", "html"),
    ("tw_anws", "https://www.anws.gov.tw/", "html"),
    ("tw_fisheries", "https://www.fa.gov.tw/list.php?theme=Announcement&subtheme=", "html"),
    ("cn_mod_list", "http://www.mod.gov.cn/gfbw/qwfb/index.html", "html"),
    ("cn_mod_json", "http://www.mod.gov.cn/gfbw/qwfb/index.json", "json"),
    ("cn_mod_xwfyr", "http://www.mod.gov.cn/gfbw/xwfyr/index.html", "html"),
    ("jp_mod_press", "https://www.mod.go.jp/j/press/news/index.html", "html"),
    ("us_indopacom", "https://www.pacom.mil/DesktopModules/ArticleCS/RSS.ashx?ContentType=1&Site=626&max=20", "xml"),
    ("us_7flt", "https://www.c7f.navy.mil/DesktopModules/ArticleCS/RSS.ashx?ContentType=1&Site=1034&max=20", "xml"),
    ("us_state_press", "https://www.state.gov/rss-feed/press-releases/feed/", "xml"),
    ("us_dsca2", "https://www.dsca.mil/Press-Media/Major-Arms-Sales/rss", "xml"),
    ("us_congress_ndaa", "https://www.dsca.mil/DesktopModules/ArticleCS/RSS.ashx?ContentType=1&Site=1509&max=30", "xml"),
    ("ph_coast", "https://coastguard.gov.ph/index.php/notice-to-mariners", "html"),
    ("kr_mofa", "https://www.0404.go.kr/dev/country_view.mofa?idx=121", "html"),
    ("au_smart2", "https://www.smartraveller.gov.au/api/publishedpages", "json"),
    ("pm_tags", "https://gamma-api.polymarket.com/events?closed=false&limit=20&tag_slug=china", "json"),
):
    grab(t, u, e)
json.dump(idx, open(os.path.join(OUT, "index.json"), "w"), ensure_ascii=False, indent=1)
