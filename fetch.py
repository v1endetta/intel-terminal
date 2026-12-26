#!/usr/bin/env python3
"""dalta 情報站 — 資料抓取腳本。

每個來源獨立抓、獨立失敗；抓失敗就保留上一次的值，並在 panel["error"] 留下原因。
輸出：
  data/all.json          所有面板最新值（頁面只讀這一個檔）
  data/history.json      每個指標的日序列（走勢圖用，保留最近 400 點）
  data/panels/<id>.json  各面板單檔（方便 agent 直接讀）
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import html as html_mod
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("INTEL_DATA_DIR") or (ROOT / "data"))
PANELS = DATA / "panels"
PANELS.mkdir(parents=True, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36 dalta-intel/1.0"
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})
TIMEOUT = 25

TPE = timezone(timedelta(hours=8))
NOW = datetime.now(timezone.utc)
NOW_ISO = NOW.replace(microsecond=0).isoformat().replace("+00:00", "Z")
TODAY_TPE = NOW.astimezone(TPE).date()

FRED_KEY = os.environ.get("FRED_API_KEY", "").strip()
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()
REDDIT_ID = os.environ.get("REDDIT_CLIENT_ID", "").strip()
REDDIT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
CWA_KEY = os.environ.get("CWA_API_KEY", "").strip()
GUARDIAN_KEY = os.environ.get("GUARDIAN_API_KEY", "").strip()
YOUTUBE_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
CSE_KEY = os.environ.get("GOOGLE_CSE_KEY", "").strip()
CSE_CX = os.environ.get("GOOGLE_CSE_CX", "").strip()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()


# ---------- helpers ----------
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url, **kw):
    kw.setdefault("timeout", TIMEOUT)
    r = S.get(url, **kw)
    r.raise_for_status()
    return r


def gjson(url, **kw):
    return get(url, **kw).json()


def num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("%", "").replace("+", "").strip()
    if s in ("", "-", "--", "—", "X"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc_to_iso(s):
    s = str(s).strip()
    m = re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if m:
        return f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{3})/(\d{2})/(\d{2})$", s)
    if m:
        return f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
    return s


def roc_ym(s):
    m = re.match(r"^(\d{3})(\d{2})$", str(s).strip())
    return f"{int(m.group(1)) + 1911}/{m.group(2)}" if m else str(s)


def write_json(path: Path, obj, **kw):
    """Atomic write: tmp file + os.replace, so a killed process never leaves a half file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, **kw), encoding="utf-8")
    os.replace(tmp, path)


def load_prev(pid):
    p = PANELS / f"{pid}.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


RESULTS: dict[str, dict] = {}
TIMES: dict[str, float] = {}  # 每個面板本輪花的秒數（效能檢查用）
START_TS = time.time()
PANEL_CAP = {"ipr": 290, "voice": 280, "pop": 150, "house": 290, "mops": 120, "geo": 420, "news": 300, "aiwire": 120, "devpulse": 200, "social": 150, "radar": 150, "cofacts": 90, "threads_g": 300, "mood": 200, "macro": 200, "supply": 200, "tw_pulse": 150, "revenue": 200}
SOFT_DEADLINE = START_TS + 660  # workflow 硬上限 900 秒，留 4 分鐘給收尾與 commit
HISTORY: dict[str, dict[str, list]] = {}
HIST_PATH = DATA / "history.json"
if HIST_PATH.exists():
    try:
        HISTORY = json.loads(HIST_PATH.read_text(encoding="utf-8"))
    except Exception:
        HISTORY = {}


def hist_put(group: str, key: str, date: str, value):
    """Upsert (date, value) into a date-keyed series; keeps it sorted; cap 400."""
    if value is None or date is None or not isinstance(value, (int, float)) or value != value:
        return
    series = HISTORY.setdefault(group, {}).setdefault(key, [])
    for row in reversed(series):
        if row[0] == date:
            row[1] = value
            return
        if row[0] < date:
            break
    series.append([date, value])
    series.sort(key=lambda r: r[0])
    if len(series) > 400:
        del series[: len(series) - 400]


def hist_get(group: str, key: str, n: int = 30):
    return [v for _, v in HISTORY.get(group, {}).get(key, [])[-n:]]


def safe_err(e) -> str:
    msg = re.sub(r"(api[_-]?key|key|token|secret|authorization)=[^&\s]+", r"\1=***", str(e), flags=re.I)  # 先遮再截
    return f"{type(e).__name__}: {msg[:160]}"[:180]


def run(pid: str, fn, keep_if_fresh_hours: float = 0, cheap: bool = False):
    """Run one panel fetcher. keep_if_fresh_hours>0 skips re-fetch when the
    previous file is newer than that (for daily/weekly sources)."""
    prev = load_prev(pid)
    if time.time() > SOFT_DEADLINE and not cheap:  # 本輪時間快用完（cheap＝只吃本輪結果、不打外部 API 的面板照跑）：後面的面板沿用上一輪，保證有 commit
        if prev:
            RESULTS[pid] = prev
        log(f"[{pid}] over soft deadline, keep previous")
        return
    if prev and prev.get("error"):
        # 失敗退避：上次失敗距今不到 1 小時（或該面板的更新週期，取小者）就不重試
        try:
            err_ts = datetime.fromisoformat(prev["error"].split(" ")[0].replace("Z", "+00:00"))
            if NOW - err_ts < timedelta(hours=min(keep_if_fresh_hours or 0.2, 1)):  # 即時面板失敗 12 分鐘後就重試
                RESULTS[pid] = prev
                log(f"[{pid}] backoff after error, skip")
                return
        except Exception:
            pass
    elif keep_if_fresh_hours and prev and prev.get("updatedAt"):
        try:
            t = datetime.fromisoformat(prev["updatedAt"].replace("Z", "+00:00"))
            if NOW - t < timedelta(hours=keep_if_fresh_hours):
                RESULTS[pid] = prev
                log(f"[{pid}] fresh, skip")
                return
        except Exception:
            pass
    t0 = time.time()
    import signal
    def _alarm(signum, frame):
        raise TimeoutError(f"panel cap {PANEL_CAP.get(pid, 240)}s")
    signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(PANEL_CAP.get(pid, 240))  # 單一面板上限，超過當一般失敗，不拖垮整輪
    try:
        doc = fn()
        signal.alarm(0)
        doc["updatedAt"] = NOW_ISO
        doc.pop("error", None)
        RESULTS[pid] = doc
        write_json(PANELS / f"{pid}.json", doc, indent=1)
        log(f"[{pid}] ok {time.time() - t0:.1f}s")
        TIMES[pid] = round(time.time() - t0, 1)
    except BaseException as e:  # noqa: BLE001
        signal.alarm(0)
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        log(f"[{pid}] FAIL {type(e).__name__}: {e}")
        TIMES[pid] = round(time.time() - t0, 1)
        if prev:
            prev["error"] = f"{NOW_ISO} {safe_err(e)}"
            RESULTS[pid] = prev
            write_json(PANELS / f"{pid}.json", prev, indent=1)
        else:
            RESULTS[pid] = {"updatedAt": None, "error": f"{NOW_ISO} {safe_err(e)}", "items": []}


# ---------- Yahoo Finance (batch quotes + 1 month series) ----------
_yahoo_cache: dict[str, dict] = {}
YAHOO_DOWN = False  # 收到 429 後本輪不再打 Yahoo，讓各面板保留舊值


def _yahoo_get(sym, params):
    global YAHOO_DOWN
    if YAHOO_DOWN:
        raise RuntimeError("yahoo rate-limited this run")
    try:
        return gjson(f"https://query2.finance.yahoo.com/v8/finance/chart/{sym}", params=params)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 429:
            YAHOO_DOWN = True
            raise RuntimeError("yahoo 429") from None
        raise


def yahoo_chart(sym: str, rng="1mo", interval="1d"):
    if sym in _yahoo_cache:
        return _yahoo_cache[sym]
    try:
        j = _yahoo_get(sym, {"range": rng, "interval": interval, "includePrePost": "false"})
    except Exception as e:  # noqa: BLE001
        if sym not in STOOQ or interval != "1d":
            raise
        log("yahoo_chart→stooq", sym, e)
        rows = stooq_daily(STOOQ[sym])
        series = [(d, c) for d, c, _ in rows]
        price = series[-1][1] if series else None
        prev = series[-2][1] if len(series) >= 2 else None
        out = {"price": price, "chg_pct": (price - prev) / prev * 100 if price and prev else None, "ccy": None, "series": series,
               "asOf": series[-1][0] if series else None, "thin": False, "source": "stooq"}
        _yahoo_cache[sym] = out
        return out
    res = j["chart"]["result"][0]
    meta = res["meta"]
    closes = res["indicators"]["quote"][0].get("close") or []
    ts = res.get("timestamp") or []
    off = meta.get("gmtoffset") or 0
    series = [(datetime.fromtimestamp(t + off, tz=timezone.utc).date().isoformat(), c) for t, c in zip(ts, closes) if c is not None]
    # 一律以 K 棒序列為準：最新價＝最後一根收盤（盤中為當日未完成棒），前收＝前一根。
    # 不用 regularMarketPrice／previousClose：期貨換月時那兩個值常來自不同合約，會出現 +60% 這種假漲跌。
    mkt_ts = meta.get("regularMarketTime")
    mkt_day = series[-1][0] if series else (datetime.fromtimestamp(mkt_ts + off, tz=timezone.utc).date().isoformat() if mkt_ts else None)
    price = series[-1][1] if series else meta.get("regularMarketPrice")
    prev, thin = None, False
    if len(series) >= 2:
        d_prev, c_prev = series[-2]
        gap = (datetime.fromisoformat(mkt_day) - datetime.fromisoformat(d_prev)).days
        if gap <= 7:
            prev = c_prev
        thin = gap > 3
    chg_pct = (price - prev) / prev * 100 if price is not None and prev else None
    out = {"price": price, "chg_pct": chg_pct, "ccy": meta.get("currency"), "series": series, "asOf": mkt_day, "thin": thin}
    _yahoo_cache[sym] = out
    return out


# ---------- panels ----------
def p_taiex():
    rows = gjson("https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK")
    if not rows:
        prev = load_prev("taiex")
        if prev:  # 月初尚無交易日：沿用上月最後值，不算錯誤
            prev.pop("error", None)
            return prev
        raise RuntimeError("empty")
    last = rows[-1]
    series = [(roc_to_iso(r["Date"]), num(r["TAIEX"])) for r in rows]
    for d, v in series:
        hist_put("taiex", "TAIEX", d, v)
    out = {
        "date": roc_to_iso(last["Date"]),
        "index": num(last["TAIEX"]),
        "change": num(last["Change"]),
        "value": num(last["TradeValue"]),
        "transactions": num(last["Transaction"]),
        "series": [v for _, v in series],
        "history": HISTORY.get("taiex", {}).get("TAIEX", [])[-60:],
    }
    # 清掉假的歷史點：週末，以及跟前一個交易日完全一樣的值（休市日被 MIS 備援重記一次，10/17、10/23、10/31 都發生過）
    ser = HISTORY.get("taiex", {}).get("TAIEX") or []
    clean = [r for i, r in enumerate(ser) if datetime.fromisoformat(r[0]).weekday() < 5 and not (i and ser[i - 1][1] == r[1])]
    if len(clean) != len(ser):
        HISTORY["taiex"]["TAIEX"] = clean
        out["history"] = clean[-60:]
    try:  # 日檔（FMTQIK）收盤後才更新：盤中與傍晚用 MIS 即時值
        q = twse_mis()
        day = datetime.fromtimestamp(q["tlong"], TPE).strftime("%Y-%m-%d") if q.get("tlong") else ""   # 用報價自己的成交時間（沒有就不記）：台北過午夜後不會把週五收盤記成週六
        if q.get("price") and q.get("prev") and day > out["date"] and q.get("asOf") and (NOW.timestamp() - q["asOf"]) < 12 * 3600:
            out.update({"index": q["price"], "change": round(q["price"] - q["prev"], 2), "date": day,
                        "live": datetime.fromtimestamp(q["asOf"], TPE).strftime("%H:%M"), "value": None, "transactions": None})
            if out["live"] >= "13:30":   # 收盤後：今天的收盤先記進歷史，首頁和終端機才會一致；隔天日檔出來會用官方值覆蓋
                hist_put("taiex", "TAIEX", day, q["price"])
                out["history"] = HISTORY.get("taiex", {}).get("TAIEX", [])[-60:]
    except Exception as e:  # noqa: BLE001
        log("taiex mis", e)
    return out


TW_WATCH = [("2912", "統一超", "通路"), ("1216", "統一", "食品"), ("2903", "遠百", "百貨"), ("2727", "王品", "餐飲"),
            ("2723", "美食-KY", "餐飲"), ("2707", "晶華", "飯店"), ("1476", "儒鴻", "機能服飾"), ("1477", "聚陽", "機能服飾")]
# 觀察清單：(區塊, 代號, 名稱, 小分類)；債券 ETF 在櫃買
TW_LIST = [("權值", c, n, "") for c, n in [("2330", "台積電"), ("2317", "鴻海"), ("2454", "聯發科"), ("2382", "廣達"), ("2308", "台達電"), ("3711", "日月光投控"),
                                          ("2881", "富邦金"), ("2882", "國泰金"), ("2412", "中華電"), ("2603", "長榮")]] + \
          [("ETF", "0050", "元大台灣50", "市值型"), ("ETF", "006208", "富邦台50", "市值型"), ("ETF", "0056", "元大高股息", "高股息"), ("ETF", "00878", "國泰永續高股息", "高股息"),
           ("ETF", "00919", "群益台灣精選高息", "高股息"), ("ETF", "00929", "復華台灣科技優息", "高股息"), ("ETF", "00940", "元大台灣價值高息", "高股息"),
           ("ETF", "00631L", "元大台灣50正2", "槓桿反向"), ("ETF", "00675L", "富邦臺灣加權正2", "槓桿反向"), ("ETF", "00632R", "元大台灣50反1", "槓桿反向"),
           ("ETF", "00679B", "元大美債20年", "債券"), ("ETF", "00687B", "國泰20年美債", "債券"), ("ETF", "00937B", "群益ESG投等債20+", "債券")] + \
          [("消費", c, n, g) for c, n, g in TW_WATCH]
TPEX_DAILY = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"


def _tpex_rows():
    for k in range(3):  # 櫃買偶爾傳到一半斷線
        try:
            return gjson(TPEX_DAILY, timeout=60)
        except Exception as e:  # noqa: BLE001
            log("tpex daily", k, e); time.sleep(2)
    return []


def p_tw_stocks():
    rows = gjson("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
    by = {r["Code"]: ("tse", r) for r in rows}
    trows = _tpex_rows()
    for r in trows:
        c = str(r.get("SecuritiesCompanyCode") or "").strip()
        if c and c not in by:
            by[c] = ("otc", r)
    items, date, otc = [], None, set()
    for sec, code, name, sub in TW_LIST:
        mk, r = by.get(code, (None, None))
        if not r:
            continue
        if mk == "tse":
            d, px, ch, val = roc_to_iso(r["Date"]), num(r["ClosingPrice"]), num(r["Change"]), num(r.get("TradeValue"))
        else:
            otc.add(code)
            d, px, ch, val = roc_to_iso(r.get("Date")), num(r.get("Close")), num(r.get("Change")), num(r.get("TransactionAmount"))
        date = max(date or d, d)
        hist_put("tw_stocks", code, d, px)
        items.append({"code": code, "name": name, "group": sub, "sec": sec, "price": px, "chg": ch, "value": val, "date": d,
                      "spark": hist_get("tw_stocks", code)})
    if not items:
        raise RuntimeError("no watch rows")
    # 主動式 ETF（代號結尾 A）：成交值前 10
    act = []
    for c, (mk, r) in by.items():
        if not re.match(r"^\d{5}A$", c):
            continue
        if mk == "tse":
            px, ch, val, nm = num(r["ClosingPrice"]), num(r["Change"]), num(r.get("TradeValue")), r.get("Name")
        else:
            px, ch, val, nm = num(r.get("Close")), num(r.get("Change")), num(r.get("TransactionAmount")), r.get("CompanyName")
        if px:
            act.append({"code": c, "name": (nm or "")[:12], "price": px, "chg": ch, "value": val, "mk": mk})
    act.sort(key=lambda x: -(x["value"] or 0))
    MIS_DIAG.clear()
    try:
        qs = twse_mis_quotes([it["code"] for it in items], otc=otc)
        live = [it for it in items if _mis_override(it, qs.get(it["code"]), date)]
        if live:
            date = max(it["date"] for it in live)
    except Exception as e:  # noqa: BLE001
        log("tw_stocks mis", e); MIS_DIAG.append("err " + safe_err(e)[:80])
    return {"date": date, "items": items, "active": act[:12], "activeN": len(act), "mis": MIS_DIAG[:6]}


def p_fx():
    r = get("https://rate.bot.com.tw/xrt/flcsv/0/day")
    r.encoding = "utf-8-sig"
    rows = list(csv.reader(io.StringIO(r.text)))
    header = rows[0]
    # 欄位：幣別, 匯率(現金/即期), 現金買入, 即期買入, ..., 匯率, 現金賣出, 即期賣出 ...
    # 台銀 CSV 的列：幣別, 現金買入, 即期買入, 遠期..., 現金賣出, 即期賣出, ...
    want = {"USD": "美元", "EUR": "歐元", "JPY": "日圓", "CNY": "人民幣"}
    items = []
    idx_buy = [i for i, h in enumerate(header) if "即期" in h]
    for row in rows[1:]:
        if not row:
            continue
        code = row[0].strip()
        if code in want and len(idx_buy) >= 2:
            buy, sell = num(row[idx_buy[0]]), num(row[idx_buy[1]])
            if buy is None:
                continue
            hist_put("fx", code, TODAY_TPE.isoformat(), (buy + sell) / 2 if sell else buy)
            items.append({"code": code, "name": want[code], "buy": buy, "sell": sell,
                          "spark": hist_get("fx", code)})
    order = ["USD", "EUR", "JPY", "CNY"]
    if items:
        items.sort(key=lambda x: order.index(x["code"]))
        return {"label": "台銀即期", "source": "bot", "items": items}
    raise RuntimeError("no fx rows; header=" + "|".join(header)[:120])


def p_fx_yahoo():
    pairs = [("USD", "美元", "TWD=X"), ("EUR", "歐元", "EURTWD=X"), ("JPY", "日圓", "JPYTWD=X"), ("CNY", "人民幣", "CNYTWD=X")]
    items = []
    for code, name, sym in pairs:
        try:
            q = yahoo_chart(sym)
        except Exception as e:  # noqa: BLE001
            log("fx yahoo", sym, e)
            continue
        for d, v in q["series"]:
            hist_put("fx_yahoo", code, d, v)
        items.append({"code": code, "name": name, "mid": q["price"], "chg_pct": q["chg_pct"],
                      "spark": [v for _, v in q["series"][-30:]]})
    if not items:
        raise RuntimeError("yahoo fx failed")
    return {"label": "Yahoo 中價", "source": "yahoo", "items": items}


def p_fx_any():
    try:
        return p_fx()
    except Exception as e:  # noqa: BLE001
        log("fx bot", e)
        return p_fx_yahoo()


SPORTY = re.compile(r"\b(vs\.?|@)\b|spread|o/u|over/under|\bnfl\b|\bnba\b|\bmlb\b|\bnhl\b|\bufc\b|\bmls\b|premier league|la liga|serie a|bundesliga|ligue 1|champions league|europa|ncaa|grand prix|\batp\b|\bwta\b|\bf1\b|super bowl|world series|stanley cup|world cup|\bcup\b|playoffs?|finals?\b|win the 20\d\d|\bmvp\b|heisman|ballon", re.I)


POLY_TOPICS = [("Fed／利率", "fed-rates", 3), ("經濟／通膨", "economy", 2), ("經濟／通膨", "inflation", 2), ("台海／中國", "china", 3),
               ("台灣選舉", "taiwan", 3), ("地緣政治", "geopolitics", 3), ("地緣政治", "middle-east", 2), ("地緣政治", "ukraine", 2),
               ("AI／科技", "ai", 3), ("AI／科技", "big-tech", 2), ("美國期中選舉", "midterms", 3), ("加密貨幣", "crypto", 2)]
POLY_NOISE = re.compile(r"\bon (January|February|March|April|May|June|July|August|September|October|November|December) \d|\d+\s*-\s*(January|February|March|April|May|June|July|August|September|October|November|December)? ?\d+\?|bankruptcy|aliens|Millennium Prize", re.I)


# ---------- 2026 五都選戰：Polymarket 機率（只看不押；台灣下注選舉違法）＋ 新聞聲量 ＋ 手動民調 ----------
ELECT_DAY = "2026-11-28"
ELECT_CITIES = [("台北", "taipei-mayor-election-winner-20260813125857100"), ("新北", "new-taipei-mayor-election-winner-20260813125857200"),
                ("台中", "taichung-mayor-election-winner-20260813125857400"), ("台南", "tainan-mayor-election-winner-20260813125857500"),
                ("高雄", "kaohsiung-mayor-election-winner-20260813125857600")]
ELECT_NAMES = {"Chiang Wan-an": ("蔣萬安", "國民黨"), "Puma Shen": ("沈伯洋", "民進黨"), "Lee Shu-chuan": ("李四川", "國民黨"),
               "Su Chiao-hui": ("蘇巧慧", "民進黨"), "Johnny Chiang": ("江啟臣", "國民黨"), "Ho Hsin-chun": ("何欣純", "民進黨"),
               "Hsieh Lung-chieh": ("謝龍介", "國民黨"), "Chen Ting-fei": ("陳亭妃", "民進黨"), "Lin Yi-feng": ("林義豐", ""),
               "Ko Chih-en": ("柯志恩", "國民黨"), "Lai Jui-lung": ("賴瑞隆", "民進黨"), "Huang Kuo-chang": ("黃國昌", "民眾黨")}
ELECT_MENTIONS = DATA / "elect_mentions.json"
# 政見主題：看候選人在哪些議題上被報導，再用勝率加權，推估接下來四年政策和預算的方向
ELECT_TOPICS = [("居住／社宅", r"社宅|社會住宅|住宅|租金|房價|囤房|都更|危老|打房"), ("托育／生育", r"托育|育兒|生育|少子|幼兒園|托嬰|育嬰|產後|兒童"),
                ("長照／高齡", r"長照|高齡|銀髮|老人|失智|敬老|照顧"), ("交通建設", r"捷運|輕軌|交通|公車|道路|鐵路|停車|機場|高鐵|塞車"),
                ("觀光／城市活動", r"觀光|旅遊|旅宿|城市行銷|演唱會|大型活動|夜市|跨年|燈會"), ("產業／AI 科技", r"產業|AI|人工智慧|半導體|科技|招商|園區|新創|台積電"),
                ("能源／環境", r"淨零|減碳|能源|電力|綠能|空污|空氣|環保|垃圾|缺水|水情|核電"), ("治安／防詐", r"治安|詐騙|防詐|毒品|警察|酒駕"),
                ("教育／青年", r"教育|學校|青年|學生|營養午餐|課後|租屋補貼"), ("運動／文化", r"運動|體育|巨蛋|球場|文化|藝文|博物館"),
                ("醫療／健康", r"醫療|醫院|健保|健康|急診"), ("補助／發錢", r"普發|補助|津貼|發現金|減稅|退稅|紅包")]


def p_elect():
    errs, today = [], TODAY_TPE.isoformat()
    # 1) 新聞聲量：每輪把看到的標題記下來（依日期去重），算每位候選人每天被提到幾次
    titles = []
    nw = RESULTS.get("news") or {}
    titles += [x.get("title") or "" for x in (nw.get("tw") or [])]
    for v in ((RESULTS.get("localnews") or {}).get("counties") or {}).values():
        titles += [x.get("title") or "" for x in (v if isinstance(v, list) else [])]
    titles += [x.get("title") or "" for x in ((RESULTS.get("ptt") or {}).get("items") or [])]
    try:
        store = json.loads(ELECT_MENTIONS.read_text(encoding="utf-8")) if ELECT_MENTIONS.exists() else {}
    except Exception:  # noqa: BLE001
        store = {}
    zh_names = [v[0] for v in ELECT_NAMES.values()]
    def add(d, nm, t):
        lst = store.setdefault(d, {}).setdefault(nm, [])
        h = t[:80]
        if h not in lst:
            lst.append(h)
    for t in set(titles):
        for nm in zh_names:
            if nm in t:
                add(today, nm, t)
    # 每 3 小時用 Google News 搜一次每位候選人，補足情報站本身沒收到的報導（依刊出日期歸檔）
    last = store.get("_gn_at") or ""
    if not last or (NOW - datetime.fromisoformat(last)).total_seconds() > 3 * 3600:
        for nm in zh_names:
            try:
                for it in _gnews_full(f'"{nm}"') or []:
                    d = datetime.fromisoformat(it["at"].replace("Z", "+00:00")).astimezone(TPE).date().isoformat()
                    if nm in it["title"] and d >= (TODAY_TPE - timedelta(days=20)).isoformat():
                        add(d, nm, it["title"])
                time.sleep(1)
            except Exception as e:  # noqa: BLE001
                errs.append(f"新聞 {nm}: {safe_err(e)}")
        store["_gn_at"] = NOW.isoformat()
    cut = (TODAY_TPE - timedelta(days=21)).isoformat()
    store = {d: v for d, v in store.items() if d.startswith("_") or d >= cut}
    write_json(ELECT_MENTIONS, store, separators=(",", ":"))
    days7 = [(TODAY_TPE - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    days14 = [(TODAY_TPE - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    # 2) 手動民調（ops/polls.json，說「更新民調」時由 Claude 填，附出處）
    try:
        polls = json.loads((ROOT / "ops" / "polls.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        polls = {}
    # 3) 預測市場
    cities = []
    for city, slug in ELECT_CITIES:
        try:
            evs = gjson("https://gamma-api.polymarket.com/events", params={"slug": slug}, timeout=30)
            ev = evs[0] if isinstance(evs, list) and evs else {}
            cands = []
            for m in ev.get("markets") or []:
                en = m.get("groupItemTitle") or ""
                if en not in ELECT_NAMES:
                    continue
                try:
                    p = float(json.loads(m.get("outcomePrices") or "[]")[0]) * 100
                except Exception:  # noqa: BLE001
                    continue
                if p < 1.5:
                    continue
                zh, party = ELECT_NAMES[en]
                key = f"{city}:{zh}"
                hist = HISTORY.get("elect", {}).get(key) or []
                if len(hist) < 5:  # 第一次：用 Polymarket 公開歷史價格回補開盤以來的日線
                    try:
                        tok = json.loads(m.get("clobTokenIds") or "[]")[0]
                        ph = gjson("https://clob.polymarket.com/prices-history", params={"market": tok, "interval": "max", "fidelity": "1440"}, timeout=30)
                        for pt in ph.get("history") or []:
                            d = datetime.fromtimestamp(int(pt["t"]), TPE).date().isoformat()
                            hist_put("elect", key, d, round(float(pt["p"]) * 100, 1))
                        time.sleep(0.3)
                    except Exception as e:  # noqa: BLE001
                        errs.append(f"{city} 回補: {safe_err(e)}")
                hist_put("elect", key, today, round(p, 1))
                h = HISTORY.get("elect", {}).get(key) or []
                prev7 = next((v for d, v in reversed(h) if d <= (TODAY_TPE - timedelta(days=7)).isoformat()), None)
                tc = {}
                for d in days14:
                    for t in store.get(d, {}).get(zh, []):
                        for tn, pat in ELECT_TOPICS:
                            if re.search(pat, t):
                                tc[tn] = tc.get(tn, 0) + 1
                cands.append({"name": zh, "party": party, "p": round(p, 1), "d7": round(p - prev7, 1) if prev7 is not None else None,
                              "spark": [v for _, v in h[-45:]], "news": [len(store.get(d, {}).get(zh, [])) for d in days7],
                              "n14": sum(len(store.get(d, {}).get(zh, [])) for d in days14),
                              "topics": sorted(tc.items(), key=lambda kv: -kv[1])[:4]})
            cands.sort(key=lambda c: -c["p"])
            vol, v24 = float(ev.get("volume") or 0), float(ev.get("volume24hr") or 0)
            rel = "可信" if vol >= 300000 else "普通" if vol >= 50000 and v24 >= 1000 else "偏弱" if vol >= 10000 else "幾乎沒交易"
            cities.append({"city": city, "cands": cands[:3], "vol": round(vol), "vol24": round(v24), "rel": rel,
                           "url": f"https://polymarket.com/event/{slug}", "polls": (polls.get(city) or [])[:3]})
            time.sleep(0.3)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{city}: {safe_err(e)}")
    if not cities:
        raise RuntimeError(f"elect: nothing {errs[:2]}")
    # 政策風向：每位候選人的議題占比 × 勝率，五都加總；兩大陣營都在講的議題另外標出（不管誰贏都會推）
    wind = {}
    for c in cities:
        for x in c["cands"]:
            tot = sum(v for _, v in x["topics"]) or 0
            for tn, v in x["topics"]:
                w = wind.setdefault(tn, {"score": 0.0, "cities": set(), "both": set(), "_side": {}})
                w["score"] += (x["p"] / 100) * (v / tot)
                w["cities"].add(c["city"])
                w["_side"].setdefault(c["city"], set()).add(x["party"] or x["name"])
    out_wind = []
    for tn, w in wind.items():
        both = sorted(ci for ci, sides in w["_side"].items() if len(sides) >= 2)
        out_wind.append({"topic": tn, "score": round(w["score"], 2), "cities": sorted(w["cities"]), "both": both})
    out_wind.sort(key=lambda r: -r["score"])
    return {"day": ELECT_DAY, "cities": cities, "wind": out_wind[:8], "days": days7, "pollsAt": polls.get("_updated"), "errs": errs[:5],
            "src": "Polymarket 公開報價（只看不押）＋ 情報站收進來的新聞與 PTT 標題 ＋ 手動整理民調"}


ZH_CACHE = DATA / "zh_cache.json"


def _zh_translate(texts, kind="預測市場題目"):
    """英文短句翻成台灣繁中，結果存在 data/zh_cache.json，翻過就不再翻（用 Flash-Lite，省額度）。失敗就回空，前端顯示原文。"""
    try:
        cache = json.loads(ZH_CACHE.read_text(encoding="utf-8")) if ZH_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    todo = [t for t in dict.fromkeys(texts) if t and t not in cache and re.search(r"[A-Za-z]", t)]
    if todo and GEMINI_KEY:
        for i in range(0, len(todo), 60):
            chunk = todo[i:i + 60]
            prompt = (f"把下面每一行{kind}翻成台灣繁體中文，口語、簡短，保留數字、日期、百分比與專有名詞的通用中文譯名"
                      "（例如 Fed＝聯準會、bps＝基點、Kuomintang＝國民黨、DPP＝民進黨）。不要加解釋。\n"
                      '輸出 JSON：{"items": [{"en": "原文", "zh": "譯文"}]}，順序與原文相同。\n\n' + "\n".join(chunk))
            try:
                js, _m = _gemini_json(prompt, lite_first=True, max_tokens=6000, timeout=45, max_models=2)
                for it in js.get("items") or []:
                    if it.get("en") in chunk and it.get("zh"):
                        cache[it["en"]] = it["zh"].strip()
            except Exception as e:  # noqa: BLE001
                log("zh translate", e); break
        try:
            if len(cache) > 3000:
                cache = dict(list(cache.items())[-3000:])
            write_json(ZH_CACHE, cache, separators=(",", ":"))
        except Exception as e:  # noqa: BLE001
            log("zh cache write", e)
    return {t: cache.get(t) for t in texts if cache.get(t)}


def p_poly():
    groups, seen, flat = {}, set(), []
    for label, tag, k in POLY_TOPICS:
        try:
            evs = gjson("https://gamma-api.polymarket.com/events", params={"tag_slug": tag, "active": "true", "closed": "false",
                                                                          "order": "volume24hr", "ascending": "false", "limit": 12}, timeout=30)
        except Exception as e:  # noqa: BLE001
            log("poly", tag, e); continue
        got = 0
        for ev in evs:
            title = ev.get("title") or ""
            if ev.get("id") in seen or SPORTY.search(title) or POLY_NOISE.search(title):
                continue
            outs = []
            for m in ev.get("markets") or []:
                if m.get("closed") or m.get("active") is False:
                    continue
                try:
                    yes = float(json.loads(m.get("outcomePrices") or "[]")[0]) * 100
                except Exception:  # noqa: BLE001
                    continue
                if yes < 0.5 or yes > 99.5:
                    continue
                d1 = m.get("oneDayPriceChange")
                outs.append({"name": (m.get("groupItemTitle") or ("Yes" if len(ev.get("markets") or []) == 1 else m.get("question") or ""))[:40],
                             "yes": round(yes, 1), "d1": round(d1 * 100, 1) if isinstance(d1, (int, float)) else None})
            if not outs:
                continue
            outs.sort(key=lambda o: -o["yes"])
            seen.add(ev.get("id"))
            e = {"title": title[:110], "slug": ev.get("slug") or "", "vol24h": round(ev.get("volume24hr") or 0), "end": (ev.get("endDate") or "")[:10],
                 "multi": len(ev.get("markets") or []) > 1, "outs": outs[:3]}
            groups.setdefault(label, []).append(e)
            top = outs[0]
            flat.append({"question": title + (f" — {top['name']}" if e["multi"] else ""), "slug": e["slug"], "yes": top["yes"], "d1": top["d1"],
                         "vol24h": e["vol24h"], "end": e["end"], "topic": label})
            got += 1
            if got >= k:
                break
        time.sleep(0.3)
    if not flat:
        raise RuntimeError("poly: nothing")
    order = []
    for label, _, _ in POLY_TOPICS:
        if label in groups and label not in order:
            order.append(label)
    texts = [e["title"] for g in groups.values() for e in g] + [o["name"] for g in groups.values() for e in g for o in e["outs"] if o["name"] != "Yes"] \
        + [x["question"] for x in flat]
    zh = _zh_translate(texts)
    for g in groups.values():
        for e in g:
            if zh.get(e["title"]):
                e["zh"] = zh[e["title"]]
            for o in e["outs"]:
                if zh.get(o["name"]):
                    o["zh"] = zh[o["name"]]
    for x in flat:
        if zh.get(x["question"]):
            x["zh"] = zh[x["question"]]
    return {"groups": [{"topic": t, "events": groups[t]} for t in order], "items": sorted(flat, key=lambda x: -(x["vol24h"] or 0))}


HN_KW = re.compile(r"OpenAI|Anthropic|Claude|GPT|Gemini|DeepMind|Google|Meta\b|Llama|Mistral|DeepSeek|Qwen|agent|LLM|model|Nvidia|Apple|Figma|Adobe|design", re.I)


def p_tech():
    since = (NOW - timedelta(days=7)).date().isoformat()
    out = {}
    try:
        gh = gjson("https://api.github.com/search/repositories",
                   params={"q": f"created:>{since}", "sort": "stars", "order": "desc", "per_page": 8},
                   headers={"Accept": "application/vnd.github+json", **({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]} if os.environ.get("GITHUB_TOKEN") else {})})
        out["github"] = [{"name": r["full_name"], "url": r["html_url"], "stars": r["stargazers_count"],
                          "lang": r.get("language"), "desc": (r.get("description") or "")[:90]} for r in gh["items"]]
    except Exception as e:  # noqa: BLE001
        log("github", e)
    try:
        hf = gjson("https://huggingface.co/api/models", params={"sort": "trendingScore", "limit": 8})
        out["hf"] = [{"id": m.get("modelId") or m.get("id"), "downloads": m.get("downloads"), "likes": m.get("likes"),
                      "task": m.get("pipeline_tag")} for m in hf]
    except Exception as e:  # noqa: BLE001
        log("hf", e)
    try:
        # 前 60 則裡先挑 AI／大廠相關，再依分數補滿 8 則（原本直接取前 8 則會被遊戲、雜聞埋掉發布新聞）
        ids = gjson("https://hacker-news.firebaseio.com/v0/topstories.json")[:60]
        hn = []
        for i in ids:
            s = gjson(f"https://hacker-news.firebaseio.com/v0/item/{i}.json")
            if s and s.get("title"):
                t = s["title"]
                hot = bool(HN_KW.search(t))
                hn.append({"title": t, "url": s.get("url") or f"https://news.ycombinator.com/item?id={i}",
                           "score": s.get("score"), "comments": s.get("descendants"), "hot": hot})
        hn.sort(key=lambda x: (not x["hot"], -(x["score"] or 0)))
        out["hn"] = hn[:8]
    except Exception as e:  # noqa: BLE001
        log("hn", e)
    if not out:
        raise RuntimeError("all three failed")
    return out


# ---------- OSS 雷達：GitHub Trending（舊 repo 突然爆紅）＋ Simon Willison ＋ HF 熱門 Spaces ＋ 盯梢 repo 新版本 ----------
OSS_WATCH = [  # (owner/repo, 顯示名) — 名單 2026-10-09 定
    ("Comfy-Org/ComfyUI", "ComfyUI"),
    ("nexu-io/open-design", "Open Design"),
    ("remotion-dev/remotion", "Remotion"),
    ("gitroomhq/postiz-app", "Postiz"),
    ("storytold/photocraft", "PhotoCraft"),
]
OSS_SPACE_SKIP = re.compile(r"uncensored|nsfw|nude|porn|hentai", re.I)


def _strip_tags(s: str) -> str:
    return " ".join(html_mod.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def _gh_trending(since="daily", limit=10):
    page = get("https://github.com/trending", params={"since": since}, headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0"}).text
    out = []
    for blk in re.findall(r"<article[^>]*Box-row[^>]*>(.*?)</article>", page, re.S):
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="/([^"/]+/[^"/]+)"', blk, re.S)
        if not m:
            continue
        name = m.group(1).strip()
        desc = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        lang = re.search(r'itemprop="programmingLanguage"[^>]*>(.*?)<', blk, re.S)
        stars = re.search(r'href="/' + re.escape(name) + r'/stargazers"[^>]*>(.*?)</a>', blk, re.S)
        today = re.search(r'([\d,]+)\s+stars?\s+(today|this week|this month)', _strip_tags(blk))
        out.append({"name": name, "url": "https://github.com/" + name,
                    "desc": _strip_tags(desc.group(1))[:110] if desc else "",
                    "lang": _strip_tags(lang.group(1)) if lang else None,
                    "stars": num(_strip_tags(stars.group(1)).replace(",", "")) if stars else None,
                    "today": num(today.group(1).replace(",", "")) if today else None})
        if len(out) >= limit:
            break
    if not out:
        raise RuntimeError("trending: 頁面結構變了，沒解析到 repo")
    return out


def _atom(url, source, limit=8):
    raw = get(url, headers={"User-Agent": "Mozilla/5.0"}).content
    root = ET.fromstring(raw.lstrip(b"\xef\xbb\xbf \r\n\t"))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in root.findall("a:entry", ns):
        title = (e.findtext("a:title", default="", namespaces=ns) or "").strip()
        link = ""
        for l in e.findall("a:link", ns):
            if l.get("rel") in (None, "alternate"):
                link = l.get("href") or ""; break
        at = (e.findtext("a:published", default="", namespaces=ns) or e.findtext("a:updated", default="", namespaces=ns) or "").strip()
        if title:
            out.append({"source": source, "title": title[:100], "url": link, "at": at[:19] + "Z" if len(at) >= 19 else at})
        if len(out) >= limit:
            break
    return out


OSSUSE_CACHE = DATA / "ossuse_cache.json"
OSSUSE_CATS = ("語言模型", "影像影片", "聲音語音", "AI agent", "開發工具", "資料與研究", "機器人與硬體", "其他")


def p_ossuse():
    """AI 與開源動態：GitHub 每日＋每週熱門、Hugging Face 熱門模型與 Spaces（累積 14 天），加上 HF Daily Papers（累積 7 天）。
    Gemini 依「對市場的意義」排序（不是依 Vin 用不用得上）：大廠發布、新能力、爆紅被大量採用的排前面；論文依讚數排、只做中文化。看過的不重複判讀。"""
    errs, cand = [], []
    for since, lim in (("weekly", 25), ("daily", 25)):
        try:
            for r in _gh_trending(since, lim):
                cand.append({"k": "gh:" + r["name"], "name": r["name"], "url": r["url"], "desc": (r.get("desc") or "").replace(f"Star {r['name'].replace('/', ' / ')}", "").strip()[:200],
                             "src": "GitHub", "lang": r.get("lang") or "", "stars": r.get("stars"), "gain": r.get("today"), "gain_w": since == "weekly"})
        except Exception as e:  # noqa: BLE001
            errs.append(f"GitHub {since}: {safe_err(e)}")
    try:
        for m in gjson("https://huggingface.co/api/models", params={"sort": "trendingScore", "limit": 40}):
            if m.get("id") and not OSS_SPACE_SKIP.search(m["id"]):
                cand.append({"k": "hf:" + m["id"], "name": m["id"], "url": "https://huggingface.co/" + m["id"], "desc": m.get("pipeline_tag") or "",
                             "src": "HF 模型", "stars": m.get("likes"), "gain": None})
    except Exception as e:  # noqa: BLE001
        errs.append("HF 模型: " + safe_err(e))
    try:
        for sp in gjson("https://huggingface.co/api/spaces", params={"sort": "trendingScore", "limit": 40}):
            if sp.get("id") and not OSS_SPACE_SKIP.search(sp["id"]):
                cand.append({"k": "sp:" + sp["id"], "name": sp["id"], "url": "https://huggingface.co/spaces/" + sp["id"], "desc": sp.get("sdk") or "",
                             "src": "HF Spaces", "stars": sp.get("likes"), "gain": None})
    except Exception as e:  # noqa: BLE001
        errs.append("HF Spaces: " + safe_err(e))
    # HF Daily Papers：今天和前兩天的清單（週末、假日當天可能很少）
    paps = []
    for d in (None, TODAY_TPE - timedelta(days=1), TODAY_TPE - timedelta(days=2)):
        try:
            rows = gjson("https://huggingface.co/api/daily_papers", params={"limit": 100, **({"date": d.isoformat()} if d else {})})
            for x in rows if isinstance(rows, list) else []:
                pp = x.get("paper") or x
                pid, title = pp.get("id"), (pp.get("title") or x.get("title") or "").strip()
                if not pid or not title:
                    continue
                paps.append({"k": "pa:" + str(pid), "name": title[:200], "url": "https://huggingface.co/papers/" + str(pid), "src": "論文",
                             "desc": (pp.get("ai_summary") or pp.get("summary") or "")[:400], "stars": pp.get("upvotes") or x.get("upvotes") or 0,
                             "org": ((x.get("organization") or {}).get("fullname") or (x.get("organization") or {}).get("name") or ""),
                             "day": (x.get("publishedAt") or pp.get("publishedAt") or "")[:10], "gh": pp.get("githubRepo") or ""})
        except Exception as e:  # noqa: BLE001
            errs.append(f"HF Daily Papers{' ' + d.isoformat() if d else ''}: {safe_err(e)}")
    if not cand and not paps:
        raise RuntimeError("ossuse: " + "; ".join(errs))
    cache = {}
    if OSSUSE_CACHE.exists():
        try:
            cache = json.loads(OSSUSE_CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    now = NOW.isoformat()
    for c in cand + paps:   # 指標每輪更新；第一次看到的時間留著
        x = cache.setdefault(c["k"], {"first": now})
        x.update({k: v for k, v in c.items() if k != "k" and v is not None})
        x["last"] = now
    todo = [k for k, x in cache.items() if not k.startswith("pa:") and "sig" not in x][:50]
    if todo and GEMINI_KEY:
        lines = "\n".join(f'{i}. [{cache[k]["src"]}] {cache[k]["name"]}｜{cache[k].get("lang", "")}｜{cache[k].get("desc", "")}' for i, k in enumerate(todo))
        prompt = ("你是科技產業分析師，幫一位想掌握 AI 與軟體市場最新動態的讀者整理 GitHub 和 Hugging Face 這週的熱門項目。"
                  "依「這件事對市場的意義」判斷，不要依讀者的職業或用不用得上判斷；語言模型、agent、晶片推論、開發工具、機器人都一樣重要。逐一判斷：\n"
                  "sig 0～3：3＝大廠或知名團隊的重要發布、新能力突破、開源追上閉源、短時間爆紅被大量採用；2＝能代表一個正在成形的趨勢；1＝一般熱門；"
                  "0＝雜訊（教學合集、清單、重複上架、灌星、與 AI 和軟體趨勢無關）。寧可給低分，3 分要少。\n"
                  "zh：一句繁體中文說它是什麼，15～25 字，有知名產品可比就比（例如「開源版的 Cursor」），不要用「專為」「一款」「打造」「強大的」，句尾不要句號。\n"
                  "why：sig 2 以上才寫，為什麼值得注意、代表市場往哪裡走，30 字內，講具體（誰做的、追上誰、打破什麼）。\n"
                  "ease：瀏覽器就能用｜下載安裝｜要寫程式（HF Spaces 通常是瀏覽器就能用；模型通常要寫程式，除非有現成的 App）。\n"
                  "cat：" + "|".join(OSSUSE_CATS) + "。\n"
                  "只回 JSON：{\"items\": [{\"i\": 編號, \"sig\": 分數, \"zh\": \"\", \"why\": \"\", \"ease\": \"\", \"cat\": \"\"}]}\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=9000, timeout=100, lite_first=True, max_models=3)
            for r in _items_of(data):
                try:
                    k = todo[int(r.get("i"))]
                    u = max(0, min(3, int(r.get("sig") or 0)))
                except (TypeError, ValueError, IndexError):
                    continue
                cat, ease = str(r.get("cat") or ""), str(r.get("ease") or "")
                cache[k].update({"sig": u, "zh": str(r.get("zh") or "").rstrip("。.")[:40], "why": str(r.get("why") or "").rstrip("。.")[:48] if u >= 2 else "",
                                 "ease": ease if ease in ("瀏覽器就能用", "下載安裝", "要寫程式") else "", "cat": cat if cat in OSSUSE_CATS else "其他"})
        except Exception as e:  # noqa: BLE001
            errs.append("判讀: " + safe_err(e))
    # 論文：依讚數取前段，翻成中文標題＋一句白話（不篩題目）
    pcut = (NOW - timedelta(days=7)).isoformat()
    ptop = sorted([k for k, x in cache.items() if k.startswith("pa:") and (x.get("last") or "") >= pcut], key=lambda k: -(cache[k].get("stars") or 0))[:20]
    ptodo = [k for k in ptop if cache[k].get("zv") != 2]
    if ptodo and GEMINI_KEY:
        lines = "\n".join(f'{i}. {cache[k]["name"]}｜{cache[k].get("org", "")}｜{cache[k].get("desc", "")[:300]}' for i, k in enumerate(ptodo))
        prompt = ("下面是 Hugging Face Daily Papers 讚數最高的 AI 論文。逐篇用台灣用語的繁體中文寫：\n"
                  "zh：中文標題，說它做到什麼，12～24 字，用一般人聽得懂的話，不要直譯英文標題、不要中國用語。\n"
                  "why：一句白話，非研究人員也看得懂：解決什麼問題、比之前好在哪，35 字內。\n"
                  "兩者都不要用「打造」「專為」「首創」「賦能」「一款」，不要用蒸餾、詞元、token、梯度這類術語（非用不可就加一句白話解釋），句尾不要句號。\n"
                  "cat：" + "|".join(OSSUSE_CATS) + "。\n"
                  "只回 JSON：{\"items\": [{\"i\": 編號, \"zh\": \"\", \"why\": \"\", \"cat\": \"\"}]}\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=6000, timeout=90, lite_first=True, max_models=3)
            for r in _items_of(data):
                try:
                    k = ptodo[int(r.get("i"))]
                except (TypeError, ValueError, IndexError):
                    continue
                cat = str(r.get("cat") or "")
                cache[k].update({"zh": str(r.get("zh") or "").rstrip("。.")[:40], "why": str(r.get("why") or "").rstrip("。.")[:56], "cat": cat if cat in OSSUSE_CATS else "其他", "zv": 2})
        except Exception as e:  # noqa: BLE001
            errs.append("論文判讀: " + safe_err(e))
    cut = (NOW - timedelta(days=14)).isoformat()
    cache = {k: x for k, x in cache.items() if (x.get("last") or "") >= (pcut if k.startswith("pa:") else cut)}
    write_json(OSSUSE_CACHE, cache, separators=(",", ":"))
    hot = [dict(x, k=k) for k, x in cache.items() if not k.startswith("pa:") and x.get("sig", 0) >= 2]
    hot.sort(key=lambda x: (-x["sig"], -(x.get("gain") or 0), -(x.get("stars") or 0)))
    papers = [dict(cache[k], k=k) for k in ptop]
    slim = lambda x: {k: x.get(k) for k in ("name", "url", "src", "zh", "why", "ease", "cat", "sig", "stars", "gain", "gain_w", "first", "org", "day", "gh")}
    return {"hot": [slim(x) for x in hot[:30]], "papers": [slim(x) for x in papers[:15]],
            "n_seen": sum(1 for k in cache if not k.startswith("pa:")), "n_judged": sum(1 for k, x in cache.items() if not k.startswith("pa:") and "sig" in x),
            "n_papers": sum(1 for k in cache if k.startswith("pa:")), "errs": errs[:6],
            "src": "GitHub Trending（每日、每週）、Hugging Face 熱門模型與 Spaces（近 14 天）、HF Daily Papers（近 7 天）；重要性由 Gemini 依對市場的意義判讀"}


def p_oss():
    errs, out = [], {}
    gh_hdr = {"Accept": "application/vnd.github+json", **({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]} if os.environ.get("GITHUB_TOKEN") else {})}
    try:
        out["trending"] = _gh_trending("daily", 10)
    except Exception as e:  # noqa: BLE001
        errs.append("GitHub Trending: " + safe_err(e))
    # Gemini 一句話：只替「沒看過的 repo」補，一輪最多一次呼叫；看過的從上一輪快取帶出，不重複花額度
    # ZH_VER 改版時舊快取作廢、全部重寫；寫得爛的（套話、重複詞）不進快取，下一輪再試一次，第二次就收
    ZH_VER = "v2"
    prev = load_prev("oss") or {}
    same = prev.get("zh_ver") == ZH_VER
    cache = dict(prev.get("zh_cache") or {}) if same else {}
    tries = dict(prev.get("zh_tries") or {}) if same else {}
    todo = [r for r in out.get("trending") or [] if r["name"] not in cache]
    if todo and GEMINI_KEY:
        lines = "\n".join(f"- {r['name']}｜{r.get('lang') or '—'}｜{r.get('desc') or '（沒有描述）'}" for r in todo)
        prompt = f"""下面是今天 GitHub Trending 上的 repo（名稱｜語言｜英文描述）。替每一個寫一句繁體中文、台灣用語的說明，讓不寫程式的設計師一看就懂它是什麼、能拿來幹嘛。

寫法：
- 15 到 25 字，直接講它做什麼，動詞開頭或直接講它是什麼
- 有知名產品可以比，就說「像 Photoshop 的開源版」這種講法，比抽象描述好懂
- 同一個詞在一句裡只能出現一次
- 不要用：「專為…設計」「一款」「打造」「賦能」「極致」「實用的」「強大的」，也不要每句都用「工具」結尾
- 描述太少看不出用途，就寫「描述太少，看不出用途」，不要猜

好的寫法：
- 把 PS5 遊戲搬到電腦上跑
- 讓 AI 寫程式助手畫出好看的架構圖
- 像 Photoshop 的開源版，用 Rust 從零重寫
- 讓 Claude 跨對話記住你講過的事

不要這樣寫：
- 專為藝術家設計的創作引擎（套話，沒講它做什麼）
- 有圖形介面的除錯與除錯輔助軟體（同一個詞重複）
- 分享給 AI 助理使用的實用工作技能（空泛）

輸出 JSON：{{"items": [{{"name": "owner/repo", "zh": "一句話"}}]}}

{lines}"""
        bad = re.compile(r"專為|一款|打造|賦能|極致|實用的|強大的")
        try:
            js, _model = _gemini_json(prompt, lite_first=True)
            for it in (js.get("items") or []):
                nm, zh = (it.get("name") or "").strip(), (it.get("zh") or "").strip().rstrip("。")
                if not (nm and zh):
                    continue
                poor = bool(bad.search(zh) or re.search(r"([\u4e00-\u9fff]{2,}).*\1", zh))
                if poor and tries.get(nm, 0) < 1:
                    tries[nm] = tries.get(nm, 0) + 1  # 這輪先不收，下一輪重寫
                    continue
                cache[nm] = "" if poor else zh[:40]  # 重寫還是爛就放棄，頁面改顯示英文描述，也不再花額度重試
                tries.pop(nm, None)
        except Exception as e:  # noqa: BLE001
            errs.append("Gemini 摘要: " + safe_err(e))
    for r in out.get("trending") or []:
        if cache.get(r["name"]):
            r["zh"] = cache[r["name"]]
    out["zh_ver"] = ZH_VER
    out["zh_tries"] = dict(list(tries.items())[-100:])
    out["zh_cache"] = dict(list(cache.items())[-300:])
    try:
        out["simonw"] = _atom("https://simonwillison.net/atom/everything/", "Simon Willison", 8)
    except Exception as e:  # noqa: BLE001
        errs.append("Simon Willison: " + safe_err(e))
    try:
        sp = gjson("https://huggingface.co/api/spaces", params={"sort": "trendingScore", "limit": 20})
        out["spaces"] = [{"id": s.get("id"), "likes": s.get("likes"), "sdk": s.get("sdk"), "url": "https://huggingface.co/spaces/" + (s.get("id") or "")}
                         for s in sp if s.get("id") and not OSS_SPACE_SKIP.search(s["id"])][:8]
    except Exception as e:  # noqa: BLE001
        errs.append("HF Spaces: " + safe_err(e))
    rel = []
    for repo, label in OSS_WATCH:
        try:
            rs = gjson(f"https://api.github.com/repos/{repo}/releases", params={"per_page": 1}, headers=gh_hdr)
            if rs:
                r = rs[0]
                rel.append({"repo": repo, "label": label, "tag": (r.get("tag_name") or "")[:40], "title": (r.get("name") or r.get("tag_name") or "")[:90],
                            "url": r.get("html_url"), "at": r.get("published_at") or ""})
            else:  # 沒發 Release 的專案退回看最新 tag
                ts = gjson(f"https://api.github.com/repos/{repo}/tags", params={"per_page": 1}, headers=gh_hdr)
                if ts:
                    rel.append({"repo": repo, "label": label, "tag": ts[0].get("name", "")[:40], "title": ts[0].get("name", "")[:90],
                                "url": f"https://github.com/{repo}/releases/tag/{ts[0].get('name', '')}", "at": ""})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{label}: " + safe_err(e))
    rel.sort(key=lambda x: x.get("at") or "", reverse=True)
    out["releases"] = rel
    if not any(out.get(k) for k in ("trending", "simonw", "spaces", "releases")):
        raise RuntimeError(f"oss: nothing {errs[:3]}")
    out["errs"] = errs[:6]
    return out


def p_trends():
    r = get("https://trends.google.com/trending/rss", params={"geo": "TW"})
    root = ET.fromstring(r.content)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        traffic = (it.findtext("ht:approx_traffic", namespaces=ns) or "").strip()
        news = it.find("ht:news_item", ns)
        headline, link = "", ""
        if news is not None:
            headline = (news.findtext("ht:news_item_title", namespaces=ns) or "").strip()
            link = (news.findtext("ht:news_item_url", namespaces=ns) or "").strip()
        # 過濾非繁中／英文標題（簡體、日文）
        if re.search(r"[぀-ヿ]", headline) or re.search(r"[们这个说时会为发对]", headline):
            headline = ""
        items.append({"title": title, "traffic": traffic, "news": headline[:48], "url": link})
        if len(items) >= 12:
            break
    if not items:
        raise RuntimeError("empty rss")
    return {"items": items}


LUX = [("MC.PA", "LVMH"), ("KER.PA", "Kering"), ("RMS.PA", "Hermès"), ("ITX.MC", "Inditex"),
       ("9983.T", "Fast Retailing"), ("NKE", "Nike"), ("1913.HK", "Prada"), ("BRBY.L", "Burberry")]


def p_luxury():
    items, as_of = [], None
    for sym, name in LUX:
        try:
            q = yahoo_chart(sym)
        except Exception as e:  # noqa: BLE001
            log("lux", sym, e)
            continue
        as_of = max(as_of or "", q["asOf"] or "")
        for d, v in q["series"]:
            hist_put("luxury", sym, d, v)
        items.append({"sym": sym, "name": name, "price": q["price"], "chg_pct": q["chg_pct"], "ccy": q["ccy"],
                      "spark": [v for _, v in q["series"][-30:]]})
    if not items:
        raise RuntimeError("no quotes")
    return {"label": "最近收盤", "asOf": as_of, "items": items}


CMD = [("CT=F", "棉花", "USc/lb"), ("CL=F", "WTI 原油", "USD/bbl"), ("BZ=F", "Brent 原油", "USD/bbl"),
       ("HG=F", "銅", "USD/lb"), ("ALI=F", "鋁", "USD/t"), ("GC=F", "黃金", "USD/oz"), ("SI=F", "白銀", "USD/oz"),
       ("TIO=F", "鐵礦砂 62%", "USD/t"), ("HRC=F", "熱軋鋼捲", "USD/t")]
FRED_SERIES = {"CT=F": "PCOTTINDUSDM", "CL=F": "DCOILWTICO", "BZ=F": "DCOILBRENTEU", "HG=F": "PCOPPUSDM", "ALI=F": "PALUMUSDM"}


def fred(series_id, n=40):
    j = gjson("https://api.stlouisfed.org/fred/series/observations",
              params={"series_id": series_id, "api_key": FRED_KEY, "file_type": "json", "sort_order": "desc", "limit": n})
    obs = [(o["date"], num(o["value"])) for o in j["observations"] if num(o["value"]) is not None]
    obs.reverse()
    return obs


def p_commodities():
    items, as_of = [], None
    for sym, name, unit in CMD:
        q = None
        try:
            q = yahoo_chart(sym)
        except Exception as e:  # noqa: BLE001
            log("cmdty yahoo", sym, e)
            if FRED_KEY and sym in FRED_SERIES:
                try:
                    obs = fred(FRED_SERIES[sym])
                    q = {"price": obs[-1][1], "chg_pct": (obs[-1][1] - obs[-2][1]) / obs[-2][1] * 100 if len(obs) > 1 else None,
                         "ccy": "USD", "series": obs, "asOf": obs[-1][0], "fred": True}
                except Exception as e2:  # noqa: BLE001
                    log("cmdty fred", sym, e2)
        if not q:
            continue
        as_of = max(as_of or "", q["asOf"] or "")
        for d, v in q["series"]:
            hist_put("commodities", sym + ("_fred" if q.get("fred") else ""), d, v)
        items.append({"sym": sym, "name": name, "unit": unit, "price": q["price"], "chg_pct": q["chg_pct"],
                      "spark": [v for _, v in q["series"][-30:]]})
    shipping = []
    try:
        html = re.sub(r"<[^>]+>", " ", get("https://www.drewry.co.uk/supply-chain-advisors/supply-chain-expertise/world-container-index-assessed-by-drewry").text)
        # 只看含 "per 40ft" 的那一句，避免抓到頁面其他數字
        sent = next((x for x in re.split(r"(?<=[.!?])\s+", html) if re.search(r"per\s*40ft", x, re.I) and re.search(r"\$[\d,]{4,6}", x)), "")
        m = re.search(r"\$([\d,]{4,6})\s*per\s*40ft", sent)
        pct = re.search(r"(decreased|increased|fell|rose|down|up)\s+(?:by\s+)?(\d+(?:\.\d+)?)%", sent, re.I)
        dt = re.search(r"(\d{1,2}\s+[A-Z][a-z]+\s+20\d\d)", sent) or re.search(r"(\d{1,2}\s+[A-Z][a-z]+\s+20\d\d)", html)
        if m:
            val = num(m.group(1))
            chg = None
            if pct:
                chg = num(pct.group(2)) * (-1 if pct.group(1).lower() in ("decreased", "fell", "down") else 1)
            key_date = TODAY_TPE.isoformat()
            if dt:
                for fmt_ in ("%d %b %Y", "%d %B %Y"):
                    try:
                        key_date = datetime.strptime(dt.group(1), fmt_).date().isoformat()
                        break
                    except ValueError:
                        continue
            hist_put("shipping", "WCI", key_date, val)
            shipping.append({"name": "Drewry WCI", "value": val, "unit": "USD/40ft", "date": dt.group(1) if dt else "",
                             "chg_pct": chg, "chg_label": "週%", "spark": hist_get("shipping", "WCI", 20)})
    except Exception as e:  # noqa: BLE001
        log("drewry", e)
    prev = load_prev("commodities") or {}
    if not shipping and prev.get("shipping"):
        shipping = prev["shipping"]
    if not items:
        raise RuntimeError("no commodity quotes")
    return {"label": "期貨近月", "asOf": as_of, "items": items, "shipping": shipping}


REV_WATCH = {"2912": "統一超", "5903": "全家", "5904": "寶雅", "2903": "遠百", "8454": "momo", "8044": "PChome", "1216": "統一",
             "2330": "台積電", "2317": "鴻海", "2382": "廣達"}
REV_GROUP = {"2330": "供應鏈", "2317": "供應鏈", "2382": "供應鏈"}  # 其餘＝通路


def p_revenue():
    items = {}
    # 1) FinMind 一次拿上市＋上櫃（免 token 也可，額度較低）
    try:
        start = (TODAY_TPE - timedelta(days=430)).isoformat()
        headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"} if FINMIND_TOKEN else {}
        for code, name in REV_WATCH.items():
            try:
                j = gjson("https://api.finmindtrade.com/api/v4/data",
                          params={"dataset": "TaiwanStockMonthRevenue", "data_id": code, "start_date": start}, headers=headers)
                rows = j.get("data") or []
                if len(rows) < 2:
                    continue
                rows.sort(key=lambda r: (r["revenue_year"], r["revenue_month"]))
                last, prevm = rows[-1], rows[-2]
                yoy = next((r for r in rows if r["revenue_year"] == last["revenue_year"] - 1 and r["revenue_month"] == last["revenue_month"]), None)
                rev = last["revenue"] / 1000  # 元 → 千元
                items[code] = {"code": code, "name": name, "rev": rev, "group": REV_GROUP.get(code, "通路"),
                               "mom": (last["revenue"] - prevm["revenue"]) / prevm["revenue"] * 100 if prevm["revenue"] else None,
                               "yoy": (last["revenue"] - yoy["revenue"]) / yoy["revenue"] * 100 if yoy and yoy["revenue"] else None,
                               "period": f"{last['revenue_year']}/{last['revenue_month']:02d}",
                               "spark": [r["revenue"] / 1000 for r in rows[-13:]]}
            except Exception as e:  # noqa: BLE001
                log("finmind", code, e)
            time.sleep(0.4)
    except Exception as e:  # noqa: BLE001
        log("finmind revenue", e)
    # 2) 證交所／櫃買 備援
    if len(items) < len(REV_WATCH):
        for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap05_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"):
            try:
                for r in gjson(url):
                    code = r.get("公司代號")
                    if code in REV_WATCH and code not in items:
                        items[code] = {"code": code, "name": REV_WATCH[code], "group": REV_GROUP.get(code, "通路"),
                                       "rev": num(r.get("營業收入-當月營收")),
                                       "mom": num(r.get("營業收入-上月比較增減(%)")),
                                       "yoy": num(r.get("營業收入-去年同月增減(%)")),
                                       "period": roc_ym(r.get("資料年月"))}
            except Exception as e:  # noqa: BLE001
                log("revenue fallback", url, e)
    # 3) 全體上市櫃月營收依產業加總：哪個產業的營收在長
    agg, period, errs = {}, None, []
    for mk, url in (("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"), ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O")):
        try:
            for r in gjson(url):
                ind = (r.get("產業別") or "").strip() or "其他"
                cur, ly, pm = num(r.get("營業收入-當月營收")), num(r.get("營業收入-去年當月營收")), num(r.get("營業收入-上月營收"))
                if not cur or cur <= 0 or not ly or ly <= 0 or re.search(r"金融|保險|證券", ind):  # 金融業營收含投資損益、會出現負值，不適合比
                    continue
                period = period or roc_ym(r.get("資料年月"))
                a = agg.setdefault(ind, {"name": ind, "cur": 0.0, "ly": 0.0, "pm": 0.0, "n": 0, "top": []})
                a["cur"] += cur; a["ly"] += ly; a["n"] += 1
                if pm and pm > 0:
                    a["pm"] += pm; a["cur_pm"] = a.get("cur_pm", 0) + cur
                if True:
                    a["top"].append((cur - ly, r.get("公司名稱") or r.get("公司簡稱") or r.get("公司代號"), round((cur - ly) / ly * 100, 1)))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{mk}全體營收: {safe_err(e)}")
    inds = []
    for a in agg.values():
        if a["n"] < 3 or not a["ly"]:
            continue
        a["top"].sort(key=lambda t: -t[0])
        inds.append({"name": a["name"], "n": a["n"], "rev": round(a["cur"]), "yoy": round((a["cur"] - a["ly"]) / a["ly"] * 100, 1),
                     "mom": round((a.get("cur_pm", 0) - a["pm"]) / a["pm"] * 100, 1) if a["pm"] else None,
                     "lead": [{"name": str(t[1])[:10], "yoy": t[2]} for t in a["top"][:2]]})
    inds.sort(key=lambda x: -x["yoy"])
    if not items and not inds:
        raise RuntimeError("no revenue rows")
    order = list(REV_WATCH)
    return {"items": sorted(items.values(), key=lambda x: order.index(x["code"])), "inds": inds, "ind_period": period, "errs": errs}


# ---------- ETF 存股族：集保戶股權分散表（每週）裡 ETF 的持有人數 ----------
def p_etfholders():
    import csv, io
    raw = get("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5", timeout=90).content.decode("utf-8-sig", "replace")
    rows = list(csv.reader(io.StringIO(raw)))
    if len(rows) < 100:
        raise RuntimeError("tdcc 1-5: too few rows")
    hdr = rows[0]
    ci = {k: i for i, k in enumerate(hdr)}
    i_d, i_c, i_l, i_n = (ci.get("資料日期", 0), ci.get("證券代號", 1), ci.get("持股分級", 2), ci.get("人數", 3))
    date, etf, allh = None, {}, 0
    for r in rows[1:]:
        if len(r) <= i_n or r[i_l].strip() != "17":  # 17 = 合計
            continue
        date = date or r[i_d].strip()
        code, n = r[i_c].strip(), num(r[i_n]) or 0
        allh += n
        if code.startswith("00"):
            etf[code] = n
    if not etf:
        raise RuntimeError("tdcc 1-5: no ETF rows")
    d = f"{date[:4]}-{date[4:6]}-{date[6:8]}" if date and len(date) == 8 else TODAY_TPE.isoformat()
    names = {}
    for url, kc, kn in (("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "Name"),
                        ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", "SecuritiesCompanyCode", "CompanyName")):
        try:
            for x in gjson(url):
                if str(x.get(kc, "")).startswith("00"):
                    names[x[kc]] = (x.get(kn) or "").strip()
        except Exception as e:  # noqa: BLE001
            log("etf names", url, e)
    total = sum(etf.values())
    prev_total = next((v for dd, v in reversed(HISTORY.get("etf", {}).get("holders_total", [])) if dd < d), None)
    hist_put("etf", "holders_total", d, total)
    hist_put("etf", "share_pct", d, round(total / allh * 100, 2) if allh else None)
    top = sorted(etf.items(), key=lambda kv: -kv[1])[:40]
    items = []
    for code, n in top:
        pv = next((v for dd, v in reversed(HISTORY.get("etf", {}).get("h:" + code, [])) if dd < d), None)
        hist_put("etf", "h:" + code, d, n)
        items.append({"code": code, "name": names.get(code, code)[:14], "n": n, "chg": (n - pv) if pv else None,
                      "chg_pct": round((n - pv) / pv * 100, 2) if pv else None})
    return {"date": d, "total": total, "chg": (total - prev_total) if prev_total else None, "n_etf": len(etf),
            "share_pct": round(total / allh * 100, 2) if allh else None, "spark": hist_get("etf", "holders_total", 26),
            "items": items, "src": "集保結算所 集保戶股權分散表（每週）；人數為各 ETF 持有人數加總（同一人持有多檔會重複計算）"}


# ---------- 稅籍新開家數：財政部全國營業（稅籍）登記，細類行業代碼（每天更新，只含營業中） ----------
TAXREG_CODES = DATA / "taxreg_codes.json"
# 消費與生活服務類（行業代碼前兩碼）：零售、電商、住宿餐飲、廣告設計攝影、教育、照顧、藝文運動娛樂、個人服務
TAXREG_CONSUMER = {"47", "48", "55", "56", "73", "74", "76", "85", "87", "88", "90", "91", "93", "96"}


def p_taxreg():
    """各細類行業近 6 個月新設家數年增。資料只含營業中的店、最近 1–2 個月登錄還沒補齊，
    兩者都會讓原始年增偏低，所以每個行業都除以「全體」的比值，看的是相對全體的成長。"""
    import zipfile, io, csv as _csv
    from collections import defaultdict
    raw = get("https://eip.fia.gov.tw/data/BGMOPEN1.zip", timeout=300).content
    z = zipfile.ZipFile(io.BytesIO(raw))
    m0 = TODAY_TPE.replace(day=1)
    def mback(k):
        y, m = m0.year, m0.month - k
        while m <= 0:
            y, m = y - 1, m + 12
        return f"{y}-{m:02d}"
    w6, w3 = [mback(k) for k in range(6, 0, -1)], [mback(k) for k in range(3, 0, -1)]
    l6, l3 = [mback(k + 12) for k in range(6, 0, -1)], [mback(k + 12) for k in range(3, 0, -1)]
    keep = set(mback(k) for k in range(1, 26))
    cnt = defaultdict(lambda: defaultdict(int))  # code -> ym -> n（主＋副行業都算，同一家同一碼只算一次）
    names, total, asof, rows = {}, defaultdict(int), "", 0
    with z.open(z.infolist()[0]) as fh:
        rd = _csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
        hdr = next(rd)
        ci = {h.strip(): i for i, h in enumerate(hdr)}
        idate = ci["設立日期"]
        pairs = [(ci[c], ci[n]) for c, n in (("行業代號", "名稱"), ("行業代號1", "名稱1"), ("行業代號2", "名稱2"), ("行業代號3", "名稱3")) if c in ci and n in ci]
        for row in rd:
            if len(row) <= idate:
                continue
            d = row[idate].strip()
            if not rows and not d.isdigit():  # 第二行是資料日期，例如 07-OCT-26
                asof = row[0].strip()
                continue
            rows += 1
            if len(d) < 6 or not d.isdigit():
                continue
            ym = f"{int(d[:-4]) + 1911}-{d[-4:-2]}"
            if ym not in keep:
                continue
            total[ym] += 1
            seen = set()
            for ic, inn in pairs:
                if ic < len(row):
                    c = row[ic].strip()
                    if c and c not in seen:
                        seen.add(c)
                        cnt[c][ym] += 1
                        if c not in names and inn < len(row):
                            names[c] = row[inn].strip()
    if rows < 500000:
        raise RuntimeError(f"taxreg: only {rows} rows")
    s = lambda dct, ms: sum(dct.get(m, 0) for m in ms)  # noqa: E731
    N6, L6, N3, L3 = s(total, w6), s(total, l6), s(total, w3), s(total, l3)
    base6, base3 = (N6 / L6 if L6 else 1), (N3 / L3 if L3 else 1)
    codes, items = {}, []
    for c, dct in cnt.items():
        n6, ly6, n3, ly3 = s(dct, w6), s(dct, l6), s(dct, w3), s(dct, l3)
        codes[c] = [names.get(c, ""), n6, ly6, n3, ly3]
        if n6 < 30:
            continue
        it = {"code": c, "name": names.get(c, "")[:16], "n6": n6, "ly6": ly6, "n3": n3,
              "spark": [dct.get(mback(k), 0) for k in range(13, 0, -1)]}
        cons = c[:2] in TAXREG_CONSUMER
        if cons:
            it["cons"] = True
        if ly6 < max(8, n6 * 0.15):  # 去年同期幾乎沒有：多半是新設的行業代碼，年增沒有意義
            it["new"] = True
        else:
            it["yoy"] = round(((n6 / ly6) / base6 - 1) * 100)
        items.append(it)
    write_json(TAXREG_CODES, {"at": NOW_ISO, "asof": asof, "w6": [w6[0], w6[-1]], "base6": round(base6, 3), "codes": codes}, separators=(",", ":"))
    grown = sorted([x for x in items if "yoy" in x and x["ly6"] >= 15 and x.get("cons")], key=lambda x: -x["yoy"])
    hist_put("taxreg", "n6", TODAY_TPE.isoformat(), N6)
    me = taxreg_supply(r"視覺傳達|專門設計|廣告服務|廣告代理|室內設計")  # 同業：廣告、設計
    return {"asof": asof, "rows": rows, "win": [w6[0], w6[-1]], "n6": N6, "ly6": L6, "raw_yoy": round((base6 - 1) * 100, 1),
            "monthly": [[mback(k), total.get(mback(k), 0)] for k in range(25, 0, -1)],
            "up": grown[:15], "down": grown[::-1][:10], "new": sorted([x for x in items if x.get("new") and x.get("cons")], key=lambda x: -x["n6"])[:8],
            "big": sorted(items, key=lambda x: -x["n6"])[:12], "me": me,
            "src": "財政部 全國營業（稅籍）登記資料集（只含營業中）；年增已除以全體比值，校正倒店與登錄延遲；排行只列消費與生活服務類"}


def taxreg_supply(pattern, codes=None):
    """把趨勢關鍵字對應到稅籍細類（用行業名稱比對），回傳供給面的新開家數與相對年增。"""
    if not pattern:
        return None
    try:
        if codes is None:
            codes = json.loads(TAXREG_CODES.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    base, cs = codes.get("base6") or 1, codes.get("codes") or {}
    hit = [(c, v) for c, v in cs.items() if re.search(pattern, v[0])]
    if not hit:
        return None
    n6 = sum(v[1] for _, v in hit)
    old = [(c, v) for c, v in hit if v[2] >= max(8, v[1] * 0.15)]  # 年增只用去年就有的代碼，新代碼會灌水
    n6o, ly6 = sum(v[1] for _, v in old), sum(v[2] for _, v in old)
    out = {"n6": n6, "ly6": ly6, "codes": [v[0][:14] for _, v in sorted(hit, key=lambda kv: -kv[1][1])[:3]], "n_codes": len(hit),
           "win": codes.get("w6")}
    if ly6 >= 10:
        out["yoy"] = round(((n6o / ly6) / base - 1) * 100)
    return out

# ---------- 政策與民意：行政院公報「法規草案預告」＋ JOIN「提點子」連署（政府開放資料，授權可再利用） ----------
POL_TOPICS = [
    ("消費與食品", r"食品|飲料|餐飲|零售|消費|化粧品|化妝品|標示|廣告|電商|網購|網路購物|菸|酒|商品|價格|外送"),
    ("健康與照護", r"醫療|藥|健康|長照|長期照顧|照護|醫美|保健|健保|醫院|護理|心理|身心|失智"),
    ("寵物與動物", r"寵物|動物|犬|貓|動保|飼主"),
    ("居住與不動產", r"住宅|房屋|租賃|建築|社宅|社會住宅|都市|不動產|房價|包租|代管"),
    ("數位與 AI", r"數位|資訊|個資|個人資料|資安|網路|人工智慧|\bAI\b|電信|平臺|平台|演算法|電子"),
    ("金融與支付", r"金融|銀行|保險|支付|證券|虛擬資產|電子票證|信用|投資"),
    ("交通與移動", r"交通|車輛|汽車|機車|道路|捷運|鐵路|航空|停車|自行車|駕駛"),
    ("觀光與文化", r"觀光|旅館|民宿|旅行|文化|藝文|運動|體育|展演|博物館"),
    ("教育與勞動", r"教育|學校|補習|學生|勞工|勞動|工時|薪資|就業|托育|育兒|兒少|幼兒"),
    ("能源與環境", r"能源|電力|環境|減碳|碳|回收|廢棄物|空氣|水資源|再生能源|氣候|污染|汙染|塑膠|容器|包材|消防|原子能|核"),
    ("稅務與財政", r"稅|預算|財政|特別條例|補助|國債|公債"),
    ("司法與治安", r"法院|刑法|刑事|檢察|治安|詐欺|詐騙|毒品|監獄|犯罪|警察|槍砲"),
]
POL_CONSUMER = {"消費與食品", "健康與照護", "寵物與動物", "居住與不動產", "數位與 AI", "觀光與文化"}
GAZ_DRAFTS = DATA / "gazette_drafts.json"


def _pol_topic(text):
    for nm, pat in POL_TOPICS:
        if re.search(pat, text or ""):
            return nm
    return "其他"


def _roc_cn_date(s):
    m = re.search(r"(\d{2,3})年(\d{1,2})月(\d{1,2})日", s or "")
    return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def p_policy():
    import xml.etree.ElementTree as ET
    errs, today = [], TODAY_TPE.isoformat()
    # 1) 公報：每天只給「最新一期」，所以每輪都把草案預告存起來，累積成清單
    try:
        store = json.loads(GAZ_DRAFTS.read_text(encoding="utf-8")) if GAZ_DRAFTS.exists() else {}
    except Exception:  # noqa: BLE001
        store = {}
    try:
        root = ET.fromstring(get("https://gazette.nat.gov.tw/egFront/OpenData/downloadXML.jsp", timeout=90).content)
        for rec in root.findall("Record"):
            g = lambda k: (rec.findtext(k) or "").strip()  # noqa: E731
            if "草案" not in g("Doc_Style_SName") or "預告" not in g("Doc_Style_SName"):
                continue
            mid = g("MetaId")
            title = re.sub(r"^.{0,20}?公告：", "", g("Title"))
            txt = " ".join([title, g("ThemeSubject")])
            store[mid] = {"title": title[:90], "gov": g("PubGovName") or g("PubGov"), "under": g("UndertakeGov"),
                          "pub": _roc_cn_date(g("Date_Published")), "due": _roc_cn_date(g("Comment_Deadline")),
                          "kw": g("Keyword")[:60], "topic": _pol_topic(txt), "url": g("GazetteHTML")}
    except Exception as e:  # noqa: BLE001
        errs.append(f"公報: {safe_err(e)}")
    cut = (TODAY_TPE - timedelta(days=120)).isoformat()
    store = {k: v for k, v in store.items() if (v.get("pub") or today) >= cut}
    write_json(GAZ_DRAFTS, store, separators=(",", ":"))
    drafts = sorted(store.values(), key=lambda x: x.get("pub") or "", reverse=True)
    open_ = [d for d in drafts if (d.get("due") or "") >= today]
    d30 = [d for d in drafts if (d.get("pub") or "") >= (TODAY_TPE - timedelta(days=30)).isoformat()]
    tcount = {}
    for d in d30:
        tcount[d["topic"]] = tcount.get(d["topic"], 0) + 1
    # 2) JOIN 提點子：今年的提議與附議數；存每天附議數，算 7 天增加
    ideas = []
    try:
        arr = gjson(f"https://join.gov.tw/toOpenData/v2/ey/idea?year={TODAY_TPE.year}", timeout=180)
        if TODAY_TPE.month <= 2:  # 年初也看去年底的
            try:
                arr += gjson(f"https://join.gov.tw/toOpenData/v2/ey/idea?year={TODAY_TPE.year - 1}", timeout=180)
            except Exception:  # noqa: BLE001
                pass
        for x in arr:
            sup, th = int(num(x.get("附議數量")) or 0), int(num(x.get("附議門檻")) or 0)
            pub = (x.get("publishDate") or "")[:10]
            if not pub:
                continue
            url = x.get("網址") or ""
            key = url.rsplit("/", 1)[-1][:12]
            ideas.append({"k": key, "title": (x.get("標題") or "")[:70], "sup": sup, "th": th, "pub": pub, "url": url,
                          "topic": _pol_topic((x.get("標題") or "") + " " + (x.get("提議內容") or "")[:300])})
    except Exception as e:  # noqa: BLE001
        errs.append(f"提點子: {safe_err(e)}")
    hot = []
    if ideas:
        d60 = (TODAY_TPE - timedelta(days=60)).isoformat()
        live = [i for i in ideas if i["pub"] >= d60 and i["sup"] > 0]
        for i in sorted(live, key=lambda i: -i["sup"])[:40]:
            old = next((v for d, v in reversed(HISTORY.get("join", {}).get(i["k"], [])) if d <= (TODAY_TPE - timedelta(days=7)).isoformat()), None)
            hist_put("join", i["k"], today, i["sup"])
            i["chg7"] = (i["sup"] - old) if old is not None else None
        passed = [i for i in ideas if i["th"] and i["sup"] >= i["th"] and i["pub"] >= (TODAY_TPE - timedelta(days=120)).isoformat()]
        hot = sorted(live, key=lambda i: -(i.get("chg7") if i.get("chg7") is not None else i["sup"]))[:10]
    else:
        passed = []
    n30 = sum(1 for i in ideas if i["pub"] >= (TODAY_TPE - timedelta(days=30)).isoformat())
    itopic = {}
    for i in ideas:
        if i["pub"] >= (TODAY_TPE - timedelta(days=30)).isoformat():
            itopic[i["topic"]] = itopic.get(i["topic"], 0) + 1
    # 3) 立法院法律案（OpenFun LYAPI，資料 CC-BY-4.0）：依「最新進度日期」排序，抓近 45 天有動的
    bills = []
    try:
        c45 = (TODAY_TPE - timedelta(days=75)).isoformat()
        for page in range(1, 25):
            js = gjson("https://ly.govapi.tw/v2/bills", params={"議案類別": "法律案", "limit": "100", "page": str(page)}, timeout=60)
            got = js.get("bills") or []
            for b in got:
                d = b.get("最新進度日期") or ""
                if d < c45:
                    continue
                nm = re.sub(r"[，,]?請審議案。?$|案。$", "", b.get("議案名稱") or "").strip("「」 ")
                laws = " ".join(b.get("法律編號:str") or [])
                who = (b.get("提案單位/提案委員") or "").replace("本院委員", "")
                bills.append({"id": b.get("議案編號"), "title": nm[:80], "who": who[:24], "src": b.get("提案來源") or "",
                              "st": b.get("議案狀態") or "", "d": d, "topic": _pol_topic(nm + " " + laws),
                              "new": "草案" in nm and not re.search(r"修正|增訂|廢止|刪除|條文|併案|^報告", nm),
                              "url": b.get("url") or f"https://ppg.ly.gov.tw/ppg/bills/{b.get('議案編號')}/details"})
            if not got or (got[-1].get("最新進度日期") or "") < c45:
                break
            time.sleep(0.5)
    except Exception as e:  # noqa: BLE001
        errs.append(f"立法院: {safe_err(e)}")
    c30 = (TODAY_TPE - timedelta(days=60)).isoformat()  # 立法院有休會期，用 60 天才不會整段空掉
    b30 = [b for b in bills if b["d"] >= c30]
    btopic = {}
    for b in b30:
        btopic[b["topic"]] = btopic.get(b["topic"], 0) + 1
    third, seen3 = [], set()
    for b in sorted(bills, key=lambda b: b["d"], reverse=True):
        if "三讀" in b["st"] and b["title"] not in seen3:
            seen3.add(b["title"]); third.append(b)
    newlaw, seenn = [], set()
    for b in sorted(b30, key=lambda b: b["d"], reverse=True):  # 同一部新法常有好幾位委員各提一版，只留最新一筆
        if b["new"] and b["title"] not in seenn and b["title"] not in seen3:
            seenn.add(b["title"]); newlaw.append(b)
    bpick = sorted(sorted(newlaw, key=lambda b: b["d"], reverse=True), key=lambda b: b["topic"] not in POL_CONSUMER)[:8]
    if not drafts and not ideas and not bills:
        raise RuntimeError(f"policy: nothing {errs[:2]}")
    return {"drafts": drafts[:40], "open_n": len(open_), "d30_n": len(d30), "d_topics": sorted(tcount.items(), key=lambda kv: -kv[1]),
            "since": min((d.get("pub") for d in drafts if d.get("pub")), default=""),
            "ideas_hot": hot, "ideas_passed": sorted(passed, key=lambda i: i["pub"], reverse=True)[:8], "ideas_n30": n30,
            "i_topics": sorted(itopic.items(), key=lambda kv: -kv[1]), "consumer": sorted(POL_CONSUMER),
            "bills_n30": len(b30), "b_topics": sorted(btopic.items(), key=lambda kv: -kv[1]), "b_new": bpick,
            "b_newn": len(newlaw), "b_third": sorted(third, key=lambda b: b["d"], reverse=True)[:6],
            "src": "行政院公報資訊網 Open Data（法規命令草案預告）＋ 公共政策網路參與平臺「提點子」開放資料 ＋ 立法院議案（OpenFun LYAPI，CC-BY-4.0）", "errs": errs[:4]}


# ---------- 品牌與專利：智慧局商標申請、發明公開（政府開放資料 API） ----------
TIPO_TK = "43b47d07-4795-45d9-819a-9c71c72e4105"  # 智慧局在政府資料開放平臺公開的 API 金鑰
NICE = {3: "美妝保養", 5: "藥品保健", 9: "科技軟體", 10: "醫療器材", 14: "珠寶鐘錶", 16: "文具印刷", 18: "皮件包袋", 20: "家具",
        21: "居家廚具", 24: "寢具布品", 25: "服飾鞋帽", 28: "玩具運動", 29: "肉蛋乳品", 30: "烘焙咖啡茶", 31: "農產寵食", 32: "飲料",
        33: "酒", 35: "廣告零售", 36: "金融不動產", 41: "教育娛樂", 42: "科技服務", 43: "餐飲住宿", 44: "醫療美容"}
IPC_THEMES = [("AI", r"^G06N"), ("電商與商業模式", r"^G06Q"), ("醫療資訊", r"^G16H"), ("美妝保養", r"^A61Q|^A61K8"),
              ("保健食品與藥", r"^A61K(?!8)|^A61P|^A23L33"), ("食品飲料", r"^A23|^C12G|^A21"), ("醫療器材", r"^A61[BCFGHJMN]"),
              ("居家與家具", r"^A47"), ("個人用品", r"^A4[1-5]"), ("寵物與農業", r"^A01K|^A01"), ("運動與遊戲", r"^A63"),
              ("車輛與移動", r"^B60|^B62|^B64"), ("電池與能源", r"^H01M|^H02J|^Y02"), ("半導體", r"^H01L|^H10"), ("通訊", r"^H04")]
IPR_CONSUMER = {"美妝保養", "保健食品與藥", "食品飲料", "居家與家具", "個人用品", "寵物與農業", "運動與遊戲", "電商與商業模式", "AI", "醫療資訊"}


def _tipo(ep, **p):
    return gjson("https://cloud.tipo.gov.tw/S220/opdataapi/api/" + ep, params={"tk": TIPO_TK, "format": "json", **p}, timeout=180)


def _is_co(name):
    return bool(re.search(r"公司|有限|股份|集團|企業|商行|工作室|Inc|Ltd|LLC|Corp|GmbH|AG$|S\.A\.", name or ""))


def p_ipr():
    errs, out = [], {}
    # 商標：依申請號由新往回抓，用申請日期分桶；智慧局每月更新
    try:
        total = int(_tipo("TmarkAppl", top=1)["total-count"])
        recs, skip = [], total
        stop = (TODAY_TPE - timedelta(days=150)).strftime("%Y/%m/%d")
        for _ in range(10):  # 最多 5 萬筆；申請號大致照收件順序，整頁中位日期早於比較窗口就停
            skip = max(0, skip - 5000)
            page = _tipo("TmarkAppl", top=5000, skip=skip)["tmarkappl"]["tmarkcontent"]
            recs += page
            pd_ = sorted(r.get("appl-date") or "" for r in page if (r.get("appl-date") or "") >= "2000")
            if skip == 0 or (pd_ and pd_[len(pd_) // 2] < stop):
                break
            time.sleep(1)
        ds = sorted({(r.get("appl-date") or "")[:10] for r in recs if (r.get("appl-date") or "") >= "2020"})
        latest = ds[-1] if ds else ""
        # 最後一天可能還沒補齊：以「最新日期的前一個月底」為窗口終點，比較近 60 天與前 60 天
        end = datetime.strptime(latest, "%Y/%m/%d").date() if latest else TODAY_TPE
        w1 = (end - timedelta(days=59)).strftime("%Y/%m/%d"); w0 = (end - timedelta(days=119)).strftime("%Y/%m/%d")
        cur, prv, newest, seen = {}, {}, [], set()
        for r in recs:
            d = (r.get("appl-date") or "")[:10]
            if d < w0:
                continue
            cls = sorted({int(g.get("goodsclass-code") or 0) for g in (r.get("goodsclasses") or []) if str(g.get("goodsclass-code") or "").isdigit() and int(g.get("goodsclass-code")) <= 45})
            tgt = cur if d >= w1 else prv
            for c in cls:
                tgt[c] = tgt.get(c, 0) + 1
            apps = [a.get("chinese-name") or a.get("english-name") or "" for a in ((r.get("parties") or {}).get("applicants") or [])]
            co = next((a for a in apps if _is_co(a)), "")
            nm = (r.get("tmark-name") or "").strip()
            if d >= w1 and co and nm and not re.search(r"公司|標章", nm) and any(c in NICE for c in cls) and (nm, co) not in seen:
                seen.add((nm, co))
                newest.append({"name": nm[:30], "co": re.sub(r"\s+", "", co)[:24], "date": d.replace("/", "-"), "cls": [c for c in cls if c in NICE][:3]})
        rows = []
        for c, lab in NICE.items():
            a, b = cur.get(c, 0), prv.get(c, 0)
            rows.append({"cls": c, "name": lab, "n": a, "prev": b, "chg": round((a / b - 1) * 100) if b >= 20 else None})
        newest.sort(key=lambda x: x["date"], reverse=True)
        out["tm"] = {"latest": latest.replace("/", "-"), "win": [w1.replace("/", "-"), end.isoformat()], "rows": rows,
                     "total": sum(cur.values()), "new": newest[:60]}
    except Exception as e:  # noqa: BLE001
        errs.append(f"商標: {safe_err(e)}")
    # 發明公開：依申請號由新往回抓，用公開日分桶
    try:
        total = int(_tipo("PatentPub", top=1)["total-count"])
        recs, skip = [], total
        stop = (TODAY_TPE - timedelta(days=95)).strftime("%Y/%m/%d")
        for _ in range(12):  # 申請號順序和公開日不完全一致，整頁中位公開日早於比較窗口一段時間才停
            skip = max(0, skip - 5000)
            page = _tipo("PatentPub", top=5000, skip=skip)["tw-patent-pub"]["patentcontent"]
            recs += page
            nd = sorted(((r.get("publication-reference") or {}).get("notice-date") or "") for r in page)
            nd = [x for x in nd if x]
            if skip == 0 or (nd and nd[len(nd) // 2] < stop):
                break
            time.sleep(1)
        nds = sorted({((r.get("publication-reference") or {}).get("notice-date") or "") for r in recs} - {""})
        end = datetime.strptime(nds[-1], "%Y/%m/%d").date() if nds else TODAY_TPE
        w1 = (end - timedelta(days=29)).strftime("%Y/%m/%d"); w0 = (end - timedelta(days=59)).strftime("%Y/%m/%d")
        cur, prv, who = {}, {}, {}
        for r in recs:
            d = (r.get("publication-reference") or {}).get("notice-date") or ""
            if d < w0:
                continue
            ipcs = [(c.get("ipc-full") or "").replace(" ", "") for c in (r.get("classification-ipc") or [])]
            themes = {nm for nm, pat in IPC_THEMES if any(re.match(pat, i) for i in ipcs)}
            tgt = cur if d >= w1 else prv
            for t in themes:
                tgt[t] = tgt.get(t, 0) + 1
            if d >= w1:
                apps = [a.get("chinese-name") or a.get("english-name") or "" for a in ((r.get("parties") or {}).get("applicants") or [])]
                co = next((a for a in apps if _is_co(a)), "")
                for t in themes:
                    if co:
                        who.setdefault(t, {})
                        who[t][co] = who[t].get(co, 0) + 1
        rows = []
        for nm, _ in IPC_THEMES:
            a, b = cur.get(nm, 0), prv.get(nm, 0)
            top = sorted((who.get(nm) or {}).items(), key=lambda kv: -kv[1])[:3]
            rows.append({"name": nm, "n": a, "prev": b, "chg": round((a / b - 1) * 100) if b >= 15 else None,
                         "cons": nm in IPR_CONSUMER, "top": [[re.sub(r"\s+", "", k)[:20], v] for k, v in top]})
        out["pat"] = {"latest": nds[-1].replace("/", "-") if nds else "", "win": [w1.replace("/", "-"), end.isoformat()], "rows": rows,
                      "n": sum(1 for r in recs if ((r.get("publication-reference") or {}).get("notice-date") or "") >= w1)}
    except Exception as e:  # noqa: BLE001
        errs.append(f"專利: {safe_err(e)}")
    if not out:
        raise RuntimeError(f"ipr: nothing {errs[:2]}")
    return {**out, "src": "經濟部智慧財產局開放資料 API（商標註冊申請案、發明公開）", "errs": errs[:4]}

# ---------- 企業動向：誰要上市、誰易主、誰換跑道、誰要開法說會（證交所／櫃買／公開資訊觀測站，全部官方免費） ----------
CONSUMER_IND = r"食品|紡織|觀光|餐旅|貿易百貨|居家生活|生技醫療|文化創意|運動休閒|數位雲端|電子商務"


def _clean(s, n=120):
    import html as _h
    s = _h.unescape(str(s or "")).replace(" ", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


IND_CODE = {"01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維", "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷",
            "09": "造紙工業", "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造", "15": "航運業", "16": "觀光餐旅",
            "17": "金融保險", "18": "貿易百貨", "19": "綜合", "20": "其他", "21": "化學工業", "22": "生技醫療業", "23": "油電燃氣業",
            "24": "半導體業", "25": "電腦及週邊設備業", "26": "光電業", "27": "通信網路業", "28": "電子零組件業", "29": "電子通路業",
            "30": "資訊服務業", "31": "其他電子業", "32": "文化創意業", "33": "農業科技業", "34": "電子商務", "35": "綠能環保",
            "36": "數位雲端", "37": "運動休閒", "38": "居家生活"}


def p_corp():
    errs, ind = [], {}
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_R"):  # 上市、上櫃、興櫃基本資料（新股多半從興櫃來）
        for _att in range(2):  # 櫃買的大檔偶爾傳到一半斷線，重試一次
            try:
                for r in gjson(url, timeout=90):
                    c = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                    k = str(r.get("產業別") or r.get("SecuritiesIndustryCode") or "").strip()
                    if c and k:
                        ind[c] = IND_CODE.get(k.zfill(2), "")
                break
            except Exception as e:  # noqa: BLE001
                if _att:
                    errs.append(f"產業對照: {safe_err(e)}")
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap05_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"):
        try:  # 基本資料沒抓到的，用月營收表的產業別補
            for r in gjson(url, timeout=60):
                c = str(r.get("公司代號") or "").strip()
                if c and not ind.get(c):
                    ind[c] = (r.get("產業別") or "").strip()
        except Exception as e:  # noqa: BLE001
            log("corp ind fill", e)
    today = TODAY_TPE.isoformat()
    ago = lambda d: (TODAY_TPE - timedelta(days=d)).isoformat()  # noqa: E731
    ahead = lambda d: (TODAY_TPE + timedelta(days=d)).isoformat()  # noqa: E731
    # 1) 公開申購（新股掛牌前的抽籤）：只留初上市／初上櫃，掛牌日在過去 45 天到未來
    ipo = []
    try:
        j = gjson("https://www.twse.com.tw/rwd/zh/announcement/publicForm?response=json", timeout=60)
        fi = {f.strip(): i for i, f in enumerate(j.get("fields") or [])}
        g = lambda row, k: str(row[fi[k]]).strip() if k in fi and fi[k] < len(row) else ""  # noqa: E731
        for row in j.get("data") or []:
            mk = g(row, "發行市場")
            if not re.search(r"初上市|初上櫃", mk):
                continue
            lst = roc_to_iso(g(row, "撥券日期(上市、上櫃日期)"))
            if not re.match(r"\d{4}-", lst) or lst < ago(45):
                continue
            code = g(row, "證券代號")
            price = num(g(row, "實際承銷價(元)")) or num(g(row, "承銷價(元)"))
            ipo.append({"code": code, "name": g(row, "證券名稱")[:8], "mk": "上市" if "上市" in mk else "上櫃",
                        "start": roc_to_iso(g(row, "申購開始日")), "end": roc_to_iso(g(row, "申購結束日")),
                        "draw": roc_to_iso(g(row, "抽籤日期")), "list": lst, "price": price,
                        "rate": num(g(row, "中籤率(%)")), "ind": ind.get(code, "")})
        ipo.sort(key=lambda x: x["list"])
    except Exception as e:  # noqa: BLE001
        errs.append(f"公開申購: {safe_err(e)}")
    # 2) 排隊申請上市／上櫃：近 120 天送件的
    queue = []
    try:  # 證交所這支的欄位名稱錯位一格，照位置讀：序號、代號、名稱、申請日、董事長、資本額、審議會、董事會、核准、上市日…
        for r in gjson("https://openapi.twse.com.tw/v1/company/applylistingLocal", timeout=60):
            v = [str(x or "").strip() for x in r.values()]
            if len(v) < 6 or not re.match(r"^\d{4}[A-Z]?$", v[1]):
                continue
            ad = roc_to_iso(v[3])
            if not re.match(r"\d{4}-", ad) or ad < ago(120):
                continue
            steps = sum(1 for x in v[6:10] if re.match(r"^\d{7}$", x))
            queue.append({"code": v[1], "name": v[2][:8], "mk": "上市", "apply": ad, "steps": steps,
                          "cap": num(v[5]), "uw": v[10][:6] if len(v) > 10 else "", "note": _clean(v[-1], 12), "ind": ind.get(v[1], "")})
    except Exception as e:  # noqa: BLE001
        errs.append(f"申請上市: {safe_err(e)}")
    try:
        for r in gjson("https://www.tpex.org.tw/openapi/v1/tpex_esb_applicant_companies", timeout=60):
            ad = str(r.get("Date") or "")
            ad = f"{ad[:4]}-{ad[4:6]}-{ad[6:8]}" if re.match(r"^\d{8}$", ad) else ""
            if not ad or ad < ago(120):
                continue
            code = str(r.get("SecuritiesCompanyCode") or "").strip()
            steps = sum(1 for k in ("TPExListingScreeningCommitteeDate", "TPExSanctionedDate", "TPExApprovedTradingDate", "ListingDate") if str(r.get(k) or "").strip())
            cap = num(r.get("CapitalWhileApplying"))
            queue.append({"code": code, "name": str(r.get("CompanyName") or "")[:8], "mk": "上櫃", "apply": ad, "steps": steps,
                          "cap": round(cap / 1000) if cap else None, "uw": str(r.get("LeadUnderwriter") or "")[:6], "note": "", "ind": ind.get(code, "")})
    except Exception as e:  # noqa: BLE001
        errs.append(f"申請上櫃: {safe_err(e)}")
    queue.sort(key=lambda x: x["apply"], reverse=True)
    # 3) 經營權異動（近一年）＋ 4) 營業範圍重大變更（最新一季）
    control, pivot = [], []
    for mk, url in (("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap24_L"), ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap24_O")):
        try:
            for r in gjson(url, timeout=60):
                code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                d = roc_to_iso(r.get("經營權異動日期"))
                if not re.match(r"\d{4}-", d) or d < ago(365):
                    continue
                desc = _clean(r.get("經營權異動說明"), 400)
                ent = r"[^，。、；「」（()\s]{2,24}?(?:集團|有限公司|株式會社|Ltd\.?|Inc\.?)"
                who = None
                for pat in (rf"予({ent})", rf"最大股東({ent})", rf"由({ent})", rf"({ent})(?:及[^，。]{{0,40}}?)?(?:等[^，。]{{0,6}}?)?公開收購",
                            r"^([A-Za-z][A-Za-z0-9&.,\s]{2,40}?(?:Ltd\.?|Inc\.?))"):
                    who = re.search(pat, desc)
                    if who:
                        break
                who = re.sub(r"(股份)?有限公司$", "", who.group(1)).strip() if who else ""
                how = "公開收購" if "公開收購" in desc else "股權轉讓" if re.search(r"轉讓|股權交割|取得.{0,10}股權|納入合併", desc) else \
                      "合併" if "合併" in desc and "合併財務" not in desc else "董事會改組" if re.search(r"改選|改派|解任|補選", desc) else ""
                control.append({"code": code, "name": str(r.get("公司名稱") or r.get("CompanyName") or "")[:8], "mk": mk, "date": d,
                                "who": who, "how": how, "desc": _clean(desc, 160), "ind": ind.get(code, "")})
        except Exception as e:  # noqa: BLE001
            errs.append(f"經營權{mk}: {safe_err(e)}")
    control.sort(key=lambda x: x["date"], reverse=True)
    for mk, url in (("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap25_L"), ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap25_O")):
        try:
            for r in gjson(url, timeout=60):
                code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                t = str(r.get("營業範圍重大變更說明") or "")
                tags = [lbl for pat, lbl in ((r"新增主要經營業務", "新業務過半"), (r"經營業務變更", "舊本業縮到兩成以下"),
                                             (r"處分不動產、廠房", "處分廠房"), (r"營建", "轉做營建"), (r"轉投資|金融資產", "轉投資")) if re.search(pat, t)]
                pivot.append({"code": code, "name": str(r.get("公司名稱") or r.get("CompanyName") or "")[:8], "mk": mk,
                              "q": f"{r.get('年度', '')}Q{r.get('季別', '')}", "tags": tags or [_clean(t, 30)], "ind": ind.get(code, "")})
        except Exception as e:  # noqa: BLE001
            errs.append(f"營業範圍{mk}: {safe_err(e)}")
    pivot.sort(key=lambda x: (x["q"], "新業務過半" in x["tags"]), reverse=True)
    # 5) 法說會：公開資訊觀測站 法人說明會一覽表（本月＋下月），留今天起 21 天內
    conf, seen = [], set()
    months = [TODAY_TPE.replace(day=1)]
    nm = (TODAY_TPE.replace(day=28) + timedelta(days=5)).replace(day=1)
    if TODAY_TPE.day >= 10:
        months.append(nm)
    import csv as _csv, io as _io
    for typek, mk in (("sii", "上市"), ("otc", "上櫃")):
        for m0 in months:
            try:
                r = S.get("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", timeout=60,
                          params={"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "TYPEK": typek,
                                  "year": str(m0.year - 1911), "month": f"{m0.month:02d}"})
                r.encoding = "utf-8"
                fn = re.search(r"name='filename' value='([^']+)'", r.text)
                if not fn:
                    if "查無" not in r.text:
                        errs.append(f"法說會{mk}{m0.month}月: 沒有下載檔名")
                    continue
                c = S.post("https://mopsov.twse.com.tw/server-java/t105sb02", timeout=60, data={"firstin": "true", "step": "10", "filename": fn.group(1)})
                raw = c.content
                try:
                    txt = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    txt = raw.decode("big5", errors="ignore")
                for row in _csv.DictReader(_io.StringIO(txt)):
                    row = {(k or "").strip(): v for k, v in row.items()}
                    code = str(row.get("公司代號") or "").strip()
                    dm = re.findall(r"\d{3}/\d{2}/\d{2}", str(row.get("召開法人說明會日期") or ""))
                    if not code or not dm:
                        continue
                    d0, d1 = roc_to_iso(dm[0]), roc_to_iso(dm[-1])
                    if d1 < today or d0 > ahead(21) or (code, d0) in seen:
                        continue
                    seen.add((code, d0))
                    summ = _clean(row.get("法人說明會擇要訊息"), 160)
                    routine = bool(re.search(r"受邀|邀請|參加.{0,20}(論壇|研討會|投資人會議|座談)", summ)) and len(summ) < 90
                    i_ = ind.get(code, "")
                    conf.append({"code": code, "name": _clean(row.get("公司名稱"), 8), "mk": mk, "date": max(d0, today) if d0 < today <= d1 else d0,
                                 "time": _clean(row.get("召開法人說明會時間"), 8), "place": _clean(row.get("召開法人說明會地點"), 24),
                                 "summary": summ, "ind": i_, "cons": bool(i_ and re.search(CONSUMER_IND, i_)), "routine": routine})
            except Exception as e:  # noqa: BLE001
                errs.append(f"法說會{mk}{m0.month}月: {safe_err(e)}")
    conf.sort(key=lambda x: (x["date"], not x["cons"]))
    if not (ipo or queue or control or conf):
        raise RuntimeError(f"corp: nothing {errs[:3]}")
    hist_put("corp", "queue", today, len(queue))
    return {"ipo": ipo[:20], "queue": queue[:40], "queue_n": len(queue), "control": control[:30], "control_n": len(control),
            "pivot": pivot[:20], "pivot_n": len(pivot), "conf": conf[:120], "conf_n": len(conf),
            "src": "證交所／櫃買中心 OpenAPI（公開申購、申請上市櫃、經營權及營業範圍異動專區）＋ 公開資訊觀測站 法人說明會一覽表",
            "errs": errs[:6]}


FASHION_TW = {  # 台灣時尚媒體官方來源（都經過實測：網站規則允許、從 GitHub 連得到）
    "美麗佳人": ("gnews", "https://www.marieclaire.com.tw/google-news.xml"),
    "VOGUE": ("rss", "https://www.vogue.com.tw/feed/rss"),
    "ELLE": ("rss", "https://www.elle.com/tw/rss/all.xml"),
    "BAZAAR": ("rss", "https://www.harpersbazaar.com/tw/rss/all.xml"),
    "COSMO": ("rss", "https://www.cosmopolitan.com/tw/rss/all.xml"),
    "Women's Health": ("rss", "https://www.womenshealthmag.com/tw/rss/all.xml"),
    "美人圈": ("rss", "https://www.beauty321.com/rss"),
    # GQ 官網擋機房主機（Cloudflare，台灣機房也一樣），改用 Google 新聞收錄的 GQ Taiwan 文章（標題、日期、連結）
    "GQ": ("rss", "https://news.google.com/rss/search?q=site:gq.com.tw&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"),
}
FASHION_RELAY: dict = {}
# 國際版（官方 RSS，GitHub 連得到）：只拿來算分類比例，不進「本週同框」熱詞
FASHION_INTL = {
    "VOGUE US": "https://www.vogue.com/feed/rss", "ELLE US": "https://www.elle.com/rss/all.xml",
    "BAZAAR US": "https://www.harpersbazaar.com/rss/all.xml", "COSMO US": "https://www.cosmopolitan.com/rss/all.xml",
    "Marie Claire US": "https://www.marieclaire.com/feeds/all", "GQ US": "https://www.gq.com/feed/rss",
    "Women's Health US": "https://www.womenshealthmag.com/rss/all.xml",
    "VOGUE UK": "https://www.vogue.co.uk/feed/rss", "Marie Claire UK": "https://www.marieclaire.co.uk/feeds/all",
}
FASHION_HEADS_INTL = DATA / "fashion_heads_intl.json"
# 統一分類：先看網址路徑／RSS 分類（各家編輯自己分的），都沒有才用標題關鍵字
FASHION_CATS = ["時尚", "美容", "生活", "娛樂", "感情", "星座", "文化", "健康"]
_FC_PATH = [("星座", r"astrolog|horoscope|zodiac|星座"), ("美容", r"beauty|hair|skin|makeup|fragrance|nail|body-care|groom|美容|保養|彩妝"),
            ("時尚", r"fashion|(?<!life)style|watch|jewel|\bbags?\b|shoe|runway|時尚|穿搭"), ("感情", r"love|relationship|sex|secret-talk|pleasure|dating|兩性|感情"),
            ("娛樂", r"entertain|celebrit|tvshow|movie|music|star|royal|名人|娛樂"), ("文化", r"culture|\barts?\b|exhibit|\bbooks?\b|文化|藝術"),
            ("健康", r"fitness|health|wellness|wellbeing|nutrition|weight|sport|健康|健身"), ("生活", r"life|living|travel|taste|food|home|design|whats-hot|event|shop|business|wedding|生活|旅遊|美食")]
_FC_KW = [("星座", r"星座|運勢|塔羅|水逆|上升|太陽星座"), ("美容", r"保養|彩妝|香水|香氛|髮|美甲|肌膚|皮膚|防曬|口紅|唇|粉底|醫美|妝|精華|乳液|面膜|抗老|毛孔"),
          ("時尚", r"穿搭|秀場|時裝|包款|包包|鞋|精品|聯名|腕錶|手錶|錶款|西裝|潮流|珠寶|大衣|洋裝|牛仔|單品|設計師|Chanel|Dior|Gucci|Prada|LV|Hermès|愛馬仕"),
          ("感情", r"戀愛|感情|分手|約會|婚姻|另一半|男友|女友|曖昧|渣|伴侶|老公|老婆|兩性"), ("娛樂", r"韓劇|日劇|電影|影集|演唱會|女星|男星|偶像|Netflix|劇|專輯|MV|綜藝|金鐘|金馬|女團|男團"),
          ("文化", r"展覽|藝術|美術館|博物館|書|作家|攝影展|建築"), ("健康", r"運動|健身|減重|減肥|睡眠|醫師|健康|飲食|瘦|脂肪|血糖|蛋白質|跑步")]


def _fashion_cat(url: str, rcats=(), title: str = "") -> str:
    from urllib.parse import urlparse, unquote
    path = unquote(urlparse(url or "").path.lower())
    segs = [x for x in path.strip("/").split("/") if x not in ("tw", "article", "")][:2]
    for txt in [" ".join(rcats or []), " ".join(segs)]:
        if not txt.strip():
            continue
        for cat, rx in _FC_PATH:
            if re.search(rx, txt, re.I):
                return cat
    for cat, rx in _FC_KW:
        if re.search(rx, title or "", re.I):
            return cat
    return "生活"
FASHION_HEADS = DATA / "fashion_heads.json"  # 標題語感庫：滾動 60 天，寫文案時拿來校準語感
FASHION_AD = re.compile(r"星座|運勢|塔羅|開箱|懶人包|贈票|優惠|折扣|週年慶|會員日|抽獎|團購|特價|限時|報名|滿額|贈品|試用|好禮|下殺|即日起|快閃店|聯名款開賣")
FASHION_STOP = {"vogue", "elle", "bazaar", "cosmo", "cosmopolitan", "marie claire", "hot spot", "the", "and", "of", "with", "for", "in", "to", "a",
                "ig", "netflix", "youtube", "tw", "taiwan", "new", "mv", "vs", "ft", "x", "diy", "ai", "app", "led", "spa", "ok", "nt", "top"}
FASHION_GENERIC = re.compile(r"[的了是在也和與及就都很最更再又還被把讓為對從到這那個些麼何月日年天款位種件大小新上下中前後一二三四五六七八九十多]"
                             r"|打造|推出|開幕|登場|進駐|曝光|回歸|首度|限定|必看|推薦|分享|揭曉|公開|看懂|入手|教學|整理|盤點|攻略|秘密|關鍵|方法|技巧|原因|亮點|一次|懶人|穿搭|造型|單品|系列|新品|全新|最新|正式|品牌|設計|女星|男星|明星|網友|今年|秋冬|春夏|台灣|台北|臺北|臺灣|時尚|美麗|質感|靈感|風格|話題|朋友|日常|生活")


def _unesc(t: str) -> str:
    for _ in range(3):  # 來源有重複編碼（&amp;amp;）的情況
        u = html_mod.unescape(t)
        if u == t:
            break
        t = u
    return t


def _fashion_feed(kind, url):
    root = ET.fromstring(get(url).content.lstrip(b"\xef\xbb\xbf \r\n\t"))
    out = []
    if kind == "gnews":
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "n": "http://www.google.com/schemas/sitemap-news/0.9"}
        for u in root.findall("s:url", ns):
            t = _unesc((u.findtext("n:news/n:title", "", ns) or "").strip())
            if t:
                out.append({"title": t, "url": (u.findtext("s:loc", "", ns) or "").strip(), "at": _rss_date(u.findtext("n:news/n:publication_date", "", ns) or "")})
    else:
        for it in root.iter("item"):
            t = _unesc((it.findtext("title") or "").strip())
            if t:
                rc = [(c.text or "").strip().split("/")[0].strip() for c in it.findall("category") if (c.text or "").strip()]
                out.append({"title": t, "url": (it.findtext("link") or "").strip(), "at": _rss_date(it.findtext("pubDate") or ""), "rc": rc[:3]})
    return out


def _fashion_terms(title: str) -> set:
    """詞彙來源只取三種比較不會是虛詞的：拉丁字（品牌、人名）、引號書名號內的詞、3–4 字中文片段。"""
    terms = set()
    for m in re.findall(r"[「『《〈]([^」』》〉]{2,16})[」』》〉]", title):
        w = m.strip().lower()
        if w and not FASHION_GENERIC.fullmatch(w):
            terms.add(w)
    t = re.sub(r"[「」『』《》【】〈〉（）()｜|：:！!？?，,。、．…\"'“”‘’#＃＋+~～/]", " ", title)
    for m in re.findall(r"[A-Za-z][A-Za-z0-9&'.\-]+(?:\s+[A-Za-z][A-Za-z0-9&'.\-]+){0,2}", t):
        w = m.strip(" .-'").lower()
        if len(w) >= 2 and w not in FASHION_STOP:
            terms.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{3,}", t):
        for L in (3, 4):
            for i in range(len(seg) - L + 1):
                g = seg[i:i + L]
                if not FASHION_GENERIC.search(g):
                    terms.add(g)
    return terms


def p_media():
    errs, latest = [], []
    try:
        heads = json.loads(FASHION_HEADS.read_text(encoding="utf-8")) if FASHION_HEADS.exists() else {}
    except Exception:  # noqa: BLE001
        heads = {}
    srcs = list(FASHION_TW.items()) + [(s_, ("relay", k_)) for s_, k_ in FASHION_RELAY.items()]
    for src, (kind, url) in srcs:
        try:
            if kind == "relay":
                got = []
                for r in relay_rows(relay_get(f"latest/{url}", 120)):
                    t = _unesc(str(r.get("title") or "").strip())
                    if t:
                        got.append({"title": t, "url": str(r.get("link") or ""), "at": _rss_date(str(r.get("pubDate") or "")),
                                    "rc": [str(r.get("category") or "").split("/")[0].strip()] if r.get("category") else []})
            else:
                got = _fashion_feed(kind, url)
                for it in got:  # Google 新聞的標題尾巴帶「 - GQ Taiwan」
                    it["title"] = re.sub(r"\s+-\s+GQ Taiwan\s*$", "", it["title"])
        except Exception as e:  # noqa: BLE001
            log("fashion", src, e); errs.append(f"{src}: {safe_err(e)}"); continue
        got.sort(key=lambda x: x.get("at") or "", reverse=True)
        got = got[:80]  # 美人圈的 RSS 一次給上千篇，只取最新的
        for it in got:
            it["source"] = src
            it["cat"] = _fashion_cat(it["url"], it.get("rc"), it["title"])
            k = it["url"] or (src + it["title"])
            if k not in heads:
                heads[k] = {"s": src, "t": it["title"][:120], "at": it["at"] or NOW_ISO, "c": it["cat"]}
            else:
                heads[k]["t"] = it["title"][:120]
                heads[k]["c"] = it["cat"]
        latest += [x for x in got if not FASHION_AD.search(x["title"])][:6]
    cut60 = (NOW - timedelta(days=60)).isoformat().replace("+00:00", "Z")
    heads = {k: v for k, v in heads.items() if v.get("at", "") >= cut60}
    for k, v in heads.items():
        if not v.get("c"):
            v["c"] = _fashion_cat(k if k.startswith("http") else "", (), v.get("t", ""))
    write_json(FASHION_HEADS, heads, separators=(",", ":"))
    # 分類統計：近 7 天／30 天各類篇數、各家 30 天分類組成、上一個 7 天（比較用）
    def _cnt(rows):
        c = {k: 0 for k in FASHION_CATS}
        for v in rows:
            c[v.get("c") or "生活"] = c.get(v.get("c") or "生活", 0) + 1
        return c
    cut30 = (NOW - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    cut7_ = (NOW - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    cut14 = (NOW - timedelta(days=14)).isoformat().replace("+00:00", "Z")
    h30 = [v for v in heads.values() if v.get("at", "") >= cut30]
    h7 = [v for v in h30 if v.get("at", "") >= cut7_]
    hp7 = [v for v in heads.values() if cut14 <= v.get("at", "") < cut7_]
    src30: dict = {}
    for v in h30:
        src30.setdefault(v["s"], []).append(v)
    ex7 = {}
    for v in sorted(h7, key=lambda v: v.get("at", ""), reverse=True):
        if not FASHION_AD.search(v["t"]) or v.get("c") == "星座":
            ex7.setdefault(v.get("c") or "生活", v["t"])
    sp = {v["s"] for v in hp7}  # 跟上週比只算兩週都有資料的雜誌，避免新加入的來源灌水
    cats = {"order": FASHION_CATS, "w7": _cnt(h7), "p7": _cnt(hp7), "w7cmp": _cnt([v for v in h7 if v["s"] in sp]), "d30": _cnt(h30), "n7": len(h7), "n30": len(h30),
            "src30": {s_: _cnt(rows) for s_, rows in sorted(src30.items(), key=lambda kv: -len(kv[1]))}, "ex7": ex7,
            "span_days": round((NOW - min((datetime.fromisoformat(v["at"].replace("Z", "+00:00")) for v in heads.values() if v.get("at")), default=NOW)).total_seconds() / 86400, 1)}
    # 本週同框：近 7 天、排除業配與星座專欄，同一個詞在 2 家以上台灣媒體出現（家數多的排前面）
    cut7 = (NOW - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    week = [v for v in heads.values() if v.get("at", "") >= cut7 and not FASHION_AD.search(v["t"])]
    by_term: dict = {}
    for idx, v in enumerate(week):
        for term in _fashion_terms(v["t"]):
            d = by_term.setdefault(term, {"src": set(), "ids": set(), "ex": {}})
            d["src"].add(v["s"]); d["ids"].add(idx)
            d["ex"].setdefault(v["s"], v["t"])
    cand = {t: d for t, d in by_term.items() if len(d["src"]) >= 2}
    # 同一批標題裡的重疊片段（皮膚科／膚科醫／科醫師）拼回完整詞（皮膚科醫師）
    groups: dict = {}
    for t, d in cand.items():
        groups.setdefault(frozenset(d["ids"]), []).append(t)
    merged = {}
    for ids, terms in groups.items():
        terms = sorted(set(terms), key=len, reverse=True)
        changed = True
        while changed:
            changed = False
            for x in terms:
                for y in terms:
                    if x == y:
                        continue
                    for ov in range(min(len(x), len(y)) - 1, 1, -1):
                        if x.endswith(y[:ov]):
                            z = x + y[ov:]
                            if all(z in week[i]["t"].lower() for i in ids):
                                terms = [w for w in terms if w not in (x, y)] + [z]
                                changed = True
                            break
                    if changed:
                        break
                if changed:
                    break
        terms = [w for w in terms if not any(w != o and w in o for o in terms)]
        d0 = cand[next(iter(t for t in cand if frozenset(cand[t]["ids"]) == ids))]
        for w in terms:
            merged[w] = {"src": d0["src"], "n": len(ids), "ex": d0["ex"]}
    keep = []
    for t, d in sorted(merged.items(), key=lambda kv: (-len(kv[1]["src"]), -kv[1]["n"], not re.match(r"[a-z]", kv[0]), -len(kv[0]))):
        if any(t in k and t != k and len(merged[k]["src"]) >= len(d["src"]) for k in merged):
            continue
        keep.append({"term": t, "sources": sorted(d["src"]), "n": d["n"], "examples": list(d["ex"].items())[:3]})
    together = keep[:12]
    # 國際：WWD（官方 RSS）
    intl = []
    try:
        for it in _fashion_feed("rss", "https://wwd.com/feed/")[:6]:
            it["source"] = "WWD"; intl.append(it)
    except Exception as e:  # noqa: BLE001
        errs.append(f"WWD: {safe_err(e)}")
    latest.sort(key=lambda x: x.get("at") or "", reverse=True)
    if not latest and not intl:
        raise RuntimeError("no media items " + "; ".join(errs)[:160])
    per = {}
    for v in heads.values():
        per[v["s"]] = per.get(v["s"], 0) + 1
    # 國際版分類比例
    try:
        ih = json.loads(FASHION_HEADS_INTL.read_text(encoding="utf-8")) if FASHION_HEADS_INTL.exists() else {}
    except Exception:  # noqa: BLE001
        ih = {}
    for src, url in FASHION_INTL.items():
        try:
            for it in _fashion_feed("rss", url)[:80]:
                k = it["url"] or (src + it["title"])
                ih[k] = {"s": src, "t": it["title"][:120], "at": it["at"] or (ih.get(k) or {}).get("at") or NOW_ISO,
                         "c": _fashion_cat(it["url"], it.get("rc"), it["title"])}
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    ih = {k: v for k, v in ih.items() if v.get("at", "") >= cut30}
    write_json(FASHION_HEADS_INTL, ih, separators=(",", ":"))
    i30 = list(ih.values())
    i7 = [v for v in i30 if v.get("at", "") >= cut7_]
    isrc: dict = {}
    for v in i30:
        isrc.setdefault(v["s"], []).append(v)
    cats["intl"] = {"w7": _cnt(i7), "d30": _cnt(i30), "n7": len(i7), "n30": len(i30),
                    "src30": {s_: _cnt(rows) for s_, rows in sorted(isrc.items(), key=lambda kv: -len(kv[1]))}}
    return {"items": latest[:16], "intl": intl, "together": together, "cats": cats, "week_n": len(week), "lexicon": len(heads), "per_source": per, "errs": errs}


SUBS = ["taiwan", "fashion", "malefashionadvice", "marketing", "design", "artificial"]


def p_reddit():
    headers = {"User-Agent": "dalta-intel/1.0 (personal terminal)"}
    base = "https://www.reddit.com"
    if REDDIT_ID and REDDIT_SECRET:
        tok = S.post("https://www.reddit.com/api/v1/access_token", auth=(REDDIT_ID, REDDIT_SECRET),
                     data={"grant_type": "client_credentials"}, headers=headers, timeout=TIMEOUT).json()["access_token"]
        headers["Authorization"] = f"bearer {tok}"
        base = "https://oauth.reddit.com"
    items = []
    for sub in SUBS:
        try:
            j = gjson(f"{base}/r/{sub}/hot.json", params={"limit": 6, "raw_json": 1}, headers=headers)
            n = 0
            for c in j["data"]["children"]:
                d = c["data"]
                if d.get("stickied"):
                    continue
                items.append({"sub": sub, "title": d["title"], "score": d["score"], "comments": d["num_comments"],
                              "url": "https://www.reddit.com" + d["permalink"]})
                n += 1
                if n >= 3:
                    break
            time.sleep(1.2)
        except Exception as e:  # noqa: BLE001
            log("reddit", sub, e)
    if not items:
        raise RuntimeError("reddit blocked (set REDDIT_CLIENT_ID/SECRET)")
    return {"items": items}


def p_lyst():
    # 找最新一季：從今年往回試
    y, q = TODAY_TPE.year, (TODAY_TPE.month - 1) // 3 + 1
    tried = []
    for _ in range(6):
        url = f"https://www.lyst.com/the-lyst-index/Q{q}-{str(y)[2:]}"
        tried.append(url)
        r = S.get(url, timeout=TIMEOUT)
        if r.status_code == 200 and "Hottest" in r.text:
            html = r.text
            quarter = f"Q{q} {y}"
            break
        q -= 1
        if q == 0:
            q, y = 4, y - 1
    else:
        raise RuntimeError("no lyst page: " + tried[-1])
    text = re.sub(r"<script.*?</script>|<style.*?</style>", "\n", html, flags=re.S)  # 先拿掉 script：meta 和 JSON 裡也有 hottest brands
    text = re.sub(r"<[^>]+>", "\n", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    page_move = {}  # 新版面每個品牌下面直接寫名次變動（+2、-1、-）

    def grab(anchor):
        best = []
        for i in [k for k, l in enumerate(lines) if anchor.lower() in l.lower()]:  # 每個出現位置都試，取抓到最多的
            got = _lyst_list(lines[i + 1:i + 80])
            if len(got) > len(best):
                best = got
        return best

    def _lyst_list(seg):
        out = []
        for k, l in enumerate(seg):
            m = re.match(r"^(\d{1,2})\.?\s*(.*)$", l)
            if not m or int(m.group(1)) != len(out) + 1:
                continue
            name = m.group(2).strip()
            if not name and k + 1 < len(seg):  # 2026 起新版面：「01」一行、品牌名下一行、名次變動再下一行
                name = seg[k + 1].strip()
            if name and not re.match(r"^[+\-–]?\d*$", name):
                nm = name.title() if name.isupper() else name
                mv = seg[k + 2].strip() if not m.group(2).strip() and k + 2 < len(seg) else ""
                if re.match(r"^([+\-–]\d+|[-–])$", mv):
                    page_move[nm] = 0 if mv in ("-", "–") else int(mv.replace("–", "-"))
                out.append(nm)
                if len(out) == 10:
                    break
        return out

    brands = grab("hottest brands")
    products = grab("hottest products")
    if not brands:
        raise RuntimeError("could not parse brands")
    prev = load_prev("lyst") or {}
    if prev.get("quarter") == quarter:
        # 同一季：沿用上一季名單算 move，並保留手動補的欄位（例如 products.brand）
        prev_brands = prev.get("prevQuarterBrands") or []
        old_products = {p.get("name"): p for p in prev.get("products", [])}
    else:
        prev_brands = [b.get("brand") for b in prev.get("brands", [])]
        old_products = {}
    out_b = []
    for i, b in enumerate(brands):
        move = page_move[b] if b in page_move else ((prev_brands.index(b) - i) if b in prev_brands else 0)
        out_b.append({"brand": b, "move": move})
    out_p = [{**old_products.get(p, {}), "name": p, "move": old_products.get(p, {}).get("move", 0)} for p in products]
    return {"quarter": quarter, "brands": out_b, "products": out_p, "prevQuarterBrands": prev_brands}


def p_macro():
    """手動維護的 items（CPI 等）＋ 自動抓的央行、房價、景氣燈號、主計 SDMX。"""
    prev = load_prev("macro") or {"items": []}
    items = {it["label"]: it for it in prev.get("items", []) if not it.get("auto")}
    auto, errs = {}, []
    # 央行利率
    try:
        j = gjson("https://cpx.cbc.gov.tw/API/DataAPI/Get?FileName=EG2AM01")
        labels = [l.get("data", l) if isinstance(l, dict) else l for l in j["data"]["structure"]["Table1"]]
        row = j["data"]["dataSets"][-1]
        i = next(k for k, l in enumerate(labels) if "重貼現" in str(l))
        auto["rate"] = {"label": "重貼現率", "value": f"{float(row[i + 1]):.3f}%", "period": row[0].replace("M", "-"), "auto": True}
    except Exception as e:  # noqa: BLE001
        log("cbc rate", e); errs.append("cbc rate: " + safe_err(e))
    # M1B / M2 年增率
    try:
        j = gjson("https://cpx.cbc.gov.tw/API/DataAPI/Get?FileName=EF15M01")
        labels = [l.get("data", l) if isinstance(l, dict) else l for l in j["data"]["structure"]["Table1"]]
        rows = [r for r in j["data"]["dataSets"] if r and r[0]]
        row, prow = rows[-1], rows[-2]
        # 每個標籤佔兩欄：金額、年增率；標籤用全形 Ｍ１Ｂ／Ｍ２
        def col(name_part):
            fw = name_part.replace("M", "Ｍ").replace("1", "１").replace("2", "２").replace("B", "Ｂ")
            idx = [k for k, l in enumerate(labels) if l.endswith(fw) or l.endswith(name_part)]
            return 2 + 2 * idx[0] if idx else None
        for key, name in (("M1B", "M1B 年增"), ("M2", "M2 年增")):
            c = col(key)
            if c and row[c] not in ("-", ""):
                auto[key] = {"label": name, "value": f"{float(row[c]):.2f}%", "period": row[0].replace("M", "-"),
                             "prev": f"{float(prow[c]):.2f}%" if prow[c] not in ("-", "") else None,
                             "tone": "up" if prow[c] not in ("-", "") and float(row[c]) > float(prow[c]) else "down" if prow[c] not in ("-", "") and float(row[c]) < float(prow[c]) else "", "auto": True}
                hist_put("macro", key, row[0].replace("M", "-"), float(row[c]))
    except Exception as e:  # noqa: BLE001
        log("cbc money", e); errs.append("cbc money: " + safe_err(e))
    # 信義房價季指數（全台）
    try:
        raw = get("https://www.sinyinews.com.tw/quarterly").text
        qmap = {"一": 1, "二": 2, "三": 3, "四": 4}
        pm = re.search(r"(20\d\d)年第([一二三四])季", raw)
        period = f"{pm.group(1)}/Q{qmap[pm.group(2)]}" if pm else ""
        chg = re.search(r'"area"\s*:\s*"台灣"[^}]*?"增減率\(qoq\)"\s*:\s*(-?[\d.]+)[^}]*?"增減率\(yoy\)"\s*:\s*(-?[\d.]+)', raw, re.S)
        idx = (re.search(r"台灣</p>\s*</dt>\s*<dd>\s*<p>\s*([\d.]+)", raw)
               or re.search(r"台灣\s*</t[dh]>\s*<td[^>]*>\s*([\d.]+)", raw))
        if chg and idx:
            q, y = float(chg.group(1)), float(chg.group(2))
            auto["house"] = {"label": "信義房價指數（全台）", "value": idx.group(1), "period": period,
                             "sub": f"季 {q:+.2f}% · 年 {y:+.2f}%", "tone": "up" if y > 0 else "down", "auto": True}
            if period:
                hist_put("macro", "house", period, float(idx.group(1)))
        else:
            errs.append(f"sinyi parse: chg={bool(chg)} idx={bool(idx)}")
    except Exception as e:  # noqa: BLE001
        log("sinyi", e); errs.append("sinyi: " + safe_err(e))
    # 景氣燈號（國發會 SPA，用 Playwright 渲染）
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            pg = b.new_page(user_agent=UA, locale="zh-TW")
            pg.goto("https://index.ndc.gov.tw/n/zh_tw/lightscore", wait_until="networkidle", timeout=60000)
            pg.wait_for_timeout(2500)
            txt = pg.inner_text("body")
            b.close()
        mm = re.search(r"(1\d\d|20\d\d)\s*年\s*(\d{1,2})\s*月", txt)
        score = re.search(r"綜合判斷分數[^\d]{0,20}(\d{1,2})\s*分", txt) or re.search(r"(\d{1,2})\s*分", txt)
        light = re.search(r"(紅燈|黃紅燈|綠燈|黃藍燈|藍燈)", txt)
        if score and light:
            y = int(mm.group(1)) if mm else None
            if y and y < 1911:
                y += 1911
            period = f"{y}-{int(mm.group(2)):02d}" if mm else ""
            auto["light"] = {"label": "景氣燈號", "value": light.group(1), "score": int(score.group(1)), "period": period, "auto": True}
            if period:
                hist_put("macro", "light_score", period, int(score.group(1)))
    except Exception as e:  # noqa: BLE001
        log("ndc light", e); errs.append("ndc light: " + safe_err(e))
    # 主計總處 SDMX：CPI 年增（成功才覆蓋手動值）
    try:
        url = ("https://nstatdb.dgbas.gov.tw/dgbasAll/webMain.aspx?sdmx/A030101015/1.1.M"
               f"&startTime={TODAY_TPE.year - 2}-M01&endTime={TODAY_TPE.year}-M12")
        j = gjson(url, headers={"Accept": "application/json"})
        ds = j["data"]["dataSets"][0]["series"]
        first = next(iter(ds.values()))["observations"]
        vals = [float(v[0]) for _, v in sorted(first.items(), key=lambda kv: int(kv[0]))]
        periods = [x["id"] for x in j["data"]["structure"]["dimensions"]["observation"][0]["values"]]
        if len(vals) >= 14 and len(periods) == len(vals):
            cur, last, prevv, prevlast = vals[-1], vals[-13], vals[-2], vals[-14]
            yoy, yoy_prev = (cur - last) / last * 100, (prevv - prevlast) / prevlast * 100
            period = periods[-1].replace("-M", "-")
            if items.get("CPI 年增", {}).get("period") != period:
                items["CPI 年增"] = {"label": "CPI 年增", "value": f"{yoy:.2f}%", "period": period, "prev": f"{yoy_prev:.2f}%",
                                   "tone": "up" if yoy > yoy_prev else "down" if yoy < yoy_prev else ""}
    except Exception as e:  # noqa: BLE001
        log("dgbas sdmx", e)
    # 主計總處（台灣抓取站代抓的 CSV）：CPI 年增、核心 CPI 年增、失業率，比手動值新就覆蓋
    def _put(label, val, prev_val, period, unit="%"):
        old = items.get(label) or {}
        if old.get("period") and old["period"] > period:
            return
        items[label] = {"label": label, "value": f"{val:.2f}{unit}", "period": period, "prev": f"{prev_val:.2f}{unit}" if prev_val is not None else "",
                        "tone": "up" if prev_val is not None and val > prev_val else "down" if prev_val is not None and val < prev_val else "", "src": "主計總處（自動）"}
    for key, col_pat, label in (("dgc2_cpi_basic", r"^總指數$", "CPI 年增"), ("dgc2_cpi_special", r"核心物價", "核心 CPI 年增")):
        try:
            cols, rows = _dgc_wide(relay_get("static/" + key).get("csv") or "")
            j = next(i for i, c in enumerate(cols) if re.search(col_pat, c))
            ser = {per: v[j] for per, extra, v in rows if not extra and j < len(v) and v[j]}
            ms = sorted(ser)
            yoy = lambda mm: (ser[mm] - ser[f"{int(mm[:4]) - 1}{mm[4:]}"]) / ser[f"{int(mm[:4]) - 1}{mm[4:]}"] * 100 if f"{int(mm[:4]) - 1}{mm[4:]}" in ser else None
            if len(ms) >= 14 and yoy(ms[-1]) is not None:
                _put(label, yoy(ms[-1]), yoy(ms[-2]), ms[-1])
        except Exception as e:  # noqa: BLE001
            errs.append(f"{label}（主計總處 CSV）: {safe_err(e)}")
    try:
        cols, rows = _dgc_wide(relay_get("static/dgc2_labor").get("csv") or "")
        ie, iu = cols.index("就業者"), cols.index("失業者")
        rate = {per: v[iu] / (v[ie] + v[iu]) * 100 for per, extra, v in rows if re.fullmatch(r"合計\s*/\s*合計", extra or "") and v[ie] and v[iu] is not None}
        ms = sorted(rate)
        if len(ms) >= 2:
            _put("失業率", rate[ms[-1]], rate[ms[-2]], ms[-1])
    except Exception as e:  # noqa: BLE001
        errs.append(f"失業率（主計總處 CSV）: {safe_err(e)}")
    # 自動項目：這輪沒抓到就沿用上一版
    old_auto = {it["label"]: it for it in prev.get("items", []) if it.get("auto")}
    order = ["light", "rate", "M1B", "M2", "house"]
    auto_items = [auto[k] for k in order if k in auto]
    got = {a["label"] for a in auto_items}
    auto_items += [v for k, v in old_auto.items() if k not in got]
    if not items and not auto_items:
        raise RuntimeError("no macro items; edit data/panels/macro.json by hand")
    note = ("自動：景氣燈號（國發會）· 重貼現率、M1B、M2（央行）· 房價指數（信義）。"
            "CPI、核心 CPI、失業率：主計總處（台灣抓取站代抓，自動）。手動：PPI、GDP、CCI")
    return {"items": list(items.values()) + auto_items, "note": note, "auto_errors": errs}



# ---------- pulse: 24 小時會動的東西（盤中 5 分鐘線） ----------
PULSE = [("^TWII", "台股加權", "TWD"), ("BTC-USD", "Bitcoin", "USD"), ("ETH-USD", "Ethereum", "USD"),
         ("ES=F", "S&P 500 期貨", "USD"), ("NQ=F", "Nasdaq 期貨", "USD"), ("DX-Y.NYB", "美元指數", "")]


def yahoo_intraday(sym):
    j = _yahoo_get(sym, {"range": "1d", "interval": "5m", "includePrePost": "false"})
    res = j["chart"]["result"][0]
    meta = res["meta"]
    closes = res["indicators"]["quote"][0].get("close") or []
    ts = res.get("timestamp") or []
    series = [(t, c) for t, c in zip(ts, closes) if c is not None]
    price = meta.get("regularMarketPrice") or (series[-1][1] if series else None)
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    # 盤中／休市：chart API 不給 marketState，用當日正常交易時段判斷
    state = "CLOSED"
    try:
        reg = meta["currentTradingPeriod"]["regular"]
        now_ts = int(NOW.timestamp())
        if reg["start"] <= now_ts < reg["end"]:
            state = "REGULAR"
        elif now_ts < reg["start"]:
            state = "PRE"
        else:
            state = "POST"
    except Exception:
        pass
    if sym.endswith("-USD"):
        state = "REGULAR"  # 加密貨幣 24 小時
    return {"price": price, "prev": prev, "chg_pct": (price - prev) / prev * 100 if price and prev else None,
            "series": [c for _, c in series][-80:], "asOf": series[-1][0] if series else meta.get("regularMarketTime"),
            "state": state}



INTRADAY_PATH = DATA / "intraday.json"


def _intraday_series(key: str, ts: int, price: float, day: str):
    """把即時價累積成當日 5 分鐘序列（官方端點只給現價，走勢自己累積）。"""
    db = {}
    if INTRADAY_PATH.exists():
        try:
            db = json.loads(INTRADAY_PATH.read_text(encoding="utf-8"))
        except Exception:
            db = {}
    rec = db.get(key) or {}
    if rec.get("day") != day:
        rec = {"day": day, "pts": []}
    if not rec["pts"] or ts - rec["pts"][-1][0] >= 240:
        rec["pts"].append([ts, price])
    rec["pts"] = rec["pts"][-80:]
    db[key] = rec
    write_json(INTRADAY_PATH, db, separators=(",", ":"))
    return [p for _, p in rec["pts"]]


def coingecko(coin: str):
    j = gjson(f"https://api.coingecko.com/api/v3/coins/{coin}/market_chart", params={"vs_currency": "usd", "days": 1},
              headers={"Accept": "application/json"})
    pts = [(int(t / 1000), p) for t, p in j.get("prices", []) if p]
    if not pts:
        raise RuntimeError("coingecko empty")
    price, prev = pts[-1][1], pts[0][1]
    return {"price": price, "prev": prev, "chg_pct": (price - prev) / prev * 100, "series": [p for _, p in pts][-80:],
            "asOf": pts[-1][0], "state": "REGULAR"}


def twse_mis():
    """證交所官方即時：加權指數現值、昨收、時間。"""
    r = S.get("https://mis.twse.com.tw/stock/api/getStockInfo.jsp", params={"ex_ch": "tse_t00.tw", "json": "1", "delay": "0", "_": int(time.time() * 1000)},
              headers={"Referer": "https://mis.twse.com.tw/stock/index.jsp", "Accept": "application/json"}, timeout=TIMEOUT)
    r.raise_for_status()
    m = (r.json().get("msgArray") or [{}])[0]
    price, prev = num(m.get("z")) or num(m.get("y")), num(m.get("y"))
    if not price:
        raise RuntimeError("mis: no price")
    tlong = int(m.get("tlong") or 0) // 1000
    day = m.get("d") or NOW.astimezone(TPE).strftime("%Y%m%d")
    now_t = NOW.astimezone(TPE)
    state = "REGULAR" if now_t.weekday() < 5 and (9, 0) <= (now_t.hour, now_t.minute) < (13, 35) else "CLOSED"
    series = _intraday_series("TWII", tlong or int(NOW.timestamp()), price, day) if state == "REGULAR" else None
    if series is None:
        db = json.loads(INTRADAY_PATH.read_text(encoding="utf-8")) if INTRADAY_PATH.exists() else {}
        series = [p for _, p in (db.get("TWII") or {}).get("pts", [])]
    return {"price": price, "prev": prev, "chg_pct": (price - prev) / prev * 100 if prev else None,
            "series": series, "asOf": tlong or int(NOW.timestamp()), "tlong": tlong, "state": state}


MIS_DIAG: list = []


def twse_mis_quotes(codes, otc=()):
    """證交所官方即時（個股批次）：回 {code: {price, prev, chg, pct, day, time}}；未成交（z='-'）就略過該檔。"""
    ex = "|".join(f"{'otc' if c in otc else 'tse'}_{c}.tw" for c in codes)
    r = S.get("https://mis.twse.com.tw/stock/api/getStockInfo.jsp", params={"ex_ch": ex, "json": "1", "delay": "0", "_": int(time.time() * 1000)},
              headers={"Referer": "https://mis.twse.com.tw/stock/index.jsp", "Accept": "application/json"}, timeout=TIMEOUT)
    r.raise_for_status()
    out = {}
    arr = r.json().get("msgArray") or []
    MIS_DIAG.append(f"msgArray={len(arr)}")
    for m in arr:
        c = m.get("c"); z = num(m.get("z")); y = num(m.get("y"))
        if not z:  # 兩次撮合之間沒有成交價：用最佳一檔買賣價中間值，再不行用開盤價
            bid = num((m.get("b") or "").split("_")[0]); ask = num((m.get("a") or "").split("_")[0])
            z = (bid + ask) / 2 if bid and ask else (bid or ask or num(m.get("o")))
        if not c or not z or not y:
            MIS_DIAG.append(f"{c}: z={m.get('z')} b={str(m.get('b'))[:12]} y={m.get('y')}")
            continue
        d = m.get("d") or ""
        out[c] = {"price": z, "prev": y, "chg": round(z - y, 2), "pct": (z - y) / y * 100, "day": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else "",
                  "time": (m.get("t") or "")[:5]}
    return out


def _mis_override(item, q, daily_date):
    """MIS 的日期比 OpenAPI 日資料新（盤中或收盤後尚未出日檔）就用即時值蓋掉。"""
    if not q or not q.get("day") or (daily_date and q["day"] <= daily_date):
        return False
    item.update({"price": q["price"], "chg": q["chg"], "pct": q["pct"], "date": q["day"], "live": q["time"]})
    return True


def p_pulse():
    items = []
    for sym, name, ccy in PULSE:
        q = None
        try:  # 官方／專用來源優先，Yahoo 備援
            if sym == "^TWII":
                q = twse_mis()
            elif sym in ("BTC-USD", "ETH-USD"):
                q = coingecko("bitcoin" if sym.startswith("BTC") else "ethereum")
        except Exception as e:  # noqa: BLE001
            log("pulse primary", sym, e)
        if q is None:
            try:
                q = yahoo_intraday(sym)
            except Exception as e:  # noqa: BLE001
                log("pulse", sym, e)
                continue
        elif sym == "^TWII" and not q.get("series"):
            try:  # 官方端點沒有整日走勢：收盤後用 Yahoo 的 5 分鐘序列補圖
                q["series"] = yahoo_intraday(sym)["series"]
            except Exception as e:  # noqa: BLE001
                log("pulse twii spark", e)
        items.append({"sym": sym, "name": name, "ccy": ccy, "price": q["price"], "chg_pct": q["chg_pct"],
                      "spark": q["series"], "asOf": q["asOf"], "state": q["state"]})
    if not items:
        raise RuntimeError("no pulse quotes")
    return {"label": "5 分鐘線", "items": items}


# ---------- 第二階段：氣象（CWA） ----------
CWA = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/"


def cwa(dataset, **params):
    if not CWA_KEY:
        raise RuntimeError("no CWA_API_KEY")
    j = gjson(CWA + dataset, params={"Authorization": CWA_KEY, "format": "JSON", **params})
    if str(j.get("success")).lower() != "true":
        raise RuntimeError(f"cwa {dataset}: {str(j)[:100]}")
    return j["records"]


def _cwa_num(v):
    x = num(v)
    return None if x is None or x <= -90 else x


WX_CITIES = [  # (顯示名, 預報縣市名, 觀測站候選：有人站優先、自動站備援)
    ("基隆", "基隆市", ["基隆"]), ("台北", "臺北市", ["臺北"]), ("新北", "新北市", ["板橋", "新北"]), ("桃園", "桃園市", ["桃園", "新屋", "中壢"]),
    ("新竹", "新竹市", ["新竹", "新竹市東區"]), ("台中", "臺中市", ["臺中"]), ("彰化", "彰化縣", ["彰化", "田中", "彰師大"]), ("嘉義", "嘉義市", ["嘉義"]),
    ("台南", "臺南市", ["臺南"]), ("高雄", "高雄市", ["高雄"]), ("屏東", "屏東縣", ["屏東", "恆春"]), ("宜蘭", "宜蘭縣", ["宜蘭"]),
    ("花蓮", "花蓮縣", ["花蓮"]), ("台東", "臺東縣", ["臺東"]),
]


def p_weather():
    out = []
    manned = {st["StationName"]: st for st in cwa("O-A0003-001").get("Station", [])}
    auto = {}
    try:
        auto = {st["StationName"]: st for st in cwa("O-A0001-001").get("Station", [])}
    except Exception as e:  # noqa: BLE001
        log("cwa auto", e)
    rain = {st["StationName"]: st for st in cwa("O-A0002-001").get("Station", [])}
    fc = {loc["locationName"]: loc for loc in cwa("F-C0032-001").get("location", [])}
    for label, county, cands in WX_CITIES:
        # 第一順位的測站偶爾回無效氣溫（-99），就換下一個候選站；全部都沒有才用第一個有回應的站
        _ok = lambda st: _cwa_num((st.get("WeatherElement") or {}).get("AirTemperature")) is not None  # noqa: E731
        o = next((pool[c] for pool in (manned, auto) for c in cands if c in pool and _ok(pool[c])), None) \
            or next((manned[c] for c in cands if c in manned), None) or next((auto[c] for c in cands if c in auto), {})
        st_name = o.get("StationName", cands[0])
        we = o.get("WeatherElement", {})
        r = next((rain[c] for c in cands if c in rain), {}).get("RainfallElement", {})
        f = fc.get(county, {})
        els = {e["elementName"]: e["time"] for e in f.get("weatherElement", [])}

        def fparam(name, i=0):
            try:
                return els[name][i]["parameter"]["parameterName"]
            except Exception:  # noqa: BLE001
                return None
        temp = _cwa_num(we.get("AirTemperature"))
        out.append({
            "city": label, "station": st_name,
            "temp": temp, "rh": _cwa_num(we.get("RelativeHumidity")),
            "weather": we.get("Weather"), "wind": _cwa_num(we.get("WindSpeed")),
            "rain10": _cwa_num((r.get("Past10Min") or {}).get("Precipitation")),
            "rain1h": _cwa_num((r.get("Past1hr") or {}).get("Precipitation")),
            "rain24h": _cwa_num((r.get("Past24hr") or {}).get("Precipitation")),
            "obsTime": (o.get("ObsTime") or {}).get("DateTime"),
            "forecast": [{"start": els.get("Wx", [{}])[i].get("startTime", "")[5:16] if els.get("Wx") and len(els["Wx"]) > i else "",
                          "wx": fparam("Wx", i), "pop": fparam("PoP", i), "minT": fparam("MinT", i), "maxT": fparam("MaxT", i)}
                         for i in range(3)],
        })
        if temp is not None and temp > -50:
            hist_put("weather", label + "_temp", NOW.astimezone(TPE).strftime("%Y-%m-%dT%H:%M"), temp)
    warns = []
    try:
        for loc in cwa("W-C0033-001").get("location", []):
            hz = (loc.get("hazardConditions") or {}).get("hazards") or []
            for h in hz:
                info = h.get("info") or {}
                if info.get("phenomena"):
                    warns.append({"where": loc.get("locationName"), "what": info.get("phenomena"), "level": info.get("significance")})
    except Exception as e:  # noqa: BLE001
        log("cwa warn", e)
    if not any(c["temp"] is not None for c in out):
        raise RuntimeError("cwa: no observations")
    # 雨量站：全台正在下雨的站（過去 1 小時 ≥0.5mm 或 10 分鐘內有雨），地圖畫點；同一筆資料不多打 API
    rainmap, county_rain = [], {}
    for st in rain.values():
        cty0 = (st.get("GeoInfo") or {}).get("CountyName") or ""
        if cty0:
            county_rain.setdefault(cty0, 0)   # 有雨量站回報、沒在下雨 → 0（跟「沒資料」分開）
        lon, lat = _cwa_ll(st)
        re_ = st.get("RainfallElement") or {}
        r1 = _cwa_num((re_.get("Past1hr") or {}).get("Precipitation"))
        r10 = _cwa_num((re_.get("Past10Min") or {}).get("Precipitation"))
        if lon is None or lat is None or not ((r1 or 0) >= 0.5 or (r10 or 0) > 0):
            continue
        cty = (st.get("GeoInfo") or {}).get("CountyName") or ""
        rainmap.append([round(lon, 3), round(lat, 3), r1 or 0, r10 or 0, st.get("StationName", ""), cty])
        if cty:
            county_rain[cty] = max(county_rain.get(cty, 0), r1 or 0)
    rainmap.sort(key=lambda x: -x[2])
    # 紫外線：當日最大值，對應到各城市選用的有人站
    uv = {}
    try:
        for sid, v in _cwa_uv().items():
            uv[sid] = v
        id_of = {name: st.get("StationId") for name, st in manned.items()}
        for c in out:
            sid = id_of.get(c["station"])
            if sid and sid in uv:
                c["uv"] = uv[sid]
    except Exception as e:  # noqa: BLE001
        log("cwa uv", e)
    tempmap = []
    for st in list(manned.values()) + list(auto.values()):
        lon, lat = _cwa_ll(st)
        t = _cwa_num((st.get("WeatherElement") or {}).get("AirTemperature"))
        if lon is not None and t is not None and -20 < t < 45:
            tempmap.append([round(lon, 3), round(lat, 3), t, st.get("StationName", ""), ((st.get("GeoInfo") or {}).get("CountyName") or "")])
    return {"label": "氣象署", "items": out, "warnings": warns[:12], "rainmap": rainmap[:700], "rainN": len(rainmap), "tempmap": tempmap[:900],
            "countyRain": county_rain, "rainStations": len(rain)}


def _cwa_ll(st):
    cs = (st.get("GeoInfo") or {}).get("Coordinates") or []
    pick = next((c for c in cs if "WGS" in str(c.get("CoordinateName", "")).upper()), cs[-1] if cs else {})
    lon, lat = num(pick.get("StationLongitude")), num(pick.get("StationLatitude"))
    if lon is None or not (118 < lon < 123 and 21 < (lat or 0) < 27):
        return None, None
    return lon, lat


def _walk_dicts(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk_dicts(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_dicts(v)


def _cwa_uv():
    """O-A0005-001 每日紫外線最大值：回傳 {測站代號: 指數}（欄位名稱各版本不同，用掃的）。"""
    out = {}
    for d in _walk_dicts(cwa("O-A0005-001")):
        sid = next((d[k] for k in d if k.lower() in ("stationid", "locationcode")), None)
        val = next((d[k] for k in d if "uv" in k.lower() and not isinstance(d[k], (dict, list))), None)
        if sid and num(val) is not None:
            out[str(sid)] = num(val)
    return out


def _tree(o, d=0):
    if d > 6:
        return "…"
    if isinstance(o, dict):
        return {k: _tree(v, d + 1) for k, v in list(o.items())[:30]}
    if isinstance(o, list):
        return [len(o), _tree(o[0], d + 1)] if o else [0]
    return str(o)[:40]


# ---------- 颱風動態（W-C0034-005，沒有颱風時是空的） ----------
def _ll_pair(s):
    try:
        a, b = [float(x) for x in str(s).replace(" ", "").split(",")[:2]]
        return [a, b] if a > b else [b, a]  # [經度, 緯度]
    except Exception:  # noqa: BLE001
        return None


def _ci(d, *keys):
    """不分大小寫取欄位（氣象署新舊版本命名不同）。"""
    if not isinstance(d, dict):
        return None
    low = {k.lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low:
            return low[k.lower()]
    return None


def _radius(v):
    if isinstance(v, dict):
        v = _ci(v, "Radius", "radius", "value")
    return num(v)


# ---------- 氣壓圖：東亞地面氣壓（海平面氣壓）網格，前端畫等壓線、高低壓中心 ----------
# Open-Meteo（免費、免金鑰、個人非商業使用）；一次查 425 個點、每 6 小時一次（模式本來就 6 小時更新），每天約 1,700 次，遠低於免費上限
PRESS_LON = [95 + 2.5 * i for i in range(25)]   # 95E ~ 155E
PRESS_LAT = [5 + 2.5 * j for j in range(17)]    # 5N ~ 45N


def p_pressure():
    lats, lons = [], []
    for la in PRESS_LAT:
        for lo in PRESS_LON:
            lats.append(la); lons.append(lo)
    j = gjson("https://api.open-meteo.com/v1/forecast", timeout=90, params={
        "latitude": ",".join(f"{v:g}" for v in lats), "longitude": ",".join(f"{v:g}" for v in lons),
        "hourly": "pressure_msl", "forecast_days": 4, "timezone": "Asia/Taipei"})
    rows = j if isinstance(j, list) else [j]
    if len(rows) != len(lats):
        raise RuntimeError(f"pressure: got {len(rows)} points")
    times = rows[0]["hourly"]["time"]
    now = NOW.astimezone(TPE).strftime("%Y-%m-%dT%H:00")
    i0 = max(0, next((i for i, t in enumerate(times) if t >= now), 0))
    idx = [i for i in range(i0, len(times), 6)][:13]   # 現在起每 6 小時一張，共 72 小時
    frames = []
    for i in idx:
        frames.append({"t": times[i], "p": [round(r["hourly"]["pressure_msl"][i], 1) if r["hourly"]["pressure_msl"][i] is not None else None for r in rows]})
    return {"lon": PRESS_LON, "lat": PRESS_LAT, "frames": frames, "src": "Open-Meteo（各國氣象模式）海平面氣壓", "unit": "hPa"}


def p_typhoon():
    rec = cwa("W-C0034-005")
    tcs = []
    for d in _walk_dicts(rec):
        if _ci(d, "analysisData") is None and _ci(d, "forecastData") is None:
            continue
        def fixes(part):
            fx = _ci(_ci(d, part) or {}, "fix") or []
            out = []
            for f in fx if isinstance(fx, list) else [fx]:
                lon, lat = num(_ci(f, "CoordinateLongitude")), num(_ci(f, "CoordinateLatitude"))
                ll = [lon, lat] if lon is not None and lat is not None else _ll_pair(_ci(f, "coordinate"))
                if not ll:
                    continue
                out.append({"t": _ci(f, "DateTime", "fixTime", "InitialTime", "initTime") or "", "tau": num(_ci(f, "ForecastHour", "tau")), "ll": ll,
                            "wind": num(_ci(f, "MaxWindSpeed")), "gust": num(_ci(f, "MaxGustSpeed")), "p": num(_ci(f, "Pressure")),
                            "mv": num(_ci(f, "MovingSpeed")), "dir": _ci(f, "MovingDirection") or "",
                            "r15": _radius(_ci(f, "Circle15ms", "circleOf15Ms")), "r25": _radius(_ci(f, "Circle25ms", "circleOf25Ms")),
                            "r70": _radius(_ci(f, "Radius70PercentProbability", "radiusOf70PercentProbability"))})
            return out
        name = _ci(d, "CwaTyphoonName") or _ci(d, "TyphoonName") or ""
        tcs.append({"name": name, "en": _ci(d, "TyphoonName") or "", "td": _ci(d, "CwaTyNo", "CwaTdNo") or "",
                    "past": fixes("analysisData")[-24:], "fc": fixes("forecastData")})
    return {"items": tcs, "diag": None if tcs else _tree(rec)}


# ---------- 雷達回波（O-A0059-001 格點 → 自己畫成透明 PNG，地圖疊圖） ----------
CWA_FILE = "https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/"
RADAR_COLORS = [(15, (60, 170, 255, 120)), (20, (0, 200, 200, 140)), (25, (0, 200, 90, 155)), (30, (180, 230, 0, 170)), (35, (255, 220, 0, 185)),
                (40, (255, 150, 0, 200)), (45, (255, 60, 30, 210)), (50, (225, 0, 90, 220)), (55, (190, 0, 200, 230))]


def _png_rgba(w, h, rows):
    import struct
    import zlib
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def p_radar_wx():
    import math
    j = gjson(CWA_FILE + "O-A0059-001", params={"Authorization": CWA_KEY, "downloadType": "WEB", "format": "JSON"})
    ds = (j.get("cwaopendata") or j).get("dataset") or {}
    content, params = "", {}
    for d in _walk_dicts(ds):
        for k, v in d.items():
            if isinstance(v, str) and len(v) > len(content) and v.count(",") > 1000:
                content = v
            elif isinstance(v, (str, int, float)) and len(str(v)) < 40:
                params.setdefault(k, v)
        if "parameterName" in d and "parameterValue" in d:
            params.setdefault(str(d["parameterName"]), d["parameterValue"])
    def pv(*keys, default=None):
        for k, v in params.items():
            if any(x.lower() in k.lower().replace(" ", "") for x in keys) and num(v) is not None:
                return num(v)
        return default
    lon0 = pv("StartPointLongitude", "經度", default=118.0)
    lat0 = pv("StartPointLatitude", "緯度", default=20.0)
    res = pv("GridResolution", "Resolution", "解析度", default=0.0125)
    nx = int(pv("GridDimensionX", "DimensionX", default=441))
    ny = int(pv("GridDimensionY", "DimensionY", default=561))
    vals = [num(x) for x in content.split(",")] if content else []
    if len(vals) != nx * ny:
        return {"error_detail": f"grid {len(vals)} != {nx}x{ny}", "diag": _tree(ds), "params": {k: str(v)[:30] for k, v in list(params.items())[:40]}}
    when = next((params[k] for k in params if "datetime" in k.lower() or "obstime" in k.lower()), "")
    def color(v):
        if v is None or v < RADAR_COLORS[0][0]:
            return b"\x00\x00\x00\x00"
        c = RADAR_COLORS[0][1]
        for th, cc in RADAR_COLORS:
            if v >= th:
                c = cc
        return bytes(c)
    # 重新取樣成麥卡托等距的列，疊到地圖上不會南北偏移
    merc = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))
    south, north = lat0 - res / 2, lat0 + (ny - 1) * res + res / 2
    west, east = lon0 - res / 2, lon0 + (nx - 1) * res + res / 2
    ys, yn = merc(south), merc(north)
    H = ny
    rows, strong = [], 0
    for r in range(H):
        y = yn - (r + 0.5) * (yn - ys) / H
        la = math.degrees(2 * math.atan(math.exp(y)) - math.pi / 2)
        sr = min(ny - 1, max(0, int(round((la - lat0) / res))))
        line = vals[sr * nx:(sr + 1) * nx]
        rows.append(b"".join(color(v) for v in line))
        strong += sum(1 for v in line if v is not None and v >= 40)
    png = _png_rgba(nx, H, rows)
    (DATA / "radar.png").write_bytes(png)
    echo = sum(1 for v in vals if v is not None and v >= 15)
    return {"time": str(when), "bounds": [[west, north], [east, north], [east, south], [west, south]], "img": "radar.png",
            "echoPct": round(100 * echo / len(vals), 1), "strongPct": round(100 * strong / len(vals), 2),
            "maxDbz": max((v for v in vals if v is not None), default=None), "bytes": len(png)}


# ---------- 第二階段：PTT（curl_cffi 模擬瀏覽器） ----------
PTT_BOARDS = [  # (板, 中文, 情緒面向)
    ("Gossiping", "八卦", "大眾"), ("HatePolitics", "政黑", "政治"), ("Stock", "股板", "市場"), ("WomenTalk", "女板", "生活"),
    ("Lifeismoney", "省錢", "消費"), ("home-sale", "房產", "消費"), ("car", "汽車", "消費"), ("e-shopping", "網購", "消費"),
    ("Tech_Job", "科技業", "職場"), ("MakeUp", "美妝", "消費"), ("BeautySalon", "美容", "消費"), ("movie", "電影", "文化"),
]
PTT_PAGES = 2  # 每板抓最新兩頁（約 40 篇），才有足夠樣本算情緒


def _ptt_page(sess, board, idx=None):
    url = f"https://www.ptt.cc/bbs/{board}/index{'' if idx is None else idx}.html"
    html = sess.get(url, timeout=20).text
    if "r-ent" not in html:
        raise RuntimeError("blocked or empty")
    prev = re.search(r'href="/bbs/' + re.escape(board) + r'/index(\d+)\.html">&lsaquo; 上頁', html)
    rows = []
    for ent in html.split('<div class="r-ent">')[1:]:  # 用切割而不是 regex 配對，meta 裡的巢狀 div 才不會截斷日期
        ent = ent.split('<div class="r-list-sep">')[0]
        nrec = re.search(r'<div class="nrec">(?:<span class="hl f\d">)?([^<]*)', ent)
        t = re.search(r'<div class="title">\s*<a href="([^"]+)">([^<]+)</a>', ent)
        d = re.search(r'<div class="date">\s*([^<]+)</div>', ent)
        if not t:
            continue
        push_raw = (nrec.group(1) if nrec else "").strip()
        if push_raw == "爆":
            push = 100
        elif push_raw.startswith("X"):
            push = -10 if push_raw == "XX" else -int(num(push_raw[1:]) or 1)
        else:
            push = int(num(push_raw) or 0)
        rows.append({"board": board, "title": html_mod.unescape(t.group(2)).strip(), "push": push, "url": "https://www.ptt.cc" + t.group(1), "date": (d.group(1) if d else "").strip()})
    return rows, (int(prev.group(1)) if prev else None)


def p_ptt():
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        raise RuntimeError("curl_cffi not installed")
    sess = cffi.Session(impersonate="chrome")
    sess.cookies.set("over18", "1", domain="www.ptt.cc")
    items, boards = [], []
    _t = NOW.astimezone(TPE)
    today_md = f"{_t.month}/{_t.day:02d}"  # PTT 列表日期：月不補零、日補零（9/05、10/01）
    for board, zh, facet in PTT_BOARDS:
        rows = []
        try:
            page, prev_idx = _ptt_page(sess, board)
            rows += page
            for _ in range(PTT_PAGES - 1):
                if prev_idx is None:
                    break
                time.sleep(0.5)
                page, prev_idx = _ptt_page(sess, board, prev_idx)
                rows += page
            time.sleep(0.5)
        except Exception as e:  # noqa: BLE001
            log("ptt", board, e); continue
        seen_u, uniq = set(), []
        for r in rows:  # 置底文會在每頁重複出現
            if r["url"] not in seen_u and not r["title"].startswith(("[公告]", "Fw: [公告]")):
                seen_u.add(r["url"]); uniq.append(r)
        rows = uniq
        if not rows:
            continue
        pushes = [r["push"] for r in rows]
        hot = [r for r in rows if r["push"] >= 30]
        boom = sum(1 for r in rows if r["push"] >= 100); boo = sum(1 for r in rows if r["push"] < 0)
        heat = sum(max(x, 0) for x in pushes)
        today = sum(1 for r in rows if r["date"].strip() == today_md)
        # 情緒：正推比例（>0 的文章占比）減噓文占比 → -1..1；每輪存歷史畫小圖
        mood = round((sum(1 for x in pushes if x > 0) - boo) / len(pushes), 2)
        hist_put("ptt", board, NOW_ISO[:13], heat)  # 每小時一點
        boards.append({"board": board, "zh": zh, "facet": facet, "n": len(rows), "today": today, "heat": heat, "boom": boom, "boo": boo, "mood": mood,
                       "spark": hist_get("ptt", board, 48), "top": sorted(hot, key=lambda r: -r["push"])[:3]})
        items += hot
    if not items and not boards:
        raise RuntimeError("ptt: nothing fetched (blocked?)")
    items.sort(key=lambda x: -x["push"])
    # 爆卦／新聞標籤：八卦板的 [爆卦] 是最早的突發訊號
    breaking = [r for r in items if r["title"].startswith("[爆卦]")][:5]
    return {"label": "推文 ≥30", "items": items[:24], "boards": boards, "breaking": breaking}


# ---------- 第二階段：TikTok TW 熱門 hashtag（Playwright 渲染，每日一次，可能失敗） ----------
def p_tiktok():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("playwright not installed")
    url = "https://ads.tiktok.com/business/creativecenter/inspiration/popular/hashtag/pc/zh-TW?region=TW&period=7"
    items = []
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        pg = b.new_page(user_agent=UA, locale="zh-TW")
        captured = []
        pg.on("response", lambda r: captured.append(r) if "popular_trend/hashtag/list" in r.url else None)
        pg.goto(url, wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(3000)
        for r in captured:
            try:
                j = r.json()
                for h in (j.get("data") or {}).get("list") or []:
                    items.append({"tag": h.get("hashtag_name"), "posts": h.get("publish_cnt"), "views": h.get("video_views"),
                                  "rank": h.get("rank"), "trend": h.get("rank_diff")})
            except Exception:
                pass
        if not items:  # 退而求其次：讀 DOM 文字
            txt = pg.inner_text("body")
            for m in re.finditer(r"#\s?([\w\u4e00-\u9fff]{2,30})", txt):
                tag = m.group(1)
                if tag not in [i["tag"] for i in items]:
                    items.append({"tag": tag})
                if len(items) >= 15:
                    break
        b.close()
    if not items:
        raise RuntimeError("tiktok: no hashtags captured")
    return {"label": "近 7 天 · TW", "items": items[:15]}


# ---------- 台股大盤加值：法人、漲跌家數、類股、台積電、台指期夜盤、櫃買、融資融券 ----------
SECTORS = [("電子工業類指數", "電子"), ("半導體類指數", "半導體"), ("金融保險類指數", "金融"), ("未含電子指數", "非電子"),
           ("航運類指數", "航運"), ("生技醫療類指數", "生技"), ("鋼鐵類指數", "鋼鐵"), ("紡織纖維類指數", "紡織"),
           ("觀光餐旅類指數", "觀光餐旅"), ("貿易百貨類指數", "百貨")]


def _rwd(url, **params):
    return gjson(url, params={"response": "json", **params}, headers={"Referer": "https://www.twse.com.tw/"})


def _cffi_json(url, **params):
    from curl_cffi import requests as cffi
    r = cffi.get(url, params=params, impersonate="chrome", timeout=25)
    r.raise_for_status()
    return r.json()


def p_tw_market():
    out = {}
    # 三大法人（元 → 億）
    try:
        j = _rwd("https://www.twse.com.tw/rwd/zh/fund/BFI82U")
        rows = {r[0]: num(r[3]) for r in j.get("data", [])}
        foreign = (rows.get("外資及陸資(不含外資自營商)") or 0) + (rows.get("外資自營商") or 0)
        dealer = (rows.get("自營商(自行買賣)") or 0) + (rows.get("自營商(避險)") or 0)
        out["institutions"] = {"date": j.get("date"), "items": [
            {"name": "外資", "net": round(foreign / 1e8, 1)}, {"name": "投信", "net": round((rows.get("投信") or 0) / 1e8, 1)},
            {"name": "自營商", "net": round(dealer / 1e8, 1)}, {"name": "合計", "net": round((rows.get("合計") or 0) / 1e8, 1)}]}
        for it in out["institutions"]["items"]:
            hist_put("institutions", it["name"], roc_to_iso(j.get("date", "")), it["net"])
    except Exception as e:  # noqa: BLE001
        log("BFI82U", e)
    # 漲跌家數（股票欄）
    try:
        j = _rwd("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX", type="MS")
        tbl = next(t for t in j.get("tables", []) if "漲跌證券數" in (t.get("title") or ""))
        cnt = {}
        for r in tbl.get("data", []):
            m = re.match(r"^([\d,]+)(?:\((\d+)\))?", str(r[2]))
            if m:
                cnt[r[0].split("(")[0]] = {"n": int(m.group(1).replace(",", "")), "limit": int(m.group(2) or 0)}
        out["breadth"] = {"up": cnt.get("上漲", {}).get("n"), "up_limit": cnt.get("上漲", {}).get("limit"),
                          "down": cnt.get("下跌", {}).get("n"), "down_limit": cnt.get("下跌", {}).get("limit"),
                          "flat": cnt.get("持平", {}).get("n")}
    except Exception as e:  # noqa: BLE001
        log("breadth", e)
    # 類股
    try:
        rows = {r["指數"]: r for r in gjson("https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX")}
        secs = []
        for key, label in SECTORS:
            r = rows.get(key)
            if not r:
                continue
            pct = num(r.get("漲跌百分比"))
            if pct is not None and r.get("漲跌") == "-":
                pct = -abs(pct)
            secs.append({"name": label, "close": num(r.get("收盤指數")), "pct": pct})
            hist_put("sectors", label, roc_to_iso(r.get("日期", "")), num(r.get("收盤指數")))
        out["sectors"] = sorted(secs, key=lambda x: -(x["pct"] or 0))
    except Exception as e:  # noqa: BLE001
        log("sectors", e)
    # 台積電
    try:
        r = next(x for x in gjson("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL") if x.get("Code") == "2330")
        px, ch = num(r["ClosingPrice"]), num(r["Change"])
        hist_put("tw_stocks", "2330", roc_to_iso(r["Date"]), px)
        out["tsmc"] = {"price": px, "chg": ch, "pct": ch / (px - ch) * 100 if px and ch is not None else None,
                       "date": roc_to_iso(r["Date"]), "spark": hist_get("tw_stocks", "2330")}
    except Exception as e:  # noqa: BLE001
        log("tsmc", e)
    try:  # 盤中／收盤後日檔還沒出：用 MIS 即時蓋掉（日檔通常 16:00 後才更新）
        q = twse_mis_quotes(["2330"]).get("2330")
        if out.get("tsmc") is None and q:
            out["tsmc"] = {"spark": hist_get("tw_stocks", "2330")}
        if out.get("tsmc") is not None:
            _mis_override(out["tsmc"], q, out["tsmc"].get("date"))
    except Exception as e:  # noqa: BLE001
        log("tsmc mis", e)
    # 台指期（FinMind）：日盤與夜盤
    try:
        start = (TODAY_TPE - timedelta(days=10)).isoformat()
        headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"} if FINMIND_TOKEN else {}
        rows = gjson("https://api.finmindtrade.com/api/v4/data",
                     params={"dataset": "TaiwanFuturesDaily", "data_id": "TX", "start_date": start}, headers=headers).get("data", [])
        rows = [r for r in rows if r.get("volume", 0) > 0 and re.match(r"^\d{6}$", str(r.get("contract_date", "")))]
        if rows:
            def latest(session):
                cand = [r for r in rows if r["trading_session"] == session]
                if not cand:
                    return None
                d = max(r["date"] for r in cand)
                near = min(r["contract_date"] for r in cand if r["date"] == d)
                return next(r for r in cand if r["date"] == d and r["contract_date"] == near)
            day, night = latest("position"), latest("after_market")
            out["tx"] = {"contract": (night or day)["contract_date"],
                         "day": {"date": day["date"], "close": day["close"], "pct": day["spread_per"]} if day else None,
                         "night": {"date": night["date"], "close": night["close"], "pct": night["spread_per"],
                                   "vs_day": round(night["close"] - day["close"], 0) if (day and day["contract_date"] == night["contract_date"]) else None} if night else None}
    except Exception as e:  # noqa: BLE001
        log("tx futures", e)
    # 櫃買（TPEx openapi 擋一般 UA，用 curl_cffi）
    try:
        j = _cffi_json("https://www.tpex.org.tw/openapi/v1/tpex_mainborad_highlight")
        row = j[0] if isinstance(j, list) and j else j
        idx, chg = num(row.get("CloseIndex")), num(row.get("IndexChange"))
        d = roc_to_iso(row.get("Date", ""))
        out["tpex"] = {"date": d, "index": idx, "chg": chg, "pct": chg / (idx - chg) * 100 if idx and chg is not None else None,
                       "up": num(row.get("PriceRiseCompanyNumbers")), "down": num(row.get("PriceDeclineCompanyNumbers")),
                       "flat": num(row.get("PriceFlatCompanyNumbers")), "value": num(row.get("DailyTradingValue"))}
        if idx:
            hist_put("tpex", "OTC", d, idx)
        out["tpex"]["spark"] = hist_get("tpex", "OTC")
    except Exception as e:  # noqa: BLE001
        log("tpex", e)
    # 融資融券市場合計
    try:
        j = _rwd("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN", selectType="MS")
        tbls = j.get("tables") or [{"fields": j.get("fields"), "data": j.get("data"), "title": j.get("title")}]
        t0 = tbls[0]
        rows = {r[0]: r for r in (t0.get("data") or [])}
        def pick(key, i):
            r = rows.get(key)
            return num(r[i]) if r else None
        amt_today, amt_prev = pick("融資金額(仟元)", 5), pick("融資金額(仟元)", 4)
        out["margin"] = {"date": (t0.get("title") or "")[:11],
                         "margin_amt": round(amt_today / 1e5, 1) if amt_today else None,  # 仟元 → 億
                         "margin_amt_chg": round((amt_today - amt_prev) / 1e5, 1) if amt_today and amt_prev else None,
                         "margin_units": pick("融資(交易單位)", 5), "margin_units_chg": (pick("融資(交易單位)", 5) or 0) - (pick("融資(交易單位)", 4) or 0),
                         "short_units": pick("融券(交易單位)", 5), "short_units_chg": (pick("融券(交易單位)", 5) or 0) - (pick("融券(交易單位)", 4) or 0)}
        if amt_today:
            hist_put("margin", "amt", TODAY_TPE.isoformat(), round(amt_today / 1e5, 1))
    except Exception as e:  # noqa: BLE001
        log("margin", e)
    if not out:
        raise RuntimeError("tw_market: nothing")
    return out


# ---------- 台灣現場：YouBike／停車場／市區車速／桃機（全部免金鑰的原始單位開放資料） ----------
# 2026-10 起不用 TDX（免費額度每月約 4,500 次，地圖一天就用完、帳號被停權）。
# GitHub 主機連得到的來源只有：台北市資料大平臺（YouBike、停車場、VD 路段）、新北市開放資料（YouBike）、桃園機場航班檔。
# 國道（高公局 tisvcloud）、台中／高雄等 YouBike 來源擋海外 IP，所以沒有。
GEO_PATH = DATA / "geo.json"
GEO_STATIC_PATH = DATA / "geo_static.json"
GEO_ERRS: list = []
TPE_YB_URL = "https://tcgbusfs.blob.core.windows.net/dotapp/youbike/v2/youbike_immediate.json"
NTPC_YB_URL = "https://data.ntpc.gov.tw/api/datasets/010e5b15-3823-4b20-b401-b1cf000550c5/json"
TPE_PARK_DESC = "https://tcgbusfs.blob.core.windows.net/blobtcmsv/TCMSV_alldesc.json"
TPE_PARK_AV = "https://tcgbusfs.blob.core.windows.net/blobtcmsv/TCMSV_allavailable.json"
TPE_VD_URL = "https://tcgbusfs.blob.core.windows.net/blobtisv/GetVD.xml.gz"
TPE_AIR_URL = "https://www.taoyuan-airport.com/uploads/flightx/a_flight_v4.txt"
LIVE_CITIES = {
    "Taipei": {"label": "台北市", "center": [121.54, 25.05], "zoom": 11.3},
    "NewTaipei": {"label": "新北市", "center": [121.50, 25.02], "zoom": 10.2},
}
_live_cache: dict = {}

# ---------- 台灣抓取站（Google Cloud 彰化機房，ops/tw_relay.py）：每 5 分鐘把全台 YouBike、國道、省道存到 bucket 的 relay/ ----------
YB_AREAS = {"00": ("Taipei", "台北市"), "05": ("NewTaipei", "新北市"), "07": ("Taoyuan", "桃園市"), "09": ("Hsinchu", "新竹市"),
            "0B": ("HsinchuCounty", "新竹縣"), "10": ("HSP", "新竹科學園區"), "0A": ("Miaoli", "苗栗縣"), "01": ("Taichung", "台中市"),
            "08": ("Chiayi", "嘉義市"), "11": ("ChiayiCounty", "嘉義縣"), "13": ("Tainan", "台南市"), "12": ("Kaohsiung", "高雄市"),
            "14": ("Pingtung", "屏東縣"), "15": ("Taitung", "台東縣")}
_relay_cache: dict = {}


def _moea_text(url, key, **kw):
    """經濟部統計處：先直接抓；被擋（2026-10 起對國外機房 403）就讀台灣抓取站每天代抓的那份。"""
    try:
        raw = get(url, timeout=60, **kw).content
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("big5", errors="ignore")
    except Exception as e:  # noqa: BLE001
        txt = (relay_get("static/" + key) or {}).get("csv") or ""
        if not txt:
            raise RuntimeError(f"{key}: 直接抓 {safe_err(e)[:60]}；台灣抓取站也還沒有") from e
        return txt


RELAY_LOCAL = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "relay_cache"   # 同一條迴圈（約 5 小時）內共用，不進 data 分支
RELAY_USAGE = DATA / "relay_usage.json"


def _relay_download(name: str):
    """從 bucket 讀 relay/<name>.json.gz；不存在回 None。每次都算一次 Class B 讀取（免費額度每月 5 萬次）。"""
    bucket, project = os.environ.get("GCP_BUCKET"), os.environ.get("GCP_PROJECT")
    if not bucket or not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        raise RuntimeError("沒有 Google Cloud 憑證")
    import gzip
    from google.cloud import storage
    from google.api_core.exceptions import NotFound
    try:
        raw = storage.Client(project=project).bucket(bucket).blob(f"relay/{name}.json.gz").download_as_bytes(timeout=60)
    except NotFound:
        return None
    _relay_cache["_reads"] = _relay_cache.get("_reads", 0) + 1
    return json.loads(gzip.decompress(raw))


def _relay_bundle():
    """抓取站每輪寫一個 live.json.gz（即時資料＋各檔版本號＋這輪花幾秒）。
    本機留一份：還沒到抓取站下一輪的時間就不重讀；新的一份缺了哪個來源（那輪抓失敗），沿用上一份那個來源（帶舊的時間，太舊照樣會被擋）。"""
    if "_bundle" in _relay_cache:
        return _relay_cache["_bundle"]
    import gzip
    RELAY_LOCAL.mkdir(parents=True, exist_ok=True)
    lp = RELAY_LOCAL / "live.json.gz"
    local = None
    try:
        local = json.loads(gzip.decompress(lp.read_bytes())) if lp.exists() else None
    except Exception:  # noqa: BLE001
        local = None
    gap = 59 if NOW.astimezone(TPE).hour < 7 else 14   # 深夜抓取站只在整點跑
    fresh = local and (NOW - datetime.fromisoformat(local["at"])).total_seconds() / 60 < gap
    b = local
    if not fresh:
        try:
            got = _relay_download("latest/live")
        except Exception as e:  # noqa: BLE001
            got = None
            log("relay bundle", safe_err(e))
        if got:
            for k, d in ((local or {}).get("docs") or {}).items():
                got["docs"].setdefault(k, d)
            b = got
            try:
                lp.write_bytes(gzip.compress(json.dumps(b, ensure_ascii=False).encode("utf-8"), 1))
            except Exception:  # noqa: BLE001
                pass
            _relay_usage_note(b.get("last") or {})
    _relay_cache["_bundle"] = b
    return b


def _relay_usage_note(last: dict):
    """記下抓取站每一輪的秒數與 GCS 讀寫次數（同一輪只記一次），給「雲端用量」估月用量。"""
    at = last.get("at")
    if not at:
        return
    try:
        u = json.loads(RELAY_USAGE.read_text(encoding="utf-8")) if RELAY_USAGE.exists() else {}
    except Exception:  # noqa: BLE001
        u = {}
    runs = u.setdefault("runs", [])
    if any(r[0] == at for r in runs):
        return
    runs.append([at, last.get("sec"), (last.get("ops") or {}).get("a"), (last.get("ops") or {}).get("b"), last.get("sections") or {}])
    u["runs"] = runs[-400:]
    write_json(RELAY_USAGE, u)


def relay_get(name: str, max_age_min: float = 0):
    """讀抓取站的資料（latest/xxx 或 static/xxx）。max_age_min>0 時太舊就丟錯（深夜抓取站一小時一輪，自動放寬到 75 分鐘）。
    即時資料從 live.json.gz 拿；其他檔看版本號，跟本機那份一樣就不重讀。"""
    if name not in _relay_cache:
        import gzip
        d = None
        b = _relay_bundle()
        k = name.split("/", 1)[1]
        if b and name.startswith("latest/") and k in (b.get("docs") or {}):
            d = b["docs"][k]
        else:
            ver = ((b or {}).get("idx") or {}).get(name)
            lp = RELAY_LOCAL / (name.replace("/", "__") + ".json.gz")
            vp = lp.with_suffix(".ver")
            if ver and lp.exists() and vp.exists() and vp.read_text() == ver:
                try:
                    d = json.loads(gzip.decompress(lp.read_bytes()))
                except Exception:  # noqa: BLE001
                    d = None
            if d is None:
                d = _relay_download(name)
                if d is None:
                    raise RuntimeError(f"relay {name} 不存在")
                if ver:
                    try:
                        RELAY_LOCAL.mkdir(parents=True, exist_ok=True)
                        lp.write_bytes(gzip.compress(json.dumps(d, ensure_ascii=False).encode("utf-8"), 1))
                        vp.write_text(ver)
                    except Exception:  # noqa: BLE001
                        pass
        _relay_cache[name] = d
    d = _relay_cache[name]
    if max_age_min:
        if NOW.astimezone(TPE).hour < 7:
            max_age_min = max(max_age_min, 75)
        try:
            age = (NOW - datetime.fromisoformat(d["at"])).total_seconds() / 60
        except Exception:  # noqa: BLE001
            age = 1e9
        if age > max_age_min:
            raise RuntimeError(f"relay {name} 太舊（{age:.0f} 分鐘）")
    return d


def relay_rows(d) -> list:
    cols = d.get("cols") or []
    return [dict(zip(cols, r)) for r in d.get("rows") or []]


def _yb_relay() -> dict:
    """全台 YouBike（彰化機房抓的）→ {city_key: [[lon, lat, 可借, 總車位, 站名, 可還]]}。"""
    if "yb_relay" in _live_cache:
        return _live_cache["yb_relay"]
    meta = {r[0]: r for r in relay_get("static/yb_meta")["rows"]}
    out: dict = {}
    for no, area, bikes, _eb, empty, cap, status, _upd in relay_get("latest/yb", 30)["rows"]:
        m = meta.get(no)
        a = YB_AREAS.get(area)
        if not m or not a or str(status) != "1" or not m[4] or not m[5]:
            continue
        out.setdefault(a[0], []).append([round(float(m[5]), 5), round(float(m[4]), 5), int(num(bikes) or 0), int(num(cap) or 0),
                                         str(m[3] or "").replace("YouBike2.0_", "")[:14], int(num(empty) or 0)])
    if not out:
        raise RuntimeError("relay youbike empty")
    _live_cache["yb_relay"] = out
    return out


def live_cities() -> dict:
    """地圖與脈搏表要列的城市：雙北固定，其他縣市看彰化機房有沒有抓到。"""
    out = dict(LIVE_CITIES)
    try:
        yb = _yb_relay()
    except Exception as e:  # noqa: BLE001
        log("relay yb", safe_err(e))
        return out
    for code, (k, label) in YB_AREAS.items():
        st = yb.get(k)
        if k in out or not st:
            continue
        xs, ys = [r[0] for r in st], [r[1] for r in st]
        span = max(max(xs) - min(xs), max(ys) - min(ys), 0.02)
        import math
        out[k] = {"label": label, "center": [round((min(xs) + max(xs)) / 2, 4), round((min(ys) + max(ys)) / 2, 4)],
                  "zoom": round(min(12.5, max(9.3, math.log2(1.6 / span) + 8.5)), 2)}
    return out


def _gz_text(r) -> str:
    raw = r.content
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return raw.decode("utf-8-sig", errors="replace")


def _twd97_to_wgs84(x: float, y: float):
    """TWD97 TM2（中央經線 121°）→ WGS84 經緯度。"""
    import math
    a, b = 6378137.0, 6356752.314245
    lon0, k0, dx = math.radians(121), 0.9999, 250000.0
    e = math.sqrt(1 - (b / a) ** 2)
    x -= dx
    m = y / k0
    mu = m / (a * (1 - e ** 2 / 4 - 3 * e ** 4 / 64 - 5 * e ** 6 / 256))
    e1 = (1 - math.sqrt(1 - e ** 2)) / (1 + math.sqrt(1 - e ** 2))
    fp = (mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu) + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
          + (151 * e1 ** 3 / 96) * math.sin(6 * mu) + (1097 * e1 ** 4 / 512) * math.sin(8 * mu))
    e2 = (e * a / b) ** 2
    c1 = e2 * math.cos(fp) ** 2
    t1 = math.tan(fp) ** 2
    r1 = a * (1 - e ** 2) / (1 - e ** 2 * math.sin(fp) ** 2) ** 1.5
    n1 = a / math.sqrt(1 - e ** 2 * math.sin(fp) ** 2)
    d = x / (n1 * k0)
    lat = fp - (n1 * math.tan(fp) / r1) * (d ** 2 / 2 - (5 + 3 * t1 + 10 * c1 - 4 * c1 ** 2 - 9 * e2) * d ** 4 / 24
                                           + (61 + 90 * t1 + 298 * c1 + 45 * t1 ** 2 - 252 * e2 - 3 * c1 ** 2) * d ** 6 / 720)
    lon = lon0 + (d - (1 + 2 * t1 + c1) * d ** 3 / 6 + (5 - 2 * c1 + 28 * t1 - 3 * c1 ** 2 + 8 * e2 + 24 * t1 ** 2) * d ** 5 / 120) / math.cos(fp)
    return round(math.degrees(lon), 5), round(math.degrees(lat), 5)


def _yb_stations(city: str) -> list:
    """回 [[lon, lat, 可借, 總車位, 站名, 可還]]（只含營運中的站）。同一輪只抓一次。"""
    if city in _live_cache:
        return _live_cache[city]
    try:
        rows = _yb_relay().get(city)
        if rows:
            _live_cache[city] = rows
            return rows
    except Exception as e:  # noqa: BLE001
        log("yb relay", city, safe_err(e))  # 彰化機房沒資料：雙北退回市府來源
    out = []
    if city == "Taipei":
        for s in gjson(TPE_YB_URL):
            if str(s.get("act")) != "1" or not s.get("latitude"):
                continue
            out.append([round(float(s["longitude"]), 5), round(float(s["latitude"]), 5), int(s.get("available_rent_bikes") or 0),
                        int(s.get("Quantity") or 0), (s.get("sna") or "").replace("YouBike2.0_", "")[:14], int(s.get("available_return_bikes") or 0)])
    elif city == "NewTaipei":
        rows, page = [], 0
        while page < 5:  # 新北約 1,800 站：一頁 3,000 通常一次拿完
            batch = gjson(NTPC_YB_URL, params={"page": page, "size": 3000})
            rows += batch
            if len(batch) < 3000:
                break
            page += 1
        for s in rows:
            if str(s.get("act")) != "1" or not s.get("lat"):
                continue
            out.append([round(float(s["lng"]), 5), round(float(s["lat"]), 5), int(num(s.get("sbi_quantity")) or 0),
                        int(num(s.get("tot_quantity")) or 0), (s.get("sna") or "").replace("YouBike2.0_", "")[:14], int(num(s.get("bemp")) or 0)])
    _live_cache[city] = out
    return out


def _tpe_parking() -> list:
    """台北市停車場：[[lon, lat, 剩餘汽車位, 汽車位, 名稱]]。座標表一天更新一次（2.8MB），剩餘每輪抓。"""
    if "parking" in _live_cache:
        return _live_cache["parking"]
    st = {}
    if GEO_STATIC_PATH.exists():
        try:
            st = json.loads(GEO_STATIC_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            st = {}
    pos = st.get("tpe_park") if st.get("v") == 2 else None
    fresh = pos and st.get("fetchedAt", "") >= (NOW - timedelta(hours=24)).isoformat()
    if not fresh:
        try:
            desc = json.loads(_gz_text(get(TPE_PARK_DESC)))["data"]["park"]
            pos = {}
            for p in desc:
                try:
                    tot = int(p.get("totalcar") or 0)
                    if tot >= 20 and p.get("tw97x"):
                        lon, lat = _twd97_to_wgs84(float(p["tw97x"]), float(p["tw97y"]))
                        pos[p["id"]] = [lon, lat, tot, (p.get("name") or "")[:18]]
                except Exception:  # noqa: BLE001
                    continue
            write_json(GEO_STATIC_PATH, {"v": 2, "fetchedAt": NOW_ISO, "tpe_park": pos}, separators=(",", ":"))
        except Exception as e:  # noqa: BLE001
            if not pos:
                raise
            log("tpe parking desc", e)  # 座標表抓不到：沿用舊表
    out = []
    for p in json.loads(_gz_text(get(TPE_PARK_AV)))["data"]["park"]:
        meta = pos.get(p.get("id"))
        av = p.get("availablecar")
        if meta and isinstance(av, (int, float)) and av >= 0:
            out.append([meta[0], meta[1], int(min(av, meta[2])), meta[2], meta[3]])
    _live_cache["parking"] = out
    return out


def _tpe_vd() -> list:
    """台北市 VD 路段：[{name, road, spd, vol, a:[lon,lat], b:[lon,lat]}]。"""
    if "vd" in _live_cache:
        return _live_cache["vd"]
    t = _gz_text(get(TPE_VD_URL))
    out = []
    for s in re.findall(r"<vd:SectionData>(.*?)</vd:SectionData>", t, re.S):
        g = lambda tag: (re.search(rf"<vd:{tag}>(.*?)</vd:{tag}>", s) or [None, ""])[1]
        spd, vol = num(g("AvgSpd")), num(g("TotalVol"))
        ax, ay, bx, by = num(g("StartWgsX")), num(g("StartWgsY")), num(g("EndWgsX")), num(g("EndWgsY"))
        if not spd or spd <= 0 or None in (ax, ay, bx, by):
            continue
        if not all(121.40 <= x <= 121.70 for x in (ax, bx)) or not all(24.90 <= y <= 25.25 for y in (ay, by)) \
                or abs(ax - bx) + abs(ay - by) > 0.05:  # 座標錯置的路段（會拉出一條橫跨地圖的線）不畫
            continue
        name = re.sub(r"\s+", " ", g("SectionName")).strip()
        out.append({"name": name, "road": name.split(" ")[0], "spd": spd, "vol": vol or 0,
                    "a": [round(ax, 5), round(ay, 5)], "b": [round(bx, 5), round(by, 5)]})
    _live_cache["vd"] = out
    return out


def p_tw_pulse():
    """全台脈搏：雙北 YouBike、台北停車場剩餘率、台北主要道路均速與最塞路段。"""
    key = NOW.astimezone(TPE).strftime("%Y-%m-%dT%H:%M")
    bikes, errs = [], []
    park_pct = None
    try:
        pk = _tpe_parking()
        tot = sum(p[3] for p in pk)
        park_pct = round(sum(p[2] for p in pk) / tot * 100, 1) if tot else None
    except Exception as e:  # noqa: BLE001
        log("tw_pulse parking", e); errs.append("台北停車場: " + safe_err(e))
    for city, meta in live_cities().items():
        try:
            rows = _yb_stations(city)
        except Exception as e:  # noqa: BLE001
            log("tw_pulse bikes", city, e); errs.append(f"YouBike {meta['label']}: " + safe_err(e)); continue
        if not rows:
            continue
        rent = sum(r[2] for r in rows)
        label = meta["label"]
        hist_put("youbike", label, key, rent)
        bikes.append({"city": label, "stations": len(rows), "rent": rent, "empty": sum(1 for r in rows if r[2] == 0),
                      "full": sum(1 for r in rows if r[5] == 0), "park_pct": park_pct if city == "Taipei" else None,
                      "spark": hist_get("youbike", label, 48)})
    roads, jams = [], []
    try:
        secs = _tpe_vd()
        try:   # 地圖車流視角用的台北市區路段（每一段的起訖點與車速）
            write_json(DATA / "tpe_vd.json", {"at": NOW.isoformat(), "src": "臺北市政府交通局 VD", "s": [[*x["a"], *x["b"], round(x["spd"]), x["vol"], x["name"][:24]] for x in secs]},
                       separators=(",", ":"))
        except Exception as e:  # noqa: BLE001
            errs.append("台北 VD 檔: " + safe_err(e))
        agg = {}
        for s in secs:
            a = agg.setdefault(s["road"], [0.0, 0.0, 0])
            w = max(s["vol"], 1)
            a[0] += s["spd"] * w; a[1] += w; a[2] += 1
        top = sorted(((r, v) for r, v in agg.items() if v[2] >= 4), key=lambda x: -x[1][1])[:8]
        for road, (w, c, nsec) in top:
            spd = round(w / c, 1)
            hist_put("tpe_road", road, key, spd)
            roads.append({"road": road, "dir": "", "speed": spd, "count": int(c), "spark": hist_get("tpe_road", road, 48)})
        slow = sorted((s for s in secs if s["spd"] < 15 and s["vol"] >= 20), key=lambda s: s["spd"])[:6]
        jams = [{"section": s["name"][:22], "speed": round(s["spd"])} for s in slow]
    except Exception as e:  # noqa: BLE001
        log("tw_pulse vd", e); errs.append("台北 VD: " + safe_err(e))
    if not bikes and not roads:
        raise RuntimeError("tw_pulse: nothing " + "; ".join(errs)[:200])
    bikes.sort(key=lambda b: -b["stations"])
    return {"label": "全台 YouBike（彰化機房）・台北市資料大平臺", "bikes": bikes, "roads": roads, "roadKind": "city", "jams": jams, "errs": errs}


def p_geo():
    """地圖：雙北 YouBike、台北停車場、台北市區路段車速（全台概覽畫路段線）。"""
    GEO_ERRS.clear()
    prev = {}
    if GEO_PATH.exists():
        try:
            prev = json.loads(GEO_PATH.read_text(encoding="utf-8")).get("cities", {})
        except Exception:  # noqa: BLE001
            prev = {}
    cities = live_cities()
    geo = {"generatedAt": NOW_ISO, "labels": {k: v["label"] for k, v in cities.items()},
           "views": {k: [v["center"], v["zoom"]] for k, v in cities.items()}, "avail": {}, "cities": {}, "freeway": [],
           "lineLabel": "台北市區路段"}
    for city in cities:
        c = {"parking": [], "bikes": [], "speed": []}
        try:
            c["bikes"] = [r[:5] for r in _yb_stations(city)]
        except Exception as e:  # noqa: BLE001
            GEO_ERRS.append(f"bikes {city}: " + safe_err(e)); c["bikes"] = (prev.get(city) or {}).get("bikes", [])
        if city == "Taipei":
            try:
                c["parking"] = _tpe_parking()
            except Exception as e:  # noqa: BLE001
                GEO_ERRS.append("parking Taipei: " + safe_err(e)); c["parking"] = (prev.get(city) or {}).get("parking", [])
            try:
                secs = _tpe_vd()
                c["speed"] = [[round((s["a"][0] + s["b"][0]) / 2, 5), round((s["a"][1] + s["b"][1]) / 2, 5), round(s["spd"]), s["name"][:16]] for s in secs]
                geo["freeway"] = [[[s["a"], s["b"]], round(s["spd"]), s["name"][:16]] for s in secs]
            except Exception as e:  # noqa: BLE001
                GEO_ERRS.append("vd Taipei: " + safe_err(e)); c["speed"] = (prev.get(city) or {}).get("speed", [])
        geo["cities"][city] = c
        geo["avail"][city] = {"parking": bool(c["parking"]), "bikes": bool(c["bikes"]), "vd": bool(c["speed"])}
    write_json(GEO_PATH, geo, separators=(",", ":"))
    summary = {city: {k: len(v) for k, v in c.items() if v} for city, c in geo["cities"].items()}
    if not any(summary.values()):
        raise RuntimeError(f"geo: nothing errs={GEO_ERRS[:4]}")
    return {"label": "台北市資料大平臺・新北市開放資料", "cities_with_data": sum(1 for v in summary.values() if v), "freeway": len(geo["freeway"]),
            "totals": {k: sum(v.get(k, 0) for v in summary.values()) for k in ("parking", "bikes", "speed")}, "errs": GEO_ERRS[:12]}


# ---------- 智庫觀點：McKinsey Insights（RSS 有標題、摘要、分類；全文在官網，擋機房主機所以只存摘要＋連結） ----------
THINK_RSS = "https://www.mckinsey.com/insights/rss"
THINK_POD = "https://www.omnycontent.com/d/playlist/708664bd-6843-4623-8066-aede00ce0c8a/3f6f52af-fba1-496d-b11b-af040139456a/bfe0b44a-082f-495a-952a-af0401394590/podcast.rss"
THINK_GROUPS = [
    ("tech", "科技與 AI", re.compile(r"\bAI\b|Artificial|Generative|Technolog|Digital|Cloud|Cyber|Semiconductor|High Tech|Software|Data|Analytics|Disruptive|Automation|Robot|Quantum|Telecom", re.I)),
    ("consumer", "消費與行銷", re.compile(r"Consumer|Retail|Marketing|Sales|Luxury|Fashion|Brand|Customer|Travel|Media|Entertainment|Apparel|Beauty|Food|Hospitality", re.I)),
]


def _rss_items(text):
    from email.utils import parsedate_to_datetime
    root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    out = []
    for it in root.iter("item"):
        g = lambda t: html_mod.unescape((it.findtext(t) or "").strip())
        at = ""
        try:
            at = parsedate_to_datetime(g("pubDate")).astimezone(TPE).isoformat()
        except Exception:  # noqa: BLE001
            try:  # McKinsey 只給日期（Fri, 02 Oct 2026）
                at = datetime.strptime(g("pubDate")[:16].strip(), "%a, %d %b %Y").replace(hour=12, tzinfo=TPE).isoformat()
            except Exception:  # noqa: BLE001
                at = ""
        cats = [html_mod.unescape(html_mod.unescape((c.text or "").strip())) for c in it.findall("category") if (c.text or "").strip()]
        out.append({"title": g("title"), "desc": re.sub(r"<[^>]+>", "", g("description"))[:400], "url": g("link"), "at": at, "cats": cats[:8]})
    return out


def p_think():
    """McKinsey 最新文章，依分類拆成科技與 AI／消費與行銷／總經與產業；保留 120 天。"""
    prev = []
    try:
        old = json.loads((PANELS / "think.json").read_text(encoding="utf-8"))
        prev = [x for g_ in old.get("groups", []) for x in g_.get("items", [])]
    except Exception:  # noqa: BLE001
        pass
    fresh = _rss_items(get(THINK_RSS).text)
    if not fresh:
        raise RuntimeError("mckinsey rss empty")
    by_url = {x["url"]: x for x in prev if x.get("url")}
    for x in fresh:
        by_url[x["url"]] = {**by_url.get(x["url"], {}), **x}
    cutoff = (NOW.astimezone(TPE) - timedelta(days=120)).isoformat()
    items = sorted((x for x in by_url.values() if x.get("at", "") >= cutoff), key=lambda x: x.get("at", ""), reverse=True)
    groups = {k: {"key": k, "name": nm, "items": []} for k, nm, _ in THINK_GROUPS}
    groups["macro"] = {"key": "macro", "name": "總經與產業", "items": []}
    for x in items:
        blob = " ".join(x.get("cats") or []) + " " + x.get("title", "")
        score = {k: len(rx.findall(blob)) for k, _, rx in THINK_GROUPS}
        best = max(score, key=lambda k: score[k])
        k = best if score[best] > 0 else "macro"
        x["src"] = "McKinsey"
        if len(groups[k]["items"]) < 60:
            groups[k]["items"].append(x)
    pod = []
    try:
        pod = [{"title": x["title"], "url": x["url"], "at": x["at"]} for x in _rss_items(get(THINK_POD).text)[:6]]
    except Exception as e:  # noqa: BLE001
        log("think podcast", safe_err(e))
    week = (NOW.astimezone(TPE) - timedelta(days=7)).isoformat()
    return {"label": "McKinsey Insights", "groups": list(groups.values()), "podcast": pod,
            "week": sum(1 for x in items if x.get("at", "") >= week), "total": len(items)}


# ---------- 聲量雷達：關鍵字的搜尋熱度（Google 趨勢，台灣機房抓）、討論量（Google 收錄的 Dcard／PTT／Mobile01／痞客邦）、新聞量 ----------
VOICE_KW_PATH = ROOT / "ops" / "voice_keywords.json"
VOICE_SITES = [("Dcard", "dcard.tw"), ("PTT", "ptt.cc"), ("Mobile01", "mobile01.com"), ("痞客邦", "pixnet.net")]
GNEWS = "https://news.google.com/rss/search"


def _gnews_full(q):
    from email.utils import parsedate_to_datetime
    r = get(GNEWS, params={"q": q, "hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"})
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        try:
            at = parsedate_to_datetime(it.findtext("pubDate") or "").astimezone(timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        t = html_mod.unescape((it.findtext("title") or "").strip())
        src = (it.find("source").text if it.find("source") is not None else "") or ""
        t = re.sub(r"\s+-\s+" + re.escape(src) + r"\s*$", "", t) if src else t
        out.append({"title": t[:120], "url": (it.findtext("link") or "").strip(), "at": at.isoformat().replace("+00:00", "Z"), "source": src[:30]})
    return out


def p_voice():
    """每個關鍵字三種訊號：搜尋熱度、討論量（依平台）、新聞量；附 30 天每日新聞量與自動判讀。"""
    cfg = json.loads(VOICE_KW_PATH.read_text(encoding="utf-8"))
    kws, groups = cfg["keywords"], cfg.get("groups") or {}
    # 設定裡已經拿掉的關鍵字，歷史序列也一起刪（公開 repo：舊設定曾有不該公開的詞，不能留在 history.json）
    live = {kw["k"] for kw in kws}
    for g in ("voice_news",):
        for k in [k for k in (HISTORY.get(g) or {}) if k not in live]:
            del HISTORY[g][k]
    try:
        gt = relay_get("latest/gtrends", 60 * 24)
    except Exception as e:  # noqa: BLE001
        gt = {"kw": {}, "errs": {"_": safe_err(e)}}
    now = NOW.astimezone(timezone.utc)
    d30 = now - timedelta(days=30)
    d7 = now - timedelta(days=7)
    days = [(now - timedelta(days=29 - i)).astimezone(TPE).strftime("%Y-%m-%d") for i in range(30)]
    out, errs = [], []
    for kw in kws:
        q = kw["q"]
        row = {"k": kw["k"], "q": q, "group": kw.get("group", ""), **({"ref": True} if kw.get("ref") else {})}
        try:
            news = [x for x in _gnews_full(" ".join(f'"{w}"' for w in q.split()) + " when:30d") if datetime.fromisoformat(x["at"].replace("Z", "+00:00")) >= d30]
            row["news30"] = len(news)
            row["news7"] = sum(1 for x in news if datetime.fromisoformat(x["at"].replace("Z", "+00:00")) >= d7)
            cnt = {d: 0 for d in days}
            for x in news:
                dd = datetime.fromisoformat(x["at"].replace("Z", "+00:00")).astimezone(TPE).strftime("%Y-%m-%d")
                if dd in cnt:
                    cnt[dd] += 1
            row["news_daily"] = [cnt[d] for d in days]
            row["news_top"] = news[:3]
        except Exception as e:  # noqa: BLE001
            errs.append(f"{kw['k']} 新聞: {safe_err(e)}")
        try:  # 媒體年增：近 7 天 vs 去年同 7 天（Google 新聞 after:/before:，一次最多回 100 則）
            qq = " ".join(f'"{w}"' for w in q.split())
            t1 = NOW.astimezone(TPE).date() + timedelta(days=1)
            t0 = t1 - timedelta(days=7)
            def _win(a, b):
                lo, hi = datetime(a.year, a.month, a.day, tzinfo=TPE), datetime(b.year, b.month, b.day, tzinfo=TPE)
                return [x for x in _gnews_full(f"{qq} after:{a.isoformat()} before:{b.isoformat()}")
                        if lo <= datetime.fromisoformat(x["at"].replace("Z", "+00:00")) < hi]
            cur = _win(t0, t1)
            time.sleep(0.4)
            ly = _win(t0 - timedelta(days=364), t1 - timedelta(days=364))
            row["media7"], row["media7_ly"] = len(cur), len(ly)
            row["media_capped"] = len(cur) >= 90
            if not row["media_capped"]:
                row["_mratio"] = max(len(cur), 1) / max(len(ly), 3)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{kw['k']} 媒體年增: {safe_err(e)}")
        disc, ditems = {}, []
        for nm, site in VOICE_SITES:
            try:
                got = [x for x in _gnews_full(" ".join(f'"{w}"' for w in q.split()) + f" site:{site}")]
                recent = [x for x in got if datetime.fromisoformat(x["at"].replace("Z", "+00:00")) >= now - timedelta(days=90)]
                disc[nm] = len(recent)
                ditems += [{**x, "src": nm} for x in recent[:3]]
            except Exception as e:  # noqa: BLE001
                errs.append(f"{kw['k']} {nm}: {safe_err(e)}")
            time.sleep(0.4)
        row["disc90"] = disc
        row["disc_total"] = sum(disc.values())
        row["disc_top"] = sorted(ditems, key=lambda x: x["at"], reverse=True)[:4]
        tr = (gt.get("kw") or {}).get(kw["k"]) or []
        vals = [v for _, v in tr]
        row["trend"] = vals[-260:]  # 5 年每週
        if len(vals) >= 60:
            zeros = sum(1 for v in vals[-104:] if not v)
            mean = lambda a: sum(a) / len(a) if a else 0  # noqa: E731
            last4, prev12, ly4 = vals[-4:], vals[-16:-4], vals[-56:-52]
            row["trend_level"] = round(mean(last4))
            if zeros > 20 or not mean(prev12):  # 近兩年有 20 週以上是 0：量太低
                row["trend_sparse"] = True
            else:
                row["trend_chg"] = round((mean(last4) - mean(prev12)) / mean(prev12) * 100)  # 近一月 vs 前三個月
                if mean(ly4):
                    row["trend_yoy"] = round((mean(last4) - mean(ly4)) / mean(ly4) * 100)  # 年增（同期比，扣掉季節性）
            pk = max(range(len(vals)), key=lambda i: vals[i])
            row["trend_peak"] = tr[pk][0][:7]
        # 自動判讀（找機會用）：新聞與討論的來源最多回 100 則，大字會頂到上限，所以主訊號看搜尋變化
        hist_put("voice_news", kw["k"], NOW.astimezone(TPE).strftime("%Y-%m-%d"), row.get("news7", 0))
        out.append(row)
    # Google 新聞的舊文章會慢慢掉出索引，去年同期一定比較少；用全部關鍵字的中位數當基準校正
    rs = sorted(r["_mratio"] for r in out if "_mratio" in r)
    base = rs[len(rs) // 2] if rs else 1
    sup_pat = {kw["k"]: kw.get("supply") for kw in kws}
    try:
        tcodes = json.loads(TAXREG_CODES.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        tcodes = None
    for row in out:
        sp = taxreg_supply(sup_pat.get(row["k"]), tcodes) if tcodes else None
        if sp:
            row["supply"] = sp
        mr = row.pop("_mratio", None)
        if mr is not None:
            row["media_yoy"] = round((mr / base - 1) * 100)
        kw = {"k": row["k"], "ref": row.get("ref")}
        c, y = row.get("trend_chg"), row.get("trend_yoy")
        my, capped = row.get("media_yoy"), row.get("media_capped")
        g = y if y is not None else c  # 主看搜尋年增（扣季節性），沒有就看近一月
        if kw.get("ref"):
            tag = "對照組：" + ("在降溫" if g is not None and g <= -15 else "回溫中" if g is not None and g >= 15 else "持平")
        elif kw["k"] not in (gt.get("kw") or {}):
            tag = "搜尋趨勢抓取中"
        elif g is None:
            tag = "搜尋量太低，數字不穩"
        elif g >= 20 and (c or 0) >= -10 and not capped and my is not None and my <= g / 2 and (sy := (row.get("supply") or {}).get("yoy")) is not None and sy <= g / 2:
            tag = "機會窗口：需求在長，媒體和新店都還沒跟上"
        elif g >= 20 and (c or 0) >= -10 and (sy := (row.get("supply") or {}).get("yoy")) is not None and sy >= 15:
            tag = "需求在長，新店也在湧入：競爭變多"
        elif g >= 20 and (c or 0) >= -10 and not capped and my is not None and my <= g / 2:
            tag = "搜尋長得比媒體快（供給面沒有對應資料）" if not row.get("supply") else "搜尋長得比媒體快"
        elif g >= 15 and capped:
            tag = "正在發燒：媒體已經全面跟上"
        elif g >= 15 and (c or 0) >= -10:
            tag = "還在升溫：媒體也在跟"
        elif g >= 15:
            tag = "一年來在升、最近一個月放緩"
        elif g <= -15 and ((my or 0) >= 15 or capped):
            tag = "搜尋在降、媒體還在炒：小心追高"
        elif g <= -15:
            tag = "在降溫"
        elif (c or 0) >= 20:
            tag = "最近一個月突然升溫：觀察是不是新趨勢"
        else:
            tag = "平穩"
        row["tag"] = tag
    for k, e in (gt.get("errs") or {}).items():
        if k == "_cookies" or (k.startswith("_") and gt.get("kw")):
            continue
        errs.append(f"搜尋趨勢 {k}: {e}"[:160])
    return {"label": "Google 趨勢・Google 新聞收錄", "kw": out, "media_base": round(base, 2), "groups": groups, "gt_at": gt.get("at"), "errs": errs[:12]}


# ---------- 流行排行：Spotify、Netflix、Apple Podcast、KKBOX、LINE TODAY（台灣） ----------
def p_pop():
    out, errs = {}, []
    try:  # Spotify 台灣每日（kworb 整理官方排行）
        r = get("https://kworb.net/spotify/country/tw_daily.html")
        txt = r.content.decode("utf-8", "replace")
        rows = []
        for tr in re.findall(r"<tr>(.*?)</tr>", txt, re.S)[1:21]:
            cells = [html_mod.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) >= 7 and cells[0].isdigit():
                at = cells[2].split(" - ", 1)
                rows.append({"rank": int(cells[0]), "move": cells[1], "artist": at[0], "title": at[1] if len(at) > 1 else "", "days": num(cells[3]), "streams": num(cells[6])})
        out["spotify"] = rows
    except Exception as e:  # noqa: BLE001
        errs.append("Spotify: " + safe_err(e))
    try:  # Netflix 官方每週前十（全球檔，只取台灣最新一週）
        r = get("https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv", timeout=90)
        lines = [l.split("\t") for l in r.content.decode("utf-8", "replace").splitlines() if "\tTW\t" in l]
        wk = max(l[2] for l in lines)
        nf = {"week": wk, "films": [], "tv": []}
        for l in lines:
            if l[2] != wk:
                continue
            item = {"rank": int(l[4]), "title": l[6] if l[6] not in ("N/A", "") else l[5], "show": l[5], "weeks": int(num(l[7]) or 1)}
            (nf["films"] if l[3] == "Films" else nf["tv"]).append(item)
        nf["films"].sort(key=lambda x: x["rank"]); nf["tv"].sort(key=lambda x: x["rank"])
        out["netflix"] = nf
    except Exception as e:  # noqa: BLE001
        errs.append("Netflix: " + safe_err(e))
    try:  # Apple Podcast 台灣熱門（蘋果這台主機常常很慢：直接打轉址後的網址、45 秒、重試一次；還是失敗就沿用上一份榜單）
        j, last = None, None
        for _ in range(2):
            try:
                j = gjson("https://rss.marketingtools.apple.com/api/v2/tw/podcasts/top/25/podcasts.json", timeout=45); break
            except Exception as e:  # noqa: BLE001
                last = e; time.sleep(3)
        if j is None:
            raise last
        out["podcast"] = [{"rank": i + 1, "title": x.get("name", ""), "artist": x.get("artistName", ""), "url": x.get("url", ""),
                           "genre": ((x.get("genres") or [{}])[0] or {}).get("name", "")} for i, x in enumerate(j["feed"]["results"][:20])]
        out["podcast_at"] = NOW_ISO
    except Exception as e:  # noqa: BLE001
        old = load_prev("pop") or {}
        if old.get("podcast"):
            out["podcast"], out["podcast_at"] = old["podcast"], old.get("podcast_at") or old.get("updatedAt")
            out["podcast_stale"] = True
        else:
            errs.append("Podcast: " + safe_err(e))
    try:  # KKBOX 每日單曲（華語）
        j = gjson("https://kma.kkbox.com/charts/api/v1/daily", params={"category": "297", "lang": "tc", "limit": "20", "terr": "tw", "type": "song"})
        songs = (((j.get("data") or {}).get("charts") or {}).get("song") or [])
        out["kkbox"] = [{"rank": x["rankings"]["this_period"], "last": x["rankings"].get("last_period"), "title": x.get("song_name", ""),
                         "artist": x.get("artist_name", ""), "url": x.get("song_url", "")} for x in songs[:20]]
    except Exception as e:  # noqa: BLE001
        errs.append("KKBOX: " + safe_err(e))
    try:  # LINE TODAY 即時熱門
        r = get("https://today.line.me/tw/v2/tab/top")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        fb = json.loads(m.group(1))["props"]["pageProps"]["fallback"]
        best = []
        for k, v in fb.items():
            arts = v if isinstance(v, list) else (v.get("items") or v.get("articles") or []) if isinstance(v, dict) else []
            arts = [a for a in arts if isinstance(a, dict) and a.get("title")]
            if len(arts) > len(best):
                best = arts
        out["line"] = [{"rank": i + 1, "title": a["title"], "source": a.get("publisher", ""), "cat": a.get("categoryName", ""),
                        "url": ("https://today.line.me/tw/v2/article/" + a["url"]["hash"]) if isinstance(a.get("url"), dict) and a["url"].get("hash") else ""}
                       for i, a in enumerate(best[:15])]
    except Exception as e:  # noqa: BLE001
        errs.append("LINE TODAY: " + safe_err(e))
    if not out:
        raise RuntimeError("pop: nothing " + "; ".join(errs)[:160])
    return {"label": "Spotify・Netflix・Apple Podcast・KKBOX・LINE TODAY", **out, "errs": errs}


# ---------- App Store 台灣排行（Apple 官方榜單，免金鑰）：大家願意下載、願意花錢的 App；每天記一次排名算爬升 ----------
APPSTORE_HIST = DATA / "appstore_hist.json"
APPSTORE_CHARTS = [("free", "topfreeapplications", 100), ("gross", "topgrossingapplications", 100), ("paid", "toppaidapplications", 50)]


def _as_feed(slug, n):
    j = None
    for i in range(2):  # 蘋果這台主機偶爾很慢，重試一次
        try:
            j = gjson(f"https://itunes.apple.com/tw/rss/{slug}/limit={n}/json", timeout=45); break
        except Exception:  # noqa: BLE001
            if i:
                raise
            time.sleep(3)
    out = []
    for i, e in enumerate((j.get("feed") or {}).get("entry") or []):
        aid = ((e.get("id") or {}).get("attributes") or {}).get("im:id")
        if not aid:
            continue
        out.append({"rank": i + 1, "id": aid, "name": ((e.get("im:name") or {}).get("label") or "")[:48],
                    "dev": ((e.get("im:artist") or {}).get("label") or "")[:30],
                    "genre": (((e.get("category") or {}).get("attributes") or {}).get("label") or ""),
                    "url": (e.get("id") or {}).get("label") or ""})
    if len(out) < 10:
        raise RuntimeError(f"{slug}: only {len(out)}")
    return out


def p_appstore():
    from collections import Counter
    hist = json.loads(APPSTORE_HIST.read_text(encoding="utf-8")) if APPSTORE_HIST.exists() else {}
    today = TODAY_TPE.isoformat()
    charts, errs = {}, []
    for key, slug, n in APPSTORE_CHARTS:
        try:
            charts[key] = _as_feed(slug, n)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{key}: {safe_err(e)}")
    if not charts:
        raise RuntimeError("appstore: nothing " + "; ".join(errs)[:160])
    snap = hist.get(today, {})
    for k, rows in charts.items():
        snap[k] = {r["id"]: r["rank"] for r in rows}
        snap[k + "_g"] = dict(Counter(r["genre"] for r in rows))   # 當天各類別幾個（之後跟 7 天前比）
    hist[today] = snap
    hist = {d: hist[d] for d in sorted(hist)[-40:]}
    write_json(APPSTORE_HIST, hist, separators=(",", ":"))
    days = sorted(d for d in hist if d < today)
    yday = days[-1] if days else None
    wk_cut = (TODAY_TPE - timedelta(days=7)).isoformat()
    base = ([d for d in days if d <= wk_cut] or days or [None])[-1]   # 7 天前的榜；歷史還不夠 7 天就用最早那天
    base_days = (TODAY_TPE - datetime.fromisoformat(base).date()).days if base else 0
    for k, rows in charts.items():
        y, b = (hist.get(yday) or {}).get(k) or {}, (hist.get(base) or {}).get(k) or {}
        for r in rows:
            r["d1"] = (y[r["id"]] - r["rank"]) if r["id"] in y else ("new" if y else None)
            r["d7"] = (b[r["id"]] - r["rank"]) if r["id"] in b else ("new" if b else None)
    # 爬升最快：免費榜與營收榜前 100，名次進步最多；新進前 50 名另外列
    climb, newc = [], []
    for k in ("free", "gross"):
        for r in charts.get(k) or []:
            if isinstance(r["d7"], int) and r["d7"] >= 5:
                climb.append({**r, "chart": k})
            elif r["d7"] == "new" and r["rank"] <= 50:
                newc.append({**r, "chart": k})
    climb.sort(key=lambda r: (-r["d7"], r["rank"]))
    newc.sort(key=lambda r: r["rank"])
    # 類別占比（前 100 名裡各類幾個），跟 7 天前比
    genres = {}
    for k in ("free", "gross"):
        now_c = Counter(r["genre"] for r in charts.get(k) or [])
        prev_c = (hist.get(base) or {}).get(k + "_g")
        genres[k] = [{"g": g, "n": c, "prev": (prev_c.get(g, 0) if prev_c is not None else None)} for g, c in now_c.most_common(8)]
    trim = lambda rows, m: [{x: r[x] for x in ("rank", "id", "name", "dev", "genre", "url", "d1", "d7")} for r in rows[:m]]
    return {"free": trim(charts.get("free", []), 25), "gross": trim(charts.get("gross", []), 25), "paid": trim(charts.get("paid", []), 15),
            "climbers": climb[:12], "newcomers": newc[:10], "genres": genres, "base_days": base_days, "hist_days": len(hist), "errs": errs}


# ---------- 消費風向：說 vs 做。排行上正在爬的東西（做），對照有沒有人在討論（說），分成四格 ----------
WIND_HIST = DATA / "wind_hist.json"      # 每天每個話題的 [說, 做]，留 30 天，算「連續幾天」
WIND_SOCIAL = DATA / "social_tw.json"    # Threads／Dcard／IG 每日彙總（內建瀏覽器排程推上來，只有話題與次數）
SOCIAL_DRIVE_ID = "12V6fU471QIjZvacXmZQNwvL8b1R-KuhE"   # 社群彙總的中轉檔：排程寫在它的「說明」欄；只分享給 Actions 的服務帳號 intel-writer
WIND_CATS = ["影視", "音樂", "App", "遊戲", "品牌商品", "飲食", "生活習慣", "活動", "人物"]
WIND_CHART_CATS = {"影視", "音樂", "App", "遊戲"}   # 有排行可以對照的類別；其他類別（實體商品、飲食…）沒有銷售榜，不在榜上不代表沒人買


def _wind_do():
    """做：各排行正在爬升或新進榜的項目。w 是行為強度 0–1。"""
    c = []
    ap = load_prev("appstore") or {}
    for x in (ap.get("newcomers") or [])[:8]:
        c.append({"name": x["name"], "src": "App 營收" if x.get("chart") == "gross" else "App 下載", "how": f"新進榜第 {x['rank']} 名", "w": 0.9})
    for x in (ap.get("climbers") or [])[:12]:
        d = x.get("d7") if isinstance(x.get("d7"), int) else x.get("d1") if isinstance(x.get("d1"), int) else 0
        if d >= 10:
            c.append({"name": x["name"], "src": "App 營收" if x.get("chart") == "gross" else "App 下載", "how": f"爬升 {d} 名到第 {x['rank']}", "w": round(min(1, 0.45 + d / 100), 2)})
    pop = load_prev("pop") or {}
    for x in pop.get("spotify") or []:
        mv = str(x.get("move") or "")
        up = int(mv[1:]) if mv.startswith("+") and mv[1:].isdigit() else 0
        if (x.get("days") or 99) <= 10 or up >= 5:
            c.append({"name": f"{x.get('artist', '')} - {x.get('title', '')}", "src": "Spotify", "how": f"上榜 {int(x.get('days') or 0)} 天、第 {x['rank']} 名" if (x.get("days") or 99) <= 10 else f"升 {up} 名到第 {x['rank']}",
                      "w": round(0.5 + (21 - x["rank"]) / 42, 2)})
    for x in pop.get("kkbox") or []:
        last = x.get("last")
        if not last or last - x["rank"] >= 3:
            c.append({"name": f"{x.get('artist', '')} - {x.get('title', '')}", "src": "KKBOX", "how": f"新進第 {x['rank']} 名" if not last else f"升 {last - x['rank']} 名到第 {x['rank']}",
                      "w": round(0.5 + (21 - x["rank"]) / 42, 2)})
    nf = pop.get("netflix") or {}
    for kind, nm in (("tv", "Netflix 影集"), ("films", "Netflix 電影")):
        for x in nf.get(kind) or []:
            if (x.get("weeks") or 9) <= 2:
                c.append({"name": x.get("show") or x.get("title"), "src": nm, "how": f"上榜第 {x.get('weeks')} 週、第 {x['rank']} 名", "w": round(0.5 + (11 - x["rank"]) / 20, 2)})
    box = ((load_prev("attention") or {}).get("box") or {})
    for i, x in enumerate((box.get("items") or [])[:6]):
        c.append({"name": x["name"], "src": "電影票房", "how": f"本週票房第 {i + 1}（{round((x.get('week') or 0) / 1e4)} 萬）", "w": round(0.95 - i * 0.08, 2)})
    for k, nm in (("free", "App 下載"), ("gross", "App 營收")):   # 已經在最上面的也算（第一名不會再爬）
        for x in (ap.get(k) or [])[:3]:
            c.append({"name": x["name"], "src": nm, "how": f"第 {x['rank']} 名", "w": round(0.8 - 0.05 * x["rank"], 2)})
    for k, nm in (("spotify", "Spotify"), ("kkbox", "KKBOX")):
        for x in (pop.get(k) or [])[:3]:
            c.append({"name": f"{x.get('artist', '')} - {x.get('title', '')}", "src": nm, "how": f"第 {x['rank']} 名", "w": round(0.8 - 0.05 * x["rank"], 2)})
    for x in ((load_prev("trends") or {}).get("items") or [])[:10]:
        c.append({"name": x["title"], "src": "Google 熱搜", "how": f"搜尋 {x.get('traffic') or ''}".strip(), "w": 0.6})
    cut = (NOW - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    for cat in ("music", "ent"):
        for i, x in enumerate((((load_prev("youtube") or {}).get("tw") or {}).get(cat) or [])[:10]):
            if (x.get("at") or "") >= cut:
                c.append({"name": x["title"][:60], "src": "YouTube 熱門", "how": f"7 天內上架、發燒第 {i + 1}", "w": round(0.8 - i * 0.04, 2)})
    best = {}
    for x in c:   # 同一個來源的同一項只留最強的那筆
        k = (x["src"], x["name"])
        if k not in best or x["w"] > best[k]["w"]:
            best[k] = x
    return list(best.values())


def _wind_onchart(name, q):
    """只出現在討論面的話題：查它是不是其實在某個榜上（只是沒在爬）。"""
    keys = [k.lower() for k in {name, q} if len(k) >= 2]
    ap, pop = load_prev("appstore") or {}, load_prev("pop") or {}
    rows = [("App 下載", x["rank"], x["name"]) for x in ap.get("free") or []] + [("App 營收", x["rank"], x["name"]) for x in ap.get("gross") or []]
    rows += [(nm, x["rank"], f"{x.get('artist', '')} {x.get('title', '')}") for k, nm in (("spotify", "Spotify"), ("kkbox", "KKBOX")) for x in pop.get(k) or []]
    rows += [("Netflix", x["rank"], f"{x.get('show', '')} {x.get('title', '')}") for k in ("tv", "films") for x in (pop.get("netflix") or {}).get(k) or []]
    rows += [("電影票房", i + 1, x["name"]) for i, x in enumerate(((load_prev("attention") or {}).get("box") or {}).get("items") or [])]
    for src, rk, txt in rows:
        t = txt.lower()
        if any(k in t for k in keys):
            return {"src": src, "name": txt.strip(), "how": f"在榜上第 {rk} 名（沒有在爬）"}
    return None


def _wind_talk():
    """說：公開討論的標題（PTT、Mobile01、LINE TODAY、Google 焦點新聞、時尚媒體）。"""
    t = []
    t += [("PTT", x["title"]) for x in ((load_prev("ptt") or {}).get("items") or [])[:30]]
    t += [("Mobile01", x["title"]) for x in ((load_prev("forums") or {}).get("m01") or [])[:25]]
    t += [("LINE TODAY", x["title"]) for x in ((load_prev("pop") or {}).get("line") or [])[:15]]
    t += [("新聞焦點", x["t"]) for x in ((load_prev("gtop") or {}).get("items") or [])[:30]]
    t += [("時尚媒體", x["title"]) for x in ((load_prev("media") or {}).get("items") or [])[:16]]
    return t


def _social_pull():
    """綁電腦的 Claude 排程沒有 GitHub 推送權限，所以把當天彙總寫進 Drive 檔的說明欄；
    這裡用 Actions 的 GCP 服務帳號讀回來，經 ops/social_check.py 同一套規則過濾，日期比現有的新才存。回傳錯誤字串或 None。"""
    try:
        import google.auth
        from google.auth.transport.requests import Request
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
        creds.refresh(Request())
        r = requests.get(f"https://www.googleapis.com/drive/v3/files/{SOCIAL_DRIVE_ID}", params={"fields": "description,modifiedTime"},
                         headers={"Authorization": f"Bearer {creds.token}"}, timeout=20)
        r.raise_for_status()
        d = json.loads(r.json().get("description") or "{}")
        sys.path.insert(0, str(ROOT / "ops"))
        from social_check import clean as _social_clean
        d = _social_clean(d)[0]
    except Exception as e:  # noqa: BLE001
        return f"社群中轉: {safe_err(e)}"
    if not d:
        return "社群中轉: 格式不符"
    try:
        old = json.loads(WIND_SOCIAL.read_text(encoding="utf-8")).get("date", "") if WIND_SOCIAL.exists() else ""
    except Exception:  # noqa: BLE001
        old = ""
    if d["date"] >= old:
        write_json(WIND_SOCIAL, d)
    return None


def _wind_norm(s):
    return re.sub(r"[\s\W_]+", "", str(s).lower())


def _wind_soc_match(name, topics, used):
    """社群數字對到話題：先比完全相同，再比去掉大小寫、標點、空白後一個包含另一個（較短的至少 2 個中文字或 3 個英數字）。每筆只用一次。"""
    n = _wind_norm(name)
    if not n:
        return {}
    best, best_len = None, 0
    for k in topics:
        if k in used:
            continue
        m = _wind_norm(k)
        if not m:
            continue
        if m == n:
            best = k; break
        short = m if len(m) <= len(n) else n
        if (m in n or n in m) and len(short) >= (3 if short.isascii() else 2) and len(short) > best_len:
            best, best_len = k, len(short)
    if best is None:
        return {}
    used.add(best)
    return topics[best] or {}


def p_wind():
    import math
    if not GEMINI_KEY:
        raise RuntimeError("未設定 GEMINI_API_KEY")
    t0 = time.time()
    do, talk = _wind_do(), _wind_talk()
    if len(do) < 8:
        raise RuntimeError(f"wind: 排行素材不足（{len(do)}）")
    pull_err = _social_pull() if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") else None
    hist = json.loads(WIND_HIST.read_text(encoding="utf-8")) if WIND_HIST.exists() else {}
    known = sorted({k for d in sorted(hist)[-7:] for k in hist[d]})[:80]
    try:
        social = json.loads(WIND_SOCIAL.read_text(encoding="utf-8")) if WIND_SOCIAL.exists() else {}
    except Exception:  # noqa: BLE001
        social = {}
    if social.get("date") and social["date"] < (NOW.astimezone(TPE).date() - timedelta(days=2)).isoformat():
        social = {}   # 兩天以上沒更新就不用
    if social:   # 跟推送前同一套檢查：不合格式的欄位直接丟掉
        try:
            sys.path.insert(0, str(ROOT / "ops"))
            from social_check import clean as _social_clean
            social = _social_clean(social)[0] or {}
        except Exception as e:  # noqa: BLE001
            log("wind social check", e); social = {}
    soc_names = list((social.get("topics") or {}).keys())
    known = (soc_names + [k for k in known if k not in soc_names])[:80]   # 社群排程查過的名稱放最前面，Gemini 沿用才接得上
    for h in (social.get("hot") or [])[:40]:   # Dcard 各板熱門、IG 探索頁推薦：排程已經歸納成話題（不含原文），當討論面的素材
        if h.get("name"):
            talk.append((str(h.get("src") or "社群")[:12], f"{str(h['name'])[:30]}（{int(h.get('n') or 1)} 則）"))
    do_txt = "\n".join(f"D{i}. [{x['src']}] {x['name']}（{x['how']}）" for i, x in enumerate(do))
    talk_txt = "\n".join(f"T{i}. [{s}] {ttl[:70]}" for i, (s, ttl) in enumerate(talk))
    prompt = f"""你在幫台灣的消費趨勢觀察站整理「這幾天台灣人在消費、在追什麼」。
A 是行為面：各排行榜上正在爬升或剛進榜的項目（下載、收聽、觀看、票房、搜尋）。B 是討論面：論壇、新聞、時尚媒體的熱門標題。

任務：找出跟消費、娛樂、生活風格有關的「話題」，一個話題是一件具體的事：一部作品、一個 App、一首歌或一位歌手的新作、一個品牌或商品、一種吃法或生活習慣、一個活動。
- 同一件事出現在不同地方要合併成一個話題（例如同一部劇的 Netflix 排名、原聲帶、相關新聞）。
- 只出現在 B 的話題也要列，只要它跟消費或生活風格有關。
- 不要列：政治、選舉、社會案件、天災、股市個股、單純的體育比賽結果、政府服務（健保、報稅、兌獎這類季節性工具 App 也不要）、Gmail／LINE 這種常駐大 App。
- 名稱用台灣常見的中文叫法（外國作品用台灣譯名，沒有就原文），2–12 字。
- 這些是最近幾天用過的名稱，同一件事請沿用：{json.dumps(known, ensure_ascii=False)}
- q 是拿去 Google 新聞搜尋的關鍵字，1–3 個詞，要能精準找到這件事（例如作品名，不要加「熱門」「討論」這種詞）。
- 盡量涵蓋 A 裡每一種來源（App、音樂、Netflix、票房、YouTube、熱搜）各至少 1–2 個，再加上 B 裡的消費話題；目標 16–24 個話題，依你判斷的重要性排序。

A：
{do_txt}

B：
{talk_txt}

只輸出 JSON：
{{"topics": [{{"name": "名稱", "q": "搜尋詞", "cat": "{'／'.join(WIND_CATS)} 其中一個", "do": ["D 編號"], "talk": ["T 編號"]}}],
 "line": "一句 40 字內的判讀：這幾天台灣消費者的注意力往哪裡走。只根據上面的資料，不要用「不是…而是…」句型"}}"""
    data, model = _gemini_json(prompt, max_tokens=7000, timeout=90, lite_first=True, max_models=3)
    topics = []
    d_idx = lambda s: int(s[1:]) if isinstance(s, str) and s[:1] == "D" and s[1:].isdigit() and int(s[1:]) < len(do) else None  # noqa: E731
    t_idx = lambda s: int(s[1:]) if isinstance(s, str) and s[:1] == "T" and s[1:].isdigit() and int(s[1:]) < len(talk) else None  # noqa: E731
    errs = [pull_err] if pull_err else []
    soc_used = set()
    for tp in (data.get("topics") or [])[:24]:
        name = str(tp.get("name") or "").strip()[:20]
        q = str(tp.get("q") or name).strip()[:40]
        if not name:
            continue
        dl = [do[i] for i in map(d_idx, tp.get("do") or []) if i is not None]
        tl = [talk[i] for i in map(t_idx, tp.get("talk") or []) if i is not None]
        srcs = sorted({x["src"] for x in dl})
        y = min(1.0, max([x["w"] for x in dl], default=0) + 0.12 * max(0, len(srcs) - 1))   # 做：最強的那個排行，多一個來源加一點
        if not dl and (oc := _wind_onchart(name, q)):
            dl, y = [oc], 0.5   # 在榜上但沒在爬：放在中線上；有人講就算真流行，沒人講就是還沒動，不算安靜成長
        row = {"name": name, "q": q, "cat": tp.get("cat") if tp.get("cat") in WIND_CATS else "生活習慣",
               "do": [{"src": x["src"], "name": x["name"], "how": x["how"]} for x in dl][:5],
               "talk": [{"src": s, "title": ttl} for s, ttl in tl][:5], "y": round(y, 2), **({"static": True} if dl and dl[0]["how"].endswith("（沒有在爬）") else {})}
        if time.time() - t0 < 150:   # 新聞篇數：近 7 天 vs 前 7 天（同一個時間窗、同一把尺，不同類別才比得起來）
            try:
                news = _gnews_full(" ".join(f'"{w}"' for w in q.split()) + " when:14d")
                ats = [datetime.fromisoformat(x["at"].replace("Z", "+00:00")) for x in news]
                n7 = sum(1 for a in ats if a >= NOW - timedelta(days=7))
                row["news7"], row["news_p7"] = n7, sum(1 for a in ats if a < NOW - timedelta(days=7))
                row["news_capped"] = len(news) >= 95
            except Exception as e:  # noqa: BLE001
                errs.append(f"{name} 新聞: {safe_err(e)}")
            time.sleep(0.4)
        mentions = {}
        for s, _ttl in tl:
            mentions[s] = mentions.get(s, 0) + 1
        soc = _wind_soc_match(name, social.get("topics") or {}, soc_used)
        th, dc = soc.get("Threads"), soc.get("Dcard")   # Threads：每天幾篇；Dcard：近 7 天幾篇
        if isinstance(th, (int, float)) or isinstance(dc, (int, float)):
            row["social"] = {k_: round(v_, 1) for k_, v_ in (("Threads", th), ("Dcard", dc)) if isinstance(v_, (int, float))}
        row["mentions"] = mentions
        # 說：新聞量（對數，約 100 篇＝1）＋熱門標題提及（每則 0.1）＋社群（對數：Threads 一天 10 篇≈0.16、Dcard 7 天 10 篇≈0.16），兩者合計最多 0.4
        n7 = row.get("news7")
        soc_s = 0.15 * math.log10((th or 0) + 1) + 0.15 * math.log10((dc or 0) + 1)
        x_ = (math.log10(n7 + 1) / 2 if n7 is not None else 0.3) + min(0.4, 0.1 * sum(mentions.values()) + soc_s)
        row["x"] = round(min(1.0, x_), 2)
        if n7 is not None:
            p7 = row["news_p7"]
            row["talk_trend"] = "up" if n7 >= max(3, p7 * 1.5) else "down" if p7 >= max(3, n7 * 1.5) else "flat"
        topics.append(row)
    if not topics:
        raise RuntimeError(f"wind: Gemini 沒有回話題（{model}）")
    today = NOW.astimezone(TPE).date().isoformat()
    hist[today] = {r["name"]: [r["x"], r["y"]] for r in topics}
    hist = {d: hist[d] for d in sorted(hist)[-30:]}
    write_json(WIND_HIST, hist, separators=(",", ":"))
    last7 = sorted(hist)[-7:]
    for r in topics:
        seen = [hist[d][r["name"]] for d in last7 if r["name"] in hist[d]]
        r["days"] = len(seen)
        r["first"] = next((d for d in sorted(hist) if r["name"] in hist[d]), today)
        quiet_days = sum(1 for xx, yy in seen if yy >= 0.5 and xx < 0.5)
        if r.get("static"):
            r["quad"] = "hit" if r["x"] >= 0.5 else "low"
        elif r["y"] >= 0.5 and r["x"] >= 0.5:
            r["quad"] = "hit"        # 真流行：大家在買在看，也在講
        elif r["y"] >= 0.5:
            r["quad"] = "quiet" if quiet_days >= 3 else "new"   # 安靜成長（連 3 天以上）／剛冒出來
        elif r["x"] >= 0.5 and r["cat"] in WIND_CHART_CATS:
            r["quad"] = "hype"       # 只有聲量：在講，但排行上看不到
        elif r["x"] >= 0.5:
            r["quad"] = "talk"       # 有在講，但這類東西沒有銷售榜可對照（實體商品、飲食、生活習慣）
        else:
            r["quad"] = "low"
    order = {"quiet": 0, "hit": 1, "new": 2, "hype": 3, "talk": 4, "low": 5}
    topics.sort(key=lambda r: (order[r["quad"]], -(r["y"] + r["x"])))
    quads = {k: sum(1 for r in topics if r["quad"] == k) for k in order}
    return {"label": "排行（做）× 討論（說）", "line": str(data.get("line") or "")[:60], "topics": topics, "quads": quads,
            "src_do": sorted({x["src"] for x in do}), "src_talk": sorted({s for s, _ in talk}) + (["社群（Threads・Dcard・IG）"] if social else []),
            "social_at": social.get("date"), "hist_days": len(hist), "model": model, "errs": errs[:8]}


# ---------- 國道・省道即時路況（彰化機房抓的高公局、公路局資料） ----------
ROADS_GEO_PATH = DATA / "roads_geo.json"
ROADS_LIVE_PATH = DATA / "roads_live.json"
DIR_ZH = {"N": "北", "S": "南", "E": "東", "W": "西", "B": "雙向"}
_dz = lambda x: f"{DIR_ZH[x]}向" if x in DIR_ZH else ""
CMS_KW = re.compile(r"施工|事故|封閉|封\(|封）|管制|壅塞|回堵|故障|注意|颱風|豪雨|大雨|濃霧|霧|落石|坍方|車禍|散落|改道|地震|強風|拋錨|火警|路面")


def _wkt_line(t):
    m = re.search(r"\(([^()]*)\)", str(t or ""))
    if not m:
        return []
    out = []
    for pt in m.group(1).split(","):
        xy = pt.split()
        if len(xy) >= 2:
            try:
                out.append((float(xy[0]), float(xy[1])))
            except ValueError:
                pass
    return out


def _dp(pts, tol):
    """Douglas-Peucker 簡化（度）。"""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        L = (dx * dx + dy * dy) ** 0.5 or 1e-12
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            d = abs(dy * pts[i][0] - dx * pts[i][1] + x2 * y1 - y2 * x1) / L
            if d > best:
                best, bi = d, i
        if best > tol and bi > 0:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    return [q for q, k in zip(pts, keep) if k]


# eTag 常用路段旅行時間：門架編號本身帶路線與里程（01F0017N＝國1 1.7K 北向）
ETAG_CORR = [("台北→新竹", "01F", "S", 23, 95), ("新竹→台北", "01F", "N", 23, 95),
             ("新竹→台中", "01F", "S", 95, 178), ("台中→新竹", "01F", "N", 95, 178),
             ("南港→頭城（雪隧）", "05F", "S", 0, 30), ("頭城→南港（雪隧）", "05F", "N", 0, 30)]


def _gid(g):
    m = re.match(r"(\d\d[A-Z])(\d{4})([NSEW])", str(g or ""))
    return (m.group(1), int(m.group(2)) / 10, m.group(3)) if m else None


def _etag_corridors(key):
    live = relay_rows(relay_get("latest/fw_etag", 30))
    pairs = {r["ETagPairID"]: r for r in relay_rows(relay_get("static/fw_etagpair"))}
    out = []
    for label, road, d, lo, hi in ETAG_CORR:
        tt = dist = 0.0
        n_ = 0
        for r in live:
            p_ = pairs.get(r.get("ETagPairID")) or {}
            a, b = _gid(p_.get("StartETagGantryID")), _gid(p_.get("EndETagGantryID"))
            if not a or not b or a[0] != road or a[2] != d or b[0] != road:
                continue
            if not (lo <= min(a[1], b[1]) and max(a[1], b[1]) <= hi):
                continue
            car = next((f for f in (r.get("Flows") or []) if isinstance(f, dict) and str(f.get("VehicleType")) == "31"
                        and (num(f.get("TravelTime")) or 0) > 0), None)
            if not car:
                continue
            tt += num(car["TravelTime"]); dist += num(p_.get("Distance")) or abs(b[1] - a[1]); n_ += 1
        L = hi - lo
        if not n_ or dist < L * 0.6:
            continue
        mins = tt / 60 * L / dist  # 少數門架沒資料時按里程補齊
        ideal = L / 90 * 60
        hist_put("etag", label, key, round(mins, 1))
        out.append({"label": label, "min": round(mins), "ideal": round(ideal), "delay": round(mins - ideal), "km": L,
                    "cover": round(dist / L * 100), "spark": hist_get("etag", label, 48)})
    return out


def _roads_geo():
    """路段形狀（一天換一次）：{v, fw:{ids, n, c}, thb:{ids, n, c}}；c 是 [經度*1e4, 緯度*1e4, ...]。"""
    fs, fg = relay_get("static/fw_section"), relay_get("static/fw_shape")
    ts, tg = relay_get("static/thb_section"), relay_get("static/thb_shape")
    v = f'{fg.get("at")}|{tg.get("at")}|{fs.get("at")}|{ts.get("at")}'
    if ROADS_GEO_PATH.exists():
        try:
            old = json.loads(ROADS_GEO_PATH.read_text(encoding="utf-8"))
            if old.get("v") == v:
                return old
        except Exception:  # noqa: BLE001
            pass
    out = {"v": v}
    for key, sec, shp, tol in (("fw", fs, fg, 0.00025), ("thb", ts, tg, 0.0004)):
        names = {}
        for r in relay_rows(sec):
            if key == "fw":
                names[r["SectionID"]] = f'{r.get("RoadName", "")}{_dz(r.get("RoadDirection"))} {r.get("RoadSection.Start", "")}→{r.get("RoadSection.End", "")}'
            else:
                names[r["SectionID"]] = f'{r.get("RoadName", "")}{_dz(r.get("RoadDirection"))} {r.get("SectionMile.StartKM", "")}～{r.get("SectionMile.EndKM", "")}'
        ids, nm, cs = [], [], []
        for sid, wkt in shp["rows"]:
            pts = _dp(_wkt_line(wkt), tol)
            if len(pts) < 2 or not all(118 < x < 123 and 21 < y < 27 for x, y in pts):
                continue
            flat = []
            for x, y in pts:
                flat += [round(x * 1e4), round(y * 1e4)]
            ids.append(sid); nm.append(names.get(sid, "")); cs.append(flat)
        out[key] = {"ids": ids, "n": nm, "c": cs}
    write_json(ROADS_GEO_PATH, out, separators=(",", ":"))
    return out


def p_roads():
    """全台國道與省道即時路況：各國道均速、最塞區間、省道壅塞路段、即時事件、看板訊息、路況新聞。"""
    key = NOW.astimezone(TPE).strftime("%Y-%m-%dT%H:%M")
    errs = []
    fl = relay_get("latest/fw_live", 30)
    sec = {r["SectionID"]: r for r in relay_rows(relay_get("static/fw_section"))}
    fw = []
    for r in relay_rows(fl):
        s_ = sec.get(r.get("SectionID"))
        spd = num(r.get("TravelSpeed"))
        if not s_ or not spd or spd <= 0:
            continue
        fw.append({"id": r["SectionID"], "road": s_.get("RoadName", ""), "dir": DIR_ZH.get(s_.get("RoadDirection"), ""),
                   "from": s_.get("RoadSection.Start", ""), "to": s_.get("RoadSection.End", ""), "km": s_.get("SectionMile.StartKM", ""),
                   "len": num(s_.get("SectionLength")) or 0, "spd": spd})
    agg: dict = {}
    for x in fw:
        a = agg.setdefault((x["road"], x["dir"]), [0.0, 0.0, 0.0])
        a[0] += x["spd"] * x["len"]; a[1] += x["len"]; a[2] += x["len"] if x["spd"] < 60 else 0
    roads = []
    rk = lambda t: (int(re.search(r"\d+", t[0]).group()) if re.search(r"\d+", t[0]) else 99, t[0], t[1])
    for (road, d), (w, L, slow) in sorted(agg.items(), key=lambda kv: rk(kv[0])):
        if L < 8:
            continue
        avg = round(w / L, 1)
        hist_put("fw_road", road + d, key, avg)
        roads.append({"road": road, "dir": d, "speed": avg, "km": round(L, 1), "slow_km": round(slow, 1), "spark": hist_get("fw_road", road + d, 48)})
    # 國道色帶：國 1／3／5 主線依里程排好的 [起 km, 迄 km, 車速, 名稱]
    def _km(v):
        m = re.match(r"\s*(\d+)\s*[kK]\s*\+?\s*(\d*)", str(v or ""))
        return round(int(m.group(1)) + int(m.group(2) or 0) / 1000, 2) if m else None
    strips: dict = {}
    for x in fw:
        if x["road"] not in ("國道1號", "國道3號", "國道5號"):
            continue
        s_ = sec.get(x["id"]) or {}
        a, b = _km(s_.get("SectionMile.StartKM")), _km(s_.get("SectionMile.EndKM"))
        if a is None or b is None:
            continue
        strips.setdefault(x["road"], {}).setdefault(x["dir"], []).append([min(a, b), max(a, b), round(x["spd"]), f'{x["from"]}→{x["to"]}'])
    for r_ in strips.values():
        for d_ in r_:
            r_[d_].sort()
    jams = [{"title": f'{x["road"]}{x["dir"]}向 {x["from"]}→{x["to"]}', "road": x["road"], "dir": x["dir"], "km": x["km"], "speed": round(x["spd"])}
            for x in sorted((x for x in fw if x["spd"] < 50), key=lambda x: x["spd"])[:12]]
    slow_km = round(sum(x["len"] for x in fw if x["spd"] < 60), 1)
    hist_put("fw_road", "_slow_km", key, slow_km)

    thb = {"levels": {}, "jams": [], "roads": []}
    tl_rows = []
    try:
        tsec = {r["SectionID"]: r for r in relay_rows(relay_get("static/thb_section"))}
        tl_rows = relay_rows(relay_get("latest/thb_live", 30))
        lv: dict = {}
        per: dict = {}
        tj = []
        for r in tl_rows:
            lvl = int(num(r.get("CongestionLevel")) or 0)
            lv[lvl] = lv.get(lvl, 0) + 1
            s_ = tsec.get(r.get("SectionID")) or {}
            road = s_.get("RoadName") or ""
            spd = num(r.get("TravelSpeed"))
            if road:
                pr = per.setdefault(road, [0, 0])
                pr[0] += 1; pr[1] += 1 if lvl == 3 else 0
            if lvl in (2, 3) and spd and spd > 0 and road:
                tj.append({"title": f'{road}{_dz(s_.get("RoadDirection"))} {s_.get("SectionMile.StartKM", "")}～{s_.get("SectionMile.EndKM", "")}',
                           "road": road, "speed": round(spd), "lvl": lvl})
        names = {-1: "封閉", 0: "資料不足", -99: "資料不足", 1: "順暢", 2: "車多", 3: "壅塞"}
        for k_, v_ in sorted(lv.items()):
            nm_ = names.get(k_, str(k_))
            thb["levels"][nm_] = thb["levels"].get(nm_, 0) + v_
        thb["jams"] = sorted(tj, key=lambda x: (-x["lvl"], x["speed"]))[:12]
        thb["roads"] = [{"road": r, "n": n_, "jam": j} for r, (n_, j) in sorted(per.items(), key=lambda kv: -kv[1][1]) if j][:10]
        hist_put("thb", "_jam", key, lv.get(3, 0))
    except Exception as e:  # noqa: BLE001
        errs.append("省道: " + safe_err(e))

    etag = []
    try:
        etag = _etag_corridors(key)
    except Exception as e:  # noqa: BLE001
        errs.append("eTag: " + safe_err(e))

    events = []
    try:
        for r in relay_rows(relay_get("latest/fw_events", 30)):
            m = re.search(r"POINT\s*\(\s*([\d.]+)\s+([\d.]+)", str(r.get("Positions") or ""))
            events.append({"title": str(r.get("Description") or r.get("EventTitle") or "")[:160], "kind": str(r.get("EventTitle") or "").replace("事件", ""),
                           "road": r.get("Location.FreeExpressHighway.Road") or "", "dir": r.get("Location.FreeExpressHighway.Direction") or "",
                           "km": r.get("Location.FreeExpressHighway.StartKM") or "", "at": r.get("EffectiveTime") or r.get("PublishTime") or "",
                           "impact": r.get("Impact.Description") or "", "block": num(r.get("Impact.BlockedLanes")),
                           "ll": [float(m.group(1)), float(m.group(2))] if m else None})
        events.sort(key=lambda x: str(x["at"]), reverse=True)
    except Exception as e:  # noqa: BLE001
        errs.append("國道事件: " + safe_err(e))
    kinds: dict = {}
    for x in events:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1

    cms: dict = {}
    for k in ("fw_cms", "thb_cms"):
        try:
            for r in relay_rows(relay_get(f"latest/{k}", 30)):
                texts = [r.get("Messages.Message.Text")]
                for m_ in r.get("Messages") or []:
                    if isinstance(m_, dict):
                        texts.append(m_.get("Text") or m_.get("Message.Text"))
                for t in texts:
                    t = re.sub(r"\s+", " ", str(t or "")).strip()
                    if len(t) >= 4 and CMS_KW.search(t):
                        c = cms.setdefault(t, {"title": t[:80], "n": 0, "src": "國道" if k == "fw_cms" else "省道"})
                        c["n"] += 1
        except Exception as e:  # noqa: BLE001
            errs.append(f"{k}: " + safe_err(e))
    cutoff = (NOW.astimezone(TPE) - timedelta(days=3)).isoformat()
    news = []
    for k, src in (("thb_news", "公路局"), ("fw_news", "高公局")):
        try:
            for r in relay_rows(relay_get(f"latest/{k}", 60)):
                at = str(r.get("PublishTime") or r.get("UpdateTime") or "")
                if at and at.replace(" ", "T") < cutoff:
                    continue
                if k == "fw_news" and len(str(r.get("Title") or "")) < 8:  # 高公局只有「出口壅塞」這種分類標題的，事件區已經有
                    continue
                news.append({"title": str(r.get("Title") or "")[:120], "desc": str(r.get("Description") or "")[:200],
                             "url": r.get("NewsURL") or "", "source": src, "at": at})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{k}: " + safe_err(e))
    news.sort(key=lambda x: x["at"], reverse=True)

    # 地圖用：路段形狀（一天換一次）＋這輪的車速／壅塞等級
    try:
        g = _roads_geo()
        fs = {x["id"]: round(x["spd"]) for x in fw}
        tl = {r.get("SectionID"): (int(num(r.get("CongestionLevel")) or 0), round(num(r.get("TravelSpeed")) or 0)) for r in tl_rows}
        write_json(ROADS_LIVE_PATH, {"at": fl.get("at"), "v": g["v"], "fw": [fs.get(i, -1) for i in g["fw"]["ids"]],
                                     "thbL": [tl.get(i, (0, 0))[0] for i in g["thb"]["ids"]], "thbS": [tl.get(i, (0, 0))[1] for i in g["thb"]["ids"]]},
                   separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        errs.append("地圖路段: " + safe_err(e))

    return {"label": "高公局・公路局（彰化機房每 15 分鐘）", "asOf": (fl.get("meta") or {}).get("UpdateTime") or fl.get("at"),
            "fw": {"strips": strips, "roads": roads, "jams": jams, "slow_km": slow_km, "slow_spark": hist_get("fw_road", "_slow_km", 48), "n": len(fw)},
            "thb": {**thb, "n": len(tl_rows), "jam_spark": hist_get("thb", "_jam", 48)},
            "etag": etag, "events": events[:80], "kinds": kinds, "cms": sorted(cms.values(), key=lambda c: -c["n"])[:30], "news": news[:30], "errs": errs}


def p_airport():
    """桃機今日出發／抵達：班次、延誤、取消，與接下來 8 班出發（桃園機場官網航班檔）。"""
    r = get(TPE_AIR_URL, headers={"Referer": "https://www.taoyuan-airport.com/"})
    txt = r.content.decode("cp950", errors="replace")
    now_tpe = NOW.astimezone(TPE)
    today = now_tpe.strftime("%Y/%m/%d")
    out = {k: {"total": 0, "delayed": 0, "cancelled": 0, "upcoming": []} for k in ("dep", "arr")}
    seen = set()
    routes = {"dep": {}, "arr": {}}   # 今日各航點班次（航線圖用）
    legs = []                         # 前後十幾小時的班次（地圖推估哪些班機正在空中）
    for line in txt.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 14 or f[1] not in ("A", "D"):
            continue
        kind = "dep" if f[1] == "D" else "arr"
        try:
            sched = datetime.strptime(f"{f[6]} {f[7]}", "%Y/%m/%d %H:%M:%S").replace(tzinfo=TPE)
            est = datetime.strptime(f"{f[8]} {f[9]}", "%Y/%m/%d %H:%M:%S").replace(tzinfo=TPE) if f[8] and f[9] else None
        except ValueError:
            continue
        k = (kind, f[6], f[7], f[10], f[5] or f[0])  # 共掛班號（同時間、同航點、同登機門）只算一次
        if k in seen:
            continue
        seen.add(k)
        status = f[13].upper()
        zh = re.sub(r"[A-Za-z ]+", "", f[13])
        late = est is not None and (est - sched) >= timedelta(minutes=30)
        if f[6] == today:
            o = out[kind]
            o["total"] += 1
            if "CANCEL" in status:
                o["cancelled"] += 1
            elif "DELAY" in status or late:
                o["delayed"] += 1
            code = f[10].upper()
            if re.fullmatch(r"[A-Z0-9]{3}", code):
                rt = routes[kind].setdefault(code, [code, 0, 0, 0, "", ""])
                rt[1] += 1
                rt[2] += 1 if ("DELAY" in status or late) and "CANCEL" not in status else 0
                rt[3] += 1 if "CANCEL" in status else 0
                if len(f) > 12 and re.search(r"[\u4e00-\u9fff]", f[12]) and not rt[4]:
                    rt[4] = f[12][:8]
                if len(f) > 11 and not rt[5]:
                    rt[5] = f[11][:24]
        code = f[10].upper()
        win = (now_tpe - timedelta(hours=17) <= sched <= now_tpe + timedelta(hours=1)) if kind == "dep" else (now_tpe - timedelta(hours=1) <= sched <= now_tpe + timedelta(hours=17))
        if win and re.fullmatch(r"[A-Z0-9]{3}", code):
            st = "X" if "CANCEL" in status else "D" if "DEPART" in status else "L" if ("ARRIV" in status or "LAND" in status) else ""
            legs.append([f[1], f"{f[2]}{f[4].lstrip()}", code, int(sched.timestamp() // 60), int(est.timestamp() // 60) if est else 0, st])
        if (kind == "dep" and sched >= now_tpe - timedelta(minutes=5) and sched <= now_tpe + timedelta(hours=12)
                and not any(w in status for w in ("CANCEL", "DEPARTED"))):
            out["dep"]["upcoming"].append({"flight": f"{f[2]}{f[4].lstrip()}", "to": f[10], "sched": sched.strftime("%H:%M"),
                                           "est": est.strftime("%H:%M") if est else "", "remark": zh[:4], "gate": f[5][:4], "_t": sched})
    up = sorted(out["dep"]["upcoming"], key=lambda x: x["_t"])[:8]
    for u in up:
        u.pop("_t", None)
    out["dep"]["upcoming"] = up
    if not out["dep"]["total"] and not out["arr"]["total"]:
        raise RuntimeError("airport: empty")
    out["routes"] = {k: sorted(v.values(), key=lambda r: -r[1]) for k, v in routes.items()}
    out["legs"] = legs
    out["label"] = "桃園機場"
    return out


# ---------- 台灣現場：各縣市現況（災害示警、停班停課、各地新聞）與油價 ----------
# 國家災防中心 CAP 示警（全台、不用金鑰；同一來源 3 秒內不能重打）、人事總處停班停課、中油牌價、Google News 依縣市。
TW_COUNTIES = {  # 名稱：(經度, 緯度, 標題裡會出現的寫法)
    "臺北市": (121.56, 25.05, ("臺北市", "台北市", "北市")), "新北市": (121.47, 25.01, ("新北",)), "基隆市": (121.74, 25.13, ("基隆",)),
    "桃園市": (121.22, 24.93, ("桃園", "桃市")), "新竹市": (120.97, 24.80, ("新竹市", "竹市")), "新竹縣": (121.12, 24.70, ("新竹縣", "竹縣", "竹北")),
    "苗栗縣": (120.87, 24.49, ("苗栗",)), "臺中市": (120.68, 24.16, ("臺中", "台中", "中市")), "彰化縣": (120.50, 24.00, ("彰化",)),
    "南投縣": (120.90, 23.85, ("南投",)), "雲林縣": (120.39, 23.70, ("雲林",)), "嘉義市": (120.45, 23.48, ("嘉義市", "嘉市")),
    "嘉義縣": (120.40, 23.43, ("嘉義縣", "嘉縣")), "臺南市": (120.22, 23.00, ("臺南", "台南", "南市")), "高雄市": (120.31, 22.63, ("高雄", "高市")),
    "屏東縣": (120.55, 22.55, ("屏東",)), "宜蘭縣": (121.75, 24.70, ("宜蘭",)), "花蓮縣": (121.55, 23.90, ("花蓮",)),
    "臺東縣": (121.10, 22.80, ("臺東", "台東")), "澎湖縣": (119.58, 23.57, ("澎湖",)), "金門縣": (118.35, 24.45, ("金門",)),
    "連江縣": (119.95, 26.15, ("連江", "馬祖")),
}
# 鄉鎮市區 → 縣市（只收全台唯一的名稱；東區、中正區這類多縣市都有的不收）
TW_AREAS = {"臺北市": "內湖區 北投區 南港區 士林區 大同區 文山區 松山區 萬華區", "基隆市": "七堵區 仁愛區 安樂區 暖暖區", "新北市": "三峽區 三芝區 三重區 中和區 五股區 八里區 土城區 坪林區 平溪區 新店區 新莊區 板橋區 林口區 樹林區 永和區 汐止區 泰山區 淡水區 深坑區 烏來區 瑞芳區 石碇區 石門區 萬里區 蘆洲區 貢寮區 金山區 雙溪區 鶯歌區", "連江縣": "北竿鄉 南竿鄉 東引鄉 莒光鄉", "宜蘭縣": "三星鄉 五結鄉 冬山鄉 南澳鄉 員山鄉 壯圍鄉 大同鄉 宜蘭市 礁溪鄉 羅東鎮 蘇澳鎮 釣魚臺 頭城鎮", "新竹市": "香山區", "新竹縣": "五峰鄉 北埔鄉 寶山鄉 尖石鄉 峨眉鄉 新埔鎮 新豐鄉 橫山鄉 湖口鄉 竹北市 竹東鎮 芎林鄉 關西鎮", "桃園市": "中壢區 八德區 大園區 大溪區 平鎮區 復興區 新屋區 桃園區 楊梅區 蘆竹區 觀音區 龍潭區 龜山區", "苗栗縣": "三灣鄉 三義鄉 公館鄉 卓蘭鎮 南庄鄉 大湖鄉 後龍鎮 泰安鄉 獅潭鄉 竹南鎮 苑裡鎮 苗栗市 西湖鄉 通霄鎮 造橋鄉 銅鑼鄉 頭份市 頭屋鄉", "臺中市": "中區 北屯區 南屯區 后里區 和平區 外埔區 大甲區 大肚區 大里區 大雅區 太平區 新社區 東勢區 梧棲區 沙鹿區 清水區 潭子區 烏日區 石岡區 神岡區 西屯區 豐原區 霧峰區 龍井區", "彰化縣": "二林鎮 二水鄉 伸港鄉 北斗鎮 和美鎮 員林市 埔心鄉 埔鹽鄉 埤頭鄉 大城鄉 大村鄉 彰化市 永靖鄉 溪州鄉 溪湖鎮 田中鎮 田尾鄉 社頭鄉 福興鄉 秀水鄉 竹塘鄉 線西鄉 芬園鄉 花壇鄉 芳苑鄉 鹿港鎮", "南投縣": "中寮鄉 仁愛鄉 信義鄉 南投市 名間鄉 國姓鄉 埔里鎮 水里鄉 竹山鎮 草屯鎮 集集鎮 魚池鄉 鹿谷鄉", "嘉義縣": "中埔鄉 六腳鄉 大埔鄉 大林鎮 太保市 布袋鎮 新港鄉 朴子市 東石鄉 梅山鄉 民雄鄉 水上鄉 溪口鄉 番路鄉 竹崎鄉 義竹鄉 阿里山鄉 鹿草鄉", "雲林縣": "二崙鄉 元長鄉 北港鎮 口湖鄉 古坑鄉 四湖鄉 土庫鎮 大埤鄉 崙背鄉 斗六市 斗南鎮 東勢鄉 林內鄉 水林鄉 臺西鄉 莿桐鄉 虎尾鎮 褒忠鄉 西螺鎮 麥寮鄉", "臺南市": "七股區 下營區 中西區 仁德區 佳里區 六甲區 北門區 南化區 善化區 大內區 學甲區 安南區 安定區 安平區 官田區 將軍區 山上區 左鎮區 後壁區 新化區 新市區 新營區 東山區 柳營區 楠西區 歸仁區 永康區 玉井區 白河區 西港區 關廟區 鹽水區 麻豆區 龍崎區", "高雄市": "三民區 仁武區 內門區 六龜區 前金區 前鎮區 南沙群島 大寮區 大樹區 大社區 小港區 岡山區 左營區 彌陀區 新興區 旗山區 旗津區 杉林區 東沙群島 林園區 桃源區 梓官區 楠梓區 橋頭區 永安區 湖內區 燕巢區 田寮區 甲仙區 美濃區 苓雅區 茂林區 茄萣區 路竹區 那瑪夏區 阿蓮區 鳥松區 鳳山區 鹽埕區 鼓山區", "澎湖縣": "七美鄉 望安鄉 湖西鄉 白沙鄉 西嶼鄉 馬公市", "金門縣": "烈嶼鄉 烏坵鄉 金城鎮 金寧鄉 金沙鎮 金湖鎮", "屏東縣": "三地門鄉 九如鄉 佳冬鄉 來義鄉 內埔鄉 南州鄉 屏東市 崁頂鄉 恆春鎮 新園鄉 新埤鄉 春日鄉 東港鎮 枋寮鄉 枋山鄉 林邊鄉 泰武鄉 滿州鄉 潮州鎮 牡丹鄉 獅子鄉 琉球鄉 瑪家鄉 竹田鄉 萬丹鄉 萬巒鄉 車城鄉 里港鄉 長治鄉 霧臺鄉 高樹鄉 鹽埔鄉 麟洛鄉", "臺東縣": "卑南鄉 大武鄉 太麻里鄉 延平鄉 成功鎮 東河鄉 池上鄉 海端鄉 綠島鄉 臺東市 蘭嶼鄉 達仁鄉 金峰鄉 長濱鄉 關山鎮 鹿野鄉", "花蓮縣": "光復鄉 卓溪鄉 吉安鄉 壽豐鄉 富里鄉 新城鄉 玉里鎮 瑞穗鄉 秀林鄉 花蓮市 萬榮鄉 豐濱鄉 鳳林鎮"}
AREA_TO_COUNTY = {a: c for c, v in TW_AREAS.items() for a in v.split()}
NCDR_FEED = "https://alerts.ncdr.nat.gov.tw/RssAtomFeed.ashx"
DGPA_URL = "https://www.dgpa.gov.tw/typh/daily/nds.html"
CPC_URL = "https://vipmbr.cpc.com.tw/cpcstn/ListPriceWebService.asmx/getCPCMainProdListPrice_XML"
# 類別嚴重度：3＝可能危及安全、2＝需要注意、1＝生活影響（停水只算數量，不上地圖色）
ALERT_LEVEL = {"颱風": 3, "地震": 3, "土石流": 3, "淹水": 3, "疏散避難": 3, "海嘯": 3, "降雨": 2, "雷雨": 2, "強風": 2, "高溫": 2, "低溫": 2,
               "濃霧": 2, "道路封閉": 2, "鐵路事故": 2, "水庫放流": 2, "停電": 2, "火災": 1, "停水": 1, "空氣品質": 1}


def _cap_time(s: str):
    m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})\s*(上午|下午)?\s*(\d{1,2}):(\d{2}):(\d{2})", (s or "").strip())
    if not m:
        return None
    y, mo, d, ap, hh, mi, ss = m.groups()
    hh = int(hh) % 12 + (12 if ap == "下午" else 0) if ap else int(hh)
    return datetime(int(y), int(mo), int(d), hh, int(mi), int(ss), tzinfo=TPE)


def _cty_txt(text: str) -> str:
    """「新北市」「竹北市」裡有「北市」兩個字，不先拿掉會被算成臺北市（新北的藝文活動以前全被歸到臺北）。"""
    return str(text or "").replace("新北市", "新北").replace("竹北市", "竹北")


def _counties_in(text: str) -> list:
    out = []
    text = _cty_txt(text)
    for name, (_, _, keys) in TW_COUNTIES.items():
        if any(k in text for k in keys):
            out.append(name)
    if not out:  # 只寫了區名（觀音區、龜山區…）：用鄉鎮表反查縣市
        for a, c in AREA_TO_COUNTY.items():
            if a in text and c not in out:
                out.append(c)
    return out


def p_alerts():
    """災害示警（現在仍有效的）＋ 停班停課。"""
    errs, alerts = [], []
    try:
        root = ET.fromstring(get(NCDR_FEED).content)
        ns = {"a": "http://www.w3.org/2005/Atom", "cap": "urn:oasis:names:tc:emergency:cap:1.1"}
        now_tpe = NOW.astimezone(TPE)
        for e in root.findall("a:entry", ns):
            cat = (e.findtext("a:title", "", ns) or "").strip()
            lvl = ALERT_LEVEL.get(cat)
            if not lvl or (e.findtext("cap:msgType", "", ns) or "") == "Cancel":
                continue
            exp = _cap_time(e.findtext("cap:expires", "", ns))
            if exp and exp < now_tpe:
                continue
            text = re.sub(r"<[^>]+>|\s+", " ", html_mod.unescape(e.findtext("a:summary", "", ns) or "")).strip()
            if re.search(r"已結案|已無警戒|解除|恢復供水|已恢復", text):
                continue
            area = _counties_in(text)
            link = e.find("a:link", ns)
            alerts.append({"id": e.findtext("a:id", "", ns), "cat": cat, "lvl": lvl, "area": area, "text": text[:160],
                           "src": (e.findtext("a:author/a:name", "", ns) or "")[:12], "at": _rss_date(e.findtext("a:updated", "", ns) or ""),
                           "exp": exp.isoformat() if exp else "", "url": link.get("href") if link is not None else ""})
    except Exception as e:  # noqa: BLE001
        log("ncdr", e); errs.append("災害示警: " + safe_err(e))
    # 同一類別、同一組縣市只留最新一則（水利署會對同一站連發好幾則）
    seen, uniq = set(), []
    for a in sorted(alerts, key=lambda x: x["at"], reverse=True):
        k = (a["cat"], tuple(a["area"]), a["text"][:24])
        if k in seen:
            continue
        seen.add(k); uniq.append(a)
    stop = {"items": [], "none": None, "updated": ""}
    try:
        t = get(DGPA_URL).content.decode("utf-8", errors="replace")
        m = re.search(r"更新時間：\s*([\d/: ]+)", t)
        stop["updated"] = (m.group(1).strip() if m else "")
        body = t[t.find("Table_Body"):] if "Table_Body" in t else ""
        if "無停班停課訊息" in body[:3000]:
            stop["none"] = True
        else:
            for tr in re.findall(r"<TR[^>]*>(.*?)</TR>", body, re.S | re.I)[:30]:
                cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in re.findall(r"<TD[^>]*>(.*?)</TD>", tr, re.S | re.I)]
                cells = [c for c in cells if c]
                # 每個地區（北部、中部、南部、東部、外島）第一列多一格地區名（rowspan），縣市在第二格：找第一個是縣市的格子
                i = next((i for i, c in enumerate(cells[:-1]) if _counties_in(c)), None)
                if i is not None:
                    stop["items"].append({"area": cells[i][:12], "text": cells[i + 1][:120]})
            stop["none"] = not stop["items"]
    except Exception as e:  # noqa: BLE001
        log("dgpa", e); errs.append("停班停課: " + safe_err(e))
    if not uniq and stop["none"] is None:
        raise RuntimeError("alerts: nothing " + "; ".join(errs)[:160])
    return {"alerts": uniq[:80], "n_total": len(uniq), "stopwork": stop, "errs": errs}


def p_oil():
    root = ET.fromstring(get(CPC_URL).content)
    want = {"98無鉛汽油": "98", "95無鉛汽油": "95", "92無鉛汽油": "92", "超級柴油": "柴油"}
    out, eff = [], ""
    for tb in root.iter("Table"):
        name = (tb.findtext("產品名稱") or "").strip()
        if name not in want or "自營站" not in (tb.findtext("交貨地點") or ""):
            continue
        price = num(tb.findtext("參考牌價_金額"))
        d = (tb.findtext("牌價生效日期") or "").strip()
        if len(d) == 7:
            d = f"{int(d[:3]) + 1911}-{d[3:5]}-{d[5:7]}"
        eff = eff or d
        hist_put("oil", want[name], d, price)
        hist = hist_get("oil", want[name], 10)  # 依生效日排序；同一天只會有一筆
        chg = round(hist[-1] - hist[-2], 2) if len(hist) >= 2 else None
        out.append({"name": want[name], "price": price, "chg": chg})
    if not out:
        raise RuntimeError("oil: no rows")
    order = ["92", "95", "98", "柴油"]
    out.sort(key=lambda x: order.index(x["name"]))
    return {"items": out, "effective": eff, "label": "中油"}


def p_localnews():
    """各縣市近 24 小時新聞（Google News；標題要真的提到該縣市）。"""
    out, errs = {}, []
    for name, (_, _, keys) in TW_COUNTIES.items():
        try:
            got = _gnews(f"{keys[0]} when:1d", limit=15)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}"); continue
        items = []
        for it in got:
            if not any(k in _cty_txt(it["title"]) for k in keys) or WATCH_SRC_BLOCK.search(it.get("source", "")) or CROWD_SRC_BLOCK.search(it.get("source", "")):
                continue
            items.append({"title": it["title"][:70], "url": it["url"], "source": it["source"], "at": it["at"]})
        items.sort(key=lambda x: x.get("at") or "", reverse=True)
        out[name] = items[:8]
        time.sleep(0.3)
    if not any(out.values()):
        raise RuntimeError("localnews: nothing " + "; ".join(errs)[:160])
    return {"counties": out, "errs": errs[:6]}


TOWN_COMMON = {"新社", "光復", "成功", "和平", "復興", "太平", "永安", "安定", "大樹", "清水", "大同", "民生", "新興", "三民", "福興", "東山", "大安", "中正", "中山",
               "信義", "仁愛", "和美", "新城", "新市", "長治", "水上", "大社", "大城", "大村", "萬里", "金山", "富里", "玉里", "瑞穗", "壽豐", "吉安",
               # 2026-10 補：國外地名、品牌、日常用語也會撞名
               "大埔", "關西", "獅子", "金沙", "大內", "三星", "春日", "田中", "竹田", "峨眉", "潮州", "牡丹", "滿州", "將軍", "山上", "龍井",
               "北斗", "花壇", "魚池", "林內", "安樂", "暖暖", "延平", "北門", "桃源", "莒光", "公館"}   # 一般用語也會出現的鄉鎮簡稱：要有全名或縣市才算
NEWS_AGENCY = re.compile(r"俄新社|中新社|法新社|美聯社|路透社?|共同社|新華社|韓聯社|塔斯社|朝中社|德新社|安莎社|俄羅斯衛星通訊社"
                         r"|前鎮長|南澳洲|白沙屯|大武崙|石門水庫|淡水河谷|金沙集團|布袋戲|閃耀暖暖|龍井茶|新屋主|關西機場|三重縣|岡山縣|永康街|八德路|金城武|龜山島|大湖公園|橋頭堡"
                         r"|路竹會|桃園區處|新營區處|鳳山區處|新豐洲|三大園區")   # 這些字串裡的地名不是那個鄉鎮（路竹會是醫療團體、台電「XX區處」是營業處、新豐洲在東京）
# 香港、中國、財經、星座這類標題就算撞到鄉鎮名也不是台灣地方新聞
TOWN_FOREIGN = re.compile(r"香港|港府|港澳|港元|港股|李家超|鄧炳強|澳門|深圳|廣東|廣州|內地|訪陸|大陸|中國大陸|目標價|評級|星座|運勢")
TOWN_SRC_FOREIGN = re.compile(r"巴士的報|輕新聞|明報|星島|東網|香港01|頭條日報|信報|智通財經|Investing|TradingView|on\.cc|HK01", re.I)
# 標題或來源有簡體專用字 → 中國、馬來西亞媒體（北京市政府的「香山」、星洲日報的「西港」）
TOWN_SIMP = re.compile(r"[们这个说对国发经门户网财产银马东车长为实现业进动应开问间见观报气电话认识让还边过头从县乡镇区]")
# 標題提到別的縣市、卻沒提到命中的縣市 → 多半是撞名（台東的大溪、基隆的大武崙）
TOWN_CTY_NAMES = {"臺北": {"臺北市"}, "新北": {"新北市"}, "基隆": {"基隆市"}, "桃園": {"桃園市"}, "新竹": {"新竹市", "新竹縣"}, "苗栗": {"苗栗縣"},
                  "臺中": {"臺中市"}, "彰化": {"彰化縣"}, "南投": {"南投縣"}, "雲林": {"雲林縣"}, "嘉義": {"嘉義市", "嘉義縣"}, "臺南": {"臺南市"},
                  "高雄": {"高雄市"}, "屏東": {"屏東縣"}, "宜蘭": {"宜蘭縣"}, "花蓮": {"花蓮縣"}, "臺東": {"臺東縣"}, "澎湖": {"澎湖縣"},
                  "金門": {"金門縣"}, "馬祖": {"連江縣"}, "連江": {"連江縣"}}


def _town_cty_conflict(title, county):
    t = title.replace("台", "臺").replace("中華臺北", "")
    named = [cs for n, cs in TOWN_CTY_NAMES.items() if n in t]
    return bool(named) and not any(county in cs for cs in named)


def _town_terms():
    """每個縣市要查的鄉鎮寫法：全台唯一的簡稱（板橋、竹北）優先，其他用全名；同名鄉鎮（信義區、東區…）標題要同時提到縣市才算。"""
    out = {}
    for k, (_, _, c, t) in TOWNS.items():
        stem = t[:-1] if len(t) >= 3 else ""
        term = stem if stem and len(_TOWN_BY_NAME.get(stem, [])) == 1 else t
        amb = len({x[0] for x in _TOWN_BY_NAME.get(term, [])}) > 1 or len(term) <= 2 and term == t   # 東區、北區這種太常見，要連縣市
        out.setdefault(c, []).append((term, t, amb))
    return out


def p_townnews():
    """地方新聞到鄉鎮：每個縣市把鄉鎮名分批丟 Google News（OR 查詢，近 1 天），標題真的提到該鄉鎮才收。"""
    items, errs, seen = [], [], set()
    for c, terms in _town_terms().items():
        keys = TW_COUNTIES.get(c, (0, 0, ()))[2]
        per_c = 0
        # 東區、中正區這類多縣市都有的分開查，查詢裡直接帶縣市名，不然會被台北東區的新聞淹掉（嘉義市、新竹市以前幾乎查不到）
        plain, amb = [t for t in terms if not t[2]], [t for t in terms if t[2]]
        batches = [(plain[i:i + 10], "") for i in range(0, len(plain), 10)]
        batches += [(amb[i:i + 8], "(" + " OR ".join(f'"{x}"' for x in keys) + ") ") for i in range(0, len(amb), 8)]
        for chunk, pre in batches:
            q = pre + "(" + " OR ".join(f'"{t[0]}"' for t in chunk) + ") when:1d"
            try:
                got = _gnews(q, limit=25)
            except Exception as e:  # noqa: BLE001
                errs.append(f"{c}: {safe_err(e)}"); break
            for it in got:
                title = it["title"]
                src = it.get("source", "")
                if WATCH_SRC_BLOCK.search(src) or CROWD_SRC_BLOCK.search(src) or TOWN_SRC_FOREIGN.search(src) or TOWN_SIMP.search(title + src):
                    continue
                if (TOWN_FOREIGN.search(title) and not any(x in _cty_txt(title) for x in keys)) or _town_cty_conflict(title, c):
                    continue
                k = re.sub(r"\W+", "", title)[:30]
                if k in seen:
                    continue
                t2 = _cty_txt(NEWS_AGENCY.sub("", title))   # 「據俄新社」不是台中新社區
                hit = next((t for t in chunk if t[0] in t2 and (not t[2] or any(x in t2 for x in keys))
                            and (t[0] == t[1] or t[0] not in TOWN_COMMON or t[1] in t2 or any(x in t2 for x in keys))), None)   # 光復、成功這類常用詞：要有全名或縣市才算
                if not hit:
                    continue
                seen.add(k)
                items.append({"title": title[:80], "url": it["url"], "source": it["source"], "at": it["at"], "county": c, "town": hit[1]})
                per_c += 1
            time.sleep(0.35)
    if not items:
        raise RuntimeError("townnews: nothing " + "; ".join(errs)[:160])
    # 每個鄉鎮最多 2 則、全部最多 260 則（新的優先）
    items.sort(key=lambda x: x.get("at") or "", reverse=True)
    cnt, out = {}, []
    for it in items:
        k = it["county"] + it["town"]
        if cnt.get(k, 0) >= 2:
            continue
        cnt[k] = cnt.get(k, 0) + 1
        out.append(it)
        if len(out) >= 260:
            break
    return {"items": out, "n_towns": len(cnt), "errs": errs[:6]}


# ---------- 藝文活動（文化部藝文資訊平台，不用金鑰）：地圖點位、各縣市、本週值得看 ----------
CULTURE_URL = "https://cloud.culture.tw/frontsite/trans/SearchShowAction.do"
CULTURE_CATS = {"6": "展覽", "1": "音樂", "2": "戲劇", "17": "演唱會", "7": "講座", "3": "舞蹈"}
CULTURE_SKIP = re.compile(r"加購|升級|套票|停售|取消|延期|常設展|導覽服務|團體預約")


def _cul_dt(s):
    try:
        return datetime.strptime(str(s).strip()[:16], "%Y/%m/%d %H:%M").replace(tzinfo=TPE)
    except Exception:  # noqa: BLE001
        try:
            return datetime.strptime(str(s).strip()[:10], "%Y/%m/%d").replace(tzinfo=TPE)
        except Exception:  # noqa: BLE001
            return None


def p_culture():
    now = NOW.astimezone(TPE)
    soon = now + timedelta(days=7)
    events, errs = [], []
    for cat, cname in CULTURE_CATS.items():
        try:
            rows = gjson(CULTURE_URL, params={"method": "doFindTypeJ", "category": cat}, timeout=60)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{cname}: {safe_err(e)}"); continue
        for ev in rows:
            title = re.sub(r"\s+", " ", ev.get("title") or "").strip()
            if not title or CULTURE_SKIP.search(title):
                continue
            sd, ed = _cul_dt(ev.get("startDate")), _cul_dt(ev.get("endDate"))
            if ed and ed.date() < now.date():
                continue
            long_run = bool(sd and ed and (ed - sd).days > 400)  # 跨好幾年的多半是常設展
            if cat == "6" and long_run:
                continue
            # 找本週內（現在～7 天後）還有的場次；展覽只要展期涵蓋本週就算
            sess = []
            for si in ev.get("showInfo") or []:
                if not isinstance(si, dict):
                    continue
                t, te = _cul_dt(si.get("time")), _cul_dt(si.get("endTime"))
                if cat == "6":
                    ok = (t is None or t <= soon) and (te is None or te >= now)
                else:
                    ok = t is not None and now - timedelta(hours=3) <= t <= soon
                if ok:
                    sess.append((t or now, si))
            if not sess:
                continue
            sess.sort(key=lambda x: x[0])
            t, si = sess[0]
            loc = (si.get("location") or "").strip()
            county = (_counties_in(loc) or _counties_in(si.get("locationName") or "") or [""])[0]
            lat, lon = num(si.get("latitude")), num(si.get("longitude"))
            if not (lat and lon and 21 < lat < 27 and 118 < lon < 123):
                lat = lon = None
            closing = bool(cat == "6" and ed and (ed.date() - now.date()).days <= 7)
            events.append({"t": title[:60], "c": cname, "county": county, "venue": ((si.get("locationName") or "") or loc)[:24],
                           "at": t.strftime("%m/%d %H:%M") if cat != "6" else "", "end": ed.strftime("%m/%d") if ed else "",
                           "n": len(sess), "price": re.sub(r"\s+", " ", si.get("price") or "")[:30], "unit": (ev.get("showUnit") or "")[:20],
                           "url": ev.get("webSales") or ev.get("sourceWebPromote") or "", "hit": int(num(ev.get("hitRate")) or 0),
                           "ll": [round(lon, 4), round(lat, 4)] if lat else None, "closing": closing})
        time.sleep(0.3)
    if not events:
        raise RuntimeError("culture: nothing " + "; ".join(errs)[:160])
    # 同名同場地去重
    seen, uniq = set(), []
    for e in sorted(events, key=lambda x: -x["hit"]):
        k = (e["t"][:24], e["venue"][:10])
        if k not in seen:
            seen.add(k); uniq.append(e)
    by_county = {}
    for e in uniq:
        if e["county"]:
            by_county.setdefault(e["county"], []).append(e)
    counts = {k: len(v) for k, v in by_county.items()}
    top = {k: v[:4] for k, v in by_county.items()}
    exhib = [e for e in uniq if e["c"] == "展覽"]
    picks = {"closing": [e for e in exhib if e["closing"]][:6], "exhib": exhib[:8],
             "stage": [e for e in uniq if e["c"] in ("演唱會", "戲劇", "舞蹈", "音樂")][:8]}
    points = [[e["ll"][0], e["ll"][1], e["t"], e["c"], e["venue"], e["at"] or ("至 " + e["end"]), e["url"], e["price"]] for e in uniq if e["ll"]][:900]
    cat_n = {c: sum(1 for e in uniq if e["c"] == c) for c in CULTURE_CATS.values()}
    return {"counts": counts, "top": top, "picks": picks, "points": points, "catN": cat_n, "n": len(uniq), "errs": errs}


# ---------- 菜價（農業部批發市場，台北一為基準；颱風前後會跳） ----------
MOA_VEG = "https://data.moa.gov.tw/Service/OpenData/FromM/FarmTransData.aspx"
VEG_BASKET = [("甘藍", "高麗菜"), ("包心白", "大白菜"), ("小白菜", "小白菜"), ("青江白菜", "青江菜"), ("蕹菜", "空心菜"), ("菠菜", "菠菜"),
              ("萵苣菜", "萵苣"), ("青蔥", "青蔥"), ("花椰菜", "花椰菜"), ("胡瓜", "小黃瓜"), ("絲瓜", "絲瓜"), ("茄子", "茄子"),
              ("番茄", "番茄"), ("胡蘿蔔", "胡蘿蔔"), ("蘿蔔", "白蘿蔔"), ("辣椒", "辣椒")]


def p_veg():
    today = NOW.astimezone(TPE).date()
    roc = lambda d: f"{d.year - 1911}.{d.month:02d}.{d.day:02d}"
    have = HISTORY.get("veg", {}).get("高麗菜") or []
    since = today - timedelta(days=4 if len(have) >= 10 else 30)  # 第一次回補一個月
    rows, skip = [], 0
    while skip < 30000:
        got = gjson(MOA_VEG, params={"StartDate": roc(since), "EndDate": roc(today), "Market": "台北一", "$top": "3000", "$skip": str(skip)}, timeout=60)
        rows += got
        if len(got) < 3000:
            break
        skip += 3000
    agg = {}  # (日期, 品名) -> [金額, 量]
    for r in rows:
        if r.get("市場名稱") != "台北一":
            continue
        name = (r.get("作物名稱") or "").split("-")[0]
        p, v = num(r.get("平均價")), num(r.get("交易量"))
        if not p or not v:
            continue
        for key, label in VEG_BASKET:
            if name == key:
                d = r.get("交易日期") or ""
                m = re.match(r"(\d+)\.(\d+)\.(\d+)", d)
                if not m:
                    continue
                iso = f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
                a = agg.setdefault((iso, label), [0.0, 0.0])
                a[0] += p * v; a[1] += v
    for (iso, label), (amt, vol) in agg.items():
        hist_put("veg", label, iso, round(amt / vol, 1))
        hist_put("veg_vol", label, iso, round(vol))
    items, ratios = [], []
    for _, label in VEG_BASKET:
        h = HISTORY.get("veg", {}).get(label) or []
        if not h:
            continue
        vals = [v for _, v in h[-15:]]
        cur = vals[-1]
        base = sum(vals[:-1]) / len(vals[:-1]) if len(vals) > 1 else None
        chg = round(100 * (cur / base - 1), 1) if base else None
        if chg is not None:
            ratios.append(chg)
        items.append({"name": label, "price": cur, "date": h[-1][0], "prev": vals[-2] if len(vals) > 1 else None, "chg14": chg, "spark": vals})
    if not items:
        raise RuntimeError(f"veg: no basket rows ({len(rows)} rows)")
    idx = round(sum(ratios) / len(ratios), 1) if ratios else None
    if idx is not None:
        hist_put("veg_idx", "basket", max(i["date"] for i in items), idx)
    items.sort(key=lambda x: -(x["chg14"] or 0))
    return {"market": "台北一", "date": max(i["date"] for i in items), "index": idx, "items": items, "rows": len(rows)}


# ---------- 魚價（農業部漁產品交易行情：全台魚市場，近十個交易日） ----------
MOA_FISH = "https://data.moa.gov.tw/Service/OpenData/FromM/AquaticTransData.aspx"


def p_fish():
    rows = gjson(MOA_FISH, params={"IsTransData": "1", "UnitId": "039"}, timeout=120)
    agg, vol10 = {}, {}  # (日期, 魚) -> [金額, 量]；魚 -> 十日量
    for r in rows:
        name = (r.get("魚貨名稱") or "").strip()
        p, v = num(r.get("平均價")), num(r.get("交易量"))
        m = re.match(r"(\d{3})(\d{2})(\d{2})$", str(r.get("交易日期") or ""))
        # 冷凍大宗（鮪、鯊、下雜魚）多在漁港拍賣，跟餐桌價格無關，排除
        if not name or name.startswith("其他") or "凍" in name or "雜" in name or not p or not v or not m:
            continue
        iso = f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
        a = agg.setdefault((iso, name), [0.0, 0.0])
        a[0] += p * v; a[1] += v
        vol10[name] = vol10.get(name, 0) + v
    if not agg:
        raise RuntimeError(f"fish: no rows ({len(rows)})")
    top = [k for k, _ in sorted(vol10.items(), key=lambda kv: -kv[1])[:40]]  # 只存量大的，歷史檔才不會膨脹
    for (iso, name), (amt, vol) in agg.items():
        if name in top:
            hist_put("fish", name, iso, round(amt / vol, 1))
    basket = top[:16]
    items, ratios = [], []
    for name in basket:
        h = HISTORY.get("fish", {}).get(name) or []
        vals = [v for _, v in h[-15:]]
        if not vals:
            continue
        cur = vals[-1]
        base = sum(vals[:-1]) / len(vals[:-1]) if len(vals) > 1 else None
        chg = round(100 * (cur / base - 1), 1) if base else None
        if chg is not None:
            ratios.append(chg)
        items.append({"name": name, "price": cur, "date": h[-1][0], "prev": vals[-2] if len(vals) > 1 else None, "chg14": chg,
                      "spark": vals, "vol": round(vol10[name] / 1000, 1)})
    idx = round(sorted(ratios)[len(ratios) // 2], 1) if ratios else None  # 中位數：單一魚種暴漲暴跌不會拉歪
    date = max(i["date"] for i in items)
    if idx is not None:
        hist_put("fish_idx", "basket", date, idx)
    items.sort(key=lambda x: -(x["chg14"] or 0))
    return {"date": date, "index": idx, "items": items, "rows": len(rows), "src": "農業部資料開放平臺 · 漁產品交易行情"}


# ---------- 水果（同一個果菜批發資料源，台北一，量最大的 16 種） ----------
def p_fruit():
    today = NOW.astimezone(TPE).date()
    roc = lambda d: f"{d.year - 1911}.{d.month:02d}.{d.day:02d}"  # noqa: E731
    have = HISTORY.get("fruit", {}).get("香蕉") or []
    since = today - timedelta(days=4 if len(have) >= 10 else 30)
    rows, skip = [], 0
    while skip < 30000:
        got = gjson(MOA_VEG, params={"StartDate": roc(since), "EndDate": roc(today), "Market": "台北一", "$top": "3000", "$skip": str(skip)}, timeout=60)
        rows += got
        if len(got) < 3000:
            break
        skip += 3000
    agg, vol = {}, {}
    for r in rows:
        if r.get("種類代碼") != "N05" or r.get("市場名稱") != "台北一":
            continue
        name = (r.get("作物名稱") or "").split("-")[0]
        p, v = num(r.get("平均價")), num(r.get("交易量"))
        m = re.match(r"(\d+)\.(\d+)\.(\d+)", r.get("交易日期") or "")
        if not name or name == "其他" or not p or not v or not m:
            continue
        iso = f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
        a = agg.setdefault((iso, name), [0.0, 0.0]); a[0] += p * v; a[1] += v
        vol[name] = vol.get(name, 0) + v
    top = [k for k, _ in sorted(vol.items(), key=lambda kv: -kv[1])[:30]]
    for (iso, name), (amt, v) in agg.items():
        if name in top:
            hist_put("fruit", name, iso, round(amt / v, 1))
    items, ratios = [], []
    for name in top[:16]:
        h = HISTORY.get("fruit", {}).get(name) or []
        vals = [v for _, v in h[-15:]]
        if not vals:
            continue
        cur, base = vals[-1], (sum(vals[:-1]) / len(vals[:-1]) if len(vals) > 1 else None)
        chg = round(100 * (cur / base - 1), 1) if base else None
        if chg is not None:
            ratios.append(chg)
        items.append({"name": name, "price": cur, "date": h[-1][0], "prev": vals[-2] if len(vals) > 1 else None, "chg14": chg, "spark": vals})
    if not items:
        raise RuntimeError(f"fruit: no rows ({len(rows)})")
    idx = round(sorted(ratios)[len(ratios) // 2], 1) if ratios else None
    items.sort(key=lambda x: -(x["chg14"] or 0))
    return {"date": max(i["date"] for i in items), "index": idx, "items": items, "market": "台北一"}


# ---------- 肉蛋（農業部毛豬交易行情、家禽交易行情） ----------
def p_meat():
    out = []
    try:  # 毛豬：各市場依成交頭數加權
        rows = gjson("https://data.moa.gov.tw/Service/OpenData/FromM/AnimalTransData.aspx", params={"IsTransData": "1", "UnitId": "026"}, timeout=120)
        agg = {}
        for r in rows:
            m = re.match(r"(\d{3})(\d{2})(\d{2})$", str(r.get("交易日期") or ""))
            n_, p = num(r.get("成交頭數-總數")), num(r.get("成交頭數-平均價格"))
            if not m or not n_ or not p:
                continue
            iso = f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}"
            a = agg.setdefault(iso, [0.0, 0.0]); a[0] += p * n_; a[1] += n_
        for iso, (amt, n_) in agg.items():
            hist_put("meat", "毛豬", iso, round(amt / n_, 1))
    except Exception as e:  # noqa: BLE001
        log("pig", e)
    try:  # 白肉雞、雞蛋（元／台斤）
        rows = gjson("https://data.moa.gov.tw/Service/OpenData/FromM/PoultryTransBoiledChickenData.aspx", params={"IsTransData": "1", "UnitId": "056"}, timeout=120)
        for r in rows:
            d = (r.get("日期") or "").replace("/", "-")
            if not re.match(r"\d{4}-\d{2}-\d{2}$", d):
                continue
            for k, label in (("白肉雞(2.0Kg以上)", "白肉雞"), ("雞蛋(產地價)", "雞蛋產地價"), ("雞蛋(大運輸價)", "雞蛋批發價")):
                v = num(r.get(k))
                if v:
                    hist_put("meat", label, d, v)
    except Exception as e:  # noqa: BLE001
        log("poultry", e)
    units = {"毛豬": "元/公斤", "白肉雞": "元/台斤", "雞蛋產地價": "元/台斤", "雞蛋批發價": "元/台斤"}
    for label, unit in units.items():
        h = HISTORY.get("meat", {}).get(label) or []
        vals = [v for _, v in h[-15:]]
        if not vals:
            continue
        cur, base = vals[-1], (sum(vals[:-1]) / len(vals[:-1]) if len(vals) > 1 else None)
        out.append({"name": label, "unit": unit, "price": cur, "date": h[-1][0], "prev": vals[-2] if len(vals) > 1 else None,
                    "chg14": round(100 * (cur / base - 1), 1) if base else None, "spark": vals,
                    "yoy": next((round(100 * (cur / v - 1), 1) for d, v in reversed(h) if d <= (date_from(h[-1][0]) - timedelta(days=365)).isoformat()), None)})
    if not out:
        raise RuntimeError("meat: nothing")
    return {"date": max(i["date"] for i in out), "items": out}


def date_from(iso):
    return datetime.strptime(iso[:10], "%Y-%m-%d").date()


# ---------- 信用卡各類簽帳（聯合信用卡處理中心，金管會開放資料，2014 起每月） ----------
def p_cards():
    txt = get("https://www.nccc.com.tw/dataDownload/Gender/BANK_TWN_ALL_GD.CSV", timeout=90).content.decode("utf-8-sig", "ignore")
    agg = {}
    for row in csv.reader(io.StringIO(txt)):
        if len(row) < 6 or not row[0].isdigit():
            continue
        ym, cat, amt = row[0], row[2], num(row[5])
        if amt:
            agg.setdefault(cat, {}); agg[cat][ym] = agg[cat].get(ym, 0) + amt
    tot = {}
    for cat, s in agg.items():
        for ym, v in s.items():
            tot[ym] = tot.get(ym, 0) + v
    agg["總計"] = tot
    write_json(DATA / "cards_series.json", agg, separators=(",", ":"))  # 給預測帳本回測用
    last = max(tot)
    def yoy(s, ym):
        p = f"{int(ym[:4]) - 1}{ym[4:]}"
        return round(100 * (s[ym] / s[p] - 1), 1) if s.get(ym) and s.get(p) else None
    yms = sorted(tot)[-24:]
    rows = []
    for cat in ["總計", "食", "衣", "住", "行", "文教康樂", "百貨", "其他"]:
        s = agg.get(cat) or {}
        if last not in s:
            continue
        y3 = sorted(v for v in (yoy(s, m) for m in sorted(s)[-3:]) if v is not None)
        rows.append({"cat": cat, "amt": round(s[last] / 1e8, 1), "yoy": yoy(s, last), "yoy3": y3[len(y3) // 2] if y3 else None,  # 中位數，避開單月異常大額
                     "spark": [yoy(s, m) for m in yms if yoy(s, m) is not None]})
    t3 = next((r["yoy3"] for r in rows if r["cat"] == "總計"), None)
    for r in rows:  # 刷卡本身每年在長，所以看「比整體多長多少」才是真的變熱
        r["rel"] = round(r["yoy3"] - t3, 1) if r["yoy3"] is not None and t3 is not None and r["cat"] != "總計" else None
    errs = []
    counties, ec = [], []
    try:   # 各縣市（依持卡人帳單地址）：近 3 個月合計比去年同期，避開單月大額
        txt = get("https://www.nccc.com.tw/dataDownload/Billing%20Address/BANK_LCSUM_IDSUM_BA.CSV", timeout=90).content.decode("utf-8-sig", "ignore")
        cs = {}
        for row in csv.reader(io.StringIO(txt)):
            if len(row) < 5 or not row[0].isdigit() or row[1] not in CARD_AREA:
                continue
            a = num(row[4])
            if a:
                d = cs.setdefault(CARD_AREA[row[1]], {}).setdefault(row[2], {})
                d[row[0]] = d.get(row[0], 0) + a
        def s3(s, ym):
            return sum(s.get(_ym_add(ym, -i), 0) for i in range(3))
        for c, cats in cs.items():
            tot_c = {}
            for s in cats.values():
                for ym, v in s.items():
                    tot_c[ym] = tot_c.get(ym, 0) + v
            lc = max(tot_c)
            a, b = s3(tot_c, lc), s3(tot_c, _ym_add(lc, -12))
            if not b:
                continue
            cy = {k: round(100 * (s3(s, lc) / s3(s, _ym_add(lc, -12)) - 1), 1) for k, s in cats.items() if s3(s, _ym_add(lc, -12))}
            hot = max(cy.items(), key=lambda kv: kv[1]) if cy else None
            counties.append({"c": c, "amt": round(tot_c[lc] / 1e8, 1), "y3": round(100 * (a / b - 1), 1), "month": lc, "hot": list(hot) if hot else None, "cats": cy})
        counties.sort(key=lambda r: -r["y3"])
    except Exception as e:  # noqa: BLE001
        errs.append(f"縣市：{safe_err(e)}")
    try:   # 網購（信用卡付款的網路交易）各類別
        txt = get("https://www.nccc.com.tw/dataDownload/EC/BANK_EC_ALL.CSV", timeout=90).content.decode("utf-8-sig", "ignore")
        es = {}
        for row in csv.reader(io.StringIO(txt)):
            if len(row) < 5 or not row[0].isdigit():
                continue
            a = num(row[4])
            if a:
                es.setdefault(row[2], {})[row[0]] = es.setdefault(row[2], {}).get(row[0], 0) + a
        et = {}
        for s in es.values():
            for ym, v in s.items():
                et[ym] = et.get(ym, 0) + v
        es["總計"] = et
        le = max(et)
        for cat in ["總計", "食", "衣", "住", "行", "文教康樂", "百貨", "其他"]:
            s = es.get(cat) or {}
            if le in s:
                y3 = sorted(v for v in (yoy(s, m) for m in sorted(s)[-3:]) if v is not None)
                ec.append({"cat": cat, "amt": round(s[le] / 1e8, 1), "yoy": yoy(s, le), "yoy3": y3[len(y3) // 2] if y3 else None,
                           "share": round(100 * s[le] / (agg.get(cat) or {}).get(le, 0), 1) if (agg.get(cat) or {}).get(le) else None})
    except Exception as e:  # noqa: BLE001
        errs.append(f"網購：{safe_err(e)}")
    return {"month": f"{last[:4]}-{last[4:]}", "rows": rows, "counties": counties, "ec": ec, "errs": errs,
            "src": "聯合信用卡處理中心（金管會銀行局開放資料）：持卡人消費、各縣市依帳單地址、網路購物"}


CARD_AREA = {"63000000": "臺北市", "65000000": "新北市", "68000000": "桃園市", "66000000": "臺中市", "67000000": "臺南市", "64000000": "高雄市",
             "10002000": "宜蘭縣", "10004000": "新竹縣", "10005000": "苗栗縣", "10007000": "彰化縣", "10008000": "南投縣", "10009000": "雲林縣",
             "10010000": "嘉義縣", "10013000": "屏東縣", "10014000": "臺東縣", "10015000": "花蓮縣", "10016000": "澎湖縣", "10017000": "基隆市",
             "10018000": "新竹市", "10020000": "嘉義市", "09020000": "金門縣", "09007000": "連江縣"}


# ---------- 景氣轉向：國發會領先指標、經濟部外銷訂單 ----------
def p_lead():
    out, errs = {}, []
    try:
        meta = gjson("https://data.gov.tw/api/v2/rest/dataset/6099", timeout=60)["result"]
        u = next(d["resourceDownloadUrl"] for d in meta["distribution"] if d.get("resourceDownloadUrl"))
        z = zipfile.ZipFile(io.BytesIO(get(u, timeout=90).content))
        name = next(n for n in z.namelist() if n.startswith("景氣指標與燈號"))
        rows = list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig", "ignore"))))
        rows = [r for r in rows if re.match(r"\d{6}$", r.get("Date") or "")]
        lead = [(r["Date"], num(r.get("領先指標不含趨勢指數"))) for r in rows if num(r.get("領先指標不含趨勢指數"))]
        coin = [(r["Date"], num(r.get("同時指標不含趨勢指數"))) for r in rows if num(r.get("同時指標不含趨勢指數"))]
        sig = [(r["Date"], r.get("景氣對策信號"), num(r.get("景氣對策信號綜合分數"))) for r in rows if num(r.get("景氣對策信號綜合分數"))]
        streak = 0
        for i in range(len(lead) - 1, 0, -1):
            d = lead[i][1] - lead[i - 1][1]
            if streak == 0:
                streak = 1 if d > 0 else -1
            elif (d > 0) == (streak > 0):
                streak += 1 if streak > 0 else -1
            else:
                break
        write_json(DATA / "lead_series.json", {"lead": lead, "coin": coin}, separators=(",", ":"))  # 給預測帳本回測用
        out["lead"] = {"month": lead[-1][0], "value": round(lead[-1][1], 2), "chg": round(lead[-1][1] - lead[-2][1], 2), "streak": streak,
                       "spark": [round(v, 2) for _, v in lead[-36:]], "coin": [round(v, 2) for _, v in coin[-36:]],
                       "signal": sig[-1][1] if sig else None, "score": sig[-1][2] if sig else None, "scores": [s for _, _, s in sig[-24:]]}
    except Exception as e:  # noqa: BLE001
        errs.append(f"領先指標: {safe_err(e)}")
    try:
        txt = _moea_text("https://service.moea.gov.tw/EE520/opendata/b.csv", "moea_orders")
        s = {}
        for row in csv.reader(io.StringIO(txt)):
            if len(row) >= 3 and row[0] == "外銷訂單金額" and re.match(r"\d{5}$", row[1]):
                s[row[1]] = num(row[2])
        ks = sorted(s)
        def yoy(k):
            p = f"{int(k[:3]) - 1:03d}{k[3:]}"
            return round(100 * (s[k] / s[p] - 1), 1) if s.get(p) else None
        out["orders"] = {"month": f"{int(ks[-1][:3]) + 1911}-{ks[-1][3:]}", "value": s[ks[-1]], "yoy": yoy(ks[-1]),
                         "spark": [yoy(k) for k in ks[-24:] if yoy(k) is not None]}
    except Exception as e:  # noqa: BLE001
        errs.append(f"外銷訂單: {safe_err(e)}")
    try:  # FAO 全球糧價指數（CC BY-NC-SA 3.0 IGO，個人非商業使用可用、需標示出處）；檔名帶版本號，每次從頁面找
        pg = get("https://www.fao.org/worldfoodsituation/foodpricesindex/en/", timeout=60).text
        u = html_mod.unescape(re.search(r'href="([^"]+food_price_indices_data\.csv[^"]*)"', pg).group(1))
        rows = [r for r in csv.reader(io.StringIO(get(u, timeout=60).content.decode("utf-8-sig", "ignore"))) if r and re.match(r"\d{4}-\d{2}$", r[0])]
        cols = ["Food Price Index", "Meat", "Dairy", "Cereals", "Oils", "Sugar"]
        zh = {"Food Price Index": "總指數", "Meat": "肉", "Dairy": "乳製品", "Cereals": "穀物", "Oils": "油脂", "Sugar": "糖"}
        ser = {c: {r[0]: num(r[i + 1]) for r in rows if len(r) > i + 1 and num(r[i + 1])} for i, c in enumerate(cols)}
        last = max(ser["Food Price Index"])
        ly = f"{int(last[:4]) - 1}{last[4:]}"
        items = [{"name": zh[c], "value": ser[c].get(last), "yoy": round(100 * (ser[c][last] / ser[c][ly] - 1), 1) if ser[c].get(last) and ser[c].get(ly) else None,
                  "spark": [ser[c][k] for k in sorted(ser[c])[-24:]]} for c in cols]
        out["fao"] = {"month": last, "items": items}
    except Exception as e:  # noqa: BLE001
        errs.append(f"FAO 糧價: {safe_err(e)}")
    if not out:
        raise RuntimeError(f"lead: nothing {errs}")
    out["errs"] = errs
    return out


# ---------- 台北捷運各站進站人次（逐月 OD 檔，約 300MB／月，只在新月份出現時抓） ----------
METRO_STORE = DATA / "metro_months.json"


def _metro_month(url):
    tot = {}
    with S.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        first = True
        for raw in r.iter_lines():
            if first:
                first = False; continue
            parts = raw.decode("utf-8", "ignore").split(",")
            if len(parts) < 5:
                continue
            try:
                v = int(parts[4])
            except ValueError:
                continue
            if v:
                st = re.sub(r"^[A-Z]+", "", parts[2])
                tot[st] = tot.get(st, 0) + v
    return tot


def p_metro():
    try:
        store = json.loads(METRO_STORE.read_text(encoding="utf-8")) if METRO_STORE.exists() else {}
    except Exception:  # noqa: BLE001
        store = {}
    idx = get("https://data.taipei/api/dataset/63f31c7e-7fc3-418b-bd82-b95158755b4d/resource/eb481f58-1238-4cff-8caa-fa7bb20cb4f4/download", timeout=60)
    months = {}
    for row in csv.reader(io.StringIO(idx.content.decode("utf-8-sig", "ignore"))):
        if len(row) >= 4 and row[1].isdigit() and row[2].isdigit():
            months[f"{row[1]}-{int(row[2]):02d}"] = row[3]
    latest = max(months)
    ly = f"{int(latest[:4]) - 1}{latest[4:]}"
    fetched = 0
    for m in (latest, ly):
        if m not in store and m in months and fetched < 2:
            store[m] = _metro_month(months[m]); fetched += 1
            write_json(METRO_STORE, store, separators=(",", ":"))
    if latest not in store or ly not in store:
        raise RuntimeError("metro: months missing")
    cur, prev = store[latest], store[ly]
    rows = []
    for st, v in cur.items():
        p = prev.get(st)
        if p and p >= 150000:
            rows.append({"st": st, "n": v, "prev": p, "chg": round(100 * (v / p - 1), 1)})
    tc, tp = sum(cur.values()), sum(prev.values())
    rows.sort(key=lambda r: -r["chg"])
    newst = [st for st, v in cur.items() if st not in prev and v >= 50000]
    return {"month": latest, "total": tc, "total_chg": round(100 * (tc / tp - 1), 1) if tp else None,
            "up": rows[:10], "down": rows[-6:][::-1], "new": newst[:6], "n": len(rows)}


# ---------- 主題溫度計（維基百科逐月瀏覽量，2016 起；中文 vs 英文、日文看誰先動） ----------
WIKI_MAP = DATA / "wiki_map.json"
WIKI_SERIES = DATA / "wiki_series.json"


WIKI_UA = {"User-Agent": "intel-terminal/1.0 (personal research; https://github.com/v1endetta/intel-terminal)"}  # 維基媒體規定要寫清楚的 UA


def _wiki_api(params):
    for k in range(4):
        r = requests.get("https://zh.wikipedia.org/w/api.php", params=params, headers=WIKI_UA, timeout=40)
        if r.status_code == 429:
            time.sleep(5 * (k + 1)); continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def _wiki_pv(lang, title, end):
    t = requests.utils.quote(title.replace(" ", "_"), safe="")
    for k in range(4):
        r = requests.get(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{lang}.wikipedia/all-access/user/{t}/monthly/20160101/{end}",
                         headers=WIKI_UA, timeout=40)
        if r.status_code == 429:
            time.sleep(5 * (k + 1)); continue
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return [[i["timestamp"][:6], i["views"]] for i in r.json().get("items", [])]
    r.raise_for_status()


def _corr(a, b):
    n = len(a)
    if n < 12:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a) ** .5
    vb = sum((y - mb) ** 2 for y in b) ** .5
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb) if va and vb else None


_TWCC = None


def _tw(t):
    """簡體轉台灣繁體用語（維基條目標題常是簡體）。"""
    global _TWCC
    if not t:
        return t
    try:
        if _TWCC is None:
            from opencc import OpenCC
            _TWCC = OpenCC("s2twp")
        return _TWCC.convert(t)
    except Exception:  # noqa: BLE001
        return t


def p_wiki():
    cfg = json.loads((ROOT / "ops" / "wiki_topics.json").read_text(encoding="utf-8"))["topics"]
    try:
        mp = json.loads(WIKI_MAP.read_text(encoding="utf-8")) if WIKI_MAP.exists() else {}
    except Exception:  # noqa: BLE001
        mp = {}
    errs = []
    todo = [q for q, _ in cfg if not (q in mp and mp[q].get("at", "") >= (TODAY_TPE - timedelta(days=30)).isoformat())]
    if todo:  # 一次查全部（維基 API 一次最多 50 個標題）；英文、日文各查一次
        try:
            got = {}
            for lang in ("en", "ja"):
                j = _wiki_api({"action": "query", "titles": "|".join(todo[:50]), "prop": "langlinks", "lllang": lang, "lllimit": "500",
                               "redirects": "1", "converttitles": "1", "format": "json"})
                alias = {}
                for k in ("normalized", "converted", "redirects"):
                    for x in j["query"].get(k, []):
                        alias[x["from"]] = x["to"]
                for pg in j["query"]["pages"].values():
                    t = pg.get("title")
                    g_ = got.setdefault(t, {"missing": "missing" in pg})
                    for x in pg.get("langlinks", []):
                        g_[lang] = x["*"]
                time.sleep(1)
            for q in todo:
                t = q
                for _ in range(4):
                    t = alias.get(t, t)
                g_ = got.get(t)
                mp[q] = {"zh": None if (not g_ or g_["missing"]) else t, "en": (g_ or {}).get("en"), "ja": (g_ or {}).get("ja"), "at": TODAY_TPE.isoformat()}
        except Exception as e:  # noqa: BLE001
            errs.append(f"對應條目: {safe_err(e)}")
    write_json(WIKI_MAP, mp)
    end = (TODAY_TPE.replace(day=1) - timedelta(days=1)).strftime("%Y%m%d")
    series = {}
    for q, grp in cfg:
        m = mp.get(q) or {}
        if not m.get("zh"):
            continue
        s = {}
        for lang in ("zh", "en", "ja"):
            if m.get(lang):
                try:
                    s[lang] = _wiki_pv(lang, m[lang], end); time.sleep(0.4)
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{q}/{lang}: {safe_err(e)}")
        series[q] = s
    write_json(WIKI_SERIES, series, separators=(",", ":"))
    # 維基整體流量這幾年在掉（AI 摘要分走讀者），所以每個主題都除以該語言維基的總瀏覽量，看「占比」的變化才公平
    base = {}
    for lang in ("zh", "en", "ja"):
        try:
            r = requests.get(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/aggregate/{lang}.wikipedia/all-access/user/monthly/2016010100/{end}00",
                             headers=WIKI_UA, timeout=40)
            r.raise_for_status()
            base[lang] = {i["timestamp"][:6]: i["views"] for i in r.json().get("items", [])}
            time.sleep(0.4)
        except Exception as e:  # noqa: BLE001
            errs.append(f"總量 {lang}: {safe_err(e)}")
    def norm(lang, ser):
        b_ = base.get(lang) or {}
        return [[k, round(v / b_[k] * 1e7, 2)] for k, v in ser if b_.get(k)] if b_ else ser
    series = {q: {lang: norm(lang, ser) for lang, ser in s.items()} for q, s in series.items()}
    write_json(DATA / "wiki_norm.json", {"series": series, "young_cut": 0.15}, separators=(",", ":"))  # 給預測帳本回測用
    rows = []
    for q, grp in cfg:
        s = series.get(q) or {}
        zh = s.get("zh") or []
        if len(zh) < 27:
            continue
        v = [x[1] for x in zh]
        def yoy3(vals):
            return round(100 * (sum(vals[-3:]) / sum(vals[-15:-12]) - 1)) if len(vals) >= 15 and sum(vals[-15:-12]) > 0 else None
        g12 = round(100 * (sum(v[-12:]) / sum(v[-24:-12]) - 1)) if sum(v[-24:-12]) else None
        g12p = round(100 * (sum(v[-24:-12]) / sum(v[-36:-24]) - 1)) if len(v) >= 36 and sum(v[-36:-24]) else None
        now = sum(v[-3:]) / 3
        pk = max(range(len(v)), key=lambda i: v[i])
        ratio = now / v[pk] if v[pk] else 0
        y3 = yoy3(v)
        young = len(v) < 48 or sum(v[-48:-36]) < 0.15 * sum(v[-12:])  # 條目近幾年才建立或改名，早期幾乎沒流量，成長率會失真
        spiked = ratio < .5 and pk >= len(v) - 60 and v[pk] > 2 * (sum(v[max(0, pk - 36):max(1, pk - 24)]) / 12 or 1)
        foreign, lead = [], None
        for lang in ("en", "ja"):
            fv = [x[1] for x in (s.get(lang) or [])]
            if len(fv) < 27:
                continue
            fy = yoy3(fv)
            foreign.append({"lang": lang, "yoy3": fy})
            # 時間差：用年增率序列找「國外領先幾個月」相關最高
            zmap = dict(zh); fmap = {k: x for k, x in s[lang]}
            keys = sorted(set(zmap) & set(fmap))
            zy = {k: zmap[k] / zmap[p] - 1 for k in keys for p in [f"{int(k[:4]) - 1}{k[4:]}"] if zmap.get(p)}
            fyy = {k: fmap[k] / fmap[p] - 1 for k in keys for p in [f"{int(k[:4]) - 1}{k[4:]}"] if fmap.get(p)}
            kk = sorted(set(zy) & set(fyy))[-72:]
            best = None
            for L in range(1, 13):
                a = [fyy[kk[i - L]] for i in range(L, len(kk))]
                b = [zy[kk[i]] for i in range(L, len(kk))]
                r = _corr(a, b)
                if r is not None and r >= .5 and (best is None or r > best[1]):
                    best = (L, round(r, 2))
            if best and best[0] >= 2 and best[1] >= .6 and (lead is None or best[1] > lead["r"]):
                lead = {"lang": lang, "lag": best[0], "r": best[1]}
        abroad = False
        rows.append({"q": q, "title": _tw(mp[q]["zh"]), "grp": grp, "spiked": spiked, "young": young, "g12p": g12p, "yoy3": y3, "g12": g12,
                     "peak": zh[pk][0], "ratio": round(ratio, 2), "spark": v[-60:], "foreign": foreign, "lead": lead, "abroad": abroad,
                     "last": zh[-1][0]})
    if not rows:
        raise RuntimeError(f"wiki: nothing {errs[:3]}")
    # 不同主題一起比：用所有主題的中位數當基準，扣掉「維基整體被 AI 摘要分流」這種大家一起掉的效應
    med = lambda xs: sorted(xs)[len(xs) // 2] if xs else 0  # noqa: E731
    m3 = med([r["yoy3"] for r in rows if r["yoy3"] is not None and not r["young"]]); m12 = med([r["g12"] for r in rows if r["g12"] is not None and not r["young"]])
    m12p = med([r["g12p"] for r in rows if r["g12p"] is not None and not r["young"]])
    for r in rows:
        r["rel3"] = r["yoy3"] - m3 if r["yoy3"] is not None else None
        r["rel12"] = r["g12"] - m12 if r["g12"] is not None else None
        rel12p = r["g12p"] - m12p if r["g12p"] is not None else None
        if r["young"]:
            r["kind"] = "資料不足"
        elif r["rel3"] is not None and r["rel3"] >= 40 and r["ratio"] >= .6:
            r["kind"] = "新興加速"
        elif r["spiked"]:
            r["kind"] = "熱潮已退"
        elif r["rel12"] is not None and r["rel12"] >= 15 and (rel12p is None or rel12p > 0):
            r["kind"] = "長期上升"
        elif r["rel12"] is not None and r["rel12"] <= -15:
            r["kind"] = "退燒中"
        else:
            r["kind"] = "穩定"
    fmed = {lang: med([f["yoy3"] for r in rows for f in r["foreign"] if f["lang"] == lang and f["yoy3"] is not None]) for lang in ("en", "ja")}
    # 走勢線也除以「所有主題每月的中位數」，線往上＝比其他主題熱
    mon = {}
    for q in series:
        for k, v in (series[q].get("zh") or []):
            mon.setdefault(k, []).append(v)
    mmed = {k: med(v) for k, v in mon.items() if len(v) >= 10}
    for r in rows:
        zs = series[r["q"]]["zh"][-60:]
        r["spark"] = [round(v / mmed[k], 3) for k, v in zs if mmed.get(k)]
        for f in r["foreign"]:
            f["rel3"] = max(-99, min(300, f["yoy3"] - fmed[f["lang"]])) if f["yoy3"] is not None else None
        r["abroad"] = any((f["rel3"] or 0) >= 30 for f in r["foreign"]) and (r["rel3"] is None or r["rel3"] < 10)
    order = {"新興加速": 0, "長期上升": 1, "穩定": 3, "退燒中": 4, "熱潮已退": 5, "資料不足": 6}
    rows.sort(key=lambda r: (order[r["kind"]] - (1 if r["abroad"] else 0) * .5, -(r["yoy3"] or 0)))
    return {"rows": rows, "month": rows[0]["last"], "base3": m3, "base12": m12, "errs": errs[:5],
            "src": "維基百科逐月瀏覽量（Wikimedia Pageviews API，2016 起）· 每千萬次瀏覽中的占比，已扣掉維基整體流量下滑 · 中文維基＝全球中文讀者，台灣占大宗"}


# ---------- 科技前沿：開發者在裝什麼（PyPI、npm）、研究在追什麼（OpenAlex）、玩家在玩什麼（Steam） ----------
TECH_PYPI = ["openai", "anthropic", "google-genai", "langchain", "llama-index", "litellm", "mcp", "openai-agents", "pydantic-ai",
             "crewai", "browser-use", "transformers", "vllm", "ollama"]
TECH_NPM = ["ai", "openai", "@anthropic-ai/sdk", "@google/genai", "@modelcontextprotocol/sdk", "langchain", "@mastra/core", "next", "astro", "svelte"]
TECH_PAPERS = [("agentic AI", "AI 代理"), ("humanoid robot", "人形機器人"), ("GLP-1", "GLP-1"), ("solid-state battery", "固態電池"),
               ("quantum error correction", "量子糾錯"), ("small modular reactor", "小型核反應爐"), ("microplastics", "微塑膠"),
               ("longevity", "長壽"), ("digital twin", "數位分身"), ("brain-computer interface", "腦機介面"), ("perovskite solar", "鈣鈦礦太陽能"),
               ("gut microbiome", "腸道菌")]
TECH_UA = {"User-Agent": "intel-terminal/1.0 (personal research; https://github.com/v1endetta/intel-terminal)"}


def _dl_row(pkg, v):
    """下載量很吵（CI、機器人），用每日中位數比：近 28 天 vs 前 28 天、vs 三個月前。"""
    med = lambda xs: sorted(xs)[len(xs) // 2] if xs else 0  # noqa: E731
    a, b, c = med(v[-28:]), med(v[-56:-28]), med(v[-112:-84])
    return {"name": pkg, "day": a, "chg": round(100 * (a / b - 1), 1) if b else None, "chg90": round(100 * (a / c - 1), 1) if c else None,
            "spark": [med(v[i:i + 7]) for i in range(max(0, len(v) - 112), len(v) - 6, 7)]}


def p_tech2():
    out, errs = {}, []
    # PyPI：近 30 天 vs 前 30 天（不含鏡像站）
    rows = []
    for pkg in TECH_PYPI:
        try:
            r = requests.get(f"https://pypistats.org/api/packages/{pkg}/overall", params={"mirrors": "false"}, headers=TECH_UA, timeout=40)
            if r.status_code == 429:
                time.sleep(10); r = requests.get(f"https://pypistats.org/api/packages/{pkg}/overall", params={"mirrors": "false"}, headers=TECH_UA, timeout=40)
            r.raise_for_status()
            days = sorted((x["date"], x["downloads"]) for x in r.json().get("data", []) if x.get("category") == "without_mirrors")
            v = [d for _, d in days]
            if len(v) >= 112:
                rows.append(_dl_row(pkg, v))
            time.sleep(1.2)
        except Exception as e:  # noqa: BLE001
            errs.append(f"PyPI {pkg}: {safe_err(e)}")
    out["pypi"] = sorted(rows, key=lambda x: -(x["chg90"] if x["chg90"] is not None else -999))
    # npm：近 30 天 vs 前 30 天
    rows = []
    end = TODAY_TPE - timedelta(days=1); start = end - timedelta(days=125)
    for pkg in TECH_NPM:
        try:
            r = requests.get(f"https://api.npmjs.org/downloads/range/{start.isoformat()}:{end.isoformat()}/{pkg}", headers=TECH_UA, timeout=40)
            r.raise_for_status()
            v = [x["downloads"] for x in r.json().get("downloads", [])]
            if len(v) >= 112:
                rows.append(_dl_row(pkg, v))
            time.sleep(0.5)
        except Exception as e:  # noqa: BLE001
            errs.append(f"npm {pkg}: {safe_err(e)}")
    out["npm"] = sorted(rows, key=lambda x: -(x["chg90"] if x["chg90"] is not None else -999))
    # OpenAlex：近 12 個月 vs 前 12 個月論文數（標題與摘要）
    rows = []
    d0 = TODAY_TPE - timedelta(days=365); d1 = d0 - timedelta(days=365)
    for q, zh in TECH_PAPERS:
        try:
            def cnt(a, b):
                r = requests.get("https://api.openalex.org/works", params={"filter": f"title_and_abstract.search:{q},from_publication_date:{a},to_publication_date:{b}",
                                                                          "per-page": "1", "mailto": "intel-terminal@users.noreply.github.com"}, headers=TECH_UA, timeout=40)
                r.raise_for_status(); time.sleep(0.3)
                return r.json()["meta"]["count"]
            a = cnt(d0.isoformat(), TODAY_TPE.isoformat()); b = cnt(d1.isoformat(), (d0 - timedelta(days=1)).isoformat())
            rows.append({"name": zh, "q": q, "n12": a, "chg": round(100 * (a / b - 1), 1) if b else None})
        except Exception as e:  # noqa: BLE001
            errs.append(f"OpenAlex {q}: {safe_err(e)}")
    out["papers"] = sorted(rows, key=lambda x: -(x["chg"] or -999))
    # Steam：官方最多人玩排行（每天存一份，看誰在爬升）
    try:
        r = requests.get("https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/", headers=TECH_UA, timeout=40)
        r.raise_for_status()
        ranks = (r.json().get("response") or {}).get("ranks") or []
        names = {}
        try:
            names = json.loads((DATA / "steam_names.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            names = {}
        games = []
        for x in ranks[:20]:
            aid = str(x.get("appid"))
            if aid not in names:
                try:
                    d = requests.get("https://store.steampowered.com/api/appdetails", params={"appids": aid, "l": "tchinese", "filters": "basic"},
                                     headers=TECH_UA, timeout=30).json()
                    names[aid] = ((d.get(aid) or {}).get("data") or {}).get("name") or aid
                    time.sleep(1.5)
                except Exception:  # noqa: BLE001
                    names[aid] = aid
            peak = x.get("peak_in_game") or x.get("concurrent_in_game")
            hist_put("steam", aid, TODAY_TPE.isoformat(), peak)
            h = HISTORY.get("steam", {}).get(aid) or []
            prev = next((v for d, v in reversed(h) if d <= (TODAY_TPE - timedelta(days=7)).isoformat()), None)
            games.append({"name": names[aid], "rank": x.get("rank"), "peak": peak, "chg7": round(100 * (peak / prev - 1), 1) if prev and peak else None,
                          "last_rank": x.get("last_week_rank")})
        write_json(DATA / "steam_names.json", names)
        out["steam"] = games
    except Exception as e:  # noqa: BLE001
        errs.append(f"Steam: {safe_err(e)}")
    for k in ("pypi", "npm"):  # 整個平台的下載量會一起起伏（CI、鏡像、統計口徑），看「比同一組其他套件」才準
        xs = sorted(x["chg90"] for x in out.get(k, []) if x["chg90"] is not None)
        m = xs[len(xs) // 2] if xs else 0
        for x in out.get(k, []):
            x["rel90"] = round(x["chg90"] - m, 1) if x["chg90"] is not None else None
        out[k + "_base"] = m
        out[k] = sorted(out.get(k, []), key=lambda x: -(x["rel90"] if x["rel90"] is not None else -999))
    if not any(out.get(k) for k in ("pypi", "npm", "papers", "steam")):
        raise RuntimeError(f"tech2: nothing {errs[:3]}")
    out["errs"] = errs[:6]
    return out


# ---------- 農產品進口量（農業部，依貨品，每月；只涵蓋約 50 項主要農產品） ----------
def p_imports():
    base = "https://data.moa.gov.tw/service/opendata/agrstatUnit.aspx"
    s = {}
    for sk in range(0, 200000, 9999):
        js = gjson(base, params={"item_code": "GA0410", "dimension_group_code_1": "GA01", "dimension_group_code_2": "XX32", "IsTransData": "1",
                                 "UnitId": "634", "$top": "9999", "$skip": str(sk)}, timeout=120)
        for j in js or []:
            nm, d, v = j.get("dname1") or "", str(j.get("date") or ""), num(j.get("value"))
            if "刪除" in nm or not re.match(r"\d{5}$", d) or v is None:
                continue
            s.setdefault(nm, {}); s[nm][d] = s[nm].get(d, 0) + v  # 各國加總
        if not js or len(js) < 9999:
            break
    if not s:
        raise RuntimeError("imports: nothing")
    last = max(max(v) for v in s.values())
    def ym_add(ym, k):
        y, m = int(ym[:3]), int(ym[3:]) + k
        while m <= 0:
            y -= 1; m += 12
        while m > 12:
            y += 1; m -= 12
        return f"{y:03d}{m:02d}"
    cur = [ym_add(last, -i) for i in range(3)]
    prev = [ym_add(m, -12) for m in cur]
    rows = []
    for nm, ser in s.items():
        a, b = sum(ser.get(m, 0) for m in cur), sum(ser.get(m, 0) for m in prev)
        if a + b < 20000:  # 太小的品項（不到 20 公噸）不看
            continue
        label = re.sub(r"[，,]\s*(生鮮|冷藏|冷凍|鮮).*$", "", nm)
        label = re.sub(r"[（(][^）)]*[）)]", "", label)
        label = re.sub(r"[（(][^）)]*$", "", label).strip("，, ")[:16]
        rows.append({"name": label, "full": nm, "t": round(a / 1000, 1), "chg": round(100 * (a / b - 1), 1) if b else None,
                     "spark": [round(ser.get(ym_add(last, -i), 0) / 1000, 1) for i in range(23, -1, -1)]})
    rows.sort(key=lambda r: -(r["chg"] if r["chg"] is not None else 999))
    return {"month": f"{int(last[:3]) + 1911}-{last[3:]}", "window": "近 3 個月 vs 去年同期", "rows": rows, "n": len(s),
            "src": "農業部農產品進口貿易重量（CCC 代碼，各國加總）"}


# ---------- 預測帳本：把訊號寫成可驗證的預測，到期自動對答案；機率用歷史回測的命中率 ----------
LEDGER = DATA / "forecast_ledger.json"
LEDGER_RULES = {
    "wiki_up": ("熱潮還是趨勢", "升溫的主題 3 個月後仍比其他主題熱"),
    "wiki_down": ("熱潮還是趨勢", "退燒的主題 3 個月後仍比其他主題冷"),
    "wiki_abroad": ("國外先、台灣後", "國外在漲、台灣還沒的主題，6 個月內台灣也轉熱"),
    "cards_hot": ("品類起落", "上個月最熱的刷卡類別，下個月仍比整體熱"),
    "lead_up": ("景氣轉向", "領先指標連升 3 個月以上，3 個月後同時指標更高"),
    "lead_down": ("景氣轉向", "領先指標連降 3 個月以上，3 個月後同時指標更低"),
    "veg_revert": ("生活成本", "兩週內漲超過 20% 的菜，再兩週會回落"),
    "elect_fav": ("事件機率", "預測市場看好的候選人當選"),
    "house_mom": ("房市", "台北房價近半年漲跌超過 1%，再半年會同方向"),
    "house_vol": ("房市", "全台買賣棟數近 3 個月年增減超過 10%，台北房價下一個半年的漲幅跟著變快或變慢"),
    "mort_rate": ("房市", "購屋貸款利率 3 個月內升（降）0.05 個百分點以上，半年後全台買賣棟數的年增會比現在低（高）"),
    "biz_net": ("景氣轉向", "公司淨新設（新設減解散）近 3 個月比去年同期少（多）一成以上，3 個月後同時指標比現在低（高）"),
    "chain_gap": ("缺口會不會被填", "主題鏈判「缺口窗口」的主題，6 個月內新設店家年增比現在高（供給跟上）"),
    "chain_hot": ("缺口會不會被填", "主題鏈判「供給過熱」的主題，6 個月內新設店家年增比現在低（開始收）"),
    "credit_wide": ("錢往哪走", "高收益債利差一個月內從低檔跳到近 3 年前 30%，3 個月後台股比現在低"),
    "bounce_hi": ("企業壓力", "退票金額比率創 12 個月新高，3 個月後同時指標比現在低"),
    "furlough_up": ("企業壓力", "減班休息人數連兩期增加，3 個月後同時指標比現在低"),
    "dlead_turn": ("景氣轉向", "dalta 領先指標確認高點（低點），9 個月後同時指標比現在低（高）"),
    "thesis": ("論點追蹤", "每個論點寫一條可驗證的預測，到期日指標過門檻就算對；機率是設定論點時的信心，不是回測"),
}
LEDGER_NOBT = {"elect_fav", "chain_gap", "chain_hot", "credit_wide", "bounce_hi", "furlough_up", "dlead_turn", "thesis"}  # 沒有足夠歷史回測的規則：機率先給 50%，對過答案再說


def _ym_add(ym, k):  # ym = "YYYYMM"
    y, m = int(ym[:4]), int(ym[4:6]) + k
    while m > 12:
        y += 1; m -= 12
    while m <= 0:
        y -= 1; m += 12
    return f"{y}{m:02d}"


def _wiki_state(series, t):
    """在月份 t（YYYYMM）當下，每個主題的近 3 月年增、近 12 月成長、是否新條目；回傳 (rows, 中位數)。"""
    rows = {}
    for q, s in series.items():
        zh = {k: v for k, v in (s.get("zh") or []) if k <= t}
        ks = sorted(zh)
        if len(ks) < 48 or ks[-1] != t:
            continue
        v = [zh[k] for k in ks]
        if sum(v[-48:-36]) < 0.15 * sum(v[-12:]) or not sum(v[-15:-12]) or not sum(v[-24:-12]):
            continue
        rows[q] = {"y3": 100 * (sum(v[-3:]) / sum(v[-15:-12]) - 1), "g12": 100 * (sum(v[-12:]) / sum(v[-24:-12]) - 1)}
    if len(rows) < 8:
        return {}, 0, 0
    med = lambda xs: sorted(xs)[len(xs) // 2]  # noqa: E731
    return rows, med([r["y3"] for r in rows.values()]), med([r["g12"] for r in rows.values()])


def _backtests():
    bt = {}
    # 維基：升溫／退燒延續
    try:
        series = json.loads((DATA / "wiki_norm.json").read_text(encoding="utf-8"))["series"]
        months = sorted({k for s in series.values() for k, _ in (s.get("zh") or [])})
        up, dn = [0, 0], [0, 0]
        for t in months:
            t3 = _ym_add(t, 3)
            if t3 > months[-1]:
                break
            now, _, m12 = _wiki_state(series, t)
            later, l3, _ = _wiki_state(series, t3)
            for q, r in now.items():
                if q not in later:
                    continue
                rel_later = later[q]["y3"] - l3
                if r["g12"] - m12 >= 15:
                    up[1] += 1; up[0] += rel_later > 0
                elif r["g12"] - m12 <= -15:
                    dn[1] += 1; dn[0] += rel_later < 0
        bt["wiki_up"], bt["wiki_down"] = up, dn
        # 國外先：英文近 3 月年增比英文中位數高 30 以上、中文還沒熱 → 6 個月後中文比中位數熱
        ab = [0, 0]
        en_s = {q: dict(s.get("en") or []) for q, s in series.items()}
        for t in months:
            t6 = _ym_add(t, 6)
            if t6 > months[-1]:
                break
            now, n3, _ = _wiki_state(series, t)
            later, l3, _ = _wiki_state(series, t6)
            ey = {}
            for q in now:
                e = en_s.get(q) or {}
                a = sum(e.get(_ym_add(t, -i), 0) for i in range(3)); b = sum(e.get(_ym_add(t, -12 - i), 0) for i in range(3))
                if a and b:
                    ey[q] = 100 * (a / b - 1)
            if len(ey) < 8:
                continue
            em = sorted(ey.values())[len(ey) // 2]
            for q, y in ey.items():
                if y - em >= 30 and now[q]["y3"] - n3 < 10 and q in later:
                    ab[1] += 1; ab[0] += later[q]["y3"] - l3 > 0
        bt["wiki_abroad"] = ab
    except Exception as e:  # noqa: BLE001
        log("ledger bt wiki", e)
    # 信用卡：最熱類別下個月仍比整體熱
    try:
        agg = json.loads((DATA / "cards_series.json").read_text(encoding="utf-8"))
        tot = agg["總計"]; cats = [c for c in agg if c not in ("總計", "其他")]
        def rel(c, ym):
            p = f"{int(ym[:4]) - 1}{ym[4:]}"
            if not (agg[c].get(ym) and agg[c].get(p) and tot.get(ym) and tot.get(p)):
                return None
            return (agg[c][ym] / agg[c][p]) - (tot[ym] / tot[p])
        hc = [0, 0]
        for ym in sorted(tot):
            nx = _ym_add(ym, 1)
            rs = {c: rel(c, ym) for c in cats}
            rs = {c: v for c, v in rs.items() if v is not None}
            if not rs or nx not in tot:
                continue
            c = max(rs, key=rs.get); v = rel(c, nx)
            if v is not None:
                hc[1] += 1; hc[0] += v > 0
        bt["cards_hot"] = hc
    except Exception as e:  # noqa: BLE001
        log("ledger bt cards", e)
    # 領先指標
    try:
        ls = json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))
        lead = dict(ls["lead"]); coin = dict(ls["coin"]); ks = sorted(lead)
        u, d = [0, 0], [0, 0]
        for i in range(3, len(ks)):
            t = ks[i]; t3 = _ym_add(t, 3)
            if t3 not in coin or t not in coin:
                continue
            diffs = [lead[ks[j]] - lead[ks[j - 1]] for j in range(i - 2, i + 1)]
            if all(x > 0 for x in diffs):
                u[1] += 1; u[0] += coin[t3] > coin[t]
            elif all(x < 0 for x in diffs):
                d[1] += 1; d[0] += coin[t3] < coin[t]
        bt["lead_up"], bt["lead_down"] = u, d
    except Exception as e:  # noqa: BLE001
        log("ledger bt lead", e)
    # 菜價：兩週漲超過 20% 後再兩週回落
    vr = [0, 0]
    for label, h in (HISTORY.get("veg") or {}).items():
        dd = dict(h); ks = sorted(dd)
        for t in ks:
            t0 = (date_from(t) - timedelta(days=14)).isoformat(); t1 = (date_from(t) + timedelta(days=14)).isoformat()
            p0 = next((dd[k] for k in reversed(ks) if k <= t0), None); p1 = next((dd[k] for k in ks if k >= t1), None)
            if p0 and p1 and dd[t] / p0 - 1 >= .2 and (date_from(next(k for k in ks if k >= t1)) - date_from(t)).days <= 18:
                vr[1] += 1; vr[0] += p1 < dd[t]
    bt["veg_revert"] = vr
    # 房市：台北房價動能延續、買賣棟數領先房價
    try:
        hs = json.loads(HOUSE_SERIES.read_text(encoding="utf-8")); tpe, vol = hs["tpe"], hs["vol"]
        hm, hv = [0, 0], [0, 0]
        for t in sorted(tpe):
            a, b = tpe.get(_ym_add(t, -6)), tpe.get(_ym_add(t, 6))
            if not (a and b):
                continue
            d0 = tpe[t] / a - 1; d1 = b / tpe[t] - 1
            if abs(d0) >= .01:
                hm[1] += 1; hm[0] += (d1 > 0) == (d0 > 0)
            x = [vol.get(_ym_add(t, -i)) for i in range(3)]; y = [vol.get(_ym_add(t, -12 - i)) for i in range(3)]
            if all(x) and all(y):
                v = 100 * (sum(x) / sum(y) - 1)
                if v <= -10:
                    hv[1] += 1; hv[0] += d1 < d0
                elif v >= 10:
                    hv[1] += 1; hv[0] += d1 > d0
        bt["house_mom"], bt["house_vol"] = hm, hv
        mort = hs.get("mort") or {}
        mr = [0, 0]
        def vy3(t):
            x = [vol.get(_ym_add(t, -i)) for i in range(3)]; y = [vol.get(_ym_add(t, -12 - i)) for i in range(3)]
            return 100 * (sum(x) / sum(y) - 1) if all(x) and all(y) else None
        for t in sorted(mort):
            p3 = mort.get(_ym_add(t, -3)); v0, v6 = vy3(t), vy3(_ym_add(t, 6))
            if not p3 or v0 is None or v6 is None:
                continue
            dr = mort[t]["rate"] - p3["rate"]
            if dr >= .05:
                mr[1] += 1; mr[0] += v6 < v0
            elif dr <= -.05:
                mr[1] += 1; mr[0] += v6 > v0
        bt["mort_rate"] = mr
    except Exception as e:  # noqa: BLE001
        log("ledger bt house", e)
    try:
        bz = json.loads(BIZ_SERIES.read_text(encoding="utf-8")); coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"])
        bn = [0, 0]
        net3 = lambda t: sum((bz.get(_ym_add(t, -i)) or {}).get("new", 0) - (bz.get(_ym_add(t, -i)) or {}).get("close", 0) for i in range(3)) if all(bz.get(_ym_add(t, -i)) for i in range(3)) else None  # noqa: E731
        for t in sorted(bz):
            a, b = net3(t), net3(_ym_add(t, -12))
            if a is None or not b or t not in coin or _ym_add(t, 3) not in coin:
                continue
            ch = a / b - 1
            if ch <= -.1:
                bn[1] += 1; bn[0] += coin[_ym_add(t, 3)] < coin[t]
            elif ch >= .1:
                bn[1] += 1; bn[0] += coin[_ym_add(t, 3)] > coin[t]
        bt["biz_net"] = bn
    except Exception as e:  # noqa: BLE001
        log("ledger bt biz", e)
    return bt


def p_ledger():
    try:
        L = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else {}
    except Exception:  # noqa: BLE001
        L = {}
    preds = L.get("preds", [])
    today = TODAY_TPE.isoformat()
    # 1) 回測（每週一次）
    missing_bt = set(LEDGER_RULES) - LEDGER_NOBT - set(L.get("bt") or {})  # 新規則立刻補回測
    if not L.get("bt_at") or (date_from(today) - date_from(L["bt_at"])).days >= 7 or (missing_bt and L.get("bt_try") != today):
        L["bt_try"] = today
        L["bt"] = _backtests(); L["bt_at"] = today
    bt = L.get("bt", {})
    def prob(rule, default=.6):
        h, n = (bt.get(rule) or [0, 0])
        return round(min(.95, max(.05, h / n)), 2) if n >= 20 else default
    # 2) 對答案
    series = None
    try:
        series = json.loads((DATA / "wiki_norm.json").read_text(encoding="utf-8"))["series"]
    except Exception:  # noqa: BLE001
        pass
    for p in preds:
        if p["status"] != "open":
            continue
        try:
            r = p["rule"]
            if r in ("wiki_up", "wiki_down", "wiki_abroad") and series:
                due = p["due"].replace("-", "")
                rows, m3, _ = _wiki_state(series, due)
                if rows:
                    if p["subject"] not in rows:
                        p["status"] = "void"; p["actual"] = "資料不足"; continue
                    rel = rows[p["subject"]]["y3"] - m3
                    ok = rel > 0 if r != "wiki_down" else rel < 0
                    p.update(status="hit" if ok else "miss", actual=f"比基準 {rel:+.0f}", resolved=today)
            elif r == "cards_hot":
                agg = json.loads((DATA / "cards_series.json").read_text(encoding="utf-8"))
                due = p["due"].replace("-", ""); prv = f"{int(due[:4]) - 1}{due[4:]}"
                c, tot = agg.get(p["subject"], {}), agg["總計"]
                if c.get(due) and c.get(prv) and tot.get(due):
                    rel = 100 * ((c[due] / c[prv]) - (tot[due] / tot[prv]))
                    p.update(status="hit" if rel > 0 else "miss", actual=f"比整體 {rel:+.1f}", resolved=today)
            elif r in ("lead_up", "lead_down"):
                ls = json.loads((DATA / "lead_series.json").read_text(encoding="utf-8")); coin = dict(ls["coin"])
                due = p["due"].replace("-", ""); base = p["base"]
                if due in coin:
                    ok = coin[due] > base if r == "lead_up" else coin[due] < base
                    p.update(status="hit" if ok else "miss", actual=f"同時指標 {base:.2f} → {coin[due]:.2f}", resolved=today)
            elif r == "veg_revert":
                h = dict(HISTORY.get("veg", {}).get(p["subject"]) or [])
                later = [k for k in sorted(h) if k >= p["due"]]
                if later and (date_from(later[0]) - date_from(p["due"])).days <= 4:
                    v = h[later[0]]
                    p.update(status="hit" if v < p["base"] else "miss", actual=f"{p['base']} → {v} 元/公斤", resolved=today)
            elif r in ("house_mom", "house_vol"):
                tpe = json.loads(HOUSE_SERIES.read_text(encoding="utf-8"))["tpe"]; due = p["due"].replace("-", "")
                if due in tpe:
                    d1 = tpe[due] / p["base"] - 1
                    ok = (d1 > 0) == (p["dir"] > 0) if r == "house_mom" else (d1 < p["base_chg"]) == (p["dir"] < 0)
                    p.update(status="hit" if ok else "miss", actual=f"指數 {p['base']:.2f} → {tpe[due]:.2f}（半年 {100 * d1:+.1f}%）", resolved=today)
            elif r == "mort_rate":
                hs = json.loads(HOUSE_SERIES.read_text(encoding="utf-8")); vol = hs["vol"]; due = p["due"].replace("-", "")
                x = [vol.get(_ym_add(due, -i)) for i in range(3)]; y = [vol.get(_ym_add(due, -12 - i)) for i in range(3)]
                if all(x) and all(y):
                    v = 100 * (sum(x) / sum(y) - 1)
                    ok = v < p["base"] if p["dir"] > 0 else v > p["base"]
                    p.update(status="hit" if ok else "miss", actual=f"買賣棟數近 3 月年增 {p['base']:+.1f}% → {v:+.1f}%", resolved=today)
            elif r == "biz_net":
                coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); due = p["due"].replace("-", "")
                if due in coin:
                    ok = coin[due] < p["base"] if p["dir"] < 0 else coin[due] > p["base"]
                    p.update(status="hit" if ok else "miss", actual=f"同時指標 {p['base']:.2f} → {coin[due]:.2f}", resolved=today)
            elif r in ("chain_gap", "chain_hot") and today >= p["due"]:
                kw = next((x for x in ((RESULTS.get("voice") or {}).get("kw") or []) if x.get("k") == p["subject"]), {})
                v = (kw.get("supply") or {}).get("yoy")
                if v is not None:
                    ok = v > max(p["base"], 0) if r == "chain_gap" else v < p["base"]
                    p.update(status="hit" if ok else "miss", actual=f"新店年增 {p['base']:+.0f}% → {v:+.0f}%", resolved=today)
            elif r == "credit_wide" and today >= p["due"]:
                tx = [(d, v) for d, v in (HISTORY.get("taiex", {}).get("TAIEX") or []) if d >= p["due"]]
                if tx:
                    p.update(status="hit" if tx[0][1] < p["base"] else "miss", actual=f"加權指數 {p['base']:,.0f} → {tx[0][1]:,.0f}", resolved=today)
            elif r == "dlead_turn":
                coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); due = p["due"].replace("-", "")
                if due in coin:
                    ok = coin[due] < p["base"] if p["dir"] < 0 else coin[due] > p["base"]
                    p.update(status="hit" if ok else "miss", actual=f"同時指標 {p['base']:.2f} → {coin[due]:.2f}", resolved=today)
            elif r in ("bounce_hi", "furlough_up"):
                coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); due = p["due"].replace("-", "")
                if due in coin:
                    p.update(status="hit" if coin[due] < p["base"] else "miss", actual=f"同時指標 {p['base']:.2f} → {coin[due]:.2f}", resolved=today)
            elif r == "thesis":
                ser = HISTORY.get("thesis_m", {}).get(p["metric"]) or []
                nx = next(((d, v) for d, v in ser if d >= p["due"]), None)
                if nx:
                    v, t = nx[1], p["target"]
                    ok = {">": v > t, ">=": v >= t, "<": v < t, "<=": v <= t}[p["op"]]
                    p.update(status="hit" if ok else "miss", actual=f"{v:,.2f}（門檻 {p['op']} {t:,.2f}，{nx[0]}）", resolved=today)
            elif r == "elect_fav" and today >= p["due"]:
                ev = gjson("https://gamma-api.polymarket.com/events", params={"slug": p["slug"]}, timeout=30)
                ms = (ev[0] if ev else {}).get("markets") or []
                win = [m.get("groupItemTitle") for m in ms if m.get("closed") and (json.loads(m.get("outcomePrices") or "[0]")[0] in ("1", 1, "1.0"))]
                if win:
                    p.update(status="hit" if p["en"] in win else "miss", actual=f"當選：{win[0]}", resolved=today)
        except Exception as e:  # noqa: BLE001
            log("ledger resolve", p.get("id"), e)
    # 3) 每週寫新預測（同一規則同一對象還沒到期就不重寫）
    new_rules = set(LEDGER_RULES) - set(L.get("gen_rules") or [])  # 新加的規則不用等滿一週
    if not L.get("gen_at") or (date_from(today) - date_from(L["gen_at"])).days >= 7 or new_rules:
        open_keys = {(p["rule"], p["subject"]) for p in preds if p["status"] == "open"}
        new = []
        def add(rule, subject, text, due, **kw):
            if (rule, subject) in open_keys:
                return
            new.append({"id": f"{today}-{rule}-{len(preds) + len(new)}", "made": today, "rule": rule, "subject": subject, "text": text,
                        "prob": kw.pop("prob", None) or prob(rule), "due": due, "status": "open", **kw})
        W = RESULTS.get("wiki") or {}
        wm = str(W.get("month") or "")
        if wm:
            for r in (W.get("rows") or []):
                if r.get("kind") in ("長期上升", "新興加速"):
                    add("wiki_up", r["q"], f"「{r['q']}」到 {_ym_add(wm, 3)[:4]}/{_ym_add(wm, 3)[4:]} 仍比其他主題熱", f"{_ym_add(wm, 3)[:4]}-{_ym_add(wm, 3)[4:]}")
                elif r.get("kind") in ("退燒中", "熱潮已退"):
                    add("wiki_down", r["q"], f"「{r['q']}」到 {_ym_add(wm, 3)[:4]}/{_ym_add(wm, 3)[4:]} 仍比其他主題冷", f"{_ym_add(wm, 3)[:4]}-{_ym_add(wm, 3)[4:]}")
                if r.get("abroad"):
                    add("wiki_abroad", r["q"], f"「{r['q']}」國外先熱，台灣到 {_ym_add(wm, 6)[:4]}/{_ym_add(wm, 6)[4:]} 也會轉熱", f"{_ym_add(wm, 6)[:4]}-{_ym_add(wm, 6)[4:]}")
        C = RESULTS.get("cards") or {}
        cr = [r for r in (C.get("rows") or []) if r.get("rel") is not None and r["cat"] not in ("總計", "其他")]
        if cr and C.get("month"):
            top = max(cr, key=lambda r: r["rel"]); nx = _ym_add(C["month"].replace("-", ""), 1)
            add("cards_hot", top["cat"], f"刷卡「{top['cat']}」到 {nx[:4]}/{nx[4:]} 仍比整體熱", f"{nx[:4]}-{nx[4:]}")
        LD = (RESULTS.get("lead") or {}).get("lead") or {}
        if LD.get("streak") and abs(LD["streak"]) >= 3:
            try:
                ls = json.loads((DATA / "lead_series.json").read_text(encoding="utf-8")); coin = dict(ls["coin"]); m = max(coin)
                d3 = _ym_add(m, 3); rule = "lead_up" if LD["streak"] > 0 else "lead_down"
                add(rule, "景氣", f"同時指標到 {d3[:4]}/{d3[4:]} {'高於' if rule == 'lead_up' else '低於'}現在（{coin[m]:.2f}）", f"{d3[:4]}-{d3[4:]}", base=coin[m])
            except Exception as e:  # noqa: BLE001
                log("ledger lead gen", e)
        for it in ((RESULTS.get("veg") or {}).get("items") or []):
            if (it.get("chg14") or 0) >= 20:
                due = (date_from(it["date"]) + timedelta(days=14)).isoformat()
                add("veg_revert", it["name"], f"{it['name']}（{it['price']} 元）兩週後會比現在便宜", due, base=it["price"])
        for c in ((RESULTS.get("elect") or {}).get("cities") or []):
            if c.get("cands") and c.get("rel") != "幾乎沒交易":
                f = c["cands"][0]
                en = next((k for k, v in ELECT_NAMES.items() if v[0] == f["name"]), f["name"])
                slug = dict(ELECT_CITIES).get(c["city"])
                add("elect_fav", c["city"], f"{c['city']}市長：{f['name']} 當選", "2026-11-29", prob=round(f["p"] / 100, 2), en=en, slug=slug)
        HF = RESULTS.get("housefc") or {}
        if HF.get("tpe_month") and HF.get("tpe_6m") is not None:
            tm, d0 = HF["tpe_month"], HF["tpe_6m"]; du = _ym_add(tm, 6); dus = f"{du[:4]}/{du[4:]}"
            if abs(d0) >= 1:
                add("house_mom", "台北房價", f"台北房價指數到 {dus} {'高於' if d0 > 0 else '低於'}現在（{HF['tpe']:.2f}，近半年 {d0:+.1f}%）", f"{du[:4]}-{du[4:]}", base=HF["tpe"], dir=d0)
            vy = HF.get("vol_yoy3")
            if vy is not None and abs(vy) >= 10 and prob("house_vol") >= .5:  # 回測不到五成就不寫（量領先價在台北不成立時，帳本只留統計）
                add("house_vol", "台北房價", f"全台買賣棟數近 3 月 {vy:+.0f}%：台北房價到 {dus} 的半年漲幅{'低於' if vy < 0 else '高於'}前半年（{d0:+.1f}%）",
                    f"{du[:4]}-{du[4:]}", base=HF["tpe"], base_chg=d0 / 100, dir=vy)
        if HF.get("mort_month") and HF.get("mort_rate_d3") is not None and abs(HF["mort_rate_d3"]) >= .05 and HF.get("vol_yoy3") is not None and prob("mort_rate") >= .55:
            du = _ym_add(HF["vol_month"], 6); up = HF["mort_rate_d3"] > 0
            add("mort_rate", "買賣棟數", f"房貸利率 3 個月{'升' if up else '降'} {abs(HF['mort_rate_d3']):.2f} 個百分點：全台買賣棟數到 {du[:4]}/{du[4:]} 的年增{'低於' if up else '高於'}現在（{HF['vol_yoy3']:+.1f}%）",
                f"{du[:4]}-{du[4:]}", base=HF["vol_yoy3"], dir=HF["mort_rate_d3"])
        BZ = RESULTS.get("bizlife") or {}
        if BZ.get("net3_ly") and prob("biz_net") >= .55:
            ch = BZ["net3"] / BZ["net3_ly"] - 1
            try:
                coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); cm = max(coin)
                if abs(ch) >= .1:
                    du = _ym_add(cm, 3)
                    add("biz_net", "景氣", f"公司淨新設近 3 月比去年{'少' if ch < 0 else '多'} {abs(ch) * 100:.0f}%：同時指標到 {du[:4]}/{du[4:]} {'低於' if ch < 0 else '高於'}現在（{coin[cm]:.2f}）",
                        f"{du[:4]}-{du[4:]}", base=coin[cm], dir=ch)
            except Exception as e:  # noqa: BLE001
                log("ledger biz gen", e)
        d6 = (TODAY_TPE + timedelta(days=182)).isoformat()
        for r in ((RESULTS.get("chain") or {}).get("rows") or []):  # 還沒有歷史可回測：機率先給 50%，等對完答案再說
            sv = next((x.get("v") for x in r.get("stages") or [] if x.get("k") == "新店"), None)
            if sv is None:
                continue
            if r["verdict"] == "缺口窗口":
                add("chain_gap", r["k"], f"「{r['k']}」相關新店到 {d6[:7].replace('-', '/')} 年增高於現在（{sv:+.0f}%），供給會跟上", d6, base=sv, prob=0.5)
            elif r["verdict"] == "供給過熱":
                add("chain_hot", r["k"], f"「{r['k']}」相關新店到 {d6[:7].replace('-', '/')} 年增低於現在（{sv:+.0f}%），開始收", d6, base=sv, prob=0.5)
        preds += new
        if not new_rules or not L.get("gen_at") or (date_from(today) - date_from(L["gen_at"])).days >= 7:
            L["gen_at"] = today
        L["gen_rules"] = sorted(LEDGER_RULES)
    # 訊號型規則（利差、退票、減班）：每輪都檢查，訊號出現當天就寫，不等每週一次
    open_keys2 = {(p["rule"], p["subject"]) for p in preds if p["status"] == "open"}
    def add(rule, subject, text, due, **kw):
        if (rule, subject) in open_keys2:
            return
        open_keys2.add((rule, subject))
        preds.append({"id": f"{today}-{rule}-{len(preds)}", "made": today, "rule": rule, "subject": subject, "text": text,
                      "prob": kw.pop("prob", None) or prob(rule), "due": due, "status": "open", **kw})
    hy = next((x for x in ((RESULTS.get("credit") or {}).get("rows") or []) if x.get("id") == "BAMLH0A0HYM2"), None)
    tx = (HISTORY.get("taiex", {}).get("TAIEX") or [])
    if hy and tx and hy["pct"] >= 70 and hy["pct"] - hy["pct20"] >= 30:
        d3 = (TODAY_TPE + timedelta(days=91)).isoformat()
        add("credit_wide", "台股", f"高收益債利差一個月內從第 {hy['pct20']} 跳到第 {hy['pct']} 百分位：加權指數到 {d3[:10].replace('-', '/')} 低於現在（{tx[-1][1]:,.0f}）",
            d3, base=tx[-1][1], prob=0.5)
    ST = RESULTS.get("stress") or {}
    try:
        coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); cm = max(coin); du = _ym_add(cm, 3)
        if (ST.get("bounce") or {}).get("hi12"):
            add("bounce_hi", "景氣", f"退票金額比率創 12 個月新高（{ST['bounce']['month']}）：同時指標到 {du[:4]}/{du[4:]} 低於現在（{coin[cm]:.2f}）", f"{du[:4]}-{du[4:]}", base=coin[cm], prob=0.5)
        if (ST.get("furlough") or {}).get("up2"):
            add("furlough_up", "景氣", f"減班休息人數連兩期增加：同時指標到 {du[:4]}/{du[4:]} 低於現在（{coin[cm]:.2f}）", f"{du[:4]}-{du[4:]}", base=coin[cm], prob=0.5)
    except Exception as e:  # noqa: BLE001
        log("ledger stress gen", e)
    DL = RESULTS.get("dlead") or {}
    cf = DL.get("confirmed") or {}
    try:
        if cf.get("month") and (date_from(today) - date_from(cf["month"] + "-01")).days <= 240:   # 剛確認的轉折（高低點後 6～8 個月內）
            coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); cm = max(coin); du = _ym_add(cm, 9); up = cf["kind"] == "谷"
            th = DL.get("turn_hit") or {}
            add("dlead_turn", f"景氣{cf['kind']}{cf['month']}", f"dalta 領先指標確認{'低點' if up else '高點'}（{cf['month'].replace('-', '/')}）：同時指標到 {du[:4]}/{du[4:]} {'高於' if up else '低於'}現在（{coin[cm]:.2f}）",
                f"{du[:4]}-{du[4:]}", base=coin[cm], dir=1 if up else -1, prob=th.get("rate") if (th.get("n") or 0) >= 10 and th.get("rate") else 0.5)
    except Exception as e:  # noqa: BLE001
        log("ledger dlead gen", e)
    THESES_REV = "r2"   # 2026-10-17 Vin 審過推翻條件後改版：還沒到期的論點預測照新定義改寫（不算重寫）
    for tp in ((RESULTS.get("theses") or {}).get("preds") or []):   # 論點追蹤：每個論點一條，到期前不重寫
        old = next((p for p in preds if p["rule"] == "thesis" and p["subject"] == tp["tid"] and p["status"] == "open"), None)
        if old and old.get("rev") != THESES_REV:
            if old.get("metric") != tp["metric"] or old.get("op") != tp["op"] or (tp.get("fixed") and old.get("target") != tp["target"]):
                old.update(text=tp["text"], due=tp["due"], metric=tp["metric"], op=tp["op"], target=tp["target"], prob=tp["prob"])
            old["rev"] = THESES_REV
        add("thesis", tp["tid"], tp["text"], tp["due"], metric=tp["metric"], op=tp["op"], target=tp["target"], prob=tp["prob"], rev=THESES_REV)
    L["preds"] = preds[-600:]
    write_json(LEDGER, L)
    # 4) 統計
    stats = {}
    for rule, (cat, desc) in LEDGER_RULES.items():
        rs = [p for p in preds if p["rule"] == rule]
        done = [p for p in rs if p["status"] in ("hit", "miss")]
        brier = round(sum((p["prob"] - (1 if p["status"] == "hit" else 0)) ** 2 for p in done) / len(done), 3) if done else None
        h, n = bt.get(rule) or [0, 0]
        stats[rule] = {"cat": cat, "desc": desc, "open": sum(1 for p in rs if p["status"] == "open"), "done": len(done),
                       "hits": sum(1 for p in done if p["status"] == "hit"), "brier": brier, "bt_n": n, "bt_rate": round(h / n, 2) if n else None}
    done = [p for p in preds if p["status"] in ("hit", "miss")]
    opn = sorted([p for p in preds if p["status"] == "open"], key=lambda p: p["due"])
    return {"stats": stats, "open": opn[:40], "recent": sorted(done, key=lambda p: p.get("resolved", ""), reverse=True)[:12],
            "n_open": len(opn), "n_done": len(done), "n_hit": sum(1 for p in done if p["status"] == "hit"), "gen_at": L.get("gen_at"), "bt_at": L.get("bt_at")}


# ---------- 人口結構：內政部統計（出生、死亡、三段年齡、戶數，月） ----------
DEMO_SERIES = DATA / "demo_series.json"


def _moi_csv(funid, y0=101):
    """內政部統計查詢網 CSV（UTF-8）：回傳 {欄名: {YYYYMM: 值}}，只取「區域別總計」的欄。"""
    y1 = TODAY_TPE.year - 1911
    url = (f"https://statis.moi.gov.tw/micst/webMain.aspx?sys=220&kind=21&type=1&funid={funid}&cycle=41&outmode=12&utf=1"
           f"&compmode=0&outkind=1&ym={y0}01&ymt={y1}12&fldspc=0,30,")
    rows = list(csv.reader(io.StringIO(get(url, timeout=90).content.decode("utf-8-sig", "replace"))))
    head = rows[0]
    out = {h: {} for h in head[1:] if "區域別總計" in h}
    for r in rows[1:]:
        m = re.match(r"(\d+)年\s*(\d+)月", r[0] if r else "")
        if not m:
            continue
        ym = f"{int(m.group(1)) + 1911}{int(m.group(2)):02d}"
        for h, v in zip(head[1:], r[1:]):
            if h in out:
                try:
                    out[h][ym] = float(v.replace(",", ""))
                except ValueError:
                    pass
    return out


def p_demo():
    b = _moi_csv("c0120103"); d = _moi_csv("c0120201"); a = _moi_csv("c0110201"); hh = _moi_csv("c0110101")
    pick = lambda D, key: next((v for k, v in D.items() if k.startswith(key)), {})  # noqa: E731
    births, deaths = pick(b, "出生人數/"), pick(d, "死亡人數/")
    pop, old, young = pick(a, "人口數/"), pick(a, "老年人口"), pick(a, "幼年人口")
    hhs, hsz = pick(hh, "戶數"), pick(hh, "戶量")
    if len(births) < 24 or len(pop) < 24:
        raise RuntimeError(f"demo: 資料太短 births={len(births)} pop={len(pop)}")
    write_json(DEMO_SERIES, {"births": births, "deaths": deaths, "pop": pop, "old": old, "young": young, "hh": hhs, "hsz": hsz}, separators=(",", ":"))
    m = max(births)
    def y3(s, t=m):
        a_ = [s.get(_ym_add(t, -i)) for i in range(3)]; b_ = [s.get(_ym_add(t, -12 - i)) for i in range(3)]
        return round(100 * (sum(a_) / sum(b_) - 1), 1) if all(a_) and all(b_) else None
    share = lambda t: round(100 * old[t] / pop[t], 2) if old.get(t) and pop.get(t) else None  # noqa: E731
    ks = sorted(births)[-36:]
    return {"month": m, "births": births[m], "births_y3": y3(births), "deaths": deaths.get(m), "deaths_y3": y3(deaths),
            "natural": (births[m] - deaths[m]) if deaths.get(m) else None,
            "natural_12": round(sum(births.get(_ym_add(m, -i), 0) - deaths.get(_ym_add(m, -i), 0) for i in range(12))),
            "pop": pop.get(m), "pop_chg12": round(pop[m] - pop[_ym_add(m, -12)]) if pop.get(m) and pop.get(_ym_add(m, -12)) else None,
            "old_share": share(m), "old_share_12": share(_ym_add(m, -12)), "young_share": round(100 * young[m] / pop[m], 2) if young.get(m) and pop.get(m) else None,
            "hh": hhs.get(m), "hh_y": round(100 * (hhs[m] / hhs[_ym_add(m, -12)] - 1), 2) if hhs.get(m) and hhs.get(_ym_add(m, -12)) else None, "hsz": hsz.get(m),
            "births_spark": [births[k] for k in ks], "deaths_spark": [deaths.get(k) for k in ks],
            "src": "內政部統計查詢網（出生、死亡、三段年齡人口、戶數，月）"}


# ---------- 公司開關：經濟部商工（公司新設與解散撤銷廢止，月；分行業只給最近兩個月，逐月累積） ----------
BIZ_IND = DATA / "biz_industry.json"
BIZ_SERIES = DATA / "biz_series.json"


def _gcis_dist(ds):
    meta = gjson(f"https://data.gov.tw/api/v2/rest/dataset/{ds}", timeout=40)["result"]
    return [(x.get("resourceDescription") or "", x.get("resourceDownloadUrl")) for x in meta.get("distribution") or [] if x.get("resourceDownloadUrl")]


def _gcis_get(url):
    for k in range(3):  # 商工主機偶爾 504
        try:
            return get(url, timeout=60).content.decode("utf-8-sig", "replace")
        except Exception:  # noqa: BLE001
            if k == 2:
                raise
            time.sleep(5 * (k + 1))


BIRTH_CACHE = DATA / "births_towns.json"


def p_births():
    """各鄉鎮每月出生登記（內政部戶政司，出生登記子女從姓統計，加總所有從姓方式＝出生數）。
    每輪補 4 個沒抓過的月份，留 25 個月；算最近 12 個月合計、比前 12 個月。"""
    cache = {}
    if BIRTH_CACHE.exists():
        try:
            cache = json.loads(BIRTH_CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    j = gjson("https://data.gov.tw/api/v2/rest/dataset/157994", timeout=40)
    dist = {}
    for d in (j.get("result") or {}).get("distribution") or []:
        m = re.match(r"(\d{3})(\d{2})", d.get("resourceDescription") or "")
        u = d.get("resourceDownloadUrl")
        if m and u:
            dist[f"{int(m.group(1)) + 1911}{m.group(2)}"] = u
    want = sorted(dist)[-25:]
    errs, got = [], 0
    for ym in sorted((k for k in want if k not in cache), reverse=True)[:4]:
        try:
            rows = list(csv.reader(io.StringIO(get(dist[ym], timeout=60).content.decode("utf-8-sig", "replace"))))
            t = {}
            for r in rows[1:]:
                if len(r) >= 6 and re.fullmatch(r"\d{8}", r[1] or ""):
                    k = (r[2] or "").strip().replace("台", "臺")
                    t[k] = t.get(k, 0) + int(num(r[5]) or 0)
            if len(t) > 300:
                cache[ym] = t; got += 1
            else:
                errs.append(f"{ym}: 只有 {len(t)} 區")
        except Exception as e:  # noqa: BLE001
            errs.append(f"{ym}: {safe_err(e)}")
    cache = {k: v for k, v in cache.items() if k in want}
    write_json(BIRTH_CACHE, cache, separators=(",", ":"))
    ks = sorted(cache)
    if not ks:
        raise RuntimeError("births: no months " + "; ".join(errs[:3]))
    last = ks[-1]
    cur = [k for k in ks if k > _ym_add(last, -12)]
    prv = [k for k in ks if _ym_add(last, -24) < k <= _ym_add(last, -12)]
    towns = []
    for key in cache[last]:
        c, tn = key[:3], key[3:]
        if c not in TW_COUNTIES or not tn:
            continue
        a = sum(cache[k].get(key, 0) for k in cur)
        b = sum(cache[k].get(key, 0) for k in prv) if len(prv) == len(cur) else None
        towns.append([c, tn, a, b, cache[last].get(key, 0)])
    towns.sort(key=lambda r: -r[2])
    return {"month": last, "n_months": len(cur), "prev_ok": len(prv) == len(cur), "towns": towns, "have": len(ks), "errs": errs,
            "src": "內政部戶政司 出生登記統計（鄉鎮市區，每月；依登記地，不是出生醫院所在地）"}


def p_permits():
    """建造執照與使用執照（內政部統計查詢網，月）：全台件數、樓地板面積，依用途分。
    建照＝未來一兩年要蓋的量（供給領先指標），使照＝蓋好可以交屋的量。"""
    out, errs = {"month": None, "build": [], "use": []}, []
    for key, fid in (("build", "c0850101"), ("use", "c0850201")):
        try:
            D = _moi_csv(fid, y0=TODAY_TPE.year - 1911 - 4)
            for h, s in D.items():
                if not s:
                    continue
                last = max(s)
                def s3(ym):
                    vs = [s.get(_ym_add(ym, -i)) for i in range(3)]
                    return sum(vs) if all(v is not None for v in vs) else None
                a, b = s3(last), s3(_ym_add(last, -12))
                out[key].append({"h": h.replace("/ 區域別總計", "").strip(), "month": last, "v": s[last], "y3": round(100 * (a / b - 1), 1) if a is not None and b else None,
                                 "spark": [s.get(k) for k in sorted(s)[-36:]]})
                out["month"] = max(out["month"] or "", last)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{key}: {safe_err(e)}")
    if not out["build"] and not out["use"]:
        raise RuntimeError("permits: " + "; ".join(errs))
    return {**out, "errs": errs, "src": "內政部統計查詢網（國土管理署 建造執照、使用執照統計，月）"}


def _gov_csv(ds):
    """data.gov.tw 資料集第一個下載檔 → list of rows（自動判斷 UTF-8／Big5）。"""
    j = gjson(f"https://data.gov.tw/api/v2/rest/dataset/{ds}", timeout=40)
    u = next(d.get("resourceDownloadUrl") for d in (j.get("result") or {}).get("distribution") or [] if d.get("resourceDownloadUrl"))
    b = get(u, timeout=90).content
    for enc in ("utf-8-sig", "cp950"):
        try:
            return list(csv.reader(io.StringIO(b.decode(enc))))
        except UnicodeDecodeError:
            continue
    return list(csv.reader(io.StringIO(b.decode("utf-8", "replace"))))


def p_renewal():
    """都市更新：國土署全國民間都更案（核定日期）＋新北每月核定清單（比全國新）＋台中審議中案件。
    重建案＝舊屋拆掉、幾年後新屋交屋，跟預售屋一樣是未來裝修與換設備需求的預告。"""
    errs, cases = [], []
    try:
        rows = _gov_csv(8201)
        hd = [h.strip() for h in rows[0]]
        ix = {k: hd.index(k) for k in ("處理方式", "縣市", "鄉鎮市區", "案名", "實施者", "事業計畫核定日期") if k in hd}
        ia = next((i for i, h in enumerate(hd) if "面積" in h), None)
        for r in rows[1:]:
            g = lambda k: (r[ix[k]].strip() if k in ix and ix[k] < len(r) else "")
            m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})", g("事業計畫核定日期"))
            if not m or not g("縣市"):
                continue
            cases.append({"c": g("縣市").replace("台", "臺"), "t": g("鄉鎮市區"), "name": g("案名")[:60], "by": g("實施者")[:30], "kind": g("處理方式"),
                          "d": f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", "area": num(r[ia]) if ia is not None and ia < len(r) else None})
    except Exception as e:  # noqa: BLE001
        errs.append(f"全國：{safe_err(e)}")
    nat_max = max((c["d"] for c in cases), default="")
    try:   # 新北：每月更新，補全國清單之後核定的案子
        for r in _gov_csv(122883)[1:]:
            if len(r) < 5:
                continue
            m = re.search(r"(\d{2,3})\.(\d{1,2})\.(\d{1,2})", r[4])
            if not m:
                continue
            d = f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            if d > nat_max:
                cases.append({"c": "新北市", "t": r[2].strip() + ("區" if not r[2].strip().endswith(("區", "市", "鎮", "鄉")) else ""), "name": r[3].strip()[:60],
                              "by": "", "kind": "重建", "d": d, "area": None})
    except Exception as e:  # noqa: BLE001
        errs.append(f"新北：{safe_err(e)}")
    pending = {}
    try:   # 台中：報核審議中、已審定未核定
        for r in _gov_csv(83957)[1:]:
            if len(r) >= 6 and r[3].strip():
                pending.setdefault("臺中市" + r[3].strip(), []).append([r[4].strip()[:60], r[5].strip()])
    except Exception as e:  # noqa: BLE001
        errs.append(f"台中：{safe_err(e)}")
    if not cases:
        raise RuntimeError("renewal: " + "; ".join(errs))
    cut = (TODAY_TPE - timedelta(days=3 * 365)).isoformat()
    towns = {}
    for c in cases:
        if "重建" not in c["kind"]:
            continue
        k = c["c"] + c["t"]
        x = towns.setdefault(k, [0, 0, None])
        x[1] += 1
        if c["d"] >= cut:
            x[0] += 1
        if not x[2] or c["d"] > x[2][2]:
            x[2] = [c["name"], c["by"], c["d"]]
    recent = sorted([c for c in cases if "重建" in c["kind"] and c["d"] >= cut], key=lambda c: c["d"], reverse=True)
    by_c = {}
    for c in recent:
        by_c[c["c"]] = by_c.get(c["c"], 0) + 1
    return {"asof": max(c["d"] for c in cases), "nat_asof": nat_max, "n": len(cases), "n_recent": len(recent), "counties": by_c,
            "towns": {k: v for k, v in towns.items()}, "pending": pending, "recent": [[c["c"], c["t"], c["name"], c["by"], c["d"]] for c in recent[:40]],
            "errs": errs, "src": "內政部國土管理署 民間都更事業（事業計畫核定日期）、新北市都市更新核定成果（每月）、臺中市都市更新辦理進度"}


def p_cars():
    """新車領牌數（交通部公路局，月）：自用小客車、機車，近 3 個月合計比去年同期。"""
    txt = get("https://www.thb.gov.tw/Common/ThbOpenDataService.ashx?SN=517&format=4&rel=156232", timeout=60).content
    for enc in ("utf-8-sig", "cp950"):
        try:
            txt = txt.decode(enc); break
        except UnicodeDecodeError:
            continue
    if isinstance(txt, bytes):
        txt = txt.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(txt)))
    hd = [h.strip() for h in rows[0]]
    cols = {"car": "小客車/自用", "moto": "機車", "lease": "小客車/營業/租賃", "truck": "小貨車"}
    ix = {k: hd.index(v) for k, v in cols.items() if v in hd}
    ser = {k: {} for k in ix}
    for r in rows[1:]:
        m = re.match(r"(\d{2,3})年\s*(\d{1,2})月", (r[0] if r else "").strip())
        if not m:
            continue
        ym = f"{int(m.group(1)) + 1911}{int(m.group(2)):02d}"
        for k, i in ix.items():
            v = num(r[i]) if i < len(r) else None
            if v is not None:
                ser[k][ym] = v
    if not ser.get("car"):
        raise RuntimeError(f"cars: 欄位 {hd[:8]}")
    last = max(ser["car"])
    def s3(s, ym):
        return sum(s.get(_ym_add(ym, -i), 0) for i in range(3))
    out = {}
    for k, s in ser.items():
        if last not in s:
            continue
        a, b = s3(s, last), s3(s, _ym_add(last, -12))
        out[k] = {"v": s[last], "yoy": round(100 * (s[last] / s[_ym_add(last, -12)] - 1), 1) if s.get(_ym_add(last, -12)) else None,
                  "y3": round(100 * (a / b - 1), 1) if b else None, "spark": [s.get(m) for m in sorted(s)[-25:]]}
    return {"month": last, **out, "src": "交通部公路局 新車領牌數（月）"}


def p_bizlife():
    tot = {}
    for _, u in _gcis_dist(29237)[:1]:
        for r in csv.DictReader(io.StringIO(_gcis_get(u))):
            ym = str(r.get("年月別") or "").strip()
            if re.fullmatch(r"\d{5}", ym):
                try:
                    tot[f"{int(ym[:3]) + 1911}{ym[3:]}"] = {"new": int(r["新設立家數"]), "close": int(r["解撤廢家數"]), "stock": int(r["本月底現有家數"])}
                except (KeyError, ValueError):
                    pass
    if len(tot) < 36:
        raise RuntimeError(f"bizlife: 只有 {len(tot)} 個月")
    write_json(BIZ_SERIES, tot, separators=(",", ":"))
    try:
        ind = json.loads(BIZ_IND.read_text(encoding="utf-8")) if BIZ_IND.exists() else {}
    except Exception:  # noqa: BLE001
        ind = {}
    errs = []
    try:
        for desc, u in _gcis_dist(9347):
            m = re.search(r"(\d{4})年(\d{2})月", desc)
            if not m:
                continue
            ym = m.group(1) + m.group(2)
            rows = {}
            for r in csv.reader(io.StringIO(_gcis_get(u))):
                if len(r) < 7 or r[0] == "行業別":
                    continue
                name = r[0]; lvl = (len(name) - len(name.lstrip())) // 2
                try:
                    rows[name.strip()] = {"lvl": lvl, "new": int(r[3]), "close": int(r[5]), "stock": int(r[15]) if len(r) > 15 else None}
                except ValueError:
                    pass
            if rows:
                ind[ym] = rows
        write_json(BIZ_IND, dict(sorted(ind.items())[-36:]), separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        errs.append(f"分行業：{safe_err(e)}")
    m = max(tot)
    def s3(key, t=m):
        return sum(tot.get(_ym_add(t, -i), {}).get(key, 0) for i in range(3))
    def y3(key):
        a, b = s3(key), s3(key, _ym_add(m, -12))
        return round(100 * (a / b - 1), 1) if b else None
    im = max(ind) if ind else None
    inds = []
    if im:
        for nm, r in ind[im].items():
            if nm == "總計" or r["lvl"] < 2:
                continue  # lvl 2＝大類（農林漁牧、製造業…），lvl 3＝中類
            p = ind.get(_ym_add(im, -1), {}).get(nm) or {}
            inds.append({"name": nm, "lvl": r["lvl"], "new": r["new"], "close": r["close"], "net": r["new"] - r["close"],
                         "stock": r.get("stock"), "net_prev": (p.get("new", 0) - p.get("close", 0)) if p else None})
    ks = sorted(tot)[-36:]
    return {"month": m, "new": tot[m]["new"], "close": tot[m]["close"], "stock": tot[m]["stock"],
            "new_y3": y3("new"), "close_y3": y3("close"), "net3": s3("new") - s3("close"), "net3_ly": s3("new", _ym_add(m, -12)) - s3("close", _ym_add(m, -12)),
            "new_spark": [tot[k]["new"] for k in ks], "close_spark": [tot[k]["close"] for k in ks], "ind_month": im,
            "ind_major": sorted([x for x in inds if x["lvl"] == 2 and x["name"] not in ("未分類",) and (x["new"] or x["close"])], key=lambda x: -x["net"]),
            "ind_mfg": sorted([x for x in inds if x["lvl"] >= 3], key=lambda x: -x["net"]),  # 只有製造業有拆中類
            "errs": errs, "src": "經濟部商工行政資料開放平臺（公司登記統計表、按行業別異動）"}


# ---------- 房市動能：全台建物買賣移轉棟數（內政部，月）＋ 台北市住宅價格月指數（北市地政局）——給預測帳本回測用 ----------
HOUSE_SERIES = DATA / "house_series.json"
HOUSE_CITIES = ["臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市", "新竹縣", "新竹市"]


def _mort_summary(mort, mbal):
    if not mort:
        return {}
    mm = max(mort)
    a3 = sum(mort.get(_ym_add(mm, -i), {}).get("amt", 0) for i in range(3)); b3 = sum(mort.get(_ym_add(mm, -12 - i), {}).get("amt", 0) for i in range(3))
    r3 = mort.get(_ym_add(mm, -3), {}).get("rate")
    bm = max(mbal) if mbal else None
    ks = sorted(mort)[-36:]
    return {"mort_month": mm, "mort_amt": mort[mm]["amt"], "mort_amt_y3": round(100 * (a3 / b3 - 1), 1) if b3 else None,
            "mort_rate": mort[mm]["rate"], "mort_rate_d3": round(mort[mm]["rate"] - r3, 3) if r3 else None,
            "mort_spark": [mort[k]["amt"] for k in ks], "rate_spark": [mort[k]["rate"] for k in ks],
            "mbal_month": bm, "mbal": mbal[bm]["bal"] if bm else None, "mbal_yoy": mbal[bm]["yoy"] if bm else None}


def p_housefc():
    y0 = TODAY_TPE.year - 1911
    url = ("https://statis.moi.gov.tw/micst/webMain.aspx?sys=220&kind=21&type=1&funid=c0510302&cycle=41&outmode=12&utf=1&compmode=0&outkind=3&fldlst=11"
           f"&codspc0=0,2,3,2,6,1,9,1,12,1,15,16,&codspc1=0,14,&ym=10101&ymt={y0}12")
    txt = get(url, timeout=120).content.decode("utf-8-sig", "replace")
    vol, city = {}, {}
    for m in re.finditer(r'"(\d+)年\s*(\d+)月/\s*([^/]+?)/\s*買賣",(-|\d+),', txt):
        ym = f"{int(m.group(1)) + 1911}{int(m.group(2)):02d}"; area = m.group(3).strip(); v = m.group(4)
        if not v.isdigit():
            continue
        if area == "區域別總計":
            vol[ym] = int(v)
        elif area in HOUSE_CITIES:
            city.setdefault(area, {})[ym] = int(v)
    if len(vol) < 60:
        raise RuntimeError(f"housefc: 買賣棟數只有 {len(vol)} 個月")
    rb = get("https://data.taipei/api/dataset/ce4ea2c6-6334-44f8-945a-5705492b187d/resource/02c7bb70-2113-4daf-81d3-5c14b9ae26df/download", timeout=60).content
    raw = rb.decode("utf-8-sig", "replace")
    if "全市" not in raw:   # 2026-10 起改成 Big5 編碼
        raw = rb.decode("cp950", "replace")
    tpe = {}
    for row in csv.reader(io.StringIO(raw)):
        if len(row) > 2 and row[0] == "全市" and re.match(r"\d+/\d+$", row[1]):
            yy, mm = row[1].split("/")
            try:
                tpe[f"{int(yy) + 1911}{int(mm):02d}"] = float(row[2])
            except ValueError:
                pass
    tpe_err = None
    if len(tpe) < 24:   # 解析失敗不要把舊序列蓋成空的（10/30 就這樣被清掉過）
        try:
            old = json.loads(HOUSE_SERIES.read_text(encoding="utf-8")).get("tpe") or {}
        except Exception:  # noqa: BLE001
            old = {}
        tpe_err = f"台北房價指數只解析到 {len(tpe)} 個月，沿用舊序列 {len(old)} 個月"
        if len(old) > len(tpe):
            tpe = old
    # 房貸（央行）：五大銀行新承做購屋貸款金額與利率（1997 起）、購置住宅貸款餘額年增率（1988 起）
    mort, mbal, merr = {}, {}, None
    try:
        for r in csv.DictReader(io.StringIO(get("https://www.cbc.gov.tw/public/data/OpenData/經研處/EH45M01.csv", timeout=60).content.decode("utf-8-sig", "replace"))):
            m_ = re.fullmatch(r"(\d{4})M(\d{2})", (r.get("期間") or "").strip())
            if m_:
                try:
                    mort[m_.group(1) + m_.group(2)] = {"amt": float(r["購屋貸款-金額"]), "rate": float(r["購屋貸款-利率"])}
                except (KeyError, ValueError):
                    pass
        for r in csv.DictReader(io.StringIO(get("https://www.cbc.gov.tw/public/data/OpenData/經研處/EF99M01.csv", timeout=60).content.decode("utf-8-sig", "replace"))):
            m_ = re.fullmatch(r"(\d{4})M(\d{2})", (r.get("期間") or "").strip())
            if m_:
                try:
                    mbal[m_.group(1) + m_.group(2)] = {"bal": float(r["消費者貸款-購置住宅貸款-原始值"]), "yoy": float(r["消費者貸款-購置住宅貸款-年增率"])}
                except (KeyError, ValueError):
                    pass
    except Exception as e:  # noqa: BLE001
        merr = safe_err(e)
    write_json(HOUSE_SERIES, {"vol": vol, "city": city, "tpe": tpe, "mort": mort, "mbal": mbal}, separators=(",", ":"))
    def y3(s, t):  # 近 3 個月合計比去年同期
        a = [s.get(_ym_add(t, -i)) for i in range(3)]; b = [s.get(_ym_add(t, -12 - i)) for i in range(3)]
        return round(100 * (sum(a) / sum(b) - 1), 1) if all(a) and all(b) else None
    vm = max(vol); tm = max(tpe) if tpe else None
    ch = lambda k: round(100 * (tpe[tm] / tpe[_ym_add(tm, -k)] - 1), 2) if tm and tpe.get(_ym_add(tm, -k)) else None  # noqa: E731
    cities = sorted([{"city": c, "n3": sum(s.get(_ym_add(vm, -i), 0) for i in range(3)), "yoy3": y3(s, vm)} for c, s in city.items()], key=lambda r: -r["n3"])
    return {"vol_month": vm, "vol": vol[vm], "vol_yoy3": y3(vol, vm), "vol_spark": [vol[k] for k in sorted(vol)[-24:]],
            "cities": cities, "tpe_month": tm, "tpe": tpe.get(tm), "tpe_6m": ch(6), "tpe_12m": ch(12), "tpe_spark": [tpe[k] for k in sorted(tpe)[-36:]],
            **_mort_summary(mort, mbal), "mort_err": merr, "tpe_err": tpe_err,
            "src": "內政部 建物所有權登記（買賣，月）· 臺北市地政局 住宅價格月指數（全市）· 中央銀行 五大銀行新承做購屋貸款、購置住宅貸款餘額"}


# ---------- 主題鏈：同一個主題，從國外、搜尋、媒體一路看到商標、新店、消費、政策，標出走到哪一站 ----------
CHAIN_HIST = DATA / "chain_hist.json"


def p_chain():
    cfg = json.loads((ROOT / "ops" / "themes.json").read_text(encoding="utf-8"))["themes"]
    V = {x["k"]: x for x in ((RESULTS.get("voice") or {}).get("kw") or [])}
    W = {x["q"]: x for x in ((RESULTS.get("wiki") or {}).get("rows") or [])}
    TM = {r["cls"]: r for r in (((RESULTS.get("ipr") or {}).get("tm") or {}).get("rows") or [])}
    CD = {r["cat"]: r for r in ((RESULTS.get("cards") or {}).get("rows") or [])}
    SW = {r["w"]: r for r in ((RESULTS.get("secwords") or {}).get("rows") or [])}
    PO = RESULTS.get("policy") or {}
    bt, it = dict(PO.get("b_topics") or []), dict(PO.get("i_topics") or [])
    def st(v, th=10):
        return None if v is None else "up" if v >= th else "down" if v <= -th else "flat"
    rows = []
    for k, m in cfg.items():
        v = V.get(k) or {}
        stages = []
        sec = [SW[w]["chg"] for w in m.get("sec", []) if w in SW and SW[w].get("chg") is not None]
        fw = [f.get("rel3") for f in (W.get(m.get("wiki"), {}).get("foreign") or []) if f.get("rel3") is not None]
        fv = round(sum(sec + fw) / len(sec + fw)) if (sec + fw) else None
        stages.append({"k": "國外", "v": fv, "s": st(fv, 15), "note": "美國財報、英日文維基"})
        stages.append({"k": "搜尋", "v": v.get("trend_yoy"), "s": st(v.get("trend_yoy")), "note": "Google 搜尋年增"})
        wr = W.get(m.get("wiki")) or {}
        wv = wr.get("rel3") if wr.get("kind") != "資料不足" else None
        stages.append({"k": "維基", "v": wv, "s": st(wv), "note": "比其他主題"})
        stages.append({"k": "媒體", "v": v.get("media_yoy"), "s": st(v.get("media_yoy")), "note": "新聞量年增"})
        tm = [TM[c]["chg"] for c in m.get("nice", []) if c in TM and TM[c].get("chg") is not None]
        tv = round(sum(tm) / len(tm)) if tm else None
        stages.append({"k": "商標", "v": tv, "s": st(tv), "note": "相關類別申請量"})
        sv = (v.get("supply") or {}).get("yoy")
        stages.append({"k": "新店", "v": sv, "s": st(sv), "note": "稅籍新設年增"})
        cr = (CD.get(m.get("cards")) or {}).get("rel")
        stages.append({"k": "消費", "v": cr, "s": st(cr, 2), "note": f"刷卡「{m.get('cards')}」比整體" if m.get("cards") else ""})
        pt = m.get("pol")
        pn = (bt.get(pt) or 0) + (it.get(pt) or 0) if pt else None
        stages.append({"k": "政策", "v": pn, "s": None if pn is None else "info", "note": f"「{pt}」近期法案＋民眾提案件數（只當背景，不算升降）" if pt else ""})
        sc = lambda ks: sum((1 if s["s"] == "up" else -1 if s["s"] == "down" else 0) for s in stages if s["k"] in ks)  # noqa: E731
        dem, sup, abroad = sc({"搜尋", "維基", "媒體"}), sc({"商標", "新店"}), stages[0]["s"] == "up"
        known = sum(1 for s in stages if s["s"] in ("up", "down", "flat"))
        if dem == 1 and stages[1]["s"] != "up":  # 只有媒體或維基一站在漲、搜尋沒動：可能只是新聞事件，不算需求成形
            dem = 0
        if dem > 0 and sup <= 0:
            verdict, why = "缺口窗口", "需求在長，商標和新店還沒跟上"
        elif dem > 0 and sup > 0:
            verdict, why = "擴張中", "需求和供給都在長，競爭會變多"
        elif dem <= 0 and sup > 0:
            verdict, why = "供給過熱", "店和品牌在增加，但熱度沒有跟上"
        elif dem < 0 and sup < 0:
            verdict, why = "退潮", "需求和供給都在縮"
        else:
            verdict, why = "觀察中", "訊號分歧或還不明顯"
        if abroad and dem <= 0:
            why += "；國外已經先熱"
        rows.append({"k": k, "group": v.get("group") or "", "stages": stages, "verdict": verdict, "why": why, "known": known,
                     "score": dem - sup + (1 if abroad else 0)})
    order = {"缺口窗口": 0, "擴張中": 1, "觀察中": 2, "供給過熱": 3, "退潮": 4}
    rows.sort(key=lambda r: (order[r["verdict"]], -r["score"]))
    if not rows:
        raise RuntimeError("chain: nothing")
    # 判讀變化：每週存一份快照（本週內每輪覆蓋），跟上一週比，誰剛進缺口、誰剛轉過熱
    y, w, _ = TODAY_TPE.isocalendar()
    week = f"{y}-W{w:02d}"
    hist = {}
    if CHAIN_HIST.exists():
        try:
            hist = json.loads(CHAIN_HIST.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            hist = {}
    hist[week] = {r["k"]: r["verdict"] for r in rows}
    hist = dict(sorted(hist.items())[-60:])
    write_json(CHAIN_HIST, hist, separators=(",", ":"))
    prev_w = max((k for k in hist if k < week), default=None)
    moves = []
    if prev_w:
        for r in rows:
            pv = hist[prev_w].get(r["k"])
            if pv and pv != r["verdict"]:
                r["prev"] = pv
                moves.append({"k": r["k"], "from": pv, "to": r["verdict"]})
    # 連續幾週維持同一個判讀
    for r in rows:
        n_ = 0
        for wk in sorted(hist, reverse=True):
            if hist[wk].get(r["k"]) == r["verdict"]:
                n_ += 1
            else:
                break
        r["weeks"] = n_
    return {"rows": rows, "stages": ["國外", "搜尋", "維基", "媒體", "商標", "新店", "消費", "政策"], "week": week, "prev_week": prev_w, "moves": moves}


# ---------- 美國企業在談什麼（SEC EDGAR 全文檢索：10-K / 10-Q / 8-K 提到的次數，比去年同期） ----------
# SEC 存取規範：每秒不超過 10 次、User-Agent 要寫聯絡信箱。信箱放在 GitHub secret（SEC_CONTACT），不寫進公開程式碼。
SEC_WORDS = [("GLP-1", "GLP-1"), ("tariffs", "關稅"), ("agentic", "AI 代理"), ("generative AI", "生成式 AI"),
             ("data center", "資料中心"), ("humanoid", "人形機器人"), ("small modular reactor", "小型核電"), ("stablecoin", "穩定幣"),
             ("Taiwan", "台灣"), ("private label", "自有品牌"), ("trade down", "消費降級"), ("Gen Z", "Z 世代"),
             ("loyalty program", "會員經濟"), ("resale", "二手轉售"), ("influencer", "網紅行銷"), ("pet food", "寵物食品"),
             ("non-alcoholic", "無酒精"), ("longevity", "長壽經濟")]
SIC2 = {"01": "農業", "13": "油氣", "20": "食品飲料", "23": "服飾", "28": "製藥化學", "35": "電腦機械", "36": "電子半導體", "37": "汽車運輸",
        "38": "醫材儀器", "48": "電信", "49": "公用事業", "50": "批發", "51": "批發", "53": "百貨量販", "54": "食品零售", "56": "服飾零售",
        "58": "餐飲", "59": "零售", "60": "銀行", "61": "金融", "62": "證券", "63": "保險", "67": "投資控股", "70": "旅館", "73": "軟體服務",
        "78": "影視", "79": "娛樂", "80": "醫療服務", "87": "工程顧問"}


def p_secwords():
    contact = os.environ.get("SEC_CONTACT", "").strip()
    if "@" not in contact:
        raise RuntimeError("SEC_CONTACT secret 還沒設定")
    hdr = {"User-Agent": f"intel-terminal {contact}", "Accept": "application/json"}
    end = TODAY_TPE - timedelta(days=1)
    start = end - timedelta(days=89)
    ly = lambda d: d.replace(year=d.year - 1)  # noqa: E731
    def q(word, a, b):
        for k in range(3):  # 全文檢索偶爾回 500，稍等重試
            r = S.get("https://efts.sec.gov/LATEST/search-index", headers=hdr, timeout=40,
                      params={"q": f'"{word}"', "dateRange": "custom", "startdt": a.isoformat(), "enddt": b.isoformat(), "forms": "10-K,10-Q,8-K"})
            time.sleep(0.4)
            if r.status_code < 500 or k == 2:
                r.raise_for_status()
                return r.json()
            time.sleep(3 * (k + 1))
    rows, errs = [], []
    for word, label in SEC_WORDS:
        try:
            cur = q(word, start, end)
            prev = q(word, ly(start), ly(end))
            n_cur = int(((cur.get("hits") or {}).get("total") or {}).get("value") or 0)
            n_prev = int(((prev.get("hits") or {}).get("total") or {}).get("value") or 0)
            ag = cur.get("aggregations") or {}
            ent = [re.sub(r"\s*\(CIK \d+\)", "", b.get("key") or "").strip() for b in (ag.get("entity_filter") or {}).get("buckets", [])[:3]]
            sic = [(b.get("key") or "")[:2] for b in (ag.get("sic_filter") or {}).get("buckets", [])[:3]]
            rows.append({"w": word, "label": label, "n": n_cur, "prev": n_prev,
                         "chg": round(100 * (n_cur / n_prev - 1)) if n_prev >= 20 else None,
                         "co": [re.sub(r"\s{2,}", " ", e) for e in ent if e][:3], "ind": [SIC2[s] for s in dict.fromkeys(sic) if s in SIC2][:2]})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{word}: {safe_err(e)}")
    if not rows:
        raise RuntimeError(f"sec: nothing {errs[:2]}")
    for r in rows:
        hist_put("secwords", r["w"], end.isoformat(), r["n"])
    rows.sort(key=lambda r: -(r["chg"] if r["chg"] is not None else -999))
    return {"win": [start.isoformat(), end.isoformat()], "rows": rows, "errs": errs[:4],
            "src": "SEC EDGAR 全文檢索（10-K、10-Q、8-K 含附件，計文件數）"}



# ---------- 地圖：新聞定位到鄉鎮、新公司點位、航班、閃電、實價登錄 ----------
try:
    TOWNS = json.loads((ROOT / "tw_towns.json").read_text(encoding="utf-8"))  # 縣市+鄉鎮 -> [經度, 緯度, 縣市, 鄉鎮]
except Exception:  # noqa: BLE001
    TOWNS = {}
_TOWN_BY_NAME: dict = {}
for _k, (_lo, _la, _c, _t) in TOWNS.items():
    _TOWN_BY_NAME.setdefault(_t, []).append((_c, _lo, _la, _t))
    if _t.startswith("臺"):
        _TOWN_BY_NAME.setdefault("台" + _t[1:], []).append((_c, _lo, _la, _t))
# 簡稱（竹北、員林、羅東、板橋…）：只收全台唯一、不是常見詞的
_TOWN_STOP = {"中正", "中山", "信義", "仁愛", "大同", "光復", "和平", "復興", "太平", "永安", "東山", "新城", "新市", "成功", "和美", "安定", "福興",
              "大城", "大村", "新興", "三民", "前金", "中西", "長治", "民生", "大安", "東區", "西區", "南區", "北區", "中區", "安南", "大雅", "大樹",
              "大社", "五結", "三星", "大園", "八德", "平鎮", "前鎮", "新園", "萬丹", "竹田", "內埔", "里港", "東勢", "水上", "中和", "大里", "清水", "新化", "南化"}
_stems: dict = {}
for _name, _lst in list(_TOWN_BY_NAME.items()):
    if len(_lst) == 1 and len(_name) >= 3 and _name[-1] in "市鎮區鄉":
        _stems.setdefault(_name[:-1], []).append(_lst[0])
for _st, _lst in _stems.items():
    if len(_lst) == 1 and len(_st) >= 2 and _st not in _TOWN_STOP and _st not in _TOWN_BY_NAME and not any(_st in a or a.startswith(_st) for _v in TW_COUNTIES.values() for a in _v[2]) \
            and not any(c.startswith(_st) or c.startswith(_st.replace("台", "臺")) for c in TW_COUNTIES):
        _TOWN_BY_NAME[_st] = _lst


def _addr_town(addr: str):
    """登記地址 → tw_towns 的鍵（縣市＋鄉鎮），找不到回傳空字串。地址開頭可能有郵遞區號。"""
    a = re.sub(r"^[\d\s]+", "", str(addr or "")).replace("台", "臺")
    c = a[:3]
    if c not in TW_COUNTIES:
        return ""
    for n in (2, 3, 4):
        t = a[3:3 + n]
        if t and t[-1] in "鄉鎮市區" and (c + t) in TOWNS:
            return c + t
    return ""


def _jitter(key: str, r: float = 0.05):
    import hashlib
    h = hashlib.md5(key.encode("utf-8")).digest()
    return (h[0] / 255 - 0.5) * 2 * r, (h[1] / 255 - 0.5) * 2 * r


def _place(text: str, county: str = ""):
    """標題裡的地名 → (經度, 緯度, 地名, 層級)。鄉鎮優先；同名鄉鎮要靠縣市判斷。"""
    best = None
    counties = set(_counties_in(text)) | ({county} if county else set())
    for name, lst in _TOWN_BY_NAME.items():
        if name not in text:
            continue
        cands = [x for x in lst if x[0] in counties] if counties else (lst if len(lst) == 1 else [])
        if cands and (best is None or len(name) > len(best[1])):
            best = (cands[0], name)
    if best:
        (c, lo, la, t), _ = best
        dx, dy = _jitter(text, 0.012)
        return [round(lo + dx, 4), round(la + dy, 4), c.replace("臺", "台") + t, "town"]
    c = county or next(iter(_counties_in(text)), "")
    if c in TW_COUNTIES:
        lo, la, _ = TW_COUNTIES[c]
        dx, dy = _jitter(text, 0.07)
        return [round(lo + dx, 4), round(la + dy, 4), c.replace("臺", "台"), "county"]
    return None


def p_mapfeed():
    """把已抓到的新聞、示警、新公司放上地圖（不打外部 API）。"""
    pts, seen = [], set()
    def add(title, url, source, at, kind, county=""):
        if not title or title in seen:
            return
        pl = _place(title, county)
        if not pl:
            return
        seen.add(title)
        pts.append({"ll": pl[:2], "place": pl[2], "lvl": pl[3], "t": title[:80], "u": url or "", "s": (source or "")[:12], "at": at or "", "k": kind})
    for it in (RESULTS.get("townnews") or {}).get("items") or []:
        k = (it.get("county") or "") + (it.get("town") or "")
        title = it.get("title")
        if k not in TOWNS or not title or title in seen:
            continue
        lo, la, c, t = TOWNS[k]
        dx, dy = _jitter(title, 0.012)
        seen.add(title)
        pts.append({"ll": [round(lo + dx, 4), round(la + dy, 4)], "place": c.replace("臺", "台") + t, "lvl": "town", "t": title[:80], "u": it.get("url") or "",
                    "s": (it.get("source") or "")[:12], "at": it.get("at") or "", "k": "town"})
    for c, items in ((RESULTS.get("localnews") or {}).get("counties") or {}).items():
        for it in items:
            add(it.get("title"), it.get("url"), it.get("source"), it.get("at"), "local", c)
    for it in (RESULTS.get("news") or {}).get("tw") or []:
        add(it.get("title"), it.get("url"), it.get("source"), it.get("at"), "news")
    for g in (RESULTS.get("news") or {}).get("groups") or []:
        for it in (g.get("items") or []) if isinstance(g, dict) else []:
            add(it.get("title"), it.get("url"), it.get("source"), it.get("at"), "news")
    alerts = []
    for a in (RESULTS.get("alerts") or {}).get("alerts") or []:
        pl = _place(a.get("text", ""), (a.get("area") or [""])[0])
        if pl and a.get("lvl", 0) >= 1:
            alerts.append({"ll": pl[:2], "place": pl[2], "lvl": a.get("lvl"), "cat": a.get("cat"), "t": a.get("text", "")[:120], "u": a.get("url", ""), "at": a.get("at", "")})
    brands = []
    B = RESULTS.get("brands") or {}
    bl = (B.get("peers") or []) + (B.get("big") or [])
    try:
        gc = _gcis_enrich([it.get("name", "") for it in bl])
    except Exception as e:  # noqa: BLE001
        log("gcis enrich", e); gc = {}
    for it in bl:
        c = it.get("city") or ""
        g = gc.get(it.get("name", "")) or {}
        pl = _place(g["addr"], c) if g.get("addr") else None
        if pl and pl[3] == "town":
            ll, place = pl[:2], pl[2]
        elif c in TW_COUNTIES:
            lo, la, _ = TW_COUNTIES[c]
            dx, dy = _jitter(it.get("name", ""), 0.08)
            ll, place = [round(lo + dx, 4), round(la + dy, 4)], c.replace("臺", "台")
        else:
            continue
        brands.append({"ll": ll, "place": place, "t": it.get("name"), "cat": it.get("cat"), "cap": it.get("cap"), "date": it.get("date"), "city": c,
                       "addr": re.sub(r"\d+樓.*$", "", g.get("addr", "")), "boss": g.get("boss", ""), "ban": g.get("ban", "")})
    nv_errs = _news_value(pts)
    return {"news": pts, "alerts": alerts, "brands": brands, "n_town": sum(1 for p in pts if p["lvl"] == "town"), "n": len(pts), "n_scored": sum(1 for p in pts if "v" in p), "errs": nv_errs}


NEWSVAL_CACHE = DATA / "newsval_cache.json"
NEWSVAL_K = ("商業", "建設", "交通", "活動", "政策", "災害", "政治", "社會", "其他")


def _news_value(pts):
    """地方新聞「值不值得知道」：這個地方正在發生什麼變化（開店、建案、交通、活動、政策、災害）放前面，
    政治口水、社會案件往後（不刪）。標題快取，一輪最多打一次 Gemini（最多 120 則新標題）。"""
    errs = []
    try:
        cache = json.loads(NEWSVAL_CACHE.read_text(encoding="utf-8")) if NEWSVAL_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    k = lambda t: re.sub(r"\W+", "", t or "")[:40]
    todo = [p for p in sorted(pts, key=lambda x: x.get("at") or "", reverse=True) if k(p["t"]) not in cache][:120]
    if todo and GEMINI_KEY:
        lines = "\n".join(f'{i}. [{p["place"]}] {p["t"]}' for i, p in enumerate(todo))
        prompt = ("你是台灣的地方新聞編輯，要幫一個關心「各地正在發生什麼變化、哪裡有新機會」的讀者排序。替每則地方新聞打分（v，0～3）並分類（k）。\n"
                  "3＝這個地方正在改變：開店展店、商場、建案與都更、交通建設與通車、產業投資與設廠、大型活動與展演、政策補助與新制、停水停電與災害。\n"
                  "2＝有用的地方資訊：市政服務、在地活動、觀光、農產、教育。\n"
                  "1＝政治口水、人事、選舉造勢、議員質詢、公關稿、頒獎表揚。\n"
                  "0＝社會案件（車禍、犯罪、工安）、八卦、跟地方無關的內容。\n"
                  "k 只能是：" + "、".join(NEWSVAL_K) + "。只回 JSON：{\"items\": [{\"i\": 編號, \"v\": 分數, \"k\": \"分類\"}]}\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=5000, timeout=45, lite_first=True, max_models=2)
            for r in _items_of(data):
                try:
                    p_ = todo[int(r.get("i"))]; v = max(0, min(3, int(r.get("v"))))
                except (TypeError, ValueError, IndexError):
                    continue
                kk = str(r.get("k") or "")
                cache[k(p_["t"])] = [v, kk if kk in NEWSVAL_K else "其他"]
        except Exception as e:  # noqa: BLE001
            errs.append("地方新聞評分: " + safe_err(e))
    for p_ in pts:
        c = cache.get(k(p_["t"]))
        if c:
            p_["v"], p_["kc"] = c[0], c[1]
    keep = {k(p_["t"]) for p_ in pts}
    if len(cache) > 4000:
        cache = {a: b for a, b in cache.items() if a in keep}
    write_json(NEWSVAL_CACHE, cache)
    return errs


CCTV_PATH = DATA / "cctv.json"


def _city_cam_rows(raw):
    """縣市攝影機原始檔（JSON／CSV／XML）→ list of dict。"""
    import csv, io
    t = raw.strip()
    if t[:1] in "[{":
        d = json.loads(t)
        def find(x):
            if isinstance(x, list) and x and isinstance(x[0], dict):
                return x
            if isinstance(x, dict):
                for v in x.values():
                    f = find(v)
                    if f:
                        return f
            if isinstance(x, list):
                for v in x:
                    f = find(v)
                    if f:
                        return f
            return None
        return find(d) or []
    if t.startswith("<"):
        root = ET.fromstring(t.encode("utf-8"))
        rows = []
        for e in root.iter():
            kids = list(e)
            if kids and all(not list(k) for k in kids) and len(kids) >= 3:
                rows.append({k.tag.split("}")[-1]: (k.text or "").strip() for k in kids})
        return rows
    return list(csv.DictReader(io.StringIO(t)))


def p_cctv():
    """公路攝影機清單（國道、省道；台灣抓取站一天抓一次）→ data/cctv.json：[[經度, 緯度, 種類, 名稱, 影像網址]]。
    影像本身不經過我們，由看的人的瀏覽器直接向高公局、公路局載入。"""
    out, info, errs = [], {}, []
    for key, kind in (("static/fw_cctv", "fw"), ("static/thb_cctv2", "thb")):
        try:
            d = relay_get(key)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{kind}: {safe_err(e)}"); continue
        cols = d.get("cols") or []
        ci = lambda *keys: next((i for i, c in enumerate(cols) if any(k.lower() in c.lower() for k in keys)), None)
        ilo, ila = ci("PositionLon", "Lon", "px"), ci("PositionLat", "Lat", "py")
        iu = ci("VideoStreamURL", "VideoImageURL", "ImageURL", "URL", "Url")
        inm = [i for i in (ci("RoadName"), ci("RoadDirection"), ci("LocationMile", "Mileage"), ci("SurveillanceDescription", "Description", "Name")) if i is not None]
        info[kind] = {"n": len(d.get("rows") or []), "cols": cols[:30], "at": d.get("at")}
        if ilo is None or ila is None or iu is None:
            errs.append(f"{kind}: 欄位對不上 {cols[:12]}"); continue
        for r in d.get("rows") or []:
            lo, la, u = num(r[ilo]), num(r[ila]), str(r[iu] or "")
            if not lo or not la or not (118 < lo < 123 and 21 < la < 27) or not u.startswith("http"):
                continue
            nm = " ".join(dict.fromkeys(str(r[i]) for i in inm if r[i] not in (None, "")))[:40]
            out.append([round(lo, 5), round(la, 5), kind, nm, u])
    for key, kind in (("static/tc_cctv", "tc"), ("static/tn_cctv", "tn")):   # 台中、台南市區路口（交通局開放資料）
        try:
            rows = _city_cam_rows(relay_get(key).get("raw") or "")
            info[kind] = {"n": len(rows), "keys": list(rows[0].keys())[:12] if rows else [], "sample": {k: str(v)[:80] for k, v in list(rows[0].items())[:8]} if rows else {}}
            n0 = len(out)
            for r in rows:
                K = {k.lower(): v for k, v in r.items()}
                g = lambda *ks: next((K[k] for k in ks if K.get(k) not in (None, "")), None)
                lo, la = num(g("px", "wgsx", "lon", "longitude", "positionlon", "x")), num(g("py", "wgsy", "lat", "latitude", "positionlat", "y"))
                if lo and la and lo > 1000:   # TWD97 → 經緯度
                    lo, la = _twd97_to_wgs84(lo, la)
                u = str(g("url", "videostreamurl", "imageurl", "videourl", "cctvurl", "link") or "")
                if not lo or not la or not (118 < lo < 123 and 21 < la < 27) or not u.startswith("http") or (kind != "tc" and str(g("status") or "1") in ("0", "N", "停用")):
                    continue
                out.append([round(lo, 5), round(la, 5), kind, str(g("roadsection", "location", "name", "cctvname", "camname", "roadname") or "")[:40], u])
            info[kind]["kept"] = len(out) - n0
        except Exception as e:  # noqa: BLE001
            errs.append(f"{kind}: {safe_err(e)}")
    if not out:
        raise RuntimeError("cctv: nothing " + "; ".join(errs)[:200])
    write_json(CCTV_PATH, {"at": NOW.isoformat(), "cams": out, "src": "交通部高速公路局、公路局、臺中市政府交通局、臺南市政府交通局 開放資料"}, separators=(",", ":"))
    return {"n": len(out), "info": info, "errs": errs[:4]}


ADSB_URL = "https://api.adsb.lol/v2/point/23.7/121/250"


VRS_ROUTES = "https://raw.githubusercontent.com/vradarserver/standing-data/main/routes/schema-01/{c}/{code}-all.csv"


def vrs_routes(codes):
    """班號 → 航線（ICAO 機場代碼串，如 VHHH-RCTP）。資料：vradarserver/standing-data（GitHub）。
    同一個 runner 的長跑迴圈會重複跑，所以每家航空公司的表在 /tmp 快取 12 小時。"""
    out = {}
    cache = Path("/tmp/vrs_routes"); cache.mkdir(exist_ok=True)
    for code in sorted(codes):
        fp = cache / f"{code}.csv"
        try:
            if not fp.exists() or time.time() - fp.stat().st_mtime > 12 * 3600:
                r = requests.get(VRS_ROUTES.format(c=code[0], code=code), timeout=20)
                fp.write_text(r.text if r.status_code == 200 else "", encoding="utf-8")
            for row in csv.reader(io.StringIO(fp.read_text(encoding="utf-8").lstrip("\ufeff"))):
                if len(row) >= 5 and row[0] and row[0] != "Callsign":
                    out[row[0]] = row[4]
        except Exception:  # noqa: BLE001
            continue
    return out


def p_flights():
    j = gjson(ADSB_URL, timeout=20)
    out = []
    for a in j.get("ac") or []:
        lat, lon = num(a.get("lat")), num(a.get("lon"))
        alt = a.get("alt_baro")
        if lat is None or lon is None or alt == "ground":
            continue
        out.append([round(lon, 3), round(lat, 3), num(a.get("track")) or 0, num(alt) or 0, (a.get("flight") or "").strip(), a.get("t") or "", a.get("r") or "", num(a.get("gs")) or 0])
    if not out:
        raise RuntimeError("adsb: no aircraft")
    try:   # 第 9 欄：這個班號的航線（地圖用來畫飛去哪裡）
        rt = vrs_routes({it[4][:3] for it in out if re.fullmatch(r"[A-Z]{3}\d[\dA-Z]*", it[4])})
        for it in out:
            it.append(rt.get(it[4], ""))
    except Exception:  # noqa: BLE001
        pass
    return {"items": out, "src": "adsb.lol（ODbL）"}


def p_lightning():
    """氣象署閃電落雷即時觀測（O-A0039-001，平臺只給 KMZ／XML）：抓經緯度與時間。"""
    import zipfile
    last, pts, diag = None, [], None
    for fmt in ("KMZ", "XML", "JSON"):
        try:
            r = get(CWA_FILE + "O-A0039-001", params={"Authorization": CWA_KEY, "downloadType": "WEB", "format": fmt}, timeout=60)
        except Exception as e:  # noqa: BLE001
            last = e; continue
        raw = r.content
        if raw[:2] == b"PK":
            zf = zipfile.ZipFile(io.BytesIO(raw))
            raw = b"".join(zf.read(n) for n in zf.namelist() if n.lower().endswith((".kml", ".xml")))
        txt = raw.decode("utf-8", errors="replace")
        # KML：<Placemark> 內有 <coordinates>經度,緯度</coordinates>；時間可能在 <name>、<when> 或描述裡
        for pm in re.findall(r"<Placemark\b.*?</Placemark>", txt, re.S):
            m = re.search(r"<coordinates>\s*([\d.]+)\s*,\s*([\d.]+)", pm)
            if not m:
                continue
            lon, lat = float(m.group(1)), float(m.group(2))
            tm = re.search(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)", pm)
            amp = re.search(r"(-?\d+(?:\.\d+)?)\s*kA", pm)
            if 115 < lon < 127 and 18 < lat < 29:
                pts.append([round(lon, 3), round(lat, 3), tm.group(1) if tm else "", float(amp.group(1)) if amp else None])
        if not pts:  # XML／JSON：掃有經緯度的節點
            try:
                rec = json.loads(txt) if fmt == "JSON" else None
            except Exception:  # noqa: BLE001
                rec = None
            if rec is None:
                for m in re.finditer(r"<(?:\w+:)?(?:lon|longitude)>([\d.]+)</.*?<(?:\w+:)?(?:lat|latitude)>([\d.]+)<", txt, re.S | re.I):
                    lon, lat = float(m.group(1)), float(m.group(2))
                    if 115 < lon < 127 and 18 < lat < 29:
                        pts.append([round(lon, 3), round(lat, 3), "", None])
            else:
                for d in _walk_dicts(rec):
                    lon = next((num(d[k]) for k in d if k.lower() in ("longitude", "lon") and num(d[k]) is not None), None)
                    lat = next((num(d[k]) for k in d if k.lower() in ("latitude", "lat") and num(d[k]) is not None), None)
                    if lon and lat and 115 < lon < 127 and 18 < lat < 29:
                        pts.append([round(lon, 3), round(lat, 3), "", None])
        diag = {"fmt": fmt, "bytes": len(r.content), "head": re.sub(r"\s+", " ", txt[:600])}
        break
    if diag is None:
        raise RuntimeError(f"lightning: {safe_err(last)}")
    return {"items": pts[-2000:], "n": len(pts), "diag": None if pts else diag}


PLVR_SEASON = "https://plvr.land.moi.gov.tw/DownloadSeason"
PLVR_CITY = {"a": "臺北市", "b": "臺中市", "c": "基隆市", "d": "臺南市", "e": "高雄市", "f": "新北市", "g": "宜蘭縣", "h": "桃園市", "i": "嘉義市", "j": "新竹縣",
             "k": "苗栗縣", "m": "南投縣", "n": "彰化縣", "o": "新竹市", "p": "雲林縣", "q": "嘉義縣", "t": "屏東縣", "u": "花蓮縣", "v": "臺東縣", "w": "金門縣",
             "x": "澎湖縣", "z": "連江縣"}


_FW = str.maketrans("０１２３４５６７８９", "0123456789")


PLVR_RENT = []   # [縣市, 鄉鎮, 每坪月租]
RENT_PATH = DATA / "rent_towns.json"
PLVR_PRESALE = []   # 預售屋（b 檔）：[縣市, 鄉鎮, 建案名稱, 住家用?, 建物坪數, 每坪萬元]
PRESALE_PATH = DATA / "presale_towns.json"


def _plvr_rows(season):
    """一季的買賣明細（a 檔），每列回傳 dict。"""
    import zipfile
    raw = get(PLVR_SEASON, params={"season": season, "type": "zip", "fileName": "lvr_landcsv.zip"}, timeout=150).content
    zf = zipfile.ZipFile(io.BytesIO(raw))
    rows = []
    want = ("鄉鎮市區", "交易標的", "土地位置建物門牌", "交易年月日", "移轉層次", "總樓層數", "建物型態", "主要用途", "建築完成年月", "建物移轉總面積平方公尺",
            "建物現況格局-房", "建物現況格局-廳", "總價元", "單價元平方公尺", "車位移轉總面積平方公尺", "車位總價元", "備註", "電梯")
    for name in zf.namelist():   # 租賃（c 檔）順便收，給「住哪裡」算租金
        m = re.match(r"^([a-z])_lvr_land_c\.csv$", name.lower())
        if m and m.group(1) in PLVR_CITY:
            try:
                rd = list(csv.reader(io.StringIO(zf.read(name).decode("utf-8-sig", errors="replace"))))
                hd = [h.strip() for h in rd[0]]
                ix = {k: hd.index(k) for k in ("鄉鎮市區", "租賃標的", "主要用途", "單價元平方公尺", "建物型態") if k in hd}
                for r in rd[2:]:
                    d = {k: (r[i].strip() if i < len(r) else "") for k, i in ix.items()}
                    if "車位" in d.get("租賃標的", "") or not d.get("單價元平方公尺"):
                        continue
                    use, typ = d.get("主要用途", ""), d.get("建物型態", "")
                    kind = "店" if ("店面" in typ or "店鋪" in typ) else "住" if "住" in use else ""   # 店面：建物型態寫店面（店鋪）的租約
                    if kind:
                        PLVR_RENT.append([PLVR_CITY[m.group(1)], d.get("鄉鎮市區", ""), float(d["單價元平方公尺"]) * 3.30579, kind])
            except Exception:  # noqa: BLE001
                pass
    for name in zf.namelist():   # 預售屋（b 檔）：兩到四年後交屋，看哪一區接下來會有一波裝修、家具需求
        m = re.match(r"^([a-z])_lvr_land_b\.csv$", name.lower())
        if m and m.group(1) in PLVR_CITY:
            try:
                rd = list(csv.reader(io.StringIO(zf.read(name).decode("utf-8-sig", errors="replace"))))
                hd = [h.strip() for h in rd[0]]
                ix = {k: hd.index(k) for k in ("鄉鎮市區", "交易標的", "主要用途", "建物移轉總面積平方公尺", "單價元平方公尺", "建案名稱", "解約情形") if k in hd}
                for r in rd[2:]:
                    d = {k: (r[i].strip() if i < len(r) else "") for k, i in ix.items()}
                    if d.get("解約情形") or "建物" not in d.get("交易標的", "") or not d.get("鄉鎮市區"):
                        continue
                    area = num(d.get("建物移轉總面積平方公尺")) or 0
                    unit = num(d.get("單價元平方公尺")) or 0
                    PLVR_PRESALE.append([PLVR_CITY[m.group(1)], d["鄉鎮市區"], d.get("建案名稱", "")[:20], "住" in d.get("主要用途", ""),
                                         round(area / 3.30579, 1), round(unit * 3.30579 / 1e4, 1)])
            except Exception:  # noqa: BLE001
                pass
    for name in zf.namelist():
        m = re.match(r"^([a-z])_lvr_land_a\.csv$", name.lower())
        if not m or m.group(1) not in PLVR_CITY:
            continue
        txt = zf.read(name).decode("utf-8-sig", errors="replace")
        rd = list(csv.reader(io.StringIO(txt)))
        if len(rd) < 3:
            continue
        hd = [h.strip() for h in rd[0]]
        ix = {k: hd.index(k) for k in want if k in hd}
        for r in rd[2:]:
            d = {k: (r[i].strip() if i < len(r) else "") for k, i in ix.items()}
            d["city"] = PLVR_CITY[m.group(1)]
            rows.append(d)
    return rows


def _plvr_seasons():
    today = NOW.astimezone(TPE).date()
    y, q = today.year - 1911, (today.month - 1) // 3 + 1
    out = []
    for _ in range(4):
        q -= 1
        if q == 0:
            y, q = y - 1, 4
        out.append(f"{y}S{q}")
    return out


_ROAD_RE = re.compile(r"([^\d\s]{1,12}?(?:大道|路|街)(?:[一二三四五六七八九十]+段)?)")


def _plvr_clean(rows):
    """只留住宅、去掉親友／特殊交易；算出扣掉車位的每坪單價。"""
    out = []
    for d in rows:
        if "建物" not in d.get("交易標的", "") or "住" not in d.get("主要用途", "") or re.search(r"親友|特殊|關係|瑕疵|債權|法拍|增建|毛胚|含增建|地上權", d.get("備註", "")):
            continue
        total, area = num(d.get("總價元")), num(d.get("建物移轉總面積平方公尺"))
        pk_p, pk_a = num(d.get("車位總價元")) or 0, num(d.get("車位移轉總面積平方公尺")) or 0
        if not total or not area or area <= pk_a:
            continue
        ping = (area - pk_a) * 0.3025
        unit = (total - pk_p) / ping / 10000 if ping > 3 else None
        if not unit or not (3 < unit < 500):
            continue
        addr = d.get("土地位置建物門牌", "").translate(_FW)
        town = d.get("鄉鎮市區", "")
        rest = addr.split(town, 1)[-1] if town and town in addr else addr
        m = _ROAD_RE.search(rest)
        road = m.group(1) if m else ""
        road = re.sub(r"^.*?(里|村|鄰)", "", road) or road
        dt = d.get("交易年月日", "")
        built = d.get("建築完成年月", "")
        age = None
        if len(built) >= 5 and built[:-4].isdigit():
            age = NOW.astimezone(TPE).year - (int(built[:-4]) + 1911)
        num_m = re.search(re.escape(road) + r"(.{0,14}?號)", rest) if road else None
        out.append({"city": d["city"], "town": town, "road": road, "unit": round(unit, 1), "total": round(total / 10000), "ping": round(ping, 1),
                    "date": f"{dt[:-4]}/{dt[-4:-2]}/{dt[-2:]}" if len(dt) >= 7 else dt, "type": re.sub(r"\(.*?\)", "", d.get("建物型態", ""))[:6],
                    "floor": (d.get("移轉層次", "")[:8] + "/" + d.get("總樓層數", "")[:6]).strip("/"), "age": age,
                    "room": d.get("建物現況格局-房", ""), "no": num_m.group(1) if num_m else "", "car": bool(pk_p)})
    return out


def _med(v):
    v = sorted(v)
    return round(v[len(v) // 2], 1) if v else None


def p_house():
    """實價登錄：最近一季住宅買賣。全台各鄉鎮中位數（上地圖）＋各縣市明細檔（區→路段→成交，分頁面板用）。"""
    seasons = _plvr_seasons()
    rows, used = [], ""
    for ssn in seasons[:3]:
        try:
            PLVR_RENT.clear(); PLVR_PRESALE.clear()
            rows = _plvr_rows(ssn)
        except Exception as e:  # noqa: BLE001
            log("plvr", ssn, e); rows = []
        if len(rows) >= 20000:
            used = ssn
            break
    if not rows:
        raise RuntimeError("plvr: no rows")
    used = used or seasons[2]
    try:   # 租金：同一季住家用租賃，每坪月租中位數（5 筆以上才算）
        rt, sh = {}, {}
        for c, t, v, kind in PLVR_RENT:
            if kind == "住" and 100 <= v <= 6000:
                rt.setdefault(c + t, []).append(v)
            elif kind == "店" and 100 <= v <= 30000:
                sh.setdefault(c + t, []).append(v)
        write_json(RENT_PATH, {"season": used, "towns": {k: [round(_med(v)), len(v)] for k, v in rt.items() if len(v) >= 5},
                               "shops": {k: [round(_med(v)), len(v)] for k, v in sh.items() if len(v) >= 3}}, separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        log("rent", e)
    try:   # 預售屋：各鄉鎮這一季的成交件數（不含解約）、住宅坪數、每坪中位數、主要建案
        ps = {}
        for c, t, proj, res, ping, unit in PLVR_PRESALE:
            x = ps.setdefault(c + t, {"n": 0, "res": 0, "ping": 0.0, "u": [], "p": {}})
            x["n"] += 1
            if res:
                x["res"] += 1; x["ping"] += ping
                if 5 <= unit <= 400:
                    x["u"].append(unit)
            if proj:
                x["p"][proj] = x["p"].get(proj, 0) + 1
        write_json(PRESALE_PATH, {"season": used, "n": len(PLVR_PRESALE), "towns": {k: [x["n"], x["res"], round(x["ping"]), round(_med(x["u"]), 1) if x["u"] else None,
                                                                                    sorted(x["p"].items(), key=lambda kv: -kv[1])[:4]] for k, x in ps.items()}},
                   separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        log("presale", e)
    deals = _plvr_clean(rows)
    # 前一季的各區中位數（算季變化）；歷史裡沒有才多抓一次
    prev_ssn = seasons[seasons.index(used) + 1] if used in seasons and seasons.index(used) + 1 < len(seasons) else None
    if prev_ssn and not any(prev_ssn == r[0] for r in HISTORY.get("house_town", {}).get("臺北市大安區", [])):
        try:
            pv: dict = {}
            for d in _plvr_clean(_plvr_rows(prev_ssn)):
                pv.setdefault(d["city"] + d["town"], []).append(d["unit"])
            for k, v in pv.items():
                if len(v) >= 5:
                    hist_put("house_town", k, prev_ssn, _med(v))
        except Exception as e:  # noqa: BLE001
            log("plvr prev", e)
    by_town: dict = {}
    for d in deals:
        by_town.setdefault((d["city"], d["town"]), []).append(d)
    towns, by_city, detail = [], {}, {}
    for (city, town), lst in by_town.items():
        units = [d["unit"] for d in lst]
        by_city.setdefault(city, []).extend(units)
        if len(lst) < 3:
            continue
        med = _med(units)
        hist_put("house_town", city + town, used, med)
        h = HISTORY.get("house_town", {}).get(city + town, [])
        prev = next((v for s_, v in reversed(h) if s_ < used), None)
        chg = round(100 * (med / prev - 1), 1) if prev else None
        t = TOWNS.get(city + town) or TOWNS.get(city.replace("臺", "台") + town)
        if t and len(lst) >= 5:
            towns.append([t[0], t[1], city, town, med, len(lst)])
        roads: dict = {}
        for d in lst:
            roads.setdefault(d["road"] or "（未載路名）", []).append(d)
        road_rows = []
        for rd, rl in roads.items():
            rl.sort(key=lambda x: x["date"], reverse=True)
            types: dict = {}
            for d in rl:
                types[d["type"]] = types.get(d["type"], 0) + 1
            road_rows.append({"road": rd, "n": len(rl), "med": _med([d["unit"] for d in rl]), "tot": _med([d["total"] for d in rl]),
                              "ping": _med([d["ping"] for d in rl]), "type": max(types, key=types.get) if types else "",
                              "deals": [{k: d[k] for k in ("date", "no", "floor", "ping", "total", "unit", "type", "age", "room", "car")} for d in rl[:8]]})
        road_rows.sort(key=lambda x: -x["n"])
        us = sorted(units)
        types: dict = {}
        for d in lst:
            types[d["type"]] = types.get(d["type"], 0) + 1
        detail.setdefault(city, []).append({"town": town, "n": len(lst), "med": med, "p25": us[len(us) // 4], "p75": us[3 * len(us) // 4], "chg": chg,
                                            "tot": _med([d["total"] for d in lst]), "types": sorted(types.items(), key=lambda x: -x[1])[:4], "roads": road_rows[:60]})
    hd = DATA / "house"
    hd.mkdir(exist_ok=True)
    for city, lst in detail.items():
        lst.sort(key=lambda x: -x["med"])
        write_json(hd / f"{city}.json", {"season": used, "city": city, "towns": lst, "n": sum(x["n"] for x in lst)}, separators=(",", ":"))
    city_med = {c: _med(v) for c, v in by_city.items()}
    for c, v in city_med.items():
        hist_put("house", c, used, v)
    towns.sort(key=lambda x: -x[4])
    return {"season": used, "towns": towns, "city": city_med, "cityN": {c: len(v) for c, v in by_city.items()}, "rows": len(rows), "deals": len(deals),
            "files": sorted(detail)}


# ---------- 上市櫃重大訊息（證交所、櫃買中心）：分類、依公司地址上地圖 ----------
MOPS_SRC = [("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap04_L", "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"),
            ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O")]
MOPS_CAT = [("澄清", r"澄清|媒體報導|報載"), ("事故", r"火災|爆炸|事故|停工|停產|災害|資安|網路攻擊|駭客|勒索"),
            ("更名／面額", r"更名|名稱變更|變更名稱|面額"),
            ("人事", r"董事長|總經理|發言人|財務主管|會計主管|稽核主管|研發主管|董事(?!會)|監察人|經理人|獨立董事|委員|辭任|解任|異動"),
            ("營運", r"臨床|新藥|IND|藥證|許可證|訂單|合約|簽約|專利|認證|新產品|量產|得標|授權|投產|擴廠|產能"),
            ("法律", r"訴訟|判決|裁罰|罰鍰|檢調|搜索|起訴|仲裁|裁定"),
            ("財務", r"營收|財報|財務報告|盈餘|股利|配息|背書保證|資金貸與|借款|公司債|庫藏股|減資|自結|限制員工|員工認股|基準日|現金增資|發行新股"),
            ("併購投資", r"合併|收購|併購|公開收購|股權|轉投資|合資|策略聯盟|設立.*子公司|子公司.*設立|分割|增資"),
            ("資產交易", r"取得|處分|不動產|使用權資產|設備|土地|廠房|有價證券"),
            ("會議", r"董事會|股東會|法人說明會|業績發表|說明會"), ("主管機關", r"證券交易所|櫃買中心|證期局|金管會|函辦理")]


def _roc8(s):
    s = str(s).strip()
    return f"{int(s[:-4]) + 1911}-{s[-4:-2]}-{s[-2:]}" if len(s) >= 6 and s[:-4].isdigit() else s


def p_mops():
    prev = load_prev("mops") or {}
    cache_p = DATA / "listed_basic.json"
    basic = {}
    try:
        c = json.loads(cache_p.read_text(encoding="utf-8")) if cache_p.exists() else {}
        if c.get("at", "") > (NOW - timedelta(days=7)).isoformat():
            basic = c.get("map") or {}
    except Exception:  # noqa: BLE001
        basic = {}
    errs = []
    if not basic:
        for mk, _, bu in MOPS_SRC:
            try:
                for r in gjson(bu, timeout=60):
                    r = {k.strip(): v for k, v in r.items()}
                    code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                    if code:
                        basic[code] = [str(r.get("住址") or r.get("Address") or "")[:40], str(r.get("公司簡稱") or r.get("CompanyAbbreviation") or "")[:10], str(r.get("產業別") or "")[:4], mk]
            except Exception as e:  # noqa: BLE001
                errs.append(f"{mk}基本資料: {safe_err(e)}")
        if basic:
            write_json(cache_p, {"at": NOW_ISO, "map": basic}, separators=(",", ":"))
    items = []
    for mk, u, _ in MOPS_SRC:
        try:
            for r in gjson(u, timeout=60):
                r = {k.strip(): v for k, v in r.items()}
                code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                subj = re.sub(r"\s+", " ", str(r.get("主旨") or r.get("Subject") or "")).strip()
                if not code or not subj:
                    continue
                cat = next((c for c, rx in MOPS_CAT if re.search(rx, subj)), "其他")
                b = basic.get(code) or ["", "", "", mk]
                pl = _place(b[0]) if b[0] else None
                items.append({"d": _roc8(r.get("發言日期") or r.get("Date") or ""), "tm": str(r.get("發言時間") or "").zfill(6)[:4], "code": code,
                              "name": str(r.get("公司名稱") or r.get("CompanyName") or b[1])[:16], "short": b[1], "mk": mk, "cat": cat, "t": subj[:120],
                              "desc": re.sub(r"\s+", " ", str(r.get("說明") or ""))[:300], "addr": b[0], "ll": pl[:2] if pl else None,
                              "place": pl[2] if pl else "", "u": f"https://mops.twse.com.tw/mops/#/web/t05st01?companyId={code}"})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{mk}重大訊息: {safe_err(e)}")
    # 開放資料只給最新一天：跟上一輪合併，留 14 天
    cutoff = (NOW.astimezone(TPE).date() - timedelta(days=14)).isoformat()
    keyset, merged = set(), []
    for it in items + (prev.get("items") or []):
        k = (it.get("code"), it.get("d"), it.get("t", "")[:40])
        if k in keyset or (it.get("d") or "") < cutoff:
            continue
        keyset.add(k); merged.append(it)
    if not merged:
        raise RuntimeError("mops: nothing " + "; ".join(errs)[:150])
    merged.sort(key=lambda x: (x.get("d", ""), x.get("tm", "")), reverse=True)
    for it in merged:  # 類別規則改了也套到舊資料
        it["cat"] = next((c for c, rx in MOPS_CAT if re.search(rx, it.get("t", ""))), "其他")
    cats: dict = {}
    for it in merged:
        cats[it["cat"]] = cats.get(it["cat"], 0) + 1
    return {"items": merged[:400], "cats": sorted(cats.items(), key=lambda x: -x[1]), "today": len(items), "errs": errs}


# ---------- 新公司：用經濟部商工登記查地址、負責人、資本額（結果快取，不重查） ----------
GCIS_CO = "https://data.gcis.nat.gov.tw/od/data/api/6BBA2268-1367-4B42-9CCA-BC17499EBE8C"


def _gcis_enrich(names, budget=40):
    cp = DATA / "gcis_cache.json"
    try:
        cache = json.loads(cp.read_text(encoding="utf-8")) if cp.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    n = 0
    for nm in names:
        if nm in cache or n >= budget or not nm.endswith("公司"):
            continue
        n += 1
        try:
            rows = gjson(GCIS_CO, params={"$format": "json", "$filter": f"Company_Name like {nm} and Company_Status eq 01", "$skip": 0, "$top": 5}, timeout=20) or []
            r = next((x for x in rows if x.get("Company_Name") == nm), rows[0] if rows else None)
            cache[nm] = {"addr": (r or {}).get("Company_Location", "")[:60], "boss": (r or {}).get("Responsible_Name", "")[:12],
                         "ban": (r or {}).get("Business_Accounting_NO", ""), "paid": num((r or {}).get("Paid_In_Capital_Amount"))} if r else {}
        except Exception as e:  # noqa: BLE001
            log("gcis", nm, e); break
        time.sleep(0.4)
    if n:
        write_json(cp, cache, separators=(",", ":"))
    return cache


# ---------- 台指期籌碼（期交所開放資料）----------
TAIFEX = "https://openapi.taifex.com.tw/v1/"


def p_taifex():
    rows = gjson(TAIFEX + "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate", timeout=40)
    want = {"臺股期貨": "台指期", "小型臺指期貨": "小台", "微型臺指期貨": "微台"}
    out, date = {}, ""
    for r in rows:
        name = want.get(str(r.get("ContractCode") or "").strip())
        if not name:
            continue
        who = str(r.get("Item") or "")
        who = "外資" if "外資" in who else "投信" if "投信" in who else "自營商" if "自營" in who else who
        rd = str(r.get("Date") or "")
        date = date or (roc_to_iso(rd) if len(rd) == 7 else f"{rd[:4]}-{rd[4:6]}-{rd[6:8]}")
        oi = num(r.get("OpenInterest(Net)"))
        out.setdefault(name, {})[who] = {"oi": oi, "vol": num(r.get("TradingVolume(Net)")), "val": round((num(r.get("ContractValueofOpenInterest(Net)(Thousands)")) or 0) / 100000, 1)}
        hist_put("taifex", f"{name}:{who}", date, oi)
    if not out:
        raise RuntimeError("taifex: no rows")
    for name, d in out.items():
        for who, v in d.items():
            h = hist_get("taifex", f"{name}:{who}", 20)
            v["chg"] = (h[-1] - h[-2]) if len(h) >= 2 else None
            v["spark"] = h
    pcr = []
    try:
        for r in gjson(TAIFEX + "PutCallRatio", timeout=40)[:10]:
            pcr.append({"d": str(r.get("Date")), "vol": num(r.get("PutCallVolumeRatio%")), "oi": num(r.get("PutCallOIRatio%"))})
    except Exception as e:  # noqa: BLE001
        log("pcr", e)
    return {"date": date, "fut": out, "pcr": pcr}


# ---------- 美股巨頭、期貨與美債（Yahoo）----------
US_BIG = [("NVDA", "Nvidia"), ("AAPL", "Apple"), ("MSFT", "Microsoft"), ("GOOGL", "Alphabet"), ("AMZN", "Amazon"), ("META", "Meta"),
          ("TSLA", "Tesla"), ("AVGO", "Broadcom"), ("TSM", "台積電 ADR")]
US_FUT = [("ES=F", "S&P 500 期", "idx"), ("NQ=F", "Nasdaq 期", "idx"), ("YM=F", "道瓊期", "idx"), ("RTY=F", "羅素 2000 期", "idx"), ("NIY=F", "日經期", "idx"),
          ("^IRX", "美債 3 個月", "y"), ("^TNX", "美債 10 年", "y"), ("^TYX", "美債 30 年", "y")]


def p_usbig():
    big, fut, errs = [], [], []
    for sym, name in US_BIG:
        try:
            q = yahoo_daily(sym, "2mo")
            big.append({"sym": sym, "name": name, "price": q["price"], "chg_pct": q["chg_pct"], "chg5_pct": q["chg5_pct"], "open": q["open"], "spark": q["closes"][-30:]})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{sym}: {safe_err(e)}")
    for sym, name, kind in US_FUT:
        try:
            q = yahoo_daily(sym, "2mo")
            cl = q["closes"]
            bp = round((cl[-1] - cl[-2]) * 100, 1) if kind == "y" and len(cl) >= 2 else None
            fut.append({"sym": sym, "name": name, "kind": kind, "price": q["price"], "chg_pct": q["chg_pct"], "bp": bp, "spark": cl[-30:]})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{sym}: {safe_err(e)}")
    adr = None
    try:
        tsm = next(x for x in big if x["sym"] == "TSM")["price"]
        twd = yahoo_daily("TWD=X", "1mo")["price"]
        tw = next((it["price"] for it in (RESULTS.get("tw_stocks") or {}).get("items", []) if it["code"] == "2330"), None) or ((RESULTS.get("tw_market") or {}).get("tsmc") or {}).get("price")
        if tsm and twd and tw:
            adr = {"premium": round(100 * (tsm * twd / 5 / tw - 1), 1), "tsm": tsm, "twd": twd, "tw": tw}
    except Exception as e:  # noqa: BLE001
        errs.append(f"ADR: {safe_err(e)}")
    if not big and not fut:
        raise RuntimeError("usbig: nothing " + "; ".join(errs)[:150])
    return {"big": big, "fut": fut, "adr": adr, "errs": errs[:4]}

# ---------- 時事：台灣 / 國際 / 關鍵字 / 訊號 ----------
# Vin 的關注領域（Google News 繁中）：每組顯示最新 3 則。帶引號＝精準比對。改這裡。
NEWS_GROUPS = [
    ("廣告與代理商", ['"廣告代理商"', '"比稿" 廣告 OR 行銷 OR 品牌', "廣告不實 OR 誇大不實 開罰", '"數位廣告" OR "廣告量" 台灣', "坎城創意節 OR 時報廣告金像獎 OR 4A創意獎 OR 龍璽"]),
    ("品牌與設計", ['"品牌重塑" OR "品牌升級"', "台灣設計展 OR 文博會 OR 金點設計獎", '"視覺識別" OR "包裝設計"', "家具展 OR 室內設計 OR 設計師品牌"]),
    ("AI 大廠與模型", ["OpenAI OR Anthropic OR DeepMind 發布 OR 推出", "ChatGPT OR Claude OR Gemini 新功能 OR 新模型", "AI agent OR AI 代理人 OR 智慧代理",
                  "en:OpenAI OR Anthropic OR \"Google DeepMind\" launches OR announces OR releases", "en:\"AI agent\" OR agentic launch"]),
    ("AI 與製作工具", ["Sora OR Runway OR Kling 影片", "生成式AI 廣告 OR 生成式AI 版權", "Figma OR Canva 新功能", "開源模型 OR Ollama OR 本地部署"]),
    ("市場與投資", ["槓桿ETF OR 00631L OR 00675L", "聯準會 利率 OR FOMC", "台積電 法說 OR 台積電 ADR"]),
    ("地緣與科技政策", ["台海 OR 共機 OR 軍演", "關稅 台灣 OR 232條款", "半導體 出口管制 OR 晶片法案"]),
    ("時尚與奢華", ["LVMH OR Kering OR Hermès OR 愛馬仕", '"quiet luxury" OR 老錢風 穿搭', "時裝週 OR 創意總監 上任", "精品 台灣 OR 精品 業績"]),
    ("資訊安全", ["資安 OR 駭客 OR 勒索軟體 OR 個資外洩", "資安署 OR 數位發展部 資安 OR 資安法", "資安 新創 OR 資安 募資 OR 資安 併購",
              "en:cybersecurity breach OR ransomware OR \"zero-day\"", "en:\"AI security\" OR \"agent security\" startup"]),
    ("生物科技", ["生技 新藥 OR 生技 募資 OR 生技 授權", "細胞治療 OR 基因治療 OR 再生醫療 OR 外泌體", "FDA 核准 OR 食藥署 核准 新藥",
              "en:biotech raises OR \"drug discovery\" AI", "en:\"AI biology\" OR \"protein design\" OR \"gene editing\""]),
    ("文化與生活", ["廟宇 OR 媽祖 OR 民間信仰", "紀念幣 OR 錢幣 拍賣", "獨立書店 OR 誠品", "灣區 OR 舊金山 OR 加州 台灣人", "潭子 OR 台中 北屯"]),
]
# Google News 是全文比對，標題常跟關鍵字無關；以下查詢要求標題本身要命中這些字才收
WATCH_MUST = {
    '"比稿" 廣告 OR 行銷 OR 品牌': r"比稿|提案|標案|代理",
    "廣告不實 OR 誇大不實 開罰": r"廣告|誇大|不實",
    '"數位廣告" OR "廣告量" 台灣': r"廣告|行銷|媒體",
    "坎城創意節 OR 時報廣告金像獎 OR 4A創意獎 OR 龍璽": r"坎城|金像|4A|龍璽|創意獎|廣告獎",
    '"品牌重塑" OR "品牌升級"': r"品牌",
    "生成式AI 廣告 OR 生成式AI 版權": r"廣告|版權|著作|行銷|品牌|創作",
    '"quiet luxury" OR 老錢風 穿搭': r"老錢|quiet luxury|靜奢|穿搭|時尚",
    "生技 新藥 OR 生技 募資 OR 生技 授權": r"新藥|募資|臨床|授權|併購|FDA|核准|試驗",
    "家具展 OR 室內設計 OR 設計師品牌": r"家具|室內|設計",
}
# 中港官媒、轉載站與明顯不相干的標題
WATCH_SRC_BLOCK = re.compile(r"大公|文匯|新華|人民網|中新|環球網|央視|觀察者|新浪|搜狐|網易|鳳凰|IndexBox|tkww|takungpao|wenweipo|chinanews|xinhua|people\.com|cctv|huanqiu|guancha|sina|sohu|163\.com|ifeng", re.I)
WATCH_NOISE = re.compile(r"抓去關|處置股|試駕|開箱|星座|運勢|今彩|威力彩|大樂透|發票中獎")
NEWS_ERRS: list = []
HOT_POOL: list = []


def _rss_date(d: str) -> str:
    d = (d or "").strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(d.replace("GMT", "+0000") if fmt.endswith("%z") else d, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TPE if "T" not in fmt else timezone.utc)
            return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except Exception:
            continue
    try:   # ISO 8601（dc:date，例如 2026-10-14T03:12:00+09:00）
        return datetime.fromisoformat(d.replace("Z", "+00:00")).astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except Exception:  # noqa: BLE001
        return ""


def _rss(url, source, limit=8, strip_source=False, **params):
    try:
        raw = get(url, params=params or None).content
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (403, 429):
            from curl_cffi import requests as cffi
            r = cffi.get(url, params=params or None, impersonate="chrome", timeout=25); r.raise_for_status(); raw = r.content
        else:
            raise
    root = ET.fromstring(raw.lstrip(b"\xef\xbb\xbf \r\n\t"))
    out = []
    for it in (e for e in root.iter() if isinstance(e.tag, str) and (e.tag == "item" or e.tag.endswith("}item"))):   # RSS 1.0（日經亞洲）的 item 有命名空間
        title = (it.findtext("title") or it.findtext("{*}title") or "").strip()
        src = source
        if strip_source and " - " in title:  # Google News：標題 - 來源
            title, tail = title.rsplit(" - ", 1)
            src = source or tail
        if not title:
            continue
        out.append({"source": src[:12], "title": title[:90], "url": (it.findtext("link") or it.findtext("{*}link") or "").strip(),
                    "at": _rss_date(it.findtext("pubDate") or it.findtext("{*}date") or it.findtext("{*}pubDate") or "")})
        if len(out) >= limit:
            break
    return out


def _gnews(q, source="", limit=6, lang="zh"):
    loc = {"hl": "en-US", "gl": "US", "ceid": "US:en"} if lang == "en" else {"hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"}
    return _rss("https://news.google.com/rss/search", source, limit, strip_source=True, q=q, **loc)


def _try(name, fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        log("news", name, e); NEWS_ERRS.append(f"{name}: {safe_err(e)}"); return []


def _dedupe_sort(items, limit):
    seen, out = set(), []
    for it in sorted(items, key=lambda x: x.get("at") or "", reverse=True):
        k = re.sub(r"\W+", "", it["title"])[:30]
        if k in seen:
            continue
        seen.add(k); out.append(it)
        if len(out) >= limit:
            break
    return out


def _gdelt_signal():
    """全球英文新聞提到 Taiwan 的量（近 24h vs 前 48h）與平均語調。"""
    sig = {}
    vol = None
    for attempt in range(3):  # GDELT 對 GitHub 共用 IP 很常 429，退避重試
        try:
            vol = gjson("https://api.gdeltproject.org/api/v2/doc/doc", params={"query": "Taiwan", "mode": "timelinevol", "timespan": "3d", "format": "json"})
            break
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 429 and attempt < 2:
                time.sleep(20 * (attempt + 1)); continue
            raise
    pts = [(p["date"], float(p["value"])) for p in vol["timeline"][0]["data"] if p.get("value") is not None]
    cut = (NOW - timedelta(hours=24)).strftime("%Y%m%dT%H%M%SZ")
    recent = [v for d, v in pts if d >= cut]; before = [v for d, v in pts if d < cut]
    if recent and before:
        sig["vol"] = round(sum(recent) / len(recent), 3)
        sig["vol_ratio"] = round((sum(recent) / len(recent)) / max(1e-6, sum(before) / len(before)), 2)
    prev_g = (load_prev("news") or {}).get("signals", {}).get("gdelt") or {}
    tone_fresh = prev_g.get("tone_at") and (NOW - datetime.fromisoformat(prev_g["tone_at"].replace("Z", "+00:00"))) < timedelta(hours=1)
    for attempt in range(0 if tone_fresh else 2):  # 語調一小時內有值就不重抓；GDELT 大約一分鐘只肯給一次
        time.sleep(20 if attempt == 0 else 40)
        try:
            tone = gjson("https://api.gdeltproject.org/api/v2/doc/doc", params={"query": "Taiwan", "mode": "timelinetone", "timespan": "24h", "format": "json"})
            tp = [float(p["value"]) for p in tone["timeline"][0]["data"] if p.get("value") is not None]
            if tp:
                sig["tone"] = round(sum(tp) / len(tp), 2); sig["tone_at"] = NOW_ISO
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 1:
                log("gdelt tone", e)
    if "tone" not in sig:
        prev = (load_prev("news") or {}).get("signals", {}).get("gdelt") or {}
        if prev.get("tone") is not None and prev.get("tone_at") and (NOW - datetime.fromisoformat(prev["tone_at"].replace("Z", "+00:00"))) < timedelta(hours=6):
            sig["tone"], sig["tone_at"] = prev["tone"], prev["tone_at"]
    if not sig:
        raise RuntimeError("gdelt empty")
    return sig


try:
    from opencc import OpenCC
    _cc = OpenCC("s2twp")  # 維基標題常是簡體，轉台灣用語
except Exception:  # noqa: BLE001
    _cc = None


def _wiki_top(lang, limit=5):
    js = None
    for back in (1, 2):  # 昨日統計通常 UTC 上午才出，沒有就退一天
        d = (NOW - timedelta(days=back)).strftime("%Y/%m/%d")
        try:
            js = gjson(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/{lang}.wikipedia/all-access/{d}",
                       headers={"User-Agent": "dalta-intel/1.0 (personal dashboard)"})
            break
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404 and back == 1:
                continue
            raise
    skip = re.compile(r"^(Main_Page|Wikipedia:|Special:|特殊:|File:|Portal:|Help:|Talk:|Category:|Wikipedia：|首页|首頁|-)")
    out = []
    for a in js["items"][0]["articles"]:
        t = a["article"]
        if skip.search(t) or ":" in t:
            continue
        title = t.replace("_", " ")
        if lang == "zh" and _cc:
            title = _cc.convert(title)
        out.append({"title": title[:30], "views": a["views"], "url": f"https://{lang}.wikipedia.org/wiki/{t}"})
        if len(out) >= limit:
            break
    return out


# 開獎、樂透這類每天固定發的稿件不是新聞訊號，會擠掉真的頭條
NEWS_NOISE = re.compile(r"今彩\s*539|威力彩|大樂透|雙贏彩|3星彩|4星彩|賓果賓果|樂透|統一發票.*(?:中獎號碼|開獎)|頭獎.*(?:槓龜|中獎)")


# ---------- 全球新聞：國際媒體英文標題 → 台灣用語中文＋發生地點（放到地球上） ----------
# BBC、半島電視台、NPR、衛報（有金鑰時）；翻譯和地點用 Gemini（免費額度），同一則只翻一次（快取），每小時抓一次
WORLD_FEEDS = [("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"), ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
               ("NPR", "https://feeds.npr.org/1004/rss.xml"), ("BBC 商業", "https://feeds.bbci.co.uk/news/business/rss.xml"),
               # 亞洲來源：英美媒體只會報亞洲的大事，日韓中東南亞跟台灣最相關的反而最少
               ("日經亞洲", "https://asia.nikkei.com/rss/feed/nar"), ("南華早報", "https://www.scmp.com/rss/91/feed"),
               ("韓聯社", "https://en.yna.co.kr/RSS/news.xml"), ("CNA 新加坡", "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6511"),
               ("日本時報", "https://www.japantimes.co.jp/feed/"),
               # Bloomberg 官方免費 RSS（標題＋連結）：只拿來判斷「影響台灣」，內文有付費牆不抓
               ("彭博市場", "https://feeds.bloomberg.com/markets/news.rss"), ("彭博經濟", "https://feeds.bloomberg.com/economics/news.rss"),
               ("彭博 Gurman", "https://www.bloomberg.com/authors/AS7Hj1mBMGM/mark-gurman.rss")]
WNEWS_CACHE = DATA / "worldnews_cache.json"

# ---------- 台灣還沒報：國外產業與日本消費媒體裡的新東西，查台灣中文新聞近 30 天報過幾次，報得越少越前面 ----------
GAP_FEEDS = [("PR TIMES", "https://prtimes.jp/index.rdf", 40), ("FASHIONSNAP", "https://www.fashionsnap.com/rss.xml", 25),
             ("WWDJAPAN", "https://www.wwdjapan.com/feed", 25), ("Glossy", "https://www.glossy.co/feed/", 15),
             ("Wallpaper*", "https://www.wallpaper.com/feeds/all", 20), ("Modern Retail", "https://www.modernretail.co/feed/", 10),
             ("Retail Dive", "https://www.retaildive.com/feeds/news/", 10), ("Skift", "https://skift.com/feed/", 10),
             ("彭博科技", "https://feeds.bloomberg.com/technology/news.rss", 20)]
GAP_CACHE = DATA / "gap_cache.json"
GAP_CATS = ("美妝保健", "家居設計", "時尚", "零售通路", "餐飲", "旅遊", "科技商業模式", "其他")


def p_gap():
    errs, raw = [], []
    for src, url, lim in GAP_FEEDS:
        try:
            raw += _rss(url, src, lim)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    if not raw:
        raise RuntimeError("gap: nothing " + "; ".join(errs)[:160])
    cache = {}
    if GAP_CACHE.exists():
        try:
            cache = json.loads(GAP_CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    seen = cache.setdefault("items", {})   # key → 判讀結果（含來源、時間），留 14 天
    tw = cache.setdefault("tw", {})        # 關鍵字 → [台灣報導數, 查詢時間]
    key = lambda it: re.sub(r"\W+", "", it["title"].lower())[:60]
    now = NOW.timestamp()
    todo = [it for it in raw if key(it) not in seen]
    for b in range(0, len(todo) if GEMINI_KEY else 0, 40):
        part = todo[b:b + 40]
        lines = "\n".join(f'{i}. [{it["source"]}] {it["title"]}' for i, it in enumerate(part))
        prompt = ("你是趨勢研究員，幫讀者掌握「國外已經在發生、台灣可能還沒有」的新東西。下面是日本與歐美產業媒體的新聞標題（日文、英文都有）。"
                  "score 0～3：0＝例行消息（財報、人事、促銷、聯名周邊、名人、活動預告、單純新品上市而台灣同類很多）；1＝普通；2＝有新意的產品、服務或做法；"
                  "3＝明確的新商業模式、新消費行為、新通路或新的設計手法，代表市場正在變。寧可給低分，大部分應該是 0 或 1。"
                  "zh：台灣用語的繁體中文標題，30 字內，不要中國用語。what：score 2 以上才寫，一句話說新在哪裡，30 字內。"
                  "cat：" + "|".join(GAP_CATS) + "。"
                  "kw：score 2 以上才寫，台灣人如果要搜尋這件事會打的中文關鍵字，2～8 字，寫品類或做法本身（例如「外泌體保養」「無人古著店」「訂閱制穿戴」），不要寫公司全名。"
                  "kw_en：品牌名或原文關鍵字，沒有就空字串。land：score 2 以上才寫，台灣要做起來缺什麼條件（法規、通路、價格帶、習慣），25 字內。"
                  "只回 JSON：{\"items\": [{\"i\": 編號, \"score\": 分數, \"zh\": \"\", \"what\": \"\", \"cat\": \"\", \"kw\": \"\", \"kw_en\": \"\", \"land\": \"\"}]}\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=8000, timeout=90, lite_first=True, max_models=3)
            for r in _items_of(data):
                try:
                    it = part[int(r.get("i"))]
                    sc = max(0, min(3, int(r.get("score") or 0)))
                except (TypeError, ValueError, IndexError):
                    continue
                cat = str(r.get("cat") or "")
                seen[key(it)] = {"src": it["source"], "url": it["url"], "at": it["at"] or NOW.isoformat(), "en": it["title"], "score": sc,
                                 "zh": str(r.get("zh") or "")[:40], "what": str(r.get("what") or "")[:50] if sc >= 2 else "",
                                 "cat": cat if cat in GAP_CATS else "其他", "kw": str(r.get("kw") or "")[:12] if sc >= 2 else "",
                                 "kw_en": str(r.get("kw_en") or "")[:30] if sc >= 2 else "", "land": str(r.get("land") or "")[:40] if sc >= 2 else ""}
        except Exception as e:  # noqa: BLE001
            errs.append("判讀: " + safe_err(e)); break
    # 台灣報導數：Google 新聞（台灣繁中）近 30 天，中文關鍵字與原文各查一次取大的；一天查一次
    cut = (NOW - timedelta(days=14)).isoformat()
    picks = [v for v in seen.values() if v["score"] >= 2 and v.get("kw") and (v.get("at") or "") >= cut]
    picks.sort(key=lambda v: -v["score"])   # 查詢額度先給新意最高的
    q_n = 0
    for v in picks:
        for term in [v["kw"], v.get("kw_en")]:
            if not term or (term in tw and now - tw[term][1] < 86400):
                continue
            if q_n >= 30 or time.time() - START_TS > 560:
                break
            try:
                tw[term] = [len(_gnews(f'"{term}" when:30d', "", 40)), now]; q_n += 1
                time.sleep(0.4)
            except Exception as e:  # noqa: BLE001
                errs.append(f"台灣查詢 {term}: {safe_err(e)}"); break
    out = []
    for v in picks:
        ns = [tw[t][0] for t in (v["kw"], v.get("kw_en")) if t and t in tw]
        if not ns:
            continue
        out.append({**{k: v[k] for k in ("zh", "what", "cat", "kw", "land", "src", "url", "at", "score")}, "tw_n": max(ns)})
    # 落差排序：台灣報得越少越前面，再看新意分數、越新越前
    out.sort(key=lambda x: x.get("at") or "", reverse=True)
    out.sort(key=lambda x: (min(x["tw_n"], 6), -x["score"]))   # 穩定排序：同一級裡越新越前
    gap = [x for x in out if x["tw_n"] <= 3]
    cache["items"] = {k: v for k, v in seen.items() if (v.get("at") or "") >= cut}
    cache["tw"] = {k: v for k, v in tw.items() if now - v[1] < 7 * 86400}
    write_json(GAP_CACHE, cache, separators=(",", ":"))
    return {"items": gap[:30], "known": [x for x in out if x["tw_n"] > 3][:10], "n_read": len(seen), "n_new": sum(1 for v in seen.values() if v["score"] >= 2),
            "errs": errs[:6], "src": "PR TIMES、FASHIONSNAP、WWDJAPAN、Glossy、Wallpaper*、Modern Retail、Retail Dive、Skift、彭博科技；新意與關鍵字由 Gemini 判讀，台灣報導數查 Google 新聞（台灣繁中，近 30 天）"}


def _items_of(data):
    """Gemini 有時回 {"items": [...]}，有時直接回 [...]：兩種都收，只留 dict。"""
    xs = data.get("items") if isinstance(data, dict) else data if isinstance(data, list) else None
    return [x for x in (xs or []) if isinstance(x, dict)]


def p_worldnews():
    errs, raw = [], []
    for src, url in WORLD_FEEDS:
        try:
            raw += _rss(url, src, 12)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    if GUARDIAN_KEY:
        try:
            js = gjson("https://content.guardianapis.com/search", params={"section": "world", "order-by": "newest", "page-size": 12, "api-key": GUARDIAN_KEY})
            raw += [{"source": "Guardian", "title": r["webTitle"][:120], "url": r["webUrl"], "at": r["webPublicationDate"]} for r in js["response"]["results"]]
        except Exception as e:  # noqa: BLE001
            errs.append("Guardian: " + safe_err(e))
    # 每家各留最新 10 則再合併（沒有日期的來源，例如日經亞洲，不會因為排序被擠掉）
    per, seen_k = {}, set()
    for it in raw:
        per.setdefault(it["source"], []).append(it)
    items = []
    for src_, xs in per.items():
        for it in sorted(xs, key=lambda x: x.get("at") or "", reverse=True)[:10]:
            k_ = re.sub(r"\W+", "", it["title"])[:30]
            if k_ not in seen_k:
                seen_k.add(k_); items.append(it)
    items.sort(key=lambda x: x.get("at") or "", reverse=True)
    if not items:
        raise RuntimeError("worldnews: nothing " + "; ".join(errs)[:160])
    cache = {}
    if WNEWS_CACHE.exists():
        try:
            cache = json.loads(WNEWS_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    key = lambda it: re.sub(r"\W+", "", it["title"].lower())[:60]
    WN_VER = 3   # 評分標準或譯名規則改版：舊結果作廢重算一次
    todo = [it for it in items if (cache.get(key(it)) or {}).get("v") != WN_VER]
    for b in range(0, len(todo) if GEMINI_KEY else 0, 40):   # 一次 40 則；大多數已在快取，平常每小時只翻新進來的幾則
        part = todo[b:b + 40]
        lines = "\n".join(f'{i}. [{it["source"]}] {it["title"]}' for i, it in enumerate(part))
        prompt = ("你是台灣的國際新聞編輯。把下面的國際新聞英文標題翻成台灣用語的繁體中文新聞標題（自然、精簡，像台灣媒體會下的標題；人名地名用台灣常見譯名，不要中國用語；國名要譯對，例如 Philippines＝菲律賓、Netherlands＝荷蘭、Czech＝捷克），"
                  "判斷新聞主要發生在哪裡，並評估它對台灣的影響。"
                  "tw 是 0～5 分：0＝跟台灣無關（他國國內社會新聞、地方事故）；1＝間接；2＝值得留意；3＝明顯影響台灣；4＝重大影響；5＝直接衝擊台灣。"
                  "影響要看五個面向而且一樣重：經濟與市場（匯率、利率、股市、出口、關稅）、產業與供應鏈（半導體、電子、製造、能源、原物料）、消費與生活（物價、旅遊、消費趨勢）、科技（AI、平台、法規）、安全與外交（台海、區域衝突）。"
                  "不要只因為跟軍事或政治有關就給高分；評論、專欄、分析、專家意見（標題是問句或「某某說」）最多 2 分，要有實際發生的事件、政策或數據才給 3 分以上。不要因為新聞很大就給高分，要看跟台灣的關係。"
                  "why：tw 2 分以上才寫，用一句 25 字內的白話說跟台灣的關係（例如：日圓走弱，台灣出口日本的價格競爭變難），其他給空字串。"
                  "只回 JSON：{\"items\": [{\"i\": 編號, \"zh\": \"中文標題\", \"place\": \"地點（台灣譯名，國家或城市）\", "
                  "\"lat\": 緯度, \"lon\": 經度, \"cat\": \"政治|戰爭衝突|經濟|科技|災害|社會|其他\", \"tw\": 分數, \"why\": \"跟台灣的關係\"}]}。無法判斷地點時 place 給空字串、lat/lon 給 null。\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=8000, timeout=90, lite_first=True, max_models=3)
            for r in _items_of(data):
                try:
                    it = part[int(r.get("i"))]
                except (TypeError, ValueError, IndexError):
                    continue
                lat, lon = r.get("lat"), r.get("lon")
                ok = isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90 and -180 <= lon <= 180
                try:
                    tw = max(0, min(5, int(r.get("tw") or 0)))
                except (TypeError, ValueError):
                    tw = 0
                cache[key(it)] = {"zh": str(r.get("zh") or "")[:60], "place": str(r.get("place") or "")[:16], "ll": [round(lon, 2), round(lat, 2)] if ok else None,
                                  "cat": str(r.get("cat") or "")[:6], "tw": tw, "why": str(r.get("why") or "")[:40] if tw >= 2 else "", "v": WN_VER}
        except Exception as e:  # noqa: BLE001
            errs.append("翻譯: " + safe_err(e)); break
    if todo and not GEMINI_KEY:
        errs.append("翻譯: 沒有設定 GEMINI_API_KEY，先顯示原文")
    out = []
    now = datetime.now(timezone.utc)
    def _age_h(at):
        try:
            return max(0.0, (now - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds() / 3600)
        except Exception:  # noqa: BLE001
            return 24.0
    for it in items:
        c = cache.get(key(it)) or {}
        out.append({"t": c.get("zh") or "", "en": it["title"], "src": it["source"], "url": it["url"], "at": it["at"], "place": c.get("place") or "", "ll": c.get("ll"), "cat": c.get("cat") or "",
                    "tw": c.get("tw"), "why": c.get("why") or ""})
    # 同一件事有幾家媒體在報：跟台灣沒直接關係、但全世界都在報的大事，也要排得上來
    groups = []
    if GEMINI_KEY and len(out) > 3:
        lines = "\n".join(f'{i}. [{x["src"]}] {x["en"]}' for i, x in enumerate(out))
        prompt = ("下面是不同媒體的國際新聞英文標題。找出在報導同一個事件的標題（同一件事的不同報導、後續發展也算；只是同一個國家或同一類主題不算）。"
                  "只回 JSON：{\"groups\": [[編號, 編號, ...], ...]}，只列 2 則以上的群組，每則最多出現在一個群組。\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=3000, timeout=60, lite_first=True, max_models=2)
            used = set()
            for g in (data.get("groups") if isinstance(data, dict) else data if isinstance(data, list) else None) or []:
                ids = []
                for v in g if isinstance(g, list) else []:
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= v < len(out) and v not in used:
                        ids.append(v); used.add(v)
                if len(ids) >= 2:
                    groups.append(ids)
        except Exception as e:  # noqa: BLE001
            errs.append("同事件比對: " + safe_err(e))
    outlet = lambda src: re.sub(r"\s*商業$", "", src)   # BBC 和 BBC 商業算同一家
    gid = {}
    for k, ids in enumerate(groups):
        for i in ids:
            gid[i] = k
    merged, done = [], set()
    for i, x in enumerate(out):
        if i in done:
            continue
        ids = groups[gid[i]] if i in gid else [i]
        done.update(ids)
        xs = [out[j] for j in ids]
        # 代表那一則：有中文翻譯的優先，再看跟台灣的關係、越新越前面
        rep_ = max(xs, key=lambda y: (bool(y["t"]), y["tw"] or 0, y["at"] or ""))
        srcs = list(dict.fromkeys(outlet(y["src"]) for y in xs))
        r = dict(rep_)
        r["tw"] = max((y["tw"] or 0) for y in xs) if any(y["tw"] is not None for y in xs) else None
        r["why"] = next((y["why"] for y in sorted(xs, key=lambda y: -(y["tw"] or 0)) if y["why"]), "")
        r["n_src"] = len(srcs)
        r["srcs"] = srcs
        r["also"] = [{"src": y["src"], "url": y["url"], "en": y["en"]} for y in xs if y is not rep_][:5]
        r["at"] = max((y["at"] or "") for y in xs)
        merged.append(r)
    # 排序分數＝跟台灣的關係＋幾家在報（多一家約加 0.8 分），越舊越往後（每 8 小時大約扣 1 分）
    score = lambda x: (x["tw"] if x["tw"] is not None else 1) + 0.8 * (x["n_src"] - 1) - _age_h(x["at"]) / 8
    merged.sort(key=lambda x: -score(x))
    out = merged[:40]
    keep = {key(it) for it in items}
    cache = {k: v for k, v in cache.items() if k in keep or len(cache) < 800}
    write_json(WNEWS_CACHE, cache)
    return {"items": out, "n_zh": sum(1 for x in out if x["t"]), "n_tw": sum(1 for x in out if (x["tw"] or 0) >= 3), "n_big": sum(1 for x in out if x["n_src"] >= 3), "errs": errs[:8],
            "src": "BBC、半島電視台、NPR、衛報、日經亞洲、南華早報、韓聯社、CNA、日本時報、彭博；中文翻譯、地點與「對台灣的影響」由 Gemini 判斷"}


# ---------- 政府補助與徵件：Google 新聞找公告 → Gemini 判斷是不是「現在還能申請」並抽出主辦、對象、金額、截止日 ----------
GRANT_Q = ["補助 徵件", "補助計畫 受理申請", "徵件 獎金 新創", "計畫 徵求 提案 補助", "SBIR 受理申請", "文化部 補助 徵件", "經濟部 補助 申請",
           "青年 創業 補助 申請", "設計 獎勵 徵件", "數位轉型 補助 中小企業"]
GRANTS_CACHE = DATA / "grants_cache.json"
GRANT_CATS = ("新創與產業", "數位與 AI", "文化藝術與設計", "地方與社區", "青年與就業", "農業與環境", "其他")


def p_grants():
    raw, errs = [], []
    for q in GRANT_Q:
        try:
            raw += _gnews(q + " when:14d", limit=15)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{q}: {safe_err(e)}")
        time.sleep(0.5)
    items = _dedupe_sort(raw, 120)
    if not items:
        raise RuntimeError("grants: nothing " + "; ".join(errs)[:160])
    try:
        cache = json.loads(GRANTS_CACHE.read_text(encoding="utf-8")) if GRANTS_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    key = lambda it: re.sub(r"\W+", "", it["title"])[:50]
    todo = [it for it in items if key(it) not in cache][:80]
    if todo and GEMINI_KEY:
        lines = "\n".join(f'{i}. [{it["source"]}] {it["title"]}' for i, it in enumerate(todo))
        prompt = (f"今天是 {TODAY_TPE:%Y-%m-%d}。下面是台灣的新聞標題。判斷每則是不是「現在還可以申請或報名」的補助、獎勵、徵件、競賽、計畫徵求"
                  "（ok=true）；得獎名單、成果發表、已經結束、單純政策宣示、個人福利（老人、育兒、早療、租屋、節能家電退稅這類給一般民眾的補貼）都是 ok=false。\n"
                  "ok=true 的再抽出：name 計畫名稱（精簡，30 字內）、org 主辦單位、who 申請對象（例如 中小企業、新創、個人創作者、藝文團體、社區、學生）、"
                  "amt 最高金額或獎金（原文寫法，沒有就空字串）、due 截止日 YYYY-MM-DD（標題沒寫就空字串）、"
                  "cat 分類（只能是：" + "、".join(GRANT_CATS) + "）、fit 0～3（對「小型創意設計公司或個人工作室」有沒有機會申請：3 很適合、0 不可能）。\n"
                  '只回 JSON：{"items": [{"i": 編號, "ok": true, "name": "", "org": "", "who": "", "amt": "", "due": "", "cat": "", "fit": 0}]}\n\n' + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=7000, timeout=60, lite_first=True, max_models=2)
            for r in _items_of(data):
                try:
                    it = todo[int(r.get("i"))]
                except (TypeError, ValueError, IndexError):
                    continue
                if not r.get("ok"):
                    cache[key(it)] = {"ok": 0}; continue
                due = str(r.get("due") or "")
                try:
                    fit = max(0, min(3, int(r.get("fit") or 0)))
                except (TypeError, ValueError):
                    fit = 0
                cache[key(it)] = {"ok": 1, "name": str(r.get("name") or it["title"])[:40], "org": str(r.get("org") or "")[:20], "who": str(r.get("who") or "")[:20],
                                  "amt": str(r.get("amt") or "")[:20], "due": due if re.match(r"^\d{4}-\d{2}-\d{2}$", due) else "",
                                  "cat": r.get("cat") if r.get("cat") in GRANT_CATS else "其他", "fit": fit}
        except Exception as e:  # noqa: BLE001
            errs.append("判讀: " + safe_err(e))
    elif todo:
        errs.append("沒有設定 GEMINI_API_KEY")
    today = TODAY_TPE.strftime("%Y-%m-%d")
    out, seen = [], set()
    for it in items:
        c = cache.get(key(it)) or {}
        if not c.get("ok") or (c.get("due") and c["due"] < today):
            continue
        nk = re.sub(r"\W+", "", c["name"])[:16]   # 同一個計畫被好幾家報導：留一則
        if nk in seen:
            continue
        seen.add(nk)
        out.append({**{k: c.get(k) for k in ("name", "org", "who", "amt", "due", "cat", "fit")}, "t": it["title"], "url": it["url"], "src": it["source"], "at": it["at"]})
    # 排序：適合程度 → 有截止日的越近越前面 → 越新越前面
    out.sort(key=lambda x: (-(x["fit"] or 0), x["due"] or "9999", -(datetime.fromisoformat(x["at"].replace("Z", "+00:00")).timestamp() if x.get("at") else 0)))
    keep = {key(it) for it in items}
    cache = {k: v for k, v in cache.items() if k in keep or len(cache) < 1500}
    write_json(GRANTS_CACHE, cache)
    return {"items": out[:40], "n": len(out), "errs": errs[:6], "src": "Google 新聞（近兩週的補助、徵件、計畫徵求公告）；是否還能申請、對象、金額、截止日由 Gemini 從標題判讀，申請前請看原公告"}


# ---------- 觀光：觀光署統計資料庫（來台旅客、國人出國，年資料）＋台北市一般旅館營運（月資料） ----------
TOUR_IN, TOUR_OUT = "https://stat.taiwan.net.tw/data/opendata/7", "https://stat.taiwan.net.tw/data/opendata/1"
TPE_HOTEL = "https://data.taipei/api/dataset/bc56b492-1d11-4638-966a-0aeaaca0fc46/resource/ca04a980-91a4-40f6-9d3e-51803eec8fef/download"


def _tour_years(url):
    """觀光署「歷年」表：第一欄地區、第二欄國家（中英文），後面每欄一年。回傳 (年份清單, {國家: [每年人數]}, 總計)"""
    import csv, io
    txt = get(url).content.decode("utf-8-sig", "replace")
    rows = list(csv.reader(io.StringIO(txt)))
    head = rows[0]
    yi = [i for i, h in enumerate(head) if re.match(r"^\d{4}$", h.strip())]
    years = [int(head[i]) for i in yi]
    num = lambda v: float(re.sub(r"[^\d.]", "", v) or 0)
    data, total = {}, None
    for r in rows[1:]:
        if len(r) < max(yi) + 1:
            continue
        name = re.sub(r"\s*[A-Za-z(].*$", "", (r[1] or r[0]).strip()).replace("．", "・").replace(".", "・")
        vals = [num(r[i]) for i in yi]
        if re.search(r"總計", r[0] + r[1]) or r[0].strip() in ("合計", "總計", "Total"):
            total = vals; continue
        if not name or re.search(r"小計|合計|其他|地區$|未列明", name):
            continue
        data[name] = vals
    if total is None:
        total = [sum(v[i] for v in data.values()) for i in range(len(years))]
    return years, data, total


def p_tourism():
    out, errs = {}, []
    for key, url in (("inbound", TOUR_IN), ("outbound", TOUR_OUT)):
        try:
            years, data, total = _tour_years(url)
            j = max(i for i in range(len(years)) if total[i] > 0)
            yoy = lambda a, b: round((a - b) / b * 100, 1) if b else None
            rows = [{"name": k, "n": int(v[j]), "prev": int(v[j - 1]), "yoy": yoy(v[j], v[j - 1]), "pre": int(v[years.index(2019)]) if 2019 in years else None,
                     "spark": [int(x) for x in v[max(0, j - 9):j + 1]]} for k, v in data.items() if v[j] > 0]
            rows.sort(key=lambda x: -x["n"])
            big = [r for r in rows if r["n"] >= 50000 and r["yoy"] is not None]
            out[key] = {"year": years[j], "total": int(total[j]), "yoy": yoy(total[j], total[j - 1]),
                        "vs2019": round(total[j] / total[years.index(2019)] * 100, 1) if 2019 in years and total[years.index(2019)] else None,
                        "spark": [int(x) for x in total[max(0, j - 9):j + 1]], "spark_years": years[max(0, j - 9):j + 1],
                        "top": rows[:12], "rise": sorted(big, key=lambda x: -x["yoy"])[:6], "fall": sorted(big, key=lambda x: x["yoy"])[:4]}
        except Exception as e:  # noqa: BLE001
            errs.append(f"{key}: {safe_err(e)}")
    try:
        import csv, io
        raw = get(TPE_HOTEL).content
        txt = None
        for enc in ("utf-8-sig", "big5", "cp950"):
            try:
                txt = raw.decode(enc); break
            except UnicodeDecodeError:
                continue
        rows = list(csv.reader(io.StringIO(txt or "")))
        num = lambda v: float(re.sub(r"[^\d.]", "", v) or 0)
        hm = []
        for r in rows[1:]:
            m = re.match(r"^(\d{2,3})/(\d{1,2})$", (r[0] or "").strip()) if r else None
            if not m or len(r) < 6:
                continue
            hm.append({"m": f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}", "rooms": int(num(r[2])), "occ": num(r[3]), "price": int(num(r[4])), "rev": int(num(r[5]))})
        hm.sort(key=lambda x: x["m"])
        if hm:
            last = hm[-1]; ly = next((x for x in hm if x["m"] == f"{int(last['m'][:4]) - 1}{last['m'][4:]}"), None)
            out["tpe_hotel"] = {"rows": hm[-25:], "last": last, "occ_yoy_pp": round(last["occ"] - ly["occ"], 1) if ly else None,
                                "price_yoy": round((last["price"] - ly["price"]) / ly["price"] * 100, 1) if ly and ly["price"] else None}
    except Exception as e:  # noqa: BLE001
        errs.append("台北旅館: " + safe_err(e))
    if not out:
        raise RuntimeError("tourism: nothing " + "; ".join(errs)[:160])
    return {**out, "errs": errs, "src": "交通部觀光署觀光統計資料庫（來台旅客居住地、國人出國首站，年資料）・臺北市一般旅館營運報表（月資料）"}


# ---------- 物價細項：台北市主計處「消費者物價基本分類指數」月資料（全國的主計總處資料庫擋 GitHub IP；台北市的比全國早一個月出） ----------
def _dg_cpi_national():
    """台灣抓取站存的主計總處 SDMX（A030101015 消費者物價基本分類指數）→ 同 p_prices 格式；年增率自己用指數算。"""
    for k in ("static/dg_cpi_basic", "static/dg_cpi_basic_m", "static/dg_cpi_enc", "static/dg_cpi_full"):
        try:
            d = relay_get(k)
        except Exception:  # noqa: BLE001
            continue
        js = d.get("json") or {}
        data = js.get("data") or {}
        st = data.get("structure") or js.get("structure") or {}
        dims = st.get("dimensions") or {}
        sdim = (dims.get("series") or [{}])[0].get("values") or []
        odim = (dims.get("observation") or [{}])[0].get("values") or []
        per = []
        for v in odim:
            m = re.search(r"(\d{4})\D*?(\d{1,2})$", str(v.get("id") or ""))
            per.append(f"{m.group(1)}-{int(m.group(2)):02d}" if m else None)
        ser = ((data.get("dataSets") or [{}])[0].get("series")) or {}
        if not ser or not per:
            continue
        rows = {}
        for key, sv in ser.items():
            i = int(str(key).split(":")[0])
            if i >= len(sdim):
                continue
            raw = str(sdim[i].get("name") or "").strip()
            vals = {}
            for oi, ov in ((sv or {}).get("observations") or {}).items():
                try:
                    pp, val = per[int(oi)], float((ov or [None])[0])
                except (TypeError, ValueError, IndexError):
                    continue
                if pp:
                    vals[pp] = val
            rows[raw] = vals
        months = sorted({pp for v in rows.values() for pp in v})
        if len(months) < 13:
            continue
        last = months[-1]
        ly = f"{int(last[:4]) - 1}{last[4:]}"
        items = []
        for raw, vals in rows.items():
            if last not in vals:
                continue
            lvl = 0 if raw == "總指數" else 1 if re.match(r"^[一二三四五六七八九十]+[.．、]", raw) else 3 if re.match(r"^[(（]", raw) else 2
            name = re.sub(r"^[一二三四五六七八九十]+[.．、]|^\d+[.．、]|^[(（]\d+[)）]", "", raw).strip()
            yoy = round((vals[last] - vals[ly]) / vals[ly] * 100, 2) if vals.get(ly) else None
            spark = []
            for mm in months[-13:]:
                y_ = f"{int(mm[:4]) - 1}{mm[4:]}"
                spark.append(round((vals[mm] - vals[y_]) / vals[y_] * 100, 2) if vals.get(mm) and vals.get(y_) else None)
            items.append({"name": name, "lvl": lvl, "idx": vals[last], "yoy": yoy, "spark": spark})
        if items:
            return {"month": last, "area": "全國", "items": items, "n": len(items), "src": "行政院主計總處 消費者物價基本分類指數（台灣抓取站代抓）"}
    return None


RELAY_RUNS_DAY = 17 * 4 + 7    # 07–23 點每 15 分鐘、深夜每小時
RELAY_SKIP_DAY = 7 * 3         # 深夜非整點被叫醒、馬上結束的次數
RELAY_BOOT_SEC = 10            # 每次啟動容器、下載程式的額外秒數（估計值，Cloud Run 也算錢）
FREE = {"vcpu": 240_000, "gib": 450_000, "a": 5_000, "b": 50_000}


def p_relay_stats():
    """台灣抓取站的狀態與雲端用量估計：官方統計那一段抓到哪些；每輪花幾秒、各段幾秒；推估本月 Cloud Run 秒數與 GCS 讀寫次數 vs 免費額度。"""
    out = {}
    try:
        d = relay_get("static/stats_summary")
        out["jobs"] = d.get("jobs")
    except Exception as e:  # noqa: BLE001
        out["jobs_err"] = safe_err(e)[:80]
    _relay_bundle()
    try:
        u = json.loads(RELAY_USAGE.read_text(encoding="utf-8")) if RELAY_USAGE.exists() else {}
    except Exception:  # noqa: BLE001
        u = {}
    def _recent(r):
        try:
            return r[1] is not None and datetime.fromisoformat(r[0]) >= NOW - timedelta(days=3)
        except Exception:  # noqa: BLE001
            return False
    runs = [r for r in u.get("runs") or [] if _recent(r)]
    if not runs:
        out["note"] = "還沒收到抓取站新版的用量紀錄"
        return out
    n = len(runs)
    avg = lambda i: sum(float(r[i] or 0) for r in runs) / n
    sec, a, b = avg(1), avg(2), avg(3)
    secs: dict = {}
    for r in runs:
        for k, v in (r[4] or {}).items():
            secs[k] = secs.get(k, 0) + float(v or 0)
    vcpu = (sec + RELAY_BOOT_SEC) * RELAY_RUNS_DAY * 30 + RELAY_SKIP_DAY * RELAY_BOOT_SEC * 30
    mon = NOW.astimezone(TPE).strftime("%Y-%m")
    try:
        vs = json.loads((DATA / "vault_state.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        vs = {}
    fetch_a = (vs.get("ops") or {}).get(mon, 0)
    fetch_b = (u.get("fetch_reads") or {}).get(mon, 0)
    day = NOW.astimezone(TPE).day
    est = {
        "vcpu": round(vcpu), "gib": round(vcpu),   # 記憶體 1 GiB，秒數相同
        "a": round(a * RELAY_RUNS_DAY * 30 + fetch_a / max(day, 1) * 30 + 30),   # +30：門牌待辦等零星寫入
        "b": round(b * RELAY_RUNS_DAY * 30 + fetch_b / max(day, 1) * 30),
    }
    out["relay"] = {"runs": n, "since": runs[0][0], "avg_sec": round(sec, 1), "max_sec": max(float(r[1] or 0) for r in runs),
                    "sections": {k: round(v / n, 1) for k, v in sorted(secs.items(), key=lambda kv: -kv[1])},
                    "avg_a": round(a, 2), "avg_b": round(b, 2), "last": runs[-1][0]}
    out["fetch"] = {"vault_writes": fetch_a, "relay_reads": fetch_b, "month": mon, "day": day}
    out["est"] = est
    out["free"] = FREE
    out["pct"] = {k: round(est[k] / FREE[k] * 100) for k in FREE}
    out["assume"] = {"runs_day": RELAY_RUNS_DAY, "boot_sec": RELAY_BOOT_SEC}
    return out


def _dgc_wide(txt):
    """主計總處統計資料庫匯出的「寬表」CSV：第一列是分類名稱，之後一列一期（「113年1月」或「113年1月/ 合計/ 合計」）。
    回傳 (欄名清單, [(期別YYYY-MM, 複分類字串, [數值...])])"""
    import csv, io
    rows = list(csv.reader(io.StringIO(txt.lstrip("\ufeff"))))
    if not rows:
        return [], []
    cols = [c.strip() for c in rows[0][1:]]
    out = []
    for r in rows[1:]:
        if not r:
            continue
        m = re.match(r"^\s*(\d{2,3})年\s*(\d{1,2})月\s*(.*)$", r[0])
        if not m:
            continue
        vals = []
        for v in r[1:]:
            try:
                vals.append(float(v.replace(",", "").strip()))
            except ValueError:
                vals.append(None)
        out.append((f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}", m.group(3).strip(" /"), vals))
    return cols, out


def _cpi_wide(txt, area, src):
    cols, rows = _dgc_wide(txt)
    by = {per: vals for per, extra, vals in rows if not extra}
    months = sorted(p_ for p_, v in by.items() if any(x is not None for x in v))
    if len(months) < 13:
        raise RuntimeError("cpi wide: too few months")
    last = months[-1]
    yo = lambda mm, j: (round((by[mm][j] - by[f"{int(mm[:4]) - 1}{mm[4:]}"][j]) / by[f"{int(mm[:4]) - 1}{mm[4:]}"][j] * 100, 2)
                        if by.get(mm) and by.get(f"{int(mm[:4]) - 1}{mm[4:]}") and by[mm][j] and by[f"{int(mm[:4]) - 1}{mm[4:]}"][j] else None)
    items = []
    for j, raw in enumerate(cols):
        if j >= len(by[last]) or by[last][j] is None:
            continue
        lvl = 0 if raw.startswith("總指數") else 1 if re.match(r"^[一二三四五六七八九十]+[.．、]", raw) else 3 if re.match(r"^[(（]\d", raw) else 2
        name = re.sub(r"^[一二三四五六七八九十]+[.．、]|^\d+[.．、]|^[(（][一二三四五六七八九十\d]+[)）]", "", raw).strip()
        items.append({"name": name, "lvl": lvl, "idx": by[last][j], "yoy": yo(last, j), "spark": [yo(mm, j) for mm in months[-13:]]})
    return {"month": last, "area": area, "items": items, "n": len(items), "src": src}


def _cpi_csv(txt, area, src):
    """主計處統計資料庫「匯出 CSV」（台北市、主計總處同一套系統）→ {month, items:[{name,lvl,idx,yoy,spark}]}"""
    import csv, io
    rows = list(csv.reader(io.StringIO(txt.lstrip("\ufeff"))))
    if not rows or "統計期" not in rows[0][0]:
        raise RuntimeError("cpi csv: unexpected " + txt[:80])
    head = rows[0]
    yi = next((i for i, h in enumerate(head) if "年增率" in h), None)
    by = {}
    for r in rows[1:]:
        if len(r) < 3:
            continue
        m = re.match(r"^(\d{2,3})年\s*(\d{1,2})月$", r[0].strip())
        if not m:
            continue
        per = f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}"
        raw = r[1].strip()
        lvl = 0 if raw.startswith("總指數") else 1 if re.match(r"^[一二三四五六七八九十]+[.．、]", raw) else 3 if re.match(r"^[(（]\d", raw) else 2
        name = re.sub(r"^[一二三四五六七八九十]+[.．、]|^\d+[.．、]|^[(（][一二三四五六七八九十\d]+[)）]", "", raw).strip()
        try:
            idx = float(r[2])
        except ValueError:
            idx = None
        yoy = None
        if yi is not None and yi < len(r):
            try:
                yoy = float(r[yi])
            except ValueError:
                yoy = None
        by.setdefault(per, {})[name] = {"name": name, "lvl": lvl, "idx": idx, "yoy": yoy}
    if not by:
        raise RuntimeError("cpi csv: no rows")
    months = sorted(by)
    last = months[-1]
    for name, x in by[last].items():   # CSV 沒有年增率欄位時，用去年同月的指數自己算
        if x["yoy"] is None and x["idx"]:
            ly = (by.get(f"{int(last[:4]) - 1}{last[4:]}") or {}).get(name) or {}
            if ly.get("idx"):
                x["yoy"] = round((x["idx"] - ly["idx"]) / ly["idx"] * 100, 2)
    items = [{**x, "spark": [((by.get(mm) or {}).get(n_) or {}).get("yoy") for mm in months[-13:]]} for n_, x in by[last].items()]
    return {"month": last, "area": area, "items": items, "n": len(items), "src": src}


def p_prices():
    # 1) 全國：台灣抓取站代抓的主計總處 CSV　2) 全國：SDMX（目前只給結構）　3) 台北市主計處（GitHub 直接抓得到）
    try:
        d = relay_get("static/dgc2_cpi_basic")
        if d.get("csv"):
            return _cpi_wide(d["csv"], "全國", "行政院主計總處 消費者物價基本分類指數（台灣抓取站代抓）")
    except Exception as e:  # noqa: BLE001
        log("prices national csv", e)
    try:
        nat = _dg_cpi_national()
        if nat:
            return nat
    except Exception as e:  # noqa: BLE001
        log("prices national", e)
    roc = TODAY_TPE.year - 1911
    url = ("https://tsis.dbas.gov.taipei/statis/webMain.aspx?sys=220&kind=21&type=0&outmode=12&compmode=00&outkind=3&deflst=2"
           f"&ymf={roc - 1}01&ymt={roc}12&funid=A21000102&cycle=1")
    txt = get(url, timeout=90).content.decode("utf-8-sig", "replace")
    return _cpi_csv(txt, "台北市", "臺北市政府主計處 消費者物價基本分類指數（月）；全國資料還沒抓到時先用台北市")


# ---------- Google 新聞焦點新聞（台灣）：不是個人化推薦，是 Google 判斷台灣此刻最重要的新聞；每則附「幾家在報」與上榜多久 ----------
GTOP_URL = "https://news.google.com/rss?hl=zh-TW&gl=TW&ceid=TW:zh-Hant"


def p_gtop():
    root = ET.fromstring(get(GTOP_URL).content.lstrip(b"\xef\xbb\xbf \r\n\t"))
    prev = load_prev("gtop") or {}
    first = dict(prev.get("first") or {})
    items = []
    for rank, it in enumerate(root.iter("item"), 1):
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("source") or "").strip()
        if " - " in title:
            title, tail = title.rsplit(" - ", 1)
            src = src or tail
        desc = html_mod.unescape(it.findtext("description") or "")
        rel = []
        for href, t, s_ in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>(?:&nbsp;|\s)*<font[^>]*>(.*?)</font>', desc, re.S):
            rel.append({"t": re.sub(r"<[^>]+>", "", t).strip()[:80], "src": re.sub(r"<[^>]+>", "", s_).strip()[:16], "url": href})
        k = re.sub(r"\W+", "", title)[:24]
        first.setdefault(k, NOW_ISO)
        items.append({"rank": rank, "t": title[:90], "src": src[:16], "url": (it.findtext("link") or "").strip(), "at": _rss_date(it.findtext("pubDate") or ""),
                      "n": max(1, len({r["src"] for r in rel} | {src})), "rel": rel[1:5], "first": first[k]})
        if rank >= 30:
            break
    if not items:
        raise RuntimeError("gtop: empty")
    keep = {re.sub(r"\W+", "", x["t"])[:24] for x in items}
    first = {k: v for k, v in first.items() if k in keep}   # 掉出榜的就忘掉，下次上榜重新算
    # 配圖：Google 新聞的 RSS 沒有圖、連結也解不出原文，改用同一則標題去 Bing 新聞找縮圖（找不到就不放）
    imgs = {k: v for k, v in (prev.get("imgs") or {}).items() if k in keep}
    nq = 0
    for x in items[:15]:
        k = re.sub(r"\W+", "", x["t"])[:24]
        if k in imgs:
            x["img"] = imgs[k]; continue
        if nq >= 15:
            continue
        nq += 1
        try:
            b = S.get("https://www.bing.com/news/search", params={"q": x["t"][:40], "format": "rss", "mkt": "zh-TW"}, timeout=12).text
            img = ""
            for itm in re.findall(r"<item>(.*?)</item>", b, re.S)[:3]:
                t2 = html_mod.unescape(re.sub(r"<[^>]+>", "", (re.findall(r"<title>(.*?)</title>", itm, re.S) or [""])[0]))
                a1, a2 = set(re.sub(r"\W", "", x["t"])), set(re.sub(r"\W", "", t2))
                m = re.search(r"<News:Image>(.*?)</News:Image>", itm)
                if m and a1 and len(a1 & a2) / len(a1) >= 0.6:
                    img = html_mod.unescape(m.group(1)).replace("http://", "https://")
                    img += ("&" if "?" in img else "?") + "w=240&h=150&c=7"
                    break
            imgs[k] = img
            if img:
                x["img"] = img
        except Exception:  # noqa: BLE001
            pass
    return {"items": items, "first": first, "imgs": imgs, "src": "Google 新聞・焦點新聞（台灣，非個人化）；縮圖來自 Bing 新聞"}


# ---------- 台海：國防部「中共解放軍臺海周邊海、空域動態」每日公布 → 共機、逾越中線、共艦、公務船、氣球的每日數字 ----------
PLA_CACHE = DATA / "plaact_cache.json"
PLA_BASE = "https://www.mnd.gov.tw/"


def _pla_parse(body):
    txt = re.sub(r"\s+", "", html_mod.unescape(re.sub(r"<[^>]+>", " ", body)))
    n = lambda pat: int(m.group(1)) if (m := re.search(pat, txt)) else 0
    img = [u for u in re.findall(r'<img[^>]+src="([^"]+)"', body) if "NewUpload" in u and re.search(r"\.(jpe?g|png)$", u, re.I)]
    return {"air": n(r"共機(\d+)架次"), "cross": n(r"逾越中線[^。；]*?(\d+)架次"), "ship": n(r"共艦(\d+)艘"), "off": n(r"公務船(\d+)艘"),
            "balloon": n(r"氣球(\d+)顆"), "img": img[-1] if img else "", "txt": txt[:240],
            "zones": [z for z in ("北部", "中部", "西南", "東部", "東南", "南部", "東北") if (m := re.search(r"進入(.{0,30}?)空域", txt)) and z in m.group(1)]}


def _pla_date(dt):
    y, mo, dd = (int(x) for x in dt.split("."))
    return f"{y + 1911}-{mo:02d}-{dd:02d}"


PLA_LIST_RE = re.compile(r'<a href="news/plaact/(\d+)" class="news_list">\s*<div class="date[^"]*">([\d.]+)</div>\s*<div class="title[^"]*">(.*?)</div>', re.S)


def p_plaact():
    try:
        cache = json.loads(PLA_CACHE.read_text(encoding="utf-8")) if PLA_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    errs = []
    oldest_need = (TODAY_TPE - timedelta(days=200)).strftime("%Y-%m-%d")
    # 主要來源：台灣抓取站（國防部網站從美國連常常逾時）
    try:
        for pid, v in ((relay_get("static/mnd_plaact") or {}).get("items") or {}).items():
            if pid not in cache:
                x = _pla_parse(v.get("body") or "")
                x.update({"date": _pla_date(v["date"]), "title": html_mod.unescape(re.sub(r"<[^>]+>", "", v.get("title") or "")).strip()})
                cache[pid] = x
    except Exception as e:  # noqa: BLE001
        errs.append("台灣抓取站：" + safe_err(e))
    # 備援：直接抓第一頁（限時，不拖慢整輪）
    newest = max([v.get("date", "") for v in cache.values()] or [""])
    if newest < (TODAY_TPE - timedelta(days=1)).strftime("%Y-%m-%d"):
        t1 = time.time()
        try:
            t = get(f"{PLA_BASE}news/plaactlist", timeout=(10, 25)).text
            for pid, dt, title in PLA_LIST_RE.findall(t)[:8]:
                if pid in cache or time.time() - t1 > 60:
                    continue
                d = get(f"{PLA_BASE}news/plaact/{pid}", timeout=(10, 25)).text
                m = re.search(r'<div class="maincontent">(.*?)<div class="keyword', d, re.S)
                x = _pla_parse(m.group(1) if m else d)
                x.update({"date": _pla_date(dt), "title": html_mod.unescape(re.sub(r"<[^>]+>", "", title)).strip()})
                cache[pid] = x
        except Exception as e:  # noqa: BLE001
            errs.append("國防部直連：" + safe_err(e))
    cache = {k: v for k, v in cache.items() if v.get("date", "") >= oldest_need}
    write_json(PLA_CACHE, cache, separators=(",", ":"))
    daily = {}
    for pid, v in sorted(cache.items(), key=lambda kv: int(kv[0])):
        if "周邊海、空域動態" in v.get("title", "") and (v["air"] or v["ship"] or "未偵獲" in v.get("txt", "")):
            daily[v["date"]] = [v["date"], v["air"], v["cross"], v["ship"], v["off"], v["balloon"], pid]
    days = [daily[k] for k in sorted(daily)]
    if not days:
        raise RuntimeError("plaact: 沒有資料 " + "; ".join(errs)[:120])
    last = days[-1]; lv = cache[last[6]]
    avg = lambda i, n: round(sum(d[i] for d in days[-n:]) / max(1, len(days[-n:])), 1)
    events = [{"date": v["date"], "title": v["title"], "url": f"{PLA_BASE}news/plaact/{k}"} for k, v in sorted(cache.items(), key=lambda kv: -int(kv[0]))
              if "周邊海、空域動態" not in v.get("title", "")][:8]
    d90 = days[-90:]
    if "zones" not in lv:   # 舊快取沒存空域，從原文再解析一次
        lv["zones"] = [z for z in ("北部", "中部", "西南", "東部", "東南", "南部", "東北") if (m := re.search(r"進入(.{0,30}?)空域", lv.get("txt") or "")) and z in m.group(1)]
    return {"days": [d[:6] for d in days], "latest": {"date": last[0], "air": last[1], "cross": last[2], "ship": last[3], "off": last[4], "balloon": last[5],
            "img": lv.get("img", ""), "url": f"{PLA_BASE}news/plaact/{last[6]}", "zones": lv.get("zones") or []},
            "avg7": {"air": avg(1, 7), "ship": avg(3, 7)}, "avg30": {"air": avg(1, 30), "ship": avg(3, 30)},
            "max90": {"air": max(d[1] for d in d90), "air_date": max(d90, key=lambda d: d[1])[0], "ship": max(d[3] for d in d90), "ship_date": max(d90, key=lambda d: d[3])[0]},
            "events": events, "n_days": len(days), "errs": errs[:3],
            "src": "國防部 即時軍事動態（中共解放軍臺海周邊海、空域動態，每日 06 時到 06 時）"}


# ---------- 海纜：TeleGeography 海纜地圖（台灣上岸的國際海纜路線、上岸站）＋海纜受損新聞 ----------
CABLE_API = "https://www.submarinecablemap.com/api/v3/"
CABLE_CACHE = DATA / "cables_cache.json"
CABLE_ZH = {"Toucheng": "頭城", "Pa Li": "八里", "Tanshui": "淡水", "Fangshan": "枋山", "Dawu": "大武", "Guningtou": "古寧頭", "Lake Ci": "慈湖", "Wujie": "五結",
            "Dongyin": "東引", "Nangan": "南竿", "Xiju": "西莒", "Huxi Township": "湖西", "Tainan": "台南", "Taoyuan": "桃園", "Magong": "馬公", "Xiyu Township": "西嶼",
            "Beigan": "北竿", "Yuanli": "苑裡", "Jinhu Township": "金湖", "Budai": "布袋", "Jincheng Township": "金城", "Fangliao": "枋寮", "Kaohsiung": "高雄", "Keelung": "基隆"}
CABLE_NAME_ZH = {"taiwan-matsu-no-4": "台馬四號", "taiwan-penghu-kinmen-matsu-no2-tpkm2": "台澎金馬二號（TPKM2）", "taiwan-penghu-kinmen-matsu-no3-tpkm3": "台澎金馬三號（TPKM3）",
                 "taiwan-strait-express-1-tse-1": "台海快線一號（TSE-1）", "cross-straits-cable-network-cscn": "兩岸海纜（CSCN）"}
CABLE_DOMESTIC = re.compile(r"Matsu|Penghu|Kinmen|Cross-Straits|Strait Express", re.I)


def p_cables():
    try:
        cache = json.loads(CABLE_CACHE.read_text(encoding="utf-8")) if CABLE_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    fresh = cache.get("at", "") >= (NOW - timedelta(days=7)).isoformat()
    if not fresh or not cache.get("cables"):
        tw = gjson(CABLE_API + "country/taiwan.json")
        ids = {c["id"]: c for c in tw.get("cables") or []}
        geo = gjson(CABLE_API + "cable/cable-geo.json", timeout=90)
        lp = gjson(CABLE_API + "landing-point/landing-point-geo.json", timeout=90)
        def clip(lines):   # 只留台灣附近（東經 110～135、北緯 8～35），座標取兩位小數
            out = []
            for ln in lines:
                seg = []
                for lo, la in ln:
                    if 110 <= lo <= 135 and 8 <= la <= 35:
                        p_ = [round(lo, 2), round(la, 2)]
                        if not seg or abs(seg[-1][0] - p_[0]) + abs(seg[-1][1] - p_[1]) >= 0.04:
                            seg.append(p_)
                    elif len(seg) >= 2:
                        out.append(seg); seg = []
                    else:
                        seg = []
                if len(seg) >= 2:
                    out.append(seg)
            return out
        cables = []
        for f in geo.get("features") or []:
            pr = f.get("properties") or {}
            cid = pr.get("id")
            if cid not in ids:
                continue
            lines = clip((f.get("geometry") or {}).get("coordinates") or [])
            c = next((x for x in cables if x["id"] == cid), None)
            if c:
                c["lines"] += lines; continue
            info = {}
            try:
                info = gjson(CABLE_API + f"cable/{cid}.json", timeout=30)
            except Exception:  # noqa: BLE001
                pass
            lps = [x for x in (info.get("landing_points") or []) if x.get("country") == "Taiwan"]
            cables.append({"id": cid, "name": pr.get("name") or ids[cid].get("name"), "color": pr.get("color") or "#64d2ff", "rfs": ids[cid].get("rfs_year"),
                           "planned": bool(ids[cid].get("is_planned")), "length": info.get("length") or "", "owners": (info.get("owners") or "")[:160],
                           "tw_lp": [x["name"].replace(", Taiwan", "") for x in lps], "n_lp": len(ids[cid].get("landing_points") or []), "lines": lines})
        lps = [[(f["properties"].get("name") or "").replace(", Taiwan", ""), round(f["geometry"]["coordinates"][0], 3), round(f["geometry"]["coordinates"][1], 3)]
               for f in lp.get("features") or [] if str((f.get("properties") or {}).get("id", "")).endswith("-taiwan")]
        cache = {"at": NOW.isoformat(), "cables": cables, "landing": lps}
        write_json(CABLE_CACHE, cache, separators=(",", ":"))
    news, errs = [], []
    try:
        cut = (NOW - timedelta(days=60)).isoformat()
        seen = set()
        for x in _gnews("海纜 (斷 OR 斷裂 OR 受損 OR 中斷 OR 搶修 OR 破壞)", limit=20):
            k = re.sub(r"\W+", "", x["title"])[:16]
            if k in seen or (x.get("at") or "") < cut:
                continue
            seen.add(k); news.append(x)
    except Exception as e:  # noqa: BLE001
        errs.append(safe_err(e))
    news.sort(key=lambda x: x.get("at") or "", reverse=True)
    cs = [dict(c, name=CABLE_NAME_ZH.get(c["id"], c["name"]), en=c["name"], tw_lp=[CABLE_ZH.get(x, x) for x in c.get("tw_lp") or []],
               domestic=bool(CABLE_DOMESTIC.search(c["name"]))) for c in cache["cables"]]
    return {"cables": cs, "landing": [[CABLE_ZH.get(n, n), lo, la] for n, lo, la in cache.get("landing") or []], "news": news[:10], "n": len([c for c in cs if not c["planned"]]), "n_planned": len([c for c in cs if c["planned"]]),
            "errs": errs, "src": "TeleGeography Submarine Cable Map（CC BY-NC-SA 3.0，只畫台灣附近一段）＋Google 新聞"}


# ---------- 診所：健保特約名冊（每家的原始開業日、歇業日）＋診所檔（科別）→ 哪一科新開最多、開在哪一區 ----------
NHI_ROSTER = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2100G-001"   # 健保特約醫療院所名冊（全部，含歇業）
NHI_CLINIC = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D21004-009"   # 健保特約醫事機構-診所（科別）
CLINIC_GROUPS = [("身心科", r"精神科|身心"), ("醫美皮膚", r"整形外科|皮膚科|美容"), ("小兒科", r"小兒科|兒科"), ("婦產科", r"婦產科"),
                 ("復健科", r"復健科"), ("眼科", r"眼科"), ("耳鼻喉科", r"耳鼻喉科"), ("骨科", r"骨科"), ("泌尿科", r"泌尿科"), ("家醫內科", r"家庭醫學科|內科|一般科")]


def _clinic_group(kind, depts):
    k = str(kind or "")
    if "牙" in k:
        return "牙醫"
    if "中醫" in k:
        return "中醫"
    if not re.search(r"診所|西醫", k):
        return ""
    d = str(depts or "")
    for g, pat in CLINIC_GROUPS:
        if re.search(pat, d):
            return g
    return "其他西醫"


def p_clinics():
    import csv, io
    roster = list(csv.DictReader(io.StringIO(get(NHI_ROSTER, timeout=180).content.decode("utf-8-sig", "replace"))))
    clinic = {r.get("醫事機構代碼"): r for r in csv.DictReader(io.StringIO(get(NHI_CLINIC, timeout=240).content.decode("utf-8-sig", "replace")))}
    kind_by_code = {}   # 名冊只有種類代碼，用兩份都有的機構對出「代碼 → 種類名稱」，歇業的診所才分得出類
    for r in roster:
        c = clinic.get(r.get("醫事機構代碼"))
        if c and r.get("醫事機構種類"):
            kind_by_code.setdefault(r["醫事機構種類"], c.get("醫事機構種類") or "")
    today = TODAY_TPE.strftime("%Y%m%d")
    d365 = (TODAY_TPE - timedelta(days=365)).strftime("%Y%m%d")
    d730 = (TODAY_TPE - timedelta(days=730)).strftime("%Y%m%d")
    d60 = (TODAY_TPE - timedelta(days=60)).strftime("%Y%m%d")
    groups, towns, counties, recent, n_active = {}, {}, {}, [], 0
    addrs = []   # 給地址轉座標：現有＋近兩年歇業
    for r in roster:
        code = r.get("醫事機構代碼") or ""
        c = clinic.get(code) or {}
        kind = c.get("醫事機構種類") or kind_by_code.get(r.get("醫事機構種類") or "", "")
        g = _clinic_group(kind, c.get("診療科別"))
        if not g:
            continue
        start = re.sub(r"\D", "", r.get("原始合約起始日期") or "")[:8]
        end = re.sub(r"\D", "", r.get("終止合約或歇業日期") or "")[:8]
        closed = bool(end) and end <= today
        tk = _addr_town(r.get("機構地址") or c.get("地址") or "")
        cty = tk[:3] if tk else ""
        if not closed or end >= d730:
            addrs.append([code, g, start, end if closed else "", r.get("醫事機構名稱") or c.get("醫事機構名稱") or "", r.get("機構地址") or c.get("地址") or ""])
        G = groups.setdefault(g, {"active": 0, "new": 0, "new_ly": 0, "close": 0})
        T = towns.setdefault(tk, {"active": 0, "new": 0, "close": 0, "g": {}}) if tk else None
        Cc = counties.setdefault(cty, {"active": 0, "new": 0, "new_ly": 0, "close": 0}) if cty else None
        if not closed:
            n_active += 1; G["active"] += 1
            if T: T["active"] += 1
            if Cc: Cc["active"] += 1
        if start >= d365:
            G["new"] += 1
            if T:
                T["new"] += 1; T["g"][g] = T["g"].get(g, 0) + 1
            if Cc: Cc["new"] += 1
            if start >= d60 and len(recent) < 400:
                recent.append([r.get("醫事機構名稱") or c.get("醫事機構名稱") or "", g, (c.get("診療科別") or "").split(",")[0][:8], cty, TOWNS[tk][3] if tk else "", start])
        elif d730 <= start < d365:
            G["new_ly"] += 1
            if Cc: Cc["new_ly"] += 1
        if closed and end >= d365:
            G["close"] += 1
            if T: T["close"] += 1
            if Cc: Cc["close"] += 1
    try:   # 給醫美用：目前有健保特約的機構代碼
        write_json(NHI_CODES_PATH, {"at": NOW_ISO, "codes": sorted({r.get("醫事機構代碼") for r in roster
                                                                   if r.get("醫事機構代碼") and not (re.sub(r"\D", "", r.get("終止合約或歇業日期") or "")[:8] and re.sub(r"\D", "", r.get("終止合約或歇業日期") or "")[:8] <= today)})},
                   separators=(",", ":"))
    except Exception:  # noqa: BLE001
        pass
    try:
        write_json(CLINIC_ADDR, {"at": NOW_ISO, "cols": ["代碼", "科別群", "特約起", "歇業日", "名稱", "地址"], "rows": addrs}, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        pass
    if not groups:
        raise RuntimeError("clinics: no rows")
    recent.sort(key=lambda x: x[5], reverse=True)
    out_towns = [[TOWNS[k][2].replace("臺", "台"), TOWNS[k][3], v["new"], v["close"], v["active"], sorted(v["g"].items(), key=lambda x: -x[1])[:3]]
                 for k, v in towns.items() if k in TOWNS and (v["new"] or v["close"])]
    out_towns.sort(key=lambda x: -x[2])
    gl = [{"g": g, **v, "yoy": round((v["new"] - v["new_ly"]) / v["new_ly"] * 100) if v["new_ly"] else None} for g, v in groups.items()]
    gl.sort(key=lambda x: -x["new"])
    return {"asof": TODAY_TPE.strftime("%Y-%m-%d"), "n_active": n_active, "groups": gl, "towns": out_towns,
            "counties": {k.replace("臺", "台"): v for k, v in counties.items()}, "recent": recent[:150],
            "src": "衛福部健保署 健保特約醫療院所名冊（原始特約日、歇業日）＋特約診所（科別）；新開＝近 12 個月首次特約，跟前 12 個月比"}


# ---------- 醫美：衛福部「醫療機構與人員基本資料」（全部機構，含沒簽健保的自費診所）對健保名冊 → 自費醫美診所在哪 ----------
NHI_CODES_PATH = DATA / "nhi_codes.json"
CLINIC_ADDR = DATA / "clinic_addr.json"
AES_ADDR = DATA / "aes_addr.json"
AES_CACHE = DATA / "aesthetic_cache.json"
AES_NAME = re.compile(r"醫美|美學|整形|微整|形象美|美容|時尚|抗衰|逆齡|雷射")
AES_NOT = re.compile(r"牙|中醫|醫院|眼科|耳鼻|小兒|兒科|婦產|骨科|復健|精神|身心|洗腎|透析|檢驗|放射|物理治療|助產|聽力|語言|職能")


def _ods_rows(content):
    """ODS（試算表）→ 每列文字清單。只用標準函式庫，處理重複欄、重複列。"""
    import zipfile, io
    import xml.etree.ElementTree as ET
    ns = {"table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0", "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}
    T = "{%s}" % ns["table"]
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(content)).read("content.xml"))
    rows = []
    for tr in root.iter(T + "table-row"):
        row = []
        for td in tr:
            if not td.tag.endswith("table-cell") and not td.tag.endswith("covered-table-cell"):
                continue
            v = "".join("".join(p.itertext()) for p in td.findall("text:p", ns))
            row.extend([v] * min(int(td.get(T + "number-columns-repeated") or 1), 60))
        while row and not row[-1]:
            row.pop()
        if row:
            rows.append(row)
    return rows


def p_aesthetic():
    nhi = set((json.loads(NHI_CODES_PATH.read_text(encoding="utf-8")) if NHI_CODES_PATH.exists() else {}).get("codes") or [])
    if len(nhi) < 10000:
        raise RuntimeError("aesthetic: 等診所（健保名冊）先跑")
    url = "https://www.mohw.gov.tw/dl-96581-66dbb751-f83a-416a-a998-893222e20fef.html"
    try:
        res = gjson("https://data.gov.tw/api/v2/rest/dataset/15393").get("result") or {}
        url = next((d["resourceDownloadUrl"] for d in res.get("distribution") or [] if d.get("resourceDownloadUrl")), url)
    except Exception:  # noqa: BLE001
        pass
    r = get(url, timeout=180)
    asof = ""
    m = re.search(r"_(\d{8})\.ods", __import__("urllib.parse").parse.unquote(r.headers.get("content-disposition") or ""))
    if m:
        asof = f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:]}"
    rows = _ods_rows(r.content)
    hdr = rows[0]
    ix = {h: i for i, h in enumerate(hdr)}
    need = ("機構代碼", "機構名稱", "縣市區名", "地址", "科別")
    if any(k not in ix for k in need):
        raise RuntimeError("aesthetic: 欄位變了 " + ",".join(hdr[:8]))
    col = lambda row, k: row[ix[k]] if ix.get(k) is not None and ix[k] < len(row) else ""
    n_int = lambda v: int(re.sub(r"\D", "", v or "") or 0)
    towns, counties, big, codes, aaddr = {}, {}, [], [], []
    n_self = n_clear = n_west = 0
    for row in rows[1:]:
        code, name, dept = col(row, "機構代碼"), col(row, "機構名稱"), col(row, "科別")
        if not code or "診所" not in name or "醫院" in name:
            continue
        if AES_NOT.search(name) or re.search(r"牙醫|中醫", dept):
            continue
        n_west += 1
        self_pay = code not in nhi
        clear = bool(AES_NAME.search(name)) or bool(self_pay and (re.search(r"整形外科|皮膚科", dept) or "皮膚" in name))
        if not (clear or self_pay):
            continue
        tk = _addr_town(col(row, "地址")) or _addr_town(col(row, "縣市區名"))
        cty = norm_c(tk[:3]) if tk else ""
        docs = n_int(col(row, "A醫師")); nurses = n_int(col(row, "F護理師")) + n_int(col(row, "G護士"))
        kind = "醫美" if clear else "自費"
        aaddr.append([code, name[:20], kind, docs, col(row, "地址")])
        if clear:
            n_clear += 1; codes.append(code)
        if self_pay:
            n_self += 1
        if tk:
            T = towns.setdefault(tk, [0, 0, 0])   # 明確醫美、其他自費西醫、醫師數（明確醫美）
            T[0 if clear else 1] += 1
            if clear:
                T[2] += docs
            Cc = counties.setdefault(cty, [0, 0])
            Cc[0 if clear else 1] += 1
        if clear and docs >= 3:
            big.append([name[:20], cty, TOWNS[tk][3] if tk else "", docs, nurses])
    if n_clear < 200:
        raise RuntimeError(f"aesthetic: 太少（{n_clear}）")
    write_json(AES_ADDR, {"at": NOW_ISO, "asof": asof, "cols": ["代碼", "名稱", "類別", "醫師", "地址"], "rows": aaddr}, separators=(",", ":"))
    # 每年一份：記下每一版的醫美機構代碼，新的一版出來就能算這一年新開、消失幾家
    try:
        cache = json.loads(AES_CACHE.read_text(encoding="utf-8")) if AES_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    if asof:
        cache[asof] = sorted(codes)
    vers = sorted(cache)[-3:]
    cache = {k: cache[k] for k in vers}
    write_json(AES_CACHE, cache, separators=(",", ":"))
    diff = None
    if len(vers) >= 2:
        a, b = set(cache[vers[-2]]), set(cache[vers[-1]])
        diff = {"from": vers[-2], "to": vers[-1], "new": len(b - a), "gone": len(a - b)}
    big.sort(key=lambda x: -x[3])
    out_towns = sorted([[norm_c(TOWNS[k][2]), TOWNS[k][3], v[0], v[1], v[2]] for k, v in towns.items() if k in TOWNS], key=lambda x: -x[2])
    return {"asof": asof, "n_clear": n_clear, "n_self": n_self, "n_west": n_west, "towns": out_towns, "counties": counties, "big": big[:40], "diff": diff,
            "src": "衛福部醫事司 醫療機構與人員基本資料（每年一版）對照健保特約名冊；醫美＝名稱有醫美／美學／整形等，或沒簽健保的整形外科、皮膚科；自費＝沒簽健保的其他西醫診所（多數做醫美、健檢、減重）"}


# ---------- 村里中心點（台灣抓取站從國土測繪中心抓村里界一次、算好中心）→ data/villages.json ----------
VILLAGES_PATH = DATA / "villages.json"


def p_villages():
    d = relay_get("static/villages")
    v = d.get("v") or []
    if len(v) < 5000:
        raise RuntimeError(f"villages: 只有 {len(v)} 筆")
    write_json(VILLAGES_PATH, {"src": d.get("src"), "at": d.get("at"), "v": [[norm_c(r[0]), r[1], r[2], r[3], r[4]] for r in v]}, separators=(",", ":"))
    return {"n": len(v), "at": d.get("at")}


# ---------- 地址轉座標：門牌級（高雄、桃園、台南、新竹市、苗栗、台東的公開門牌座標，由台灣抓取站比對）＋路段級（其他縣市，OpenStreetMap，標「約略」） ----------
GEO_CACHE = DATA / "geocode_cache.json"
GEO_POINTS = DATA / "geo_points.json"
GEO_B_COUNTIES = ("高雄市", "桃園市", "臺南市", "新竹市", "苗栗縣", "臺東縣")
_FW = str.maketrans("０１２３４５６７８９－–—ＡＢＣＤＥＦ　", "0123456789---ABCDEF ")
_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn2n(s):
    if s.isdigit():
        return s
    if s == "十":
        return "10"
    if s.startswith("十"):
        return str(10 + _CN.get(s[1:], 0))
    if s.endswith("十"):
        return str(_CN.get(s[0], 0) * 10)
    if "十" in s:
        a, b = s.split("十", 1)
        return str(_CN.get(a, 0) * 10 + _CN.get(b, 0))
    return str(_CN.get(s, 0)) if s in _CN else s


def addr_parts(addr):
    """地址 → (縣市, 鄉鎮, 街路段, 巷, 弄, 號)；號只取主號（7之6 → 7之6，285、285-1 → 285）。對不上回傳 None。"""
    a = str(addr or "").translate(_FW).replace(" ", "").replace("台", "臺")
    a = re.sub(r"^\d{3,6}", "", a)
    a = re.sub(r"[（(].*?[)）]", "", a)
    m = re.match(r"^(.{2}[縣市])(.{1,3}?[鄉鎮市區])(.*)$", a)
    if not m:
        return None
    cty, town, rest = m.groups()
    rest = re.sub(r"^[一-鿿]{1,3}[村里](?=[一-鿿0-9]*?(?:路|街|大道|道))", "", rest)   # 村里名
    rest = re.sub(r"^\d+鄰", "", rest)
    rest = re.sub(r"([一二三四五六七八九十]+)段", lambda x: _cn2n(x.group(1)) + "段", rest)
    rest = re.sub(r"([一二三四五六七八九十]+)(?=路)", lambda x: x.group(1), rest)
    m = re.match(r"^(.+?(?:路|街|大道|道)(?:\d+段)?|.+?段)(?:(\d+)巷)?(?:(\d+)弄)?(\d+)(?:之(\d+)|-(\d+))?(?:號|[、,，及和])", rest)
    if not m:
        m2 = re.match(r"^(.+?(?:路|街|大道|道)(?:\d+段)?)", rest)
        return (cty, town, m2.group(1), "", "", "") if m2 else None
    road, lane, alley, no, z1, z2 = m.groups()
    sub = z1 or z2
    return (cty, town, road, lane or "", alley or "", no + (f"之{sub}" if sub else ""))


def addr_key(p):
    return "|".join(p) if p else ""


def _gcs_put(name, data: bytes):
    from google.cloud import storage
    storage.Client(project=os.environ.get("GCP_PROJECT")).bucket(os.environ.get("GCP_BUCKET")).blob(name).upload_from_string(data, content_type="application/gzip")


def p_geocode():
    import gzip
    try:
        gc = json.loads(GEO_CACHE.read_text(encoding="utf-8")) if GEO_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        gc = {}
    K, RD = gc.setdefault("k", {}), gc.setdefault("road", {})
    items = []   # (類型, 資料列, parts)
    for path, kind, ai in ((CLINIC_ADDR, "clinic", 5), (AES_ADDR, "aes", 4)):
        try:
            for r in json.loads(path.read_text(encoding="utf-8")).get("rows") or []:
                items.append((kind, r, addr_parts(r[ai])))
        except Exception:  # noqa: BLE001
            pass
    if not items:
        raise RuntimeError("geocode: 還沒有地址清單")
    errs = []
    # 門牌級：台灣抓取站比對的結果收進來；還沒比對到的上傳待辦
    b_done = {}
    try:
        gb = relay_get("static/geo_b")
        b_done = gb.get("done") or {}
        for k, v in (gb.get("k") or {}).items():
            if k not in K or K[k][2] != "門牌":
                K[k] = [v[0], v[1], "門牌"]
    except Exception as e:  # noqa: BLE001
        errs.append("門牌：" + safe_err(e)[:80])
    pend = {}
    for _, _, pt in items:
        if pt and pt[0] in GEO_B_COUNTIES and pt[5]:
            k = addr_key(pt)
            if k not in K or K[k][2] != "門牌":
                pend.setdefault(pt[0], set()).add(k)
    try:   # 待辦清單沒變就不重傳（GCS 寫入每月免費 5,000 次）
        import hashlib
        pj = json.dumps({c: sorted(v) for c, v in sorted(pend.items())}, ensure_ascii=False)
        ph, hp = hashlib.sha1(pj.encode("utf-8")).hexdigest()[:16], DATA / "geo_pending.sha"
        if not hp.exists() or hp.read_text().strip() != ph:
            _gcs_put("relay/in/geo_pending.json.gz", gzip.compress(json.dumps({"at": NOW_ISO, "p": json.loads(pj)}, ensure_ascii=False).encode("utf-8")))
            hp.write_text(ph)
    except Exception as e:  # noqa: BLE001
        errs.append("上傳待辦：" + safe_err(e)[:80])
    # 路段級：OpenStreetMap，一秒一筆、每輪限時，不搶整輪時間
    n_q, t0 = 0, time.time()
    for _, _, pt in items:
        if not pt:
            continue
        k = addr_key(pt)
        if k in K:
            continue
        if pt[0] in GEO_B_COUNTIES and (pt[0] not in b_done):
            continue   # 門牌級的縣市先等台灣抓取站比對，比對過還是找不到才退回路段
        rq = pt[0] + pt[1] + pt[2]
        if rq not in RD:
            if n_q >= 45 or time.time() - t0 > 60 or time.time() - START_TS > 600:
                continue
            try:
                j = S.get("https://nominatim.openstreetmap.org/search", params={"q": rq, "countrycodes": "tw", "format": "jsonv2", "limit": 1},
                          headers={"User-Agent": "dalta-intel-terminal/1.0 (personal non-commercial; github.com/v1endetta/intel-terminal)"}, timeout=15).json()
                RD[rq] = [round(float(j[0]["lon"]), 5), round(float(j[0]["lat"]), 5)] if j else 0
            except Exception as e:  # noqa: BLE001
                errs.append("OSM：" + safe_err(e)[:60]); RD[rq] = None
            n_q += 1
            time.sleep(1.05)
        v = RD.get(rq)
        if v:
            K[k] = [v[0], v[1], "路段"]
    RD = {k: v for k, v in RD.items() if v is not None}
    gc["road"] = RD
    write_json(GEO_CACHE, gc, separators=(",", ":"))
    # 輸出點位
    cl, ae, n_ok, n_b = [], [], 0, 0
    for kind, r, pt in items:
        v = K.get(addr_key(pt)) if pt else None
        if not v:
            continue
        n_ok += 1; n_b += v[2] == "門牌"
        pr = 1 if v[2] == "門牌" else 0
        if kind == "clinic":
            cl.append([v[0], v[1], r[1], r[2], r[3], pr])
        else:
            ae.append([v[0], v[1], r[2], r[3], pr, r[1]])
    write_json(GEO_POINTS, {"at": NOW_ISO, "clinic_cols": ["經度", "緯度", "科別群", "特約起", "歇業日", "門牌級"], "clinic": cl,
                            "aes_cols": ["經度", "緯度", "類別", "醫師", "門牌級", "名稱"], "aes": ae}, separators=(",", ":"))
    relay_errs = {}
    try:   # 台灣抓取站上一輪的錯誤（只留跟這裡有關的），方便遠端除錯；從 live.json.gz 拿，不另外讀 state
        bnd = _relay_bundle() or {}
        last, stt = bnd.get("last") or {}, bnd.get("relay") or {}
        relay_errs = {k: v for k, v in (last.get("errs") or {}).items() if re.match(r"geo|vill|mnd|tc_|tn_|city", k)}
        relay_errs["_at"] = last.get("at"); relay_errs["_sec"] = last.get("sec"); relay_errs["_mnd"] = stt.get("mnd"); relay_errs["_vill"] = stt.get("vill"); relay_errs["_geob"] = stt.get("geob")
    except Exception as e:  # noqa: BLE001
        relay_errs = {"_err": safe_err(e)[:80]}
    return {"items": len(items), "located": n_ok, "doorplate": n_b, "relay": relay_errs, "pending_b": {c: len(v) for c, v in pend.items()}, "osm_queries": n_q, "b_done": b_done, "errs": errs[:4]}


# ---------- 人口遷徙：內政部遷入遷出統計（到村里，每月）→ 各鄉鎮淨流入、從外縣市還是本縣搬來；最近 12 個月累計 ----------
MIG_DS = "77144"
MIG_CACHE = DATA / "migration_cache.json"
MIG_VCACHE = DATA / "migration_vcache.json"   # 村里層級，每月一份
MIG_VILL = DATA / "mig_villages.json"         # 前端讀：近 12 個月各村里遷入遷出
MIG_VCACHE_TMP = {}


def _mig_month(url):
    import csv, io
    rows = list(csv.DictReader(io.StringIO(get(url, timeout=120).content.decode("utf-8-sig", "replace"))))
    if not rows:
        return None, {}
    ym = rows[0].get("統計年月") or ""
    num = lambda v: int(re.sub(r"[^\d-]", "", str(v or "0")) or 0)
    agg, vagg = {}, {}
    for r in rows:
        area = (r.get("區域別") or "").strip()
        tk = area if area in TOWNS else _addr_town(area)
        if not tk:
            continue
        vn = (r.get("村里名稱") or "").strip()
        a = agg.setdefault(tk, [0, 0, 0, 0, 0])   # 遷入、遷出、外縣市遷入、本縣他鄉鎮遷入、國外遷入
        g2 = lambda pre: num(r.get(pre + "_男")) + num(r.get(pre + "_女"))
        a[0] += g2("遷入人數_合計"); a[1] += g2("遷出人數_合計"); a[4] += g2("遷入人數_自國外")
        a[3] += g2("遷入人數_自本縣（市）他鄉（鎮市區）")
        ext = sum(g2(k[:-2]) for k in r if k.startswith("遷入人數_自他省（市）") and k.endswith("_男")) + g2("遷入人數_自本省他縣（市）_")
        a[2] += ext
        if vn:   # 村里層級（給區域報告畫半徑用）：遷入、遷出、外縣市遷入
            v = vagg.setdefault(tk + "|" + vn, [0, 0, 0])
            v[0] += g2("遷入人數_合計"); v[1] += g2("遷出人數_合計"); v[2] += ext
    if not ym:
        return None, {}
    y, m = int(ym[:-2]) + 1911, int(ym[-2:])
    MIG_VCACHE_TMP[f"{y}-{m:02d}"] = vagg
    return f"{y}-{m:02d}", agg


def p_migration():
    res = gjson(f"https://data.gov.tw/api/v2/rest/dataset/{MIG_DS}").get("result") or {}
    dist = [d for d in (res.get("distribution") or []) if (d.get("resourceFormat") or "").upper() == "CSV" and d.get("resourceDownloadUrl")]
    if not dist:
        raise RuntimeError("migration: no distributions")
    def ym_of(d):
        m = re.search(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月", (d.get("resourceDescription") or "") + (d.get("resourceName") or ""))
        return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}" if m else None
    try:
        cache = json.loads(MIG_CACHE.read_text(encoding="utf-8")) if MIG_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    # 資源說明沒寫年月、順序也不固定：每個檔案只讀開頭幾百個位元組拿「統計年月」，記在快取裡（之後只讀新出現的檔案）
    ymap = dict(cache.get("_ym") or {})
    errs, got = [], 0
    def _head_ym(u):
        try:
            import csv, io
            r = S.get(u, timeout=15, stream=True)
            head = r.raw.read(12000, decode_content=True).decode("utf-8-sig", "replace"); r.close()
            lines = head.splitlines()[:-1]   # 最後一行可能被切一半
            rows = list(csv.reader(io.StringIO("\n".join(lines))))
            if len(rows) < 2:
                return u, None
            hdr = [h.strip() for h in rows[0]]
            i = hdr.index("統計年月") if "統計年月" in hdr else 0
            for row in rows[1:]:   # 有些檔第二行是英文欄名，跳過
                v = re.sub(r"\D", "", row[i] if i < len(row) else "")
                if len(v) == 5:
                    return u, f"{int(v[:3]) + 1911}-{v[3:]}"
            return u, ""
        except Exception:  # noqa: BLE001
            return u, None   # 讀不到：下一輪再試
    ymap = {u: y for u, y in ymap.items() if y}   # 之前讀檔頭失敗（記成空字串）的重讀
    todo_u = [d["resourceDownloadUrl"] for d in dist if d["resourceDownloadUrl"] not in ymap]
    for d in dist:
        if d["resourceDownloadUrl"] in todo_u and ym_of(d):
            ymap[d["resourceDownloadUrl"]] = ym_of(d)
    todo_u = [u for u in todo_u if u not in ymap][:150]   # 檔頭很小、同時讀，一輪就能讀完全部
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        for u, ym in ex.map(_head_ym, todo_u):
            if ym is not None:
                ymap[u] = ym
    cache["_ym"] = ymap
    floor = (TODAY_TPE - timedelta(days=800)).strftime("%Y-%m")
    for k in [k for k in cache if re.match(r"^\d{4}-\d{2}$", k) and k < floor]:
        cache.pop(k, None)   # 舊的月份（例如之前誤抓的 2018 年）丟掉
    newest = max([ym for ym in ymap.values() if ym] or [""])
    def back(ym, k):
        y, m = int(ym[:4]), int(ym[5:]) - k
        while m <= 0:
            y, m = y - 1, m + 12
        return f"{y}-{m:02d}"
    span = {back(newest, k) for k in range(12)} if newest else set()   # 最新月往回 12 個月（連續），只補這幾個月
    want = sorted({ym for ym in ymap.values() if ym in span}, reverse=True)
    for ym in want:
        if ym in cache:
            continue
        u = next(u for u, y in ymap.items() if y == ym)
        try:
            ym2, agg = _mig_month(u)
            if ym2:
                cache[ym2] = {k: v for k, v in agg.items()}
                got += 1
        except Exception as e:  # noqa: BLE001
            errs.append(safe_err(e))
        if got >= 6:   # 一次最多補 6 個月，避免第一次跑太久
            break
    # 村里層級：視窗內每個月都要有；舊版快取沒存村里的月份重抓（一輪最多 4 個月）
    try:
        vc = json.loads(MIG_VCACHE.read_text(encoding="utf-8")) if MIG_VCACHE.exists() else {}
    except Exception:  # noqa: BLE001
        vc = {}
    vc.update(MIG_VCACHE_TMP)
    vgot = 0
    for ym in want:
        if ym in vc or vgot >= 4:
            continue
        u = next((u for u, y in ymap.items() if y == ym), None)
        if not u:
            continue
        try:
            _mig_month(u); vc.update(MIG_VCACHE_TMP); vgot += 1
        except Exception as e:  # noqa: BLE001
            errs.append("村里：" + safe_err(e))
    vc = {k: v for k, v in vc.items() if k in span}
    write_json(MIG_VCACHE, vc, separators=(",", ":"))
    vw = sorted(vc)
    if vw:
        tot = {}
        for m in vw:
            for k, v in vc[m].items():
                t = tot.setdefault(k, [0, 0, 0])
                t[0] += v[0]; t[1] += v[1]; t[2] += v[2]
        rows_v = []
        for k, v in tot.items():
            tk, vn = k.split("|", 1)
            if tk in TOWNS:
                rows_v.append([norm_c(TOWNS[tk][2]), TOWNS[tk][3], vn, v[0], v[1], v[2]])
        write_json(MIG_VILL, {"months": [vw[0], vw[-1]], "n_months": len(vw), "cols": ["縣市", "鄉鎮", "村里", "遷入", "遷出", "外縣市遷入"], "v": rows_v}, separators=(",", ":"))
    known = set(ymap)
    cache["_urls"] = sorted(known)
    months = sorted(k for k in cache if re.match(r"^\d{4}-\d{2}$", k))
    for k in months[:-24]:
        cache.pop(k, None)
    months = months[-24:]
    write_json(MIG_CACHE, cache)
    if not months:
        raise RuntimeError("migration: nothing " + "; ".join(errs)[:120])
    last = months[-1]
    win = [m for m in months if m in span] or [last]
    towns = []
    for tk in cache[last]:
        if tk not in TOWNS:
            continue
        cur = cache[last][tk]
        s12 = [sum((cache[m].get(tk) or [0] * 5)[i] for m in win) for i in range(5)]
        towns.append([TOWNS[tk][2].replace("臺", "台"), TOWNS[tk][3], cur[0] - cur[1], cur[0], cur[1], s12[0] - s12[1], s12[2], s12[3], s12[4]])
    towns.sort(key=lambda x: -x[5])
    counties = {}
    for t in towns:
        c = counties.setdefault(t[0], {"net": 0, "net12": 0, "ext12": 0})
        c["net"] += t[2]; c["net12"] += t[5]; c["ext12"] += t[6]
    return {"month": last, "months12": [win[0], win[-1]], "n_months": len(win), "towns": towns, "counties": counties, "errs": errs[:4],
            "src": "內政部戶政司 遷入遷出統計（村里，每月）；淨流入＝遷入－遷出，不含出生死亡；最近 12 個月累計（資料不足 12 個月時用現有月份）"}


# ---------- 每月洞見：程式先從各份資料算出值得注意的變化並做鄉鎮交叉比對，Gemini 只負責把它寫成句子；
#            每條洞見裡的數字都必須出現在輸入資料裡，對不上就丟掉（不讓 AI 自己編數字） ----------
INSIGHT_BANNED = re.compile(r"不是.{0,12}而是|不僅.{0,12}更|在這個.{0,8}的時代|讓我們|賦能|打造|旅程|沉浸式|極致|質感|溫度|療癒|宛如")



# ---------- 各分類洞見：每個大分類各自的 2～3 條洞見（只用該分類的資料），每小時輪流重寫最舊的一類，每類約 6 小時更新一次 ----------
INS_CATS = {
    "市場": ["taiex", "tw_market", "world", "fx", "fear", "commodities", "luxury", "sectors", "revenue", "logistics", "aicycle"],
    "總經": ["macro", "prices", "veg", "oil", "tourism", "liquidity", "consume", "gmacro", "house", "cards", "cars", "permits", "renewal", "credit", "exports", "stress", "dlead"],
    "走向": ["weekly", "voice", "chain", "wiki", "migration", "attention", "demo", "gap"],
    "訊號": ["taxreg", "grants", "tenders", "radar", "clinics", "brands", "aiwire", "bizlife", "ossuse", "uspolicy"],
    "輿情": ["mood", "ptt", "trends", "cofacts", "gtop", "worldnews"],
    "現場": ["weather", "quake", "power", "alerts", "plaact", "cables", "airport", "typhoon"],
}
_SKIP = re.compile(r"url|link|href|img|image|src|updatedAt|errs?$|^at$|^id$|_cols$|history|series|spark|past|^ll$|geom|lines|coords?|points?|town?s$", re.I)


def ins_compact(x, depth=0, budget=[0]):
    """面板 JSON → 精簡版：數字、短字串；清單只留前 6 筆；去掉網址、座標、長序列。"""
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if _SKIP.search(str(k)):
                continue
            c = ins_compact(v, depth + 1)
            if c not in (None, "", [], {}):
                out[k] = c
        return out or None
    if isinstance(x, list):
        if x and all(isinstance(v, (int, float)) for v in x):
            return None if len(x) > 8 else x   # 長數列（走勢）不放
        return [c for c in (ins_compact(v, depth + 1) for v in x[:6]) if c not in (None, "", [], {})] or None
    if isinstance(x, float):
        return round(x, 2)
    if isinstance(x, str):
        s = x.strip()
        return None if not s or s.startswith("http") or len(s) > 90 else s
    return x


def ins_src(P, cat, limit=7000):
    out = {}
    for k in INS_CATS[cat]:
        p = P.get(k)
        if not p or p.get("error"):
            continue
        c = ins_compact(p)
        if c:
            out[k] = c
    s = json.dumps(out, ensure_ascii=False)
    while len(s) > limit and out:   # 太長就把最大的那份砍半
        big = max(out, key=lambda k: len(json.dumps(out[k], ensure_ascii=False)))
        v = out[big]
        if isinstance(v, dict) and len(v) > 1:
            ks = list(v); out[big] = {kk: v[kk] for kk in ks[:max(1, len(ks) // 2)]}
        else:
            out.pop(big)
        s = json.dumps(out, ensure_ascii=False)
    return out

INS_FOCUS = {
    "市場": "最近一個交易日到這一週，市場最值得注意的變化（漲跌、資金、匯率、原物料、精品），要跟前一期比。",
    "總經": "物價、景氣、消費、觀光、房市這些總體數字最近的方向，哪個在轉彎、哪個跟大家印象相反。",
    "走向": "正在升溫或降溫的主題與人口流向，哪些是新出現的趨勢。",
    "訊號": "新生意、職缺、補助、標案、新診所、新公司裡，跟平常不一樣的訊號。",
    "輿情": "台灣人這幾天在關注、在擔心、在討論什麼，國外哪件事跟台灣有關。不評論政黨立場、不評價政治人物。",
    "現場": "此刻台灣現場（天氣、地震、電力、示警、台海、海纜、機場）最不尋常的事。",
}


def p_insights_cat():
    if not GEMINI_KEY:
        raise RuntimeError("未設定 GEMINI_API_KEY")
    prev = load_prev("insights_cat") or {}
    cats = dict(prev.get("cats") or {})
    P = {k: (RESULTS.get(k) or load_prev(k) or {}) for ks in INS_CATS.values() for k in ks}
    order = sorted(INS_CATS, key=lambda c: (cats.get(c) or {}).get("at") or "")
    todo = [c for c in order if not cats.get(c)][:2] or [c for c in order[:1] if ((cats.get(c) or {}).get("at") or "") < (NOW - timedelta(hours=6)).isoformat()]
    errs = []
    for cat in todo:
        sig = ins_src(P, cat)
        if len(sig) < 2:
            errs.append(f"{cat}: 資料不足"); continue
        src = json.dumps(sig, ensure_ascii=False)
        prompt = (f"你是台灣的情報編輯，讀者是想從變化裡找機會的創業者。下面是情報站「{cat}」這一類的最新資料（JSON，程式整理過）。"
                  f"請寫 2～3 條洞見，重點：{INS_FOCUS[cat]}\n"
                  "規則：\n- 只能用 JSON 裡出現的數字，不可以自己算新的數字、不可以估計、不可以加入你自己知道的時事。\n"
                  "- 判斷要根據「變化」或「跟平常比」，只講總數、只複述資料的不要寫；資料撐不起的就不要寫，寧可少寫。\n"
                  "- title 22 字內，直接講判斷；body 80 字內，附上支撐的數字。不要寫建議。\n"
                  "- 台灣用語、白話、短句。不要用「不是…而是」「不僅…更」「在這個…的時代」「讓我們」，不要用賦能、打造、旅程、沉浸式、極致、質感、溫度、療癒、宛如。\n"
                  "- src 填這條用到的資料代號（JSON 最外層的 key，例如 taiex）。\n"
                  '只回 JSON：{"items": [{"title": "", "body": "", "src": ["taiex"]}]}\n\n' + src)
        try:
            data, model = _gemini_json(prompt, max_tokens=2500, timeout=90)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{cat}: {safe_err(e)[:80]}"); continue
        items, dropped = [], []
        for it in _items_of(data):
            t, b = str(it.get("title") or "")[:40], str(it.get("body") or "")[:180]
            if not t or not b:
                continue
            if not _num_ok(t + b, src) or INSIGHT_BANNED.search(t + b):
                dropped.append(t); continue
            items.append({"title": t, "body": b, "src": [str(x) for x in (it.get("src") or []) if str(x) in sig][:3]})
        if items:
            cats[cat] = {"at": NOW_ISO, "items": items[:3], "dropped": dropped[:3], "model": model}
        else:
            errs.append(f"{cat}: 全部沒通過檢查（{len(dropped)} 條）")
    if not cats:
        raise RuntimeError("insights_cat: " + "; ".join(errs)[:150])
    return {"cats": cats, "errs": errs[:6], "src": "情報站各分類資料（程式整理、Gemini 寫句子；數字都對過原始資料）"}


def _ins_signals():
    R = lambda k: RESULTS.get(k) or load_prev(k) or {}
    sig, towns = {}, {}
    def T(c, t):
        k = norm_c(c) + t
        return towns.setdefault(k, {"place": k})
    mg = R("migration")
    if mg.get("towns") and (mg.get("n_months") or 0) >= 6:   # 遷徙還沒補滿半年就先不用，免得拿不完整的數字下判斷
        sig["人口遷徙"] = {"期間": f"{(mg.get('months12') or ['', ''])[0]}～{mg.get('month')}（{mg.get('n_months')} 個月，遷入減遷出）",
                       "淨流入最多": [{"地點": norm_c(t[0]) + t[1], "淨流入": t[5], "外縣市搬來": t[6], "本縣他區搬來": t[7]} for t in mg["towns"][:8]],
                       "淨流出最多": [{"地點": norm_c(t[0]) + t[1], "淨流出": -t[5]} for t in mg["towns"][-5:]]}
        for t in mg["towns"][:25]:
            x = T(t[0], t[1]); x["人口淨流入"] = t[5]; x["外縣市搬來"] = t[6]
    cl = R("clinics")
    if cl.get("groups"):
        sig["診所"] = {"說明": "健保特約診所，近 12 個月新開家數跟前 12 個月比（醫美多為自費，會低估）",
                     "各科": [{"科別": g["g"], "新開": g["new"], "前一年新開": g["new_ly"], "年增%": g.get("yoy")} for g in cl["groups"] if g["new"] >= 15 and g["g"] != "其他西醫"],
                     "淨增最多的區（新開減歇業）": [{"地點": norm_c(t[0]) + t[1], "淨增": t[2] - t[3], "新開": t[2], "歇業": t[3], "現有": t[4], "主要科別": [g[0] for g in t[5]]}
                                          for t in sorted(cl["towns"], key=lambda t: -(t[2] - t[3]))[:8]],
                     "淨減最多的區": [{"地點": norm_c(t[0]) + t[1], "淨減": t[3] - t[2], "新開": t[2], "歇業": t[3]} for t in sorted(cl["towns"], key=lambda t: (t[2] - t[3]))[:4] if t[3] > t[2]]}
        for t in sorted(cl["towns"], key=lambda t: -(t[2] - t[3]))[:40]:
            x = T(t[0], t[1]); x["診所淨增"] = t[2] - t[3]; x["診所新開"] = t[2]; x["診所歇業"] = t[3]; x["新診所科別"] = [f"{g[0]}{g[1]}" for g in t[5]]
    try:
        bt = json.loads(BIZ_TOWNS_PATH.read_text(encoding="utf-8"))
        grow = [t for t in bt["towns"] if t[3] >= 20]
        pct = lambda t: round((t[2] - t[3]) / t[3] * 100)
        sig["新公司"] = {"月份": bt.get("month"), "說明": "當月新設公司與商號，跟上月比（上月少於 20 家的區不比）",
                       "比上月成長最多的區": [{"地點": norm_c(t[0]) + t[1], "本月": t[2], "上月": t[3], "月增%": pct(t), "類別": [c[0] for c in t[4]]} for t in sorted(grow, key=lambda t: -pct(t))[:6]],
                       "比上月減少最多的區": [{"地點": norm_c(t[0]) + t[1], "本月": t[2], "上月": t[3], "月增%": pct(t)} for t in sorted(grow, key=lambda t: pct(t))[:4]]}
        for t in grow:
            x = T(t[0], t[1]); x["新公司本月"] = t[2]; x["新公司上月"] = t[3]; x["新公司月增%"] = pct(t); x["新公司類別"] = [c[0] for c in t[4][:2]]
    except Exception:  # noqa: BLE001
        pass
    tx = R("taxreg")
    if tx.get("up"):
        f = lambda xs: [{"行業": x["name"], "近半年新設": x["n6"], "去年同期": x.get("ly6"), "年增%": x.get("yoy")} for x in xs]
        sig["新興生意"] = {"說明": "財政部營業登記，細分行業近半年新設家數（已扣整體景氣）", "成長最快": f(tx["up"][:6]), "新冒出": f(tx.get("new") or [])[:3], "正在退": f(tx.get("down") or [])[:4]}
    pr = R("prices")
    if pr.get("items"):
        it = sorted([x for x in pr["items"] if x.get("lvl") == 2 and x.get("yoy") is not None], key=lambda x: -x["yoy"])
        sig["物價"] = {"月份": pr.get("month"), "範圍": pr.get("area"), "漲最多": [{"項目": x["name"], "年增%": round(x["yoy"], 1)} for x in it[:5]],
                     "跌最多": [{"項目": x["name"], "年增%": round(x["yoy"], 1)} for x in it[-3:]]}
    co = R("consume")
    if co.get("up"):
        sig["消費（電子發票）"] = {"月份": co.get("month"), "成長最快": [{"行業": x["name"], "年增%": round(x["yoy"])} for x in co["up"][:5]],
                            "衰退": [{"行業": x["name"], "年增%": round(x["yoy"])} for x in (co.get("down") or [])[:3]]}
    tr = R("tourism")
    if (tr.get("inbound") or {}).get("rise"):
        sig["觀光"] = {"來台成長最快": [{"國家": x["name"], "年增%": round(x["yoy"])} for x in tr["inbound"]["rise"][:4]], "年份": tr["inbound"].get("year")}
    # 鄉鎮交叉：同一區在兩份以上資料都出現，才值得放在一起看
    cross = [v for v in towns.values() if sum(k in v for k in ("人口淨流入", "診所淨增", "新公司本月")) >= 2]
    cross.sort(key=lambda v: -((v.get("人口淨流入") or 0) / 300 + (v.get("診所淨增") or 0) + (v.get("新公司月增%") or 0) / 10))
    sig["鄉鎮交叉"] = cross[:15]
    return sig


def _ins_ranks():
    """每個鄉鎮在各指標的全台排名、縣市內排名（程式算，不經 AI）→ 洞見卡的「為什麼值得注意」。"""
    R = lambda k: RESULTS.get(k) or load_prev(k) or {}
    out = {}
    def rank(key, label, rows):   # rows: [(縣市, 鄉鎮, 數值)]，數值大的排前面
        rows = [r for r in rows if r[2] is not None and r[2] > 0]
        rows.sort(key=lambda r: -r[2])
        byc = {}
        for i, (c, t, v) in enumerate(rows):
            c = norm_c(c); n_c = byc[c] = byc.get(c, 0) + 1
            if i < 20 or n_c <= 3:
                out.setdefault(c + t, {})[key] = f"{label}全台第 {i + 1}" + (f"（{c}第 {n_c}）" if n_c <= 3 and i >= 3 else "")
    mg = R("migration")
    if mg.get("towns") and (mg.get("n_months") or 0) >= 6:
        rank("move", f"近 {mg['n_months']} 個月人口淨流入", [(t[0], t[1], t[5]) for t in mg["towns"]])
    cl = R("clinics")
    if cl.get("towns"):
        rank("clinic", "診所淨增", [(t[0], t[1], t[2] - t[3]) for t in cl["towns"]])
    try:
        bt = json.loads(BIZ_TOWNS_PATH.read_text(encoding="utf-8"))
        rank("biz", "新公司月增", [(t[0], t[1], round((t[2] - t[3]) / t[3] * 100)) for t in bt["towns"] if t[3] >= 20])
    except Exception:  # noqa: BLE001
        pass
    return out


def norm_c(c):
    return str(c or "").replace("臺", "台")


def _num_ok(text, src):
    """洞見裡的數字（去掉千分位）都要出現在輸入資料裡；12 以下的小數字（月份、名次）不檢查。"""
    pool = set(re.findall(r"-?\d+(?:\.\d+)?", src.replace(",", "")))
    pool |= {p.lstrip("-") for p in pool}
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        v = n.replace(",", "")
        if float(v) <= 12:
            continue
        if v not in pool and v.rstrip("0").rstrip(".") not in pool:
            return False
    return True


def p_insights():
    if not GEMINI_KEY:
        raise RuntimeError("未設定 GEMINI_API_KEY")
    sig = _ins_signals()
    if len(sig) < 3:
        raise RuntimeError("insights: 資料不足")
    src = json.dumps(sig, ensure_ascii=False)
    ranks = _ins_ranks()
    prompt = ("你是台灣的市場情報編輯，讀者是想從市場變化裡找機會的創業者。下面是程式從政府開放資料算好的訊號（JSON）。"
              "請寫 4～5 條洞見，每條都要把兩份以上的資料放在一起看（例如人口流入的區，同時新開了哪些診所、哪些公司），說出一個有立場的判斷。\n"
              "規則：\n- 只能用 JSON 裡出現的數字，不可以自己算新的數字、不可以估計、不可以加入你自己知道的時事。\n"
              "- title 22 字內，直接講判斷；body 90 字內，附上支撐的數字。不要寫建議或「適合開什麼店」，讀者自己判斷。\n"
              "- 台灣用語、白話、短句。不要用「不是…而是」「不僅…更」「在這個…的時代」「讓我們」，不要用賦能、打造、旅程、沉浸式、極致、質感、溫度、療癒、宛如。\n"
              "- 不談政治。資料撐不起的就不要寫。\n"
              "- 家數多不等於有意義，大行政區本來就多。判斷要根據「變化」：年增、月增、淨增（新開減歇業）、跟同縣市其他區比；只講總數的不要寫。\n"
              "- 新開和歇業要一起講，不能只講好的一面。提到某區新公司，就要寫出跟上月比的月增%（可能是負的），月增是負的不能說成長或雙增。\n"
              "- 只能談 JSON 裡有的資料：JSON 沒有「人口遷徙」就完全不要提人口移入或移出。\n"
              "- place 填最相關的一個鄉鎮（例如 新竹縣竹北市），沒有就空字串；lens 填最相關的地圖視角：move（人口遷徙）、clinic（診所）、biz（新公司），或空字串。\n"
              '只回 JSON：{"items": [{"title": "", "body": "", "tags": ["人口遷徙", "診所"], "place": "", "lens": ""}]}\n\n' + src)
    data, model = _gemini_json(prompt, max_tokens=4000, timeout=120)
    items, dropped = [], []
    for it in _items_of(data):
        t, b, so = str(it.get("title") or "")[:40], str(it.get("body") or "")[:200], ""
        if not t or not b:
            continue
        if "人口遷徙" in sig and "個月" not in b:   # 人口數字一定要帶期間
            nm = (RESULTS.get("migration") or load_prev("migration") or {}).get("n_months") or 0
            b = re.sub(r"人口淨(流入|流出)", lambda m: f"近 {nm} 個月人口淨{m.group(1)}", b, count=1)[:200]
        b = b.replace("其中外縣市搬來", "從外縣市遷入")
        txt = t + b + so
        if not _num_ok(txt, src) or INSIGHT_BANNED.search(txt):
            dropped.append(t); continue
        if "新公司" in txt and "月增" not in txt and "上月" not in txt:
            dropped.append(t + "（新公司沒講跟上月比）"); continue
        if "人口遷徙" not in sig and re.search(r"人口|移入|移出|遷入|遷出|搬來|搬入", txt):
            dropped.append(t + "（提到沒納入的人口資料）"); continue
        rk = ranks.get(str(it.get("place") or "").replace("臺", "台"), {})
        why = [rk[k] for k, w in (("move", "人口"), ("clinic", "診所"), ("biz", "新公司")) if k in rk and w in txt]
        items.append({"title": t, "body": b, "why": "、".join(why[:3]), "tags": [str(x)[:8] for x in (it.get("tags") or [])][:4],
                      "place": str(it.get("place") or "")[:12], "lens": it.get("lens") if it.get("lens") in ("move", "clinic", "biz") else ""})
    if not items:
        raise RuntimeError(f"insights: 全部沒通過數字檢查（{len(dropped)} 條）")
    return {"v": 5, "items": items[:5], "dropped": dropped[:5], "model": model, "n_sources": len(sig) - 1,
            "src": "、".join(k for k in sig if k != "鄉鎮交叉") + "（程式算訊號、Gemini 寫句子；數字都對過原始資料）"}


NEWS_KW_CACHE = DATA / "news_kw_cache.json"


def p_news():
    NEWS_ERRS.clear(); HOT_POOL.clear()
    tw = []
    for feed in ("politics", "finance", "technology"):
        tw += _try("cna " + feed, _rss, f"https://feeds.feedburner.com/rsscna/{feed}", "中央社", 6)
    if not tw:
        tw += _try("cna gnews", _gnews, "site:cna.com.tw", "中央社", 8)
    pts = _try("pts", _rss, "https://news.pts.org.tw/xml/newsfeed.xml", "公視", 6) or _try("pts gnews", _gnews, "site:news.pts.org.tw", "公視", 5)
    tw = [n for n in tw + pts if not NEWS_NOISE.search(n.get("title") or "")]
    pts = [n for n in tw if n.get("source") == "公視"]; tw = [n for n in tw if n.get("source") != "公視"]
    tw = _dedupe_sort(_dedupe_sort(tw, 8) + _dedupe_sort(pts, 4), 12)  # 保證兩家都出現，不讓中央社洗版

    intl = _try("bbc", _rss, "https://feeds.bbci.co.uk/news/world/rss.xml", "BBC", 8)
    if GUARDIAN_KEY:
        def _guardian():
            js = gjson("https://content.guardianapis.com/search", params={"section": "world|business", "order-by": "newest", "page-size": 12, "api-key": GUARDIAN_KEY})
            return [{"source": "Guardian", "title": r["webTitle"][:90], "url": r["webUrl"], "at": r["webPublicationDate"], "sec": r.get("sectionName", "")} for r in js["response"]["results"]]
        intl += _try("guardian", _guardian)
    else:
        NEWS_ERRS.append("guardian: 未設定 GUARDIAN_API_KEY")
    intl = _dedupe_sort(intl, 12)

    groups = []
    # 40 多個 Google News 查詢：以前一個接一個（每輪約 150 秒），改成 3 條並行先抓好（每條之間仍間隔 0.8 秒）
    from concurrent.futures import ThreadPoolExecutor
    def _kwfetch(q):
        lang = "en" if q.startswith("en:") else "zh"
        out = _try("kw " + q, _gnews, q[3:] if lang == "en" else q, "", 100, lang)
        time.sleep(0.8)
        return out
    allq = list(dict.fromkeys(q for _, qs in NEWS_GROUPS for q in qs))
    # 關注領域 40 多個查詢是每輪最大的成本（平均 115 秒）：每個查詢 1 小時內抓過就用快取，一輪最多重抓 14 個（最舊的先）
    try:
        kwc = json.loads(NEWS_KW_CACHE.read_text(encoding="utf-8")) if NEWS_KW_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        kwc = {}
    now_ts = time.time()
    due = sorted((q for q in allq if now_ts - (kwc.get(q) or {}).get("t", 0) > 3600), key=lambda q: (kwc.get(q) or {}).get("t", 0))[:14]
    with ThreadPoolExecutor(max_workers=3) as ex:
        for q, got in zip(due, ex.map(_kwfetch, due)):
            if got or q not in kwc:   # 這次失敗就沿用上一份
                kwc[q] = {"t": now_ts, "items": got}
    kwc = {q: kwc[q] for q in allq if q in kwc}
    write_json(NEWS_KW_CACHE, kwc, separators=(",", ":"))
    KW = {q: (kwc.get(q) or {}).get("items") or [] for q in allq}
    for name, qs in NEWS_GROUPS:
        got, all7 = [], []
        for q in qs:
            must = WATCH_MUST.get(q)
            lim = 8 if must else 4
            full = KW.get(q) or []
            for i, it in enumerate(full):
                if WATCH_SRC_BLOCK.search(it.get("source") or "") or WATCH_NOISE.search(it.get("title") or ""):
                    continue
                if must and not re.search(must, it.get("title") or "", re.I):
                    continue
                it["kw"] = q; all7.append(it)
                if i < lim:
                    got.append(it)
        # 每組 4 則：關鍵字輪流各出一則（避免單一話題洗版），標題前 14 字相同視為同一則
        fresh_cut = (NOW - timedelta(days=21)).isoformat()
        got = [g for g in got if (g.get("at") or "") >= fresh_cut]  # 三週以上的舊聞不進 Watchlist
        HOT_POOL.extend(got)  # 熱詞引擎看全部命中，不只面板挑出的 3 則
        by_kw = {q: _dedupe_sort([g for g in got if g["kw"] == q], 4) for q in qs}
        picked, seen = [], set()
        for rnd in range(4):
            for q in qs:
                if len(picked) >= 4:
                    break
                for it in by_kw[q][rnd:rnd + 1]:
                    k = re.sub(r"\W+", "", it["title"])[:14]
                    if k not in seen:
                        seen.add(k); picked.append(it)
        # 近 7 天每天幾則（用全部命中、去重後算，不是只看挑出來的 4 則）
        d7, seen7 = {}, set()
        for it in all7:
            k7 = re.sub(r"\W+", "", it.get("title") or "")[:14]
            if not it.get("at") or k7 in seen7:
                continue
            seen7.add(k7)
            dd = datetime.fromisoformat(it["at"].replace("Z", "+00:00")).astimezone(TPE).date().isoformat()
            d7[dd] = d7.get(dd, 0) + 1
        days7 = [(TODAY_TPE - timedelta(days=6 - i)).isoformat() for i in range(7)]
        groups.append({"name": name, "items": picked, "daily7": [d7.get(d, 0) for d in days7], "days7": days7})

    signals = {}
    g = _try("gdelt", _gdelt_signal)
    if g:
        signals["gdelt"] = g
        hist_put("news", "gdelt_vol", TODAY_TPE.isoformat(), g.get("vol"))
        signals["gdelt"]["spark"] = hist_get("news", "gdelt_vol", 14)
        signals["gdelt"]["at"] = NOW_ISO
    else:  # 抓不到就沿用上一輪（最多 6 小時）
        prev = (load_prev("news") or {}).get("signals", {}).get("gdelt")
        if prev and prev.get("at") and (NOW - datetime.fromisoformat(prev["at"].replace("Z", "+00:00"))) < timedelta(hours=6):
            signals["gdelt"] = prev
    wz = _try("wiki zh", _wiki_top, "zh"); we = _try("wiki en", _wiki_top, "en")
    if wz or we:
        signals["wiki"] = {"zh": wz, "en": we}
    if not (tw or intl or any(g["items"] for g in groups)):
        raise RuntimeError(f"news: nothing errs={NEWS_ERRS[:5]}")
    out = {"tw": tw, "intl": intl, "groups": groups, "signals": signals, "errs": NEWS_ERRS[:8]}
    try:
        signals["hot"] = _hot_terms(out)
    except Exception as e:  # noqa: BLE001
        log("hot", e); NEWS_ERRS.append("hot: " + safe_err(e))
    return out



# ---------- AI 快線：五家（OpenAI / Anthropic / Google / DeepSeek / xAI）部落格＋發布偵測 ----------
AI_FEEDS = [  # (url, source, vendor)
    ("https://openai.com/news/rss.xml", "OpenAI", "openai"),
    ("https://blog.google/technology/ai/rss/", "Google AI", "google"),
    ("https://blog.google/products/gemini/rss/", "Gemini", "google"),
    ("https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "The Verge", ""),
    ("https://techcrunch.com/category/artificial-intelligence/feed/", "TechCrunch", ""),
]
AI_VENDOR_RE = [("openai", re.compile(r"OpenAI|ChatGPT|GPT-?\d|Sora|DevDay", re.I)), ("anthropic", re.compile(r"Anthropic|Claude", re.I)),
                ("google", re.compile(r"Gemini|DeepMind|Google", re.I)), ("deepseek", re.compile(r"DeepSeek", re.I)), ("xai", re.compile(r"\bxAI\b|Grok", re.I))]
AI_LAUNCH = re.compile(r"introduc|launch|announc|releas|available|now in|new model|preview|rolling out|推出|發布|上線|開放", re.I)


def _html_get(url):
    """一般 GET；403/429 改用瀏覽器指紋。回傳 HTML 文字。"""
    try:
        return get(url).text
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (403, 429):
            from curl_cffi import requests as cffi
            r = cffi.get(url, impersonate="chrome", timeout=25); r.raise_for_status(); return r.text
        raise


def _html_links(url, pat, base, source, limit=6):
    """從 HTML 抓 <a href=pat>標題</a>：Anthropic news、x.ai/news、DeepSeek news 這類沒有 RSS 的頁面。"""
    html = _html_get(url)
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="(' + pat + r')"[^>]*>(.*?)</a>', html, re.S | re.I):
        href, inner = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2))
        title = re.sub(r"\s+", " ", html_mod.unescape(inner)).strip()
        if len(title) < 8 or href in seen:
            continue
        seen.add(href)
        out.append({"source": source, "title": title[:90], "url": href if href.startswith("http") else base + href, "at": ""})
        if len(out) >= limit:
            break
    return out


TITLE_DATE = re.compile(r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d\d)", re.I)
TITLE_CAT = re.compile(r"^(?:Announcements?|Product|Research|Policy|Company|News|Engineering|Blog|Safety|Featured|Science|Interpretability|Alignment|Education|Economics?|Societal Impacts?|Case Study)\s+", re.I)


def _parse_date(txt):
    for fmt in ("%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(txt.replace("Sept", "Sep").replace(".", "").strip() if "%b" in fmt else txt.strip(), fmt).replace(tzinfo=timezone.utc)
        except Exception:  # noqa: BLE001
            continue
    return None


def _clean_link_title(it):
    """官方頁面連結文字常是「Sep 18, 2026 Announcements 標題」或「Grok 4.7 Sep 21, 2026 Introducing …」：抽日期、去分類字。"""
    t = it["title"]
    m = TITLE_DATE.search(t)
    if m:
        d = _parse_date(m.group(1))
        if d and not it.get("at"):
            it["at"] = d.isoformat().replace("+00:00", "Z")
        after = t[m.end():].strip()
        if len(after) >= 8:
            t = after
        else:
            t = t[:m.start()].strip()
    t = TITLE_CAT.sub("", t).strip(" -·|:")
    it["title"] = t[:90]
    return it


def _vendor(title, default=""):
    for v, rx in AI_VENDOR_RE:
        if rx.search(title):
            return v
    return default


def p_aiwire():
    errs, items = [], []
    for url, src, vendor in AI_FEEDS:
        try:
            for i in _rss(url, src, 8):
                i["vendor"] = vendor or _vendor(i["title"]); items.append(i)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    # 沒有 RSS 的三家：抓官方頁面的連結，失敗就用英文 Google News 補
    for name, fn, args, gq, vendor in (
        ("anthropic", _html_links, ("https://www.anthropic.com/news", r"/news/[a-z0-9-]+", "https://www.anthropic.com", "Anthropic"), "Anthropic Claude", "anthropic"),
        ("xai", _html_links, ("https://x.ai/news", r"(?:https://x\.ai)?/news/[a-z0-9-]+", "https://x.ai", "xAI"), "xAI Grok", "xai"),
        ("deepseek", lambda: [{**c, "source": "DeepSeek"} for c in _changelog("https://api-docs.deepseek.com/updates/", "DeepSeek", "deepseek", 4)], (), "DeepSeek", "deepseek"),
    ):
        got = []
        try:
            got = fn(*args)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}")
        got = [_clean_link_title(i) for i in got]
        for i in got:
            i["official"] = True
        if len(got) < 2:
            errs.append(f"{name}: 官方頁只抓到 {len(got)} 則，改用 Google News 補")
            got += _try(name + " gnews", _gnews, gq, "", 4, "en")
        for i in got:
            i["vendor"] = vendor; items.append(i)
    # 發布偵測：DeepSeek / xAI 的新 GitHub repo 與 Hugging Face 新模型（權重通常比新聞早半天到一天）
    gh_hdr = {"Accept": "application/vnd.github+json", **({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]} if os.environ.get("GITHUB_TOKEN") else {})}
    for org, vendor in (("deepseek-ai", "deepseek"), ("xai-org", "xai")):
        try:
            for r in gjson(f"https://api.github.com/orgs/{org}/repos", params={"sort": "created", "per_page": 8}, headers=gh_hdr):
                # 內部元件、fork、封存的 repo 不是發布訊號（例如 DeepSeek Harness 的 dsh-* 元件）
                if r.get("fork") or r.get("archived") or re.search(r"internal|component used by|test|demo|template|mirror", r.get("description") or "", re.I):
                    continue
                items.append({"source": "GitHub", "title": f"新 repo {r['full_name']}：{(r.get('description') or '')[:60]}", "url": r["html_url"], "at": r.get("created_at") or "", "vendor": vendor, "detect": True})
        except Exception as e:  # noqa: BLE001
            errs.append(f"gh {org}: {safe_err(e)}")
        try:
            for m in gjson("https://huggingface.co/api/models", params={"author": org, "sort": "lastModified", "direction": -1, "limit": 3}):
                mid = m.get("modelId") or m.get("id")
                items.append({"source": "HF", "title": f"模型更新 {mid}", "url": f"https://huggingface.co/{mid}", "at": (m.get("lastModified") or "")[:19] + ("Z" if m.get("lastModified") else ""), "vendor": vendor, "detect": True})
        except Exception as e:  # noqa: BLE001
            errs.append(f"hf {org}: {safe_err(e)}")
    cut = (NOW - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    cut_official = (NOW - timedelta(days=21)).isoformat().replace("+00:00", "Z")  # 官方頁貼文少，放寬到三週才不會整家消失
    items = [i for i in items if not i.get("at") or i["at"] >= (cut_official if i.get("official") else cut)]
    for i in items:
        i["launch"] = bool(i.get("detect")) or bool(AI_LAUNCH.search(i["title"]))
    items = _dedupe_sort(items, 80)
    # 發布優先、再依時間；每個來源最多 4 則，避免單一媒體洗版
    ranked = sorted(items, key=lambda x: (x["launch"], x.get("at") or ""), reverse=True)
    # 先保證五家各至少 3 則（Anthropic／xAI 官方頁沒有時間戳，純依時間排會被媒體洗掉），再依排序補滿
    per_src, out, seen = {}, [], set()
    for vendor in ("openai", "anthropic", "google", "deepseek", "xai"):
        for i in [x for x in ranked if x.get("vendor") == vendor][:3]:
            out.append(i); seen.add(id(i)); per_src[i["source"]] = per_src.get(i["source"], 0) + 1
    for i in ranked:
        if id(i) in seen or per_src.get(i["source"], 0) >= 4:
            continue
        per_src[i["source"]] = per_src.get(i["source"], 0) + 1
        out.append(i); seen.add(id(i))
        if len(out) >= 20:
            break
    out.sort(key=lambda x: (x["launch"], x.get("at") or ""), reverse=True)
    if not out:
        raise RuntimeError(f"aiwire: nothing {errs[:3]}")
    return {"items": out, "errs": errs[:6]}


# ---------- Dev Pulse：兩個官方論壇當日熱串 ＋ 五家 changelog（不發部落格的悄悄改動） ----------
DEV_FORUMS = [("https://community.openai.com", "OpenAI 論壇", "openai"), ("https://discuss.ai.google.dev", "Google AI 論壇", "google")]
DEV_CHANGELOGS = [  # (url, source, vendor) — 先試 .md（OpenAI／Claude／xAI 文件站都有 markdown 版），再退回 HTML 文字
    ("https://developers.openai.com/api/docs/changelog.md", "OpenAI changelog", "openai"),
    ("https://platform.claude.com/docs/en/release-notes/overview.md", "Claude release notes", "anthropic"),
    ("https://ai.google.dev/gemini-api/docs/changelog?hl=en", "Gemini changelog", "google"),
    ("https://api-docs.deepseek.com/updates/", "DeepSeek updates", "deepseek"),
    ("https://docs.x.ai/developers/release-notes", "xAI release notes", "xai"),
]
MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
DATE_CORE = rf"(?:{MONTHS}\s+\d{{1,2}}(?:,?\s+20\d\d)?|\d{{1,2}}\s+{MONTHS}(?:\s+20\d\d)?|20\d\d[-/.]\d{{1,2}}[-/.]\d{{1,2}})"
DATE_LINE = re.compile(rf"^(?:Date|Updated|Released|Posted)?[:：]?\s*({DATE_CORE})\s*$", re.I)
DATE_START = re.compile(rf"^(?:Date|Updated|Released|Posted)?[:：]?\s*({DATE_CORE})\b(.*)$", re.I)
DATE_HEAD_MD = re.compile(rf"^#{{1,4}}\s+({DATE_CORE})\s*$", re.I)
KIND_LINE = re.compile(r"^(Feature|Fix|Deprecation|Deprecated|Update|Breaking|Improvement|New|Change|Removed|Announcement)s?\b", re.I)


def _parse_date_any(txt):
    """接受沒有年份的「September 25」：年份用今年，若月份在未來就算去年。"""
    t = txt.strip()
    d = _parse_date(t)
    if d:
        return d
    m = re.match(rf"^({MONTHS})\s+(\d{{1,2}})$", t, re.I) or re.match(rf"^(\d{{1,2}})\s+({MONTHS})$", t, re.I)
    if not m:
        return None
    mon, day = (m.group(1), m.group(2)) if re.match(r"[A-Za-z]", m.group(1)) else (m.group(2), m.group(1))
    for y in (NOW.year, NOW.year - 1):
        d = _parse_date(f"{mon[:3]} {day}, {y}")
        if d and d <= NOW + timedelta(days=2):
            return d
    return None


def _md_clean(t):
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)  # [text](url) → text
    t = re.sub(r"[*_`>#]+", "", t)
    return re.sub(r"\s+", " ", t).strip(" -•·")


def _changelog_md(text, source, vendor, url, limit):
    """markdown 版：### 日期 標題段落；同一日期可有多條。"""
    out, cur, buf = [], None, []

    def flush():
        if cur and buf:
            kind = None
            body = []
            for l in buf:
                if KIND_LINE.match(l) and "·" in l or KIND_LINE.fullmatch(l.strip()):
                    kind = l.split("·")[0].strip(); continue
                if l.startswith("<") or l.startswith("---"):
                    continue
                body.append(_md_clean(l))
            body = [b for b in body if len(b) >= 12]
            if body:
                title = re.split(r"(?<=[.!?])\s+(?=[A-Z])", body[0])[0][:140]
                d = _parse_date_any(cur)
                out.append({"source": source, "vendor": vendor, "date": cur, "kind": kind, "title": title, "url": url.replace(".md", ""), "at": d.isoformat().replace("+00:00", "Z") if d else ""})

    for raw in text.splitlines():
        l = raw.rstrip()
        m = DATE_HEAD_MD.match(l.strip())
        if m:
            flush(); cur, buf = m.group(1), []
            continue
        if re.match(r"^#{1,4}\s", l) and cur:  # 非日期標題 → 這段結束
            flush(); cur, buf = None, []
            continue
        if cur and l.strip():
            buf.append(l.strip())
    flush()
    out.sort(key=lambda o: o.get("at") or "", reverse=True)
    return out[:limit]


def _page_text(url):
    """先用 requests 拆 HTML 成文字；文字太短（SPA）就用 Playwright 渲染。"""
    html = ""
    try:
        html = _html_get(url)
    except Exception:  # noqa: BLE001
        pass
    txt = ""
    if html:
        body = re.sub(r"<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        body = re.sub(r"</?(a|code|strong|em|b|i|span|small|kbd|abbr|sup|sub)\b[^>]*>", "", body, flags=re.I)  # 行內標籤不換行，避免句子碎掉
        txt = html_mod.unescape(re.sub(r"<[^>]+>", "\n", body))
    if len(re.sub(r"\s", "", txt)) < 800:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            pg = b.new_page(user_agent=UA)
            pg.goto(url, wait_until="networkidle", timeout=45000)
            pg.wait_for_timeout(1500)
            txt = pg.inner_text("body")
            b.close()
    return txt


def _changelog(url, source, vendor, limit=4):
    # 1) markdown（.md 直接抓；非 .md 也先試加 .md）
    for u in ([url] if url.endswith(".md") else [url.split("?")[0].rstrip("/") + ".md"]):
        try:
            txt = _html_get(u)
            if "<html" not in txt[:300].lower():
                got = _changelog_md(txt, source, vendor, u, limit)
                if len(got) >= 2:
                    return got
                CL_DIAG.append(f"{source} md: {len(txt)}b {len(got)} entries head={txt[:60]!r}")
            else:
                CL_DIAG.append(f"{source} md: got html {len(txt)}b")
        except Exception as e:  # noqa: BLE001
            CL_DIAG.append(f"{source} md: {safe_err(e)[:80]}")
    # 2) HTML 文字（若其實是 markdown，去掉行首 # 再比對日期）
    lines = [re.sub(r"^#{1,6}\s+", "", re.sub(r"\s+", " ", l).strip()) for l in _page_text(url).splitlines()]
    lines = [l for l in lines if l]
    out = []

    def heading_like(x):
        return (12 <= len(x) <= 140 and not DATE_LINE.match(x) and not x.endswith((",", ";", ":")) and not re.match(r"^[a-z,;.)]", x)
                and not re.match(r"^(?:https?://|www\.)", x))

    for i, l in enumerate(lines):
        ms = DATE_START.match(l)
        if ms and not DATE_LINE.match(l):  # 「2026-09-29 – DeepSeek V4 released」同一行就有標題
            rest = ms.group(2).strip(" -–—:|·")
            if len(rest) >= 12 and not any(o["title"] == rest for o in out):
                d = _parse_date_any(ms.group(1))
                out.append({"source": source, "vendor": vendor, "date": ms.group(1), "title": rest[:140], "url": url, "at": d.isoformat().replace("+00:00", "Z") if d else ""})
            continue
        if DATE_LINE.match(l):
            cands = [lines[j] for j in list(range(i + 1, min(i + 5, len(lines)))) + [i - 1] if 0 <= j < len(lines) and heading_like(lines[j])]
            if not cands:
                continue
            title = re.split(r"(?<=[.!?])\s+(?=[A-Z])", cands[0])[0]
            if any(o["title"] == title for o in out):
                continue
            d = _parse_date_any(DATE_LINE.match(l).group(1))
            out.append({"source": source, "vendor": vendor, "date": re.sub(r"^Date:\s*", "", l), "title": title[:140], "url": url, "at": d.isoformat().replace("+00:00", "Z") if d else ""})
    out.sort(key=lambda o: o.get("at") or "", reverse=True)  # 頁面可能先列棄用表，一律依日期新到舊
    return out[:limit]


def _discourse_top(base, source, vendor, limit=5):
    try:
        js = gjson(base + "/top.json", params={"period": "daily"})
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (403, 429):
            from curl_cffi import requests as cffi
            js = cffi.get(base + "/top.json?period=daily", impersonate="chrome", timeout=25).json()
        else:
            raise
    out = []
    for t in (js.get("topic_list") or {}).get("topics") or []:
        if t.get("pinned"):
            continue
        out.append({"source": source, "vendor": vendor, "title": (t.get("title") or "")[:90], "url": f"{base}/t/{t.get('slug')}/{t.get('id')}",
                    "replies": max((t.get("posts_count") or 1) - 1, 0), "likes": t.get("like_count") or 0, "views": t.get("views") or 0, "at": (t.get("created_at") or "")[:19] + "Z"})
        if len(out) >= limit:
            break
    return out


CL_DIAG: list = []


def p_devpulse():
    errs, forums, logs = [], [], []
    CL_DIAG.clear()
    for base, src, vendor in DEV_FORUMS:
        try:
            forums += _discourse_top(base, src, vendor)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    for url, src, vendor in DEV_CHANGELOGS:
        try:
            got = _changelog(url, src, vendor)
            if not got:
                errs.append(f"{src}: 沒抓到日期段落")
            logs += got
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    # Anthropic 沒有論壇：用 claude-code 的 GitHub Releases 當「工程端動態」
    try:
        gh_hdr = {"Accept": "application/vnd.github+json", **({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]} if os.environ.get("GITHUB_TOKEN") else {})}
        for r in gjson("https://api.github.com/repos/anthropics/claude-code/releases", params={"per_page": 3}, headers=gh_hdr):
            logs.append({"source": "claude-code release", "vendor": "anthropic", "date": (r.get("published_at") or "")[:10], "title": (r.get("name") or r.get("tag_name") or "")[:120], "url": r.get("html_url"), "at": r.get("published_at") or ""})
    except Exception as e:  # noqa: BLE001
        errs.append("claude-code: " + safe_err(e))
    if not forums and not logs:
        raise RuntimeError(f"devpulse: nothing {errs[:3]}")
    return {"forums": forums, "changelogs": logs, "errs": errs[:8], "diag": CL_DIAG[:8]}


# ---------- 熱詞引擎：同一實體詞在 12 小時內出現在 ≥3 個不同來源就算「在燒」 ----------
HOT_STOP_EN = set("introducing introduces announcing announces announcements launch launches launched release releases released update updates updated model models api apps app agent agents jan feb mar apr may jun jul aug sep sept oct nov dec monday tuesday wednesday thursday friday saturday sunday the a an and or of to in on for with from by at as is are was were be been this that these those new how why what when who which will can its it into over after before about more than not no yes up down out all one two three first last year years day days week today says said say show shows video live news report reports update ai us uk eu china taiwan taipei japan korea india world government president people man woman men women police court city state county".split())
HOT_STOP_ZH = set("推出 發布 上線 代理 宣布 公布 曝光 揭曉 亮相 登場 開賣 開放 更新 升級 首度 首次 正式 全新 最新 安全 大安 中正 信義 台灣 台北 台中 高雄 新北 桃園 台南 中國 美國 日本 韓國 香港 全球 國際 國內 總統 政府 國會 立法院 立委 民眾 網友 記者 新聞 報導 影片 直播 專家 分析 表示 指出 認為 今天 今日 明天 昨天 上午 下午 晚間 凌晨 目前 最新 快訊 獨家 焦點 專題 系列 問題 情況 市場 公司 企業 產業 業者 消費者 用戶 台股 股市 大盤 個股 早盤 盤中 收盤 開盤 新台幣 美元 億元 萬元 億 萬 人 年 月 日 時 分 點 元 台 家 名 位 次 種 項 條 件 個 ETF 基金 投資人 股價 新功能 功能 模型 工具 服務 平台 系統 技術 應用 發展 影響 未來 時代 世界 生活 文化 設計 品牌 廣告 行銷 網路 社群 粉絲 議題 話題 討論 聲明 回應 消息 傳出 曝光 揭露 現場 畫面 一次 全部 這樣 這個 那個 什麼 怎麼 為何 為什麼 竟然 卻 竟 恐 將 再 也 都 又 就 才 最 更 很 太 還 已 已經 沒有 不是 就是 可以 可能 需要 應該 因為 所以 如果 但是 然而 以及 或者 之後 之前 之間 以上 以下 對於 關於 根據 透過 針對 包括 除了 另外 其中 其他 此外 關鍵 交流 論壇 合作 金融 經濟 合作 活動 計畫 計劃 成果 成功 重要 持續 加強 推動 提升 強化 支持 呼籲 啟動 舉辦 參與 發表 出席 會議 座談 研討 簽署 協議 方案 政策 措施 機制 挑戰 機會 風險 趨勢 布局 佈局 轉型 創新 升溫 降溫 大增 大減 不只 第一 首位 唯一 恐怕 背後 真相 原因 關係 狀況 結果 方式 方向 角色 價值 意義 重點 亮點 焦點".split())
HOT_LAT = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Za-z0-9]{2,}(?:[ -][A-Z][A-Za-z0-9]+)?|[A-Z]{2,}[A-Za-z]*-?\d[\w.]*|GPT-?[\w.]*|iPhone\s?\d+)(?![A-Za-z0-9])")


HOT_EDGE = set("的了在是與和及等將被對為把讓向從以就也都又再才卻更最很太還已沒不無非但而或者之其此該這那些個們者著過來去上下中內外前後間裡時年月日點元億萬千百十人次件家場位名種項條")
HOT_FUNC = set("的了在是與和及等將被對為把讓向從以就也都又再才卻更最很太還已沒不無非但而或者之其此該這那些個們者著過來去")


def _hot_terms_from(items):
    """items: [{title, source, at}] → 依「不同來源數」排序的熱詞。
    中文用 2–4 字 n-gram 跨來源計數（不靠斷詞字典，台積電、賴清德這類實體自然浮出），
    只留「最長」的一段：若某段的來源集合和更長的段一樣就丟掉（避免 台積／台積電 同時出現）。"""
    cut = (NOW - timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    hits: dict = {}

    def add(w, src, it):
        k = w.lower()
        h = hits.setdefault(k, {"term": w, "n": 0, "sources": set(), "titles": set(), "sample": {"title": (it.get("title") or "")[:60], "url": it.get("url")}})
        h["n"] += 1; h["sources"].add(src)
        h["titles"].add(re.sub(r"\W+", "", it.get("title") or "")[:18])  # 同一篇稿被多家轉載只算一次

    for it in items:
        t = it.get("title") or ""
        if not t or (it.get("at") and it["at"] < cut):
            continue
        src = (it.get("source") or "?").strip()
        terms = set()
        for m in HOT_LAT.findall(t):
            w = m.strip()
            for part in {w, re.split(r"[ -]", w)[0]}:  # 「OpenAI Agent」同時算 OpenAI
                if part.lower() not in HOT_STOP_EN and len(part) >= 3:
                    terms.add(part)
        for seg in re.findall(r"[\u4e00-\u9fff]{2,}", t):
            for n in (2, 3, 4):
                for i in range(len(seg) - n + 1):
                    g = seg[i:i + n]
                    if g[0] in HOT_EDGE or g[-1] in HOT_EDGE or any(c in HOT_FUNC for c in g) or g in HOT_STOP_ZH:
                        continue
                    terms.add(g)
        for w in terms:
            add(w, src, it)
    for h in hits.values():
        h["eff"] = min(len(h["sources"]), len(h["titles"]))  # 有效來源數：不同來源且不同標題
    cands = [h for h in hits.values() if h["eff"] >= 2]
    # 同一組標題裡的中文碎片（國軍嚴密／嚴密監控／密監控應）只留最長的一個
    by_titles: dict = {}
    for h in cands:
        if re.search(r"[\u4e00-\u9fff]", h["term"]):
            key = frozenset(h["titles"])
            if key not in by_titles or len(h["term"]) > len(by_titles[key]["term"]):
                by_titles[key] = h
    cjk_keep = {id(h) for h in by_titles.values()}
    cands = [h for h in cands if not re.search(r"[\u4e00-\u9fff]", h["term"]) or id(h) in cjk_keep]
    # 最長匹配：短段若被某個更長的段涵蓋且來源集合相同 → 丟
    keep = []
    for h in cands:
        dominated = any(o is not h and h["term"] in o["term"] and len(o["term"]) > len(h["term"]) and o["sources"] >= h["sources"] for o in cands)
        if not dominated:
            keep.append(h)
    out = [{"term": h["term"], "n": h["n"], "src": h["eff"], "sources": sorted(h["sources"])[:6], "sample": h["sample"], "hot": h["eff"] >= 3} for h in keep]
    out.sort(key=lambda x: (-x["src"], -x["n"], -len(x["term"])))
    return out[:10]


def _hot_terms(news):
    pool = list(news.get("tw") or []) + list(news.get("intl") or []) + list(HOT_POOL)
    for pid in ("aiwire", "design"):
        pool += (load_prev(pid) or {}).get("items") or []
    for r in ((load_prev("ptt") or {}).get("items") or [])[:40]:
        pool.append({"title": r.get("title"), "source": "PTT", "url": r.get("url"), "at": NOW_ISO})
    rd = load_prev("radar") or {}
    for f in (rd.get("funding") or []):
        pool.append({"title": f.get("title"), "source": f.get("source") or "funding", "url": f.get("url"), "at": f.get("at") or NOW_ISO})
    dp = load_prev("devpulse") or {}
    for f in (dp.get("forums") or []) + (dp.get("changelogs") or []):
        pool.append({"title": f.get("title"), "source": f.get("source"), "url": f.get("url"), "at": f.get("at") or NOW_ISO})
    for h in (load_prev("tech") or {}).get("hn") or []:
        pool.append({"title": h.get("title"), "source": "HN", "url": h.get("url"), "at": NOW_ISO})
    for w in ((news.get("signals") or {}).get("wiki") or {}).get("zh") or []:
        pool.append({"title": w.get("title"), "source": "Wiki", "url": w.get("url"), "at": NOW_ISO})
    return _hot_terms_from(pool)




# ---------- 社群脈搏：Dcard ＋ Bluesky（Threads 搜尋需登入／App Review，改用這兩個補「台灣人正在怎麼講」） ----------
# 固定詞：看「大眾情緒」而不是事件。台灣三個看生活壓力與對政府的怨氣，國外三個看經濟焦慮（跟總經面板對照）。
# 刻意不放政治人物：Bluesky 上那是同溫層表態，不是情緒。
SOCIAL_FIXED = [("tariffs", "外"), ("inflation", "外"), ("layoffs", "外")]  # 台灣情緒 Bluesky 撐不起，台灣端另找來源


def _social_seeds():
    hot = ((load_prev("news") or {}).get("signals") or {}).get("hot") or []
    seeds = []
    for h in sorted(hot, key=lambda x: (-x.get("src", 0), -x.get("n", 0))):
        t = h.get("term") or ""
        if t in [k for k, _ in SOCIAL_FIXED] or len(t) < 2 or t.lower() in HOT_STOP_EN or t in HOT_STOP_ZH:
            continue
        if re.search(r"[\u4e00-\u9fff]", t):  # 中文熱詞在 Bluesky 沒量，只帶英文熱詞
            continue
        seeds.append({"kw": t, "kind": "hot", "src": h.get("src"), "region": "外"})
        if len(seeds) >= 4:
            break
    return [{"kw": k, "kind": "fixed", "region": r} for k, r in SOCIAL_FIXED] + seeds


def _dcard_get(path, **params):
    url = "https://www.dcard.tw/service/api/v2/" + path
    hdr = {"Accept": "application/json", "Referer": "https://www.dcard.tw/"}
    try:
        r = S.get(url, params=params, headers=hdr, timeout=TIMEOUT)
        if r.status_code in (403, 429):
            raise requests.HTTPError(response=r)
        r.raise_for_status()
        return r.json()
    except requests.HTTPError:
        from curl_cffi import requests as cffi
        r = cffi.get(url, params=params, headers=hdr, impersonate="chrome", timeout=25)
        if r.status_code >= 400:
            raise RuntimeError(f"dcard {r.status_code} {r.text[:80]!r}")
        return r.json()


def _dcard_posts(rows):
    out = []
    for d in rows or []:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        out.append({"src": "Dcard", "text": re.sub(r"\s+", " ", (d.get("title") or "") + (("：" + d["excerpt"]) if d.get("excerpt") else ""))[:140],
                    "user": d.get("forumName") or d.get("forumAlias") or "", "url": f"https://www.dcard.tw/f/{d.get('forumAlias')}/p/{d['id']}",
                    "at": (d.get("createdAt") or "")[:19] + ("Z" if d.get("createdAt") else ""), "likes": d.get("likeCount"), "replies": d.get("commentCount")})
    return out


def _is_traditional(t):
    """粗判繁體：轉成簡體後改變的字數比例；簡體或日文假名多的就不是台灣語境。"""
    zh = re.findall(r"[\u4e00-\u9fff]", t)
    if not zh:
        return True
    if re.search(r"[\u3040-\u30ff]", t):  # 平假名／片假名
        return False
    try:
        from opencc import OpenCC
        conv = OpenCC("t2s").convert(t)
        changed = sum(1 for a, b in zip(t, conv) if a != b)
        return changed / max(len(zh), 1) >= 0.05 or len(zh) < 6  # 繁→簡會變很多字；完全不變的多半是簡體原文
    except Exception:  # noqa: BLE001
        return True


def _bsky_search(q, limit=25):
    j, last = None, None
    is_zh = bool(re.search(r"[\u4e00-\u9fff]", q))
    for host in ("https://public.api.bsky.app", "https://api.bsky.app"):
        try:
            r = requests.get(f"{host}/xrpc/app.bsky.feed.searchPosts", params={"q": q, "sort": "latest", "limit": limit, "lang": "zh" if is_zh else "en"},
                             headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0 Safari/537.36"}, timeout=TIMEOUT)
            if r.status_code >= 400:
                last = RuntimeError(f"bsky {r.status_code} {r.text[:100]!r}")
                continue
            j = r.json(); break
        except Exception as e:  # noqa: BLE001
            last = e
    if j is None:
        raise last or RuntimeError("bsky: no response")
    out = []
    for p_ in j.get("posts") or []:
        rec = p_.get("record") or {}
        handle = (p_.get("author") or {}).get("handle") or ""
        rkey = (p_.get("uri") or "").rsplit("/", 1)[-1]
        text = re.sub(r"\s+", " ", rec.get("text") or "")
        if is_zh and not _is_traditional(text):
            continue
        out.append({"src": "Bluesky", "text": text[:140], "user": handle,
                    "url": f"https://bsky.app/profile/{handle}/post/{rkey}", "at": (rec.get("createdAt") or "")[:19] + ("Z" if rec.get("createdAt") else ""),
                    "likes": p_.get("likeCount"), "replies": p_.get("replyCount"), "reposts": p_.get("repostCount")})
    return out


def p_social():
    errs, out = [], {"keywords": [], "dcard_popular": [], "sources": {"dcard": False, "bsky": False}}
    cut24 = (NOW - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    dcard_ok = False  # Dcard 走 Cloudflare 驗證，GitHub IP 被擋（403 challenge），先不抓
    for sd in _social_seeds():
        posts = []
        if dcard_ok:
            try:
                posts += _dcard_posts(_dcard_get("posts/search", query=sd["kw"], limit=20))
            except Exception as e:  # noqa: BLE001
                errs.append(f"dcard {sd['kw']}: {safe_err(e)[:60]}")
            time.sleep(0.8)
        try:
            b = _bsky_search(sd["kw"])
            posts += b
            if b:
                out["sources"]["bsky"] = True
        except Exception as e:  # noqa: BLE001
            errs.append(f"bsky {sd['kw']}: {safe_err(e)[:60]}")
        posts.sort(key=lambda x: x.get("at") or "", reverse=True)
        rec = {**sd, "n_24h": sum(1 for x in posts if x["at"] and x["at"] >= cut24),
               "n_dcard": sum(1 for x in posts if x["src"] == "Dcard"), "n_bsky": sum(1 for x in posts if x["src"] == "Bluesky"),
               "top": sorted(posts, key=lambda x: -(x.get("likes") or 0))[:3], "recent": posts[:3]}
        out["keywords"].append(rec)
    if not out["dcard_popular"] and not any(k["top"] for k in out["keywords"]):
        raise RuntimeError(f"social: nothing {errs[:3]}")
    return {**out, "errs": errs[:8]}



# ---------- Cofacts 真的假的：LINE 群組正在轉傳、被拿去查證的訊息（開放資料，免金鑰） ----------
COFACTS_TYPE = {"RUMOR": "含錯誤訊息", "NOT_RUMOR": "含正確訊息", "OPINIONATED": "個人意見", "NOT_ARTICLE": "不在查證範圍"}


def p_cofacts():
    since = (NOW - timedelta(days=7)).isoformat()
    q = """query($since: String!) {
      hot: ListArticles(filter: {createdAt: {GTE: $since}}, orderBy: [{replyRequestCount: DESC}], first: 25) {
        edges { node { id text replyRequestCount createdAt lastRequestedAt
          articleReplies(statuses: [NORMAL]) { reply { type } } } } }
      fresh: ListArticles(orderBy: [{lastRequestedAt: DESC}], first: 15) {
        edges { node { id text replyRequestCount createdAt lastRequestedAt
          articleReplies(statuses: [NORMAL]) { reply { type } } } } }
    }"""
    r = S.post("https://api.cofacts.tw/graphql", json={"query": q, "variables": {"since": since}}, headers={"Accept": "application/json"}, timeout=TIMEOUT)
    r.raise_for_status()
    js = r.json()
    if js.get("errors"):
        raise RuntimeError("cofacts: " + str(js["errors"][0].get("message"))[:120])

    def rows(key):
        out = []
        for e in ((js.get("data") or {}).get(key) or {}).get("edges") or []:
            n = e.get("node") or {}
            types = [ (ar.get("reply") or {}).get("type") for ar in n.get("articleReplies") or [] ]
            verdict = next((COFACTS_TYPE[t] for t in ("RUMOR", "NOT_RUMOR", "OPINIONATED", "NOT_ARTICLE") if t in types), "尚未查核")
            out.append({"id": n["id"], "text": re.sub(r"\s+", " ", n.get("text") or "")[:120], "requests": n.get("replyRequestCount") or 0,
                        "verdict": verdict, "checked": bool(types), "at": (n.get("lastRequestedAt") or n.get("createdAt") or "")[:19] + "Z",
                        "created": (n.get("createdAt") or "")[:10], "url": f"https://cofacts.tw/article/{n['id']}"})
        return out
    hot, fresh = rows("hot"), rows("fresh")
    if not hot and not fresh:
        raise RuntimeError("cofacts: empty")
    unchecked = sum(1 for h in hot if not h["checked"])
    rumor = sum(1 for h in hot if h["verdict"] == "含錯誤訊息")
    hist_put("cofacts", "requests", NOW_ISO[:13], sum(h["requests"] for h in hot))
    return {"hot": hot, "fresh": fresh[:8], "stats": {"hot_n": len(hot), "unchecked": unchecked, "rumor": rumor,
            "requests_total": sum(h["requests"] for h in hot), "spark": hist_get("cofacts", "requests", 48)}}


# ---------- Threads（走 Google Programmable Search 索引）：每天 100 次免費，程式端鎖 90 次 ----------
THREADS_G_FIXED = ["物價", "房價", "政府"]
CSE_QUOTA_PATH = DATA / "cse_quota.json"
CSE_DAILY_CAP = 90


def _cse_quota():
    q = {}
    if CSE_QUOTA_PATH.exists():
        try:
            q = json.loads(CSE_QUOTA_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            q = {}
    today = NOW.astimezone(TPE).strftime("%Y-%m-%d")  # Google 配額以太平洋時間重置，這裡用台北日期偏保守
    if q.get("date") != today:
        q = {"date": today, "used": 0}
    return q


def _cse(q, num=10, date_restrict="d1"):
    r = S.get("https://www.googleapis.com/customsearch/v1", params={"key": CSE_KEY, "cx": CSE_CX, "q": q, "num": num, "dateRestrict": date_restrict, "sort": "date"}, timeout=TIMEOUT)
    if r.status_code >= 400:
        try:
            msg = (r.json().get("error") or {}).get("message", "")
        except ValueError:
            msg = r.text[:100]
        raise RuntimeError(f"cse {r.status_code}: {msg[:140]}")
    js = r.json()
    out = []
    for it in js.get("items") or []:
        link = it.get("link") or ""
        m = re.search(r"threads\.(?:com|net)/@([^/]+)/post/", link)
        user = m.group(1) if m else ""
        snippet = re.sub(r"\s+", " ", it.get("snippet") or "")
        title = re.sub(r"\s+", " ", it.get("title") or "")
        text = snippet if len(snippet) > 20 else title
        text = re.sub(r"^\d+\s*(?:天|小時|分鐘|days?|hours?|minutes?)\s*(?:前|ago)\s*[·—-]*\s*", "", text)
        out.append({"src": "Threads", "user": user, "text": text[:140], "url": link, "title": title[:80]})
    return out, int((js.get("searchInformation") or {}).get("totalResults") or 0)


def _threads_grounded(kw):
    """Custom Search JSON API 已不收新客戶（403）；改用 Gemini 的 Google 搜尋 grounding 找 threads.com 貼文。"""
    prompt = f"""用 Google 搜尋找出 threads.com 上「最近一天」提到「{kw}」的公開貼文（搜尋時加上 site:threads.com）。
只回傳 JSON 物件，格式 {{"posts":[{{"user":"帳號","text":"貼文原文摘錄 60 字內（保留原本語氣，不要改寫成新聞腔）","url":"貼文網址"}}], "n_hint": 你判斷有多少則相關貼文的整數估計}}。
最多 6 則，找不到就回 {{"posts":[],"n_hint":0}}。不要加任何 JSON 以外的文字。"""
    data, model = _gemini_json(prompt, tools=[{"google_search": {}}])
    posts = []
    chunks = {(c.get("web") or {}).get("title", ""): (c.get("web") or {}).get("uri", "") for c in data.get("_grounding") or []}
    for p_ in data.get("posts") or []:
        url = p_.get("url") or ""
        if "threads" not in url and chunks:  # 模型給的網址不可靠時改用 grounding 的來源連結
            for t, u in chunks.items():
                if p_.get("user") and p_["user"].lstrip("@") in t:
                    url = u; break
        posts.append({"src": "Threads", "user": (p_.get("user") or "").lstrip("@")[:30], "text": re.sub(r"\s+", " ", p_.get("text") or "")[:140], "url": url, "title": ""})
    return posts, int(data.get("n_hint") or len(posts)), model


def p_threads_g():
    if not (CSE_KEY and CSE_CX) and not GEMINI_KEY:
        raise RuntimeError("未設定 GOOGLE_CSE_KEY／GOOGLE_CSE_CX 或 GEMINI_API_KEY")
    quota = _cse_quota()
    errs, out = [], {"keywords": [], "quota": None}
    hot = ((load_prev("news") or {}).get("signals") or {}).get("hot") or []
    seeds = [{"kw": k, "kind": "fixed"} for k in THREADS_G_FIXED]
    for h in sorted(hot, key=lambda x: (-x.get("src", 0), -x.get("n", 0))):
        t = h.get("term") or ""
        if re.search(r"[一-鿿]", t) and t not in THREADS_G_FIXED and t not in HOT_STOP_ZH and len(t) >= 2:
            seeds.append({"kw": t, "kind": "hot", "src": h.get("src")})
        if len(seeds) >= 4:  # grounding 每次要打 Gemini，關鍵字壓到 4 個省額度
            break
    for sd in seeds:
        if quota["used"] >= CSE_DAILY_CAP:
            errs.append(f"今日配額用完（{quota['used']}/{CSE_DAILY_CAP}），其餘關鍵字沿用上一輪")
            prev = {k["kw"]: k for k in (load_prev("threads_g") or {}).get("keywords") or []}
            if sd["kw"] in prev:
                out["keywords"].append(prev[sd["kw"]])
            continue
        try:
            if quota.get("cse_dead"):
                raise RuntimeError("cse closed")
            posts, total = _cse(sd["kw"])
            quota["used"] += 1
            out["keywords"].append({**sd, "n_24h": total, "posts": posts[:4], "via": "cse"})
        except Exception as e:  # noqa: BLE001
            if "cse 403" in str(e) or "cse closed" in str(e):
                quota["cse_dead"] = True  # 這個專案沒有 Custom Search 權限（新客戶已關閉），這天別再打
            else:
                errs.append(f"{sd['kw']}: {safe_err(e)[:80]}")
            if GEMINI_KEY:
                try:
                    posts, total, model = _threads_grounded(sd["kw"])
                    quota["used"] += 1  # grounding 也算一次，同樣鎖 90 次／天
                    out["keywords"].append({**sd, "n_24h": total, "posts": posts[:4], "via": "gemini:" + model})
                except Exception as e2:  # noqa: BLE001
                    errs.append(f"{sd['kw']} grounding: {safe_err(e2)[:80]}")
        time.sleep(8)  # 免費層每分鐘請求數很低，慢慢打
    write_json(CSE_QUOTA_PATH, quota)
    out["quota"] = {"used": quota["used"], "cap": CSE_DAILY_CAP, "date": quota["date"]}
    if not any(k.get("posts") for k in out["keywords"]):
        raise RuntimeError(f"threads_g: nothing {errs[:3]}")
    return {**out, "errs": errs[:6]}


# ---------- 台灣情緒（Gemini）：把 PTT／Cofacts／Threads／Bluesky 的文字丟給模型，出情緒分數與一句判讀 ----------
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]


def _gemini_models():
    """列出帳號可用的模型，挑 flash 系列最新版（模型名稱會隨時間退役，不寫死）。"""
    try:
        js = gjson("https://generativelanguage.googleapis.com/v1beta/models", params={"key": GEMINI_KEY, "pageSize": 100})
        names = [m["name"].split("/", 1)[1] for m in js.get("models") or [] if "generateContent" in (m.get("supportedGenerationMethods") or [])]
        flash = [n for n in names if "flash" in n and "image" not in n and "tts" not in n and "live" not in n and "audio" not in n and "exp" not in n]
        # 版本號大的優先；lite 放後面
        flash.sort(key=lambda n: (("lite" in n), -float(re.search(r"(\d+(?:\.\d+)?)", n).group(1)) if re.search(r"\d", n) else 0, n))
        full, lite = [n for n in flash if "lite" not in n], [n for n in flash if "lite" in n]
        return (full[:3] + lite[:2]) or names[:3]  # 確保清單裡一定有 Lite（簡單任務先用它）
    except Exception as e:  # noqa: BLE001
        log("gemini models", e); return []


def _gemini_call(prompt, model, json_mode=True, tools=None, max_tokens=6000, timeout=90):
    # maxOutputTokens 含「思考」token：預設思考會把輸出吃光而截斷 JSON，所以關掉思考、放大上限
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingBudget": 0}}}
    if json_mode and not tools:  # 開了搜尋工具就不能強制 JSON，改由 prompt 要求
        body["generationConfig"]["responseMimeType"] = "application/json"
    if tools:
        body["tools"] = tools
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = S.post(url, params={"key": GEMINI_KEY}, json=body, timeout=timeout)
    if r.status_code == 400:  # 這個模型不接受 thinkingBudget（例如只支援 thinkingLevel，或 Lite 不收思考設定；錯誤訊息不一定寫 thinking）
        body["generationConfig"].pop("thinkingConfig", None)
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
        r = S.post(url, params={"key": GEMINI_KEY}, json=body, timeout=timeout)
        if r.status_code == 400:
            body["generationConfig"].pop("thinkingConfig", None)
            r = S.post(url, params={"key": GEMINI_KEY}, json=body, timeout=timeout)
    return r


def _gemini_json(prompt, schema_hint=None, tools=None, max_tokens=6000, timeout=90, lite_first=False, max_models=None):
    last = None
    models = _gemini_models() or GEMINI_MODELS
    if lite_first:  # 簡單任務先用 Flash-Lite（免費額度一天約 500 次），把 Flash（約 20 次）留給每週摘要
        models = sorted(models, key=lambda m: "lite" not in m)
    if max_models:  # 主迴圈裡的小任務：最多試幾個模型，免得一個面板卡太久
        models = models[:max_models]
    for model in models:
        try:
            try:
                r = _gemini_call(prompt, model, tools=tools, max_tokens=max_tokens, timeout=timeout)
                if r.status_code in (429, 503):  # 每分鐘額度或過載：等 20 秒再試同一個模型一次
                    time.sleep(20)
                    r = _gemini_call(prompt, model, tools=tools, max_tokens=max_tokens, timeout=timeout)
            except requests.exceptions.Timeout:  # 這個模型太慢：換下一個
                last = RuntimeError(f"{model} timeout {timeout}s"); continue
            if r.status_code in (400, 404, 429, 503):  # 還是不行 → 換下一個模型
                try:
                    msg = (r.json().get("error") or {}).get("message", "")[:90]
                except ValueError:
                    msg = ""
                last = RuntimeError(f"{model} {r.status_code} {msg}"); continue
            if r.status_code >= 400:
                raise RuntimeError(f"gemini {r.status_code} {r.text[:120]}")
            js = r.json()
            cand = js["candidates"][0]
            txt = "".join(p_.get("text", "") for p_ in cand["content"]["parts"] if not p_.get("thought"))  # 略過思考段
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt.strip())
            try:
                data = json.loads(txt)
            except json.JSONDecodeError:
                m = re.search(r"\{.*\}", txt, re.S)
                if not m:
                    raise
                data = json.loads(m.group(0))
            if isinstance(data, dict):
                data["_grounding"] = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
            return data, model
        except (KeyError, IndexError, json.JSONDecodeError, ValueError) as e:
            raw = ""
            try:
                raw = json.dumps(r.json(), ensure_ascii=False)[:260]
            except Exception:  # noqa: BLE001
                raw = r.text[:260]
            last = RuntimeError(f"{model} parse: {str(e)[:60]} raw={raw!r}")
    raise last or RuntimeError("gemini: no model")


def p_mood():
    if not GEMINI_KEY:
        raise RuntimeError("未設定 GEMINI_API_KEY")
    ptt = load_prev("ptt") or {}
    cof = load_prev("cofacts") or {}
    thg = load_prev("threads_g") or {}
    soc = load_prev("social") or {}
    blocks = {}
    blocks["PTT"] = [f"[{r['board']}] {r['title']}" for r in (ptt.get("items") or [])[:40]]
    blocks["LINE（Cofacts）"] = [f"（被查 {h['requests']} 次）{h['text'][:80]}" for h in (cof.get("hot") or [])[:15]]
    blocks["Threads"] = [f"[{k['kw']}] {p_['text'][:90]}" for k in (thg.get("keywords") or []) for p_ in (k.get("posts") or [])[:3]]
    blocks["Mobile01"] = [x["title"] for x in ((load_prev("forums") or {}).get("m01") or [])[:25]]
    blocks["Bluesky（國外）"] = [f"[{k['kw']}] {p_['text'][:90]}" for k in (soc.get("keywords") or []) for p_ in (k.get("top") or [])[:2]]
    if sum(len(v) for v in blocks.values()) < 10:
        raise RuntimeError("mood: 素材不足")
    material = "\n\n".join(f"## {k}\n" + "\n".join(f"- {x}" for x in v) for k, v in blocks.items() if v)
    prompt = f"""你是台灣的輿情分析師。下面是今天從幾個來源抓到的原文（PTT 熱文標題、Mobile01 熱門討論、LINE 群組正在轉傳並被拿去查證的訊息、Bluesky 英文貼文）。各平台的族群不同：PTT 偏中壯年男性與政治股市、Mobile01 偏中年男性（車房 3C）、LINE 謠言偏中高齡；Dcard、Threads、IG 的年輕族群與女性目前沒有涵蓋，判斷時不要假裝代表全台灣。
請只根據這些文字判斷「大眾情緒」，不要加入你自己的時事知識。用繁體中文、台灣用語，不要用「不是…而是…」句型，不要空泛。

輸出 JSON，格式：
{{
  "taiwan": {{"score": -1到1的小數（-1 極負面、0 中性、1 極正面）, "label": "兩到四個字的情緒標籤，例如 焦慮、亢奮、無感、憤怒", "themes": ["最多三個正在燒的主題，各 2-6 字"], "line": "一句 40 字內的判讀：台灣人今天在意什麼、語氣如何"}},
  "overseas": {{"score": 同上, "label": 同上, "themes": [...], "line": "一句 40 字內的判讀（英文貼文的情緒）"}},
  "sources": {{"PTT": {{"score": 小數, "note": "15 字內"}}, "Mobile01": {{"score": 小數, "note": "15 字內"}}, "LINE": {{"score": 小數, "note": "15 字內"}}}},
  "watch": "一句 30 字內：如果只能盯一件事，盯什麼"
}}
來源沒有資料就把該來源 score 設為 null。

{material}"""
    js, model = _gemini_json(prompt, None, lite_first=True)
    tw = js.get("taiwan") or {}
    hist_put("mood", "taiwan", NOW_ISO[:13], tw.get("score"))
    hist_put("mood", "overseas", NOW_ISO[:13], (js.get("overseas") or {}).get("score"))
    return {**js, "model": model, "spark_tw": hist_get("mood", "taiwan", 72), "spark_os": hist_get("mood", "overseas", 72),
            "n_inputs": {k: len(v) for k, v in blocks.items()}, "missing": "Dcard、Threads、IG（年輕族群、女性）還沒涵蓋"}



# ---------- 每週走向摘要（Gemini）：每週一次，讀主題鏈、預測帳本、景氣、消費、國外訊號，寫「本週市場往哪走」 ----------
WEEKLY_ARCH = DATA / "weekly_archive.json"


def _wk_material():
    R = lambda k: RESULTS.get(k) or {}  # noqa: E731
    f = lambda v, d=1: "—" if v is None else f"{v:+.{d}f}" if isinstance(v, (int, float)) else str(v)  # noqa: E731
    B = {}
    L = R("lead"); ld = L.get("lead") or {}; od = L.get("orders") or {}
    mac = [f"{i['label']} {i['value']}（{i.get('period','')}，前期 {i.get('prev','—')}）" for i in (R("macro").get("items") or [])[:8]]
    B["景氣"] = [f"領先指標 {ld.get('month')} = {ld.get('value')}，月變 {f(ld.get('chg'),2)}%，連續 {ld.get('streak')} 個月同方向；景氣燈號 {ld.get('signal')} {ld.get('score')} 分",
                f"外銷訂單 {od.get('month')} 年增 {f(od.get('yoy'))}%"] + mac
    pmi = (R("supply").get("pmi") or {})
    if pmi:
        B["景氣"].append(f"製造業 PMI {pmi.get('period')} = {pmi.get('value')}（月變 {f(pmi.get('chg'))}），新訂單 {pmi.get('orders')}")
    fao = (L.get("fao") or {})
    B["糧價與菜價"] = [f"FAO 全球糧價 {fao.get('month')}：" + "、".join(f"{i['name']} {i['value']}（年增 {f(i.get('yoy'))}%）" for i in (fao.get("items") or [])[:6])]
    for k, nm in (("veg", "蔬菜"), ("fruit", "水果"), ("fish", "漁產")):
        x = R(k)
        if x.get("index") is not None:
            B["糧價與菜價"].append(f"台北{nm}批發 {x.get('date')} 籃子比近兩週均價 {f(x.get('index'))}%")
    cd = R("cards"); rows = [r for r in (cd.get("rows") or []) if r.get("rel") is not None]
    tot = next((r for r in (cd.get("rows") or []) if r["cat"] == "總計"), {})
    B["消費"] = [f"信用卡 {cd.get('month')} 總刷卡年增 {f(tot.get('yoy3'))}%（近 3 月中位數）。以下是各類年增「減掉整體年增」的差距（單位：百分點，負的代表成長比整體慢，不代表衰退）："
                 + "比整體快：" + "、".join(f"{r['cat']} {f(r['rel'])}" for r in sorted(rows, key=lambda r: -r["rel"])[:3])
                 + "；比整體慢：" + "、".join(f"{r['cat']} {f(r['rel'])}" for r in sorted(rows, key=lambda r: r["rel"])[:3])]
    cs = R("consume")
    if cs.get("up"):
        B["消費"].append(f"發票營業額 {cs.get('month')} 年增最多：" + "、".join(f"{r['name']} {f(r.get('yoy'))}%" for r in cs["up"][:5]))
    if cs.get("down"):
        B["消費"].append("年增最少：" + "、".join(f"{r['name']} {f(r.get('yoy'))}%" for r in cs["down"][:5]))
    tx = R("taxreg")
    if tx:
        B["消費"].append(f"稅籍新設近 6 個月 {tx.get('n6')} 家（去年同期 {tx.get('ly6')}）；新設增最多：" + "、".join(f"{r['name']} {r.get('yoy')}%" for r in (tx.get("up") or [])[:5])
                         + "；全新冒出的行業：" + "、".join(f"{r['name']}（{r.get('n6')} 家）" for r in (tx.get("new") or [])[:3]))
    dm = R("demo")
    if dm.get("births"):
        B["消費"].append(f"人口 {dm.get('month')}：出生近 3 月年增 {f(dm.get('births_y3'))}%、死亡 {f(dm.get('deaths_y3'))}%，近 12 個月自然減少 {abs(dm.get('natural_12') or 0):,} 人；65 歲以上占 {dm.get('old_share')}%（去年 {dm.get('old_share_12')}%）；戶數年增 {f(dm.get('hh_y'),2)}%、平均每戶 {dm.get('hsz')} 人")
    bz = R("bizlife")
    if bz.get("new"):
        B["消費"].append(f"公司新設與解散 {bz.get('month')}：新設近 3 月年增 {f(bz.get('new_y3'))}%、解散撤銷近 3 月年增 {f(bz.get('close_y3'))}%，淨新設 {bz.get('net3')} 家（去年同期 {bz.get('net3_ly')}）；{bz.get('ind_month')} 淨增最多：" + "、".join(f"{x['name']} {x['net']:+d}" for x in (bz.get('ind_major') or [])[:3]) + "；淨減最多：" + "、".join(f"{x['name']} {x['net']:+d}" for x in (bz.get('ind_major') or [])[-3:]))
    hf = R("housefc")
    if hf.get("mort_month"):
        B["消費"].append(f"房市 {hf.get('vol_month')}：全台買賣棟數近 3 月年增 {f(hf.get('vol_yoy3'))}%；台北房價半年 {f(hf.get('tpe_6m'))}%；新承做購屋貸款近 3 月年增 {f(hf.get('mort_amt_y3'))}%、利率 {hf.get('mort_rate')}%（3 個月變化 {f(hf.get('mort_rate_d3'),3)}）；購屋貸款餘額年增 {f(hf.get('mbal_yoy'),2)}%")
    mt = R("metro")
    if mt:
        B["消費"].append(f"台北捷運 {mt.get('month')} 總運量年增 {f(mt.get('total_chg'))}%；成長最多站：" + "、".join(f"{r['st']} {f(r['chg'])}%" for r in (mt.get("up") or [])[:4]))
    ch = R("chain").get("rows") or []
    B["主題鏈（需求 vs 供給）"] = [f"{r['k']}：{r['verdict']}" + (f"（上週是{r['prev']}）" if r.get("prev") else "") + f"，{r['why']}；" + "、".join(f"{s['k']} {f(s['v'],0)}" for s in r["stages"] if s.get("v") is not None and s["k"] != "政策")
                             for r in ch if r["verdict"] != "觀察中"][:14]
    wk = [r for r in (R("wiki").get("rows") or []) if r.get("kind") != "資料不足" and r.get("rel3") is not None]
    B["維基關注度（比其他主題）"] = ["（數字＝近 3 月年增減掉所有主題中位數，單位百分點）升溫：" + "、".join(f"{r['q']} {f(r['rel3'],0)}" for r in sorted(wk, key=lambda r: -r["rel3"])[:6]),
                            "退燒：" + "、".join(f"{r['q']} {f(r['rel3'],0)}" for r in sorted(wk, key=lambda r: r["rel3"])[:5]),
                            "國外在漲台灣還沒：" + ("、".join(r["q"] for r in wk if r.get("abroad")) or "無")]
    sw = [r for r in (R("secwords").get("rows") or []) if r.get("chg") is not None]
    B["美國企業財報用語（90 天比去年）"] = ["、".join(f"{r['label']} {f(r['chg'],0)}%" for r in sw[:6]) + "；減少：" + "、".join(f"{r['label']} {f(r['chg'],0)}%" for r in sw[-3:])]
    t2 = R("tech2")
    B["科技前沿"] = ["開發者套件比同組（90 天）：" + "、".join(f"{r['name']} {f(r.get('rel90'),0)}" for r in sorted([r for r in (t2.get('pypi') or []) + (t2.get('npm') or []) if r.get('rel90') is not None], key=lambda r: -r["rel90"])[:6]),
                 "論文量 12 個月比前 12 個月：" + "、".join(f"{r['name']} {f(r.get('chg'),0)}%" for r in (t2.get("papers") or [])[:6])]
    im = [r for r in (R("imports").get("rows") or []) if r.get("chg") is not None]
    B["農產品進口（近 3 月比去年）"] = ["增：" + "、".join(f"{r['name']} {f(r['chg'],0)}%" for r in sorted(im, key=lambda r: -r["chg"])[:5]) + "；減：" + "、".join(f"{r['name']} {f(r['chg'],0)}%" for r in sorted(im, key=lambda r: r["chg"])[:4])]
    rv = R("revenue")
    if rv.get("inds"):
        B["上市櫃營收"] = [f"{rv.get('ind_period')} 產業營收年增：" + "、".join(f"{r['name']} {f(r.get('yoy'))}%" for r in rv["inds"][:6])]
    po = R("policy")
    B["政策"] = [f"立法院近 60 天法案主題：" + "、".join(f"{k} {n}" for k, n in (po.get("b_topics") or [])[:6]),
               "新法草案：" + "、".join(b["title"] for b in (po.get("b_new") or [])[:6]),
               "近期三讀：" + "、".join(b["title"] for b in (po.get("b_third") or [])[:5])]
    el = R("elect")
    if el.get("cities"):
        B["選舉（11/28，Polymarket）"] = [f"{c['city']}：" + "、".join(f"{x['name']}（{x['party']}）{x.get('p')}%，7 天 {f(x.get('d7'))}" for x in c["cands"][:2]) for c in el["cities"]] + \
            ["各市議題熱度：" + "、".join(f"{w['topic']} {w['score']}" for w in (el.get("wind") or [])[:5])]
    fr, mo = R("fear"), R("mood")
    B["市場與情緒"] = [f"美股風險：{fr.get('regime')}，{fr.get('why')}",
                   f"台灣網路情緒：{(mo.get('taiwan') or {}).get('label')}，{(mo.get('taiwan') or {}).get('line')}"]
    lg = R("ledger")
    B["預測帳本"] = [f"{v['desc']}：回測命中 {round(100*v['bt_rate'])}%（{v['bt_n']} 次）" for v in (lg.get("stats") or {}).values() if v.get("bt_rate") is not None] + \
        ["目前開著的預測：" + "；".join(f"{o['text']}（{round(100*o['prob'])}%，到期 {o['due']}）" for o in (lg.get("open") or [])[:12])]
    txt = "\n\n".join(f"## {k}\n" + "\n".join(f"- {x}" for x in v if x) for k, v in B.items() if v)
    return txt, list(B)


def p_weekly(force=False, timeout=240):
    """在獨立的 weekly 工作流程跑（不佔主迴圈時間）；主迴圈只讀它寫好的檔。"""
    if not GEMINI_KEY:
        raise RuntimeError("未設定 GEMINI_API_KEY")
    y, w, _ = TODAY_TPE.isocalendar()
    week = f"{y}-W{w:02d}"
    prev = load_prev("weekly") or {}
    if not force and prev.get("week") == week and prev.get("dirs") and not prev.get("error"):
        return {k: v for k, v in prev.items() if k not in ("updatedAt", "error")}
    arch = []
    if WEEKLY_ARCH.exists():
        try:
            arch = json.loads(WEEKLY_ARCH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            arch = []
    last = next((a for a in reversed(arch) if a.get("week") != week), None)
    material, secs = _wk_material()
    last_txt = ""
    if last:
        last_txt = f"\n\n## 上週（{last['week']}）你的判斷\n標題：{last.get('headline')}\n" + "\n".join(f"- {d.get('t')}：{d.get('why')}" for d in last.get("dirs") or [])
    mon = TODAY_TPE - timedelta(days=TODAY_TPE.weekday())
    prompt = f"""你是台灣一間創意策略公司的市場分析夥伴。下面是個人情報站本週（{mon.isoformat()} 起）各面板的數據摘要，涵蓋景氣、物價、消費、主題熱度、供給（商標、新店）、國外訊號、政策、選舉、預測帳本。
目標：讀完後知道「台灣市場整體往哪走、哪裡有還沒被填的缺口、哪裡要小心」，並且能被下週的資料驗證。

規則：
1. 只根據下面的數據下判斷，不加入你自己的時事知識。每個判斷都要引用至少一個具體數字，並標出來源面板名稱（用下面的段落標題，例如「景氣」「主題鏈（需求 vs 供給）」）。
2. 把不同面板串起來看，例如景氣強但消費冷、國外先熱台灣還沒、需求在長但供給沒跟上。單一面板的單一數字不夠格當「方向」。
3. 數據互相矛盾就直接說矛盾，信心標「低」。資料月份不同時要注意時間差。
4. 繁體中文、台灣用語。句子短。不要用「不是…而是…」「不僅…更…」句型，不要用「賦能、打造、旅程、極致、質感、溫度、療癒、沉浸式」這些詞，不要空泛形容。
5. 「下週盯什麼」要寫成可以檢查的事：哪個數字、多少算對、多少算錯。只挑下週或下個月真的會公布新數字的指標。
6. 有上週判斷時，說清楚這週哪些被數據支持、哪些被推翻。
7. 「比整體」「比其他主題」的數字是相對差距，不是漲跌本身，不要寫成「跌了」「減少」。

輸出 JSON：
{{
  "headline": "一句 40 字內：本週台灣市場往哪走",
  "dirs": [{{"t": "方向，15 字內", "why": "70 字內，帶數字的依據", "src": ["面板名"], "conf": "高｜中｜低", "tone": "up｜down｜mixed"}}],   // 3 到 5 個
  "gaps": [{{"t": "缺口，15 字內", "why": "70 字內：需求證據和供給還沒跟上的證據", "src": ["面板名"]}}],   // 2 到 3 個
  "risks": [{{"t": "風險，15 字內", "why": "60 字內", "src": ["面板名"]}}],   // 1 到 3 個
  "watch": [{{"t": "下週盯什麼，30 字內", "check": "怎樣算對、怎樣算錯，40 字內（欄位名稱一定叫 check）"}}],   // 2 到 4 個
  "vs_last": "40 字內：跟上週比，什麼被證實、什麼被推翻、什麼變了；沒有上週就給空字串"
}}

{material}{last_txt}"""
    js, model = _gemini_json(prompt, None, max_tokens=4000, timeout=timeout)
    js.pop("_grounding", None)
    if not js.get("dirs"):
        raise RuntimeError("weekly: 模型沒給方向")
    out = {"week": week, "from": mon.isoformat(), "made": NOW_ISO, "model": model, "secs": secs,
           **{k: js.get(k) for k in ("headline", "dirs", "gaps", "risks", "watch", "vs_last")}}
    arch = [a for a in arch if a.get("week") != week] + [{k: out[k] for k in ("week", "made", "headline", "dirs", "gaps", "risks", "watch", "vs_last")}]
    WEEKLY_ARCH.write_text(json.dumps(arch[-60:], ensure_ascii=False, indent=0), encoding="utf-8")
    out["past"] = [{"week": a["week"], "headline": a.get("headline")} for a in arch[-9:-1]][::-1]
    return out


# ---------- 公司雷達：盯梢層（固定 5 家）＋ 雷達層（自動發現新募資、Show HN、Product Hunt） ----------
RADAR_WATCH = [  # (名稱, 一句定位, Google News 英文查詢, HN 查詢, Bluesky 查詢)
    ("Instinct", "傳簡訊辦事的 AI 助理", '"Instinct" ("Noah Shinn" OR "AI assistant")', "Instinct Shinn", '"Instinct AI"'),
    ("Moda", "品牌簡報設計代理", '"Moda" AI ("design agent" OR presentations OR "brand")', "Moda design agent", '"Moda" AI design'),
    ("Flora", "節點式創意畫布", '"Flora" AI (canvas OR creative OR Redpoint)', "Flora creative canvas", '"Flora" AI canvas'),
    ("Flick", "AI 拍片工作台", '"Flick" AI (filmmaking OR film OR video)', "Flick AI filmmaking", '"Flick" AI film'),
    ("Fish Audio", "聲音複製與配音", '"Fish Audio"', '"Fish Audio"', '"Fish Audio"'),
]
RADAR_TOPIC = re.compile(r"\b(design|designer|video|film|image|photo|creative|brand|branding|marketing|advert|ads?\b|voice|audio|music|presentation|slides?|deck|content|avatar|animation|3D|motion|font|typograph|assistant|agent|ugc|influencer|commerce|fashion|retail)", re.I)
RADAR_RAISE = re.compile(r"^(?P<co>[A-Z][\w.&'’\- ]{1,40}?)(?:,.{0,60}?,)?\s+(?:raises|lands|secures|closes|nabs|bags|gets|snags|picks up|announces)\s+(?:a\s+)?\$?(?P<amt>[\d.]+)\s*(?P<unit>[MB]|million|billion)", re.I)
RADAR_HIST = "radar"
RADAR_SKIP = re.compile(r"fintech|bank|payment|compliance|legal|insur|crypto|blockchain|logistics|supply chain|devops|database|infra", re.I)
RADAR_CATS = [  # 標籤 → 判斷規則（依序比對，第一個命中的為準）
    ("資安", re.compile(r"secur|cyber|threat|identity|zero.trust|fraud|breach|vulnerab|pentest|soc\b", re.I)),
    ("生技", re.compile(r"biotech|\bbio\b|pharma|\bdrugs?\b|therapeut|\bgenes?\b|genetic|genom|protein|antibod|\bcells?\b|molecul|clinical|diagnos|life science", re.I)),
    ("創意", re.compile(r"design|video|\bfilm|image|photo|creative|\bbrand(?:s|ing|ed)?\b|marketing|advert|voice|audio|music|presentation|slides?|deck|content|avatar|animation|3D|motion|font|ugc|influencer|fashion|retail|commerce", re.I)),
    ("AI 助理", re.compile(r"assistant|agent|copilot", re.I)),
]


def _radar_cat(t):
    return next((c for c, rx in RADAR_CATS if rx.search(t)), None)


def _hn_search(q, days=7, tags="story", min_points=0, by_date=True, hits=20):
    since = int((NOW - timedelta(days=days)).timestamp())
    js = gjson("https://hn.algolia.com/api/v1/" + ("search_by_date" if by_date else "search"),
               params={"query": q, "tags": tags, "numericFilters": f"created_at_i>{since},points>={min_points}", "hitsPerPage": hits})
    out = []
    for h in js.get("hits") or []:
        out.append({"title": h.get("title") or "", "points": h.get("points") or 0, "comments": h.get("num_comments") or 0,
                    "url": h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                    "hn": f"https://news.ycombinator.com/item?id={h.get('objectID')}", "at": (h.get("created_at") or "")[:19] + "Z"})
    return out


def _radar_amount(m):
    v = float(m.group("amt")); u = m.group("unit").lower()
    return v * 1000 if u in ("b", "billion") else v


def p_radar():
    errs, watch, funding, showhn, ph = [], [], [], [], []
    cut7 = (NOW - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    cut1 = (NOW - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    # 盯梢層
    for name, desc, gq, hq, bq in RADAR_WATCH:
        rec = {"name": name, "desc": desc, "news": [], "n_news7": 0, "n_hn7": 0, "n_bsky1": 0, "hn_top": None}
        news = _try("radar news " + name, _gnews, gq, "", 10, "en")
        news = [n_ for n_ in news if (n_.get("at") or "") >= cut7 and name.split()[0].lower() in (n_.get("title") or "").lower()]
        rec["news"] = news[:3]; rec["n_news7"] = len(news)
        try:
            hn = [h for h in _hn_search(hq, 7) if name.split()[0].lower() in h["title"].lower()]
            rec["n_hn7"] = len(hn)
            if hn:
                rec["hn_top"] = max(hn, key=lambda h: h["points"])
        except Exception as e:  # noqa: BLE001
            errs.append(f"hn {name}: {safe_err(e)[:60]}")
        try:
            b = _bsky_search(bq, 25)
            rec["n_bsky1"] = sum(1 for x in b if (x.get("at") or "") >= cut1)
        except Exception as e:  # noqa: BLE001
            errs.append(f"bsky {name}: {safe_err(e)[:60]}")
        score = rec["n_news7"] * 3 + rec["n_hn7"] * 2 + rec["n_bsky1"]
        hist_put(RADAR_HIST, name, TODAY_TPE.isoformat(), score)
        hs = hist_get(RADAR_HIST, name, 30)
        base = sorted(hs[:-1])[len(hs[:-1]) // 2] if len(hs) > 3 else None  # 過去中位數
        rec["score"] = score; rec["spark"] = hs
        rec["spike"] = bool(base is not None and score >= max(6, base * 2))
        watch.append(rec)
        time.sleep(0.6)
    # 雷達層 1：新募資（英文新聞，只留小額、主題相關）
    seen = set()
    for q in ('AI ("raises" OR "lands" OR "secures") ("seed" OR "Series A") (design OR video OR creative OR marketing OR brand)',
              'startup raises seed round AI (video OR image OR voice OR assistant OR agent OR presentations)',
              '("raises" OR "secures") ("seed" OR "Series A") (cybersecurity OR "security startup" OR "AI security")',
              '("raises" OR "secures") ("seed" OR "Series A") (biotech OR "drug discovery" OR "AI biology" OR therapeutics)'):
        for n_ in _try("radar funding", _gnews, q, "", 20, "en"):
            t = n_.get("title") or ""
            m = RADAR_RAISE.search(t)
            cat = _radar_cat(t)
            if not m or (n_.get("at") or "") < cut7 or not cat or RADAR_SKIP.search(t):
                continue
            co = m.group("co").strip(" ,")
            mm = re.search(r"rebrands as ([A-Z][\w.\-]+)", t)
            if mm:
                co = mm.group(1)
            co = re.sub(r"^.*?-based\s+(?:[a-z][\w\-]*\s+)*", "", co)  # Milan-based biotech Aptadir → Aptadir
            co = re.sub(r"^(?:AI|startup|biotech|cybersecurity|security)\s+(?:startup\s+)?", "", co, flags=re.I).strip()
            amt = _radar_amount(m)
            if amt > 150 or co.lower() in seen:  # 1.5 億美元以上就不是「小」了
                continue
            seen.add(co.lower())
            stage = "種子" if re.search(r"seed|pre-seed", t, re.I) else "A 輪" if re.search(r"series a\b", t, re.I) else "B 輪" if re.search(r"series b\b", t, re.I) else ""
            funding.append({"company": co, "amount": amt, "stage": stage, "cat": cat, "title": t[:110], "url": n_.get("url"), "at": n_.get("at"), "source": n_.get("source")})
        time.sleep(0.8)
    funding.sort(key=lambda x: x.get("at") or "", reverse=True)
    # 雷達層 2：Show HN（兩天內、≥20 分、主題相關）
    try:
        for h in _hn_search("", 2, tags="show_hn", min_points=20, hits=60):
            cat = _radar_cat(h["title"])
            if cat and not RADAR_SKIP.search(h["title"]):
                showhn.append({**h, "cat": cat})
        showhn.sort(key=lambda h: -h["points"])
    except Exception as e:  # noqa: BLE001
        errs.append("show hn: " + safe_err(e)[:80])
    # 雷達層 3：Product Hunt 精選（RSS，抓不到就略過）
    try:
        for it in _rss("https://www.producthunt.com/feed", "Product Hunt", 40):
            cat = _radar_cat(it["title"])
            if cat:
                ph.append({**it, "cat": cat})
    except Exception as e:  # noqa: BLE001
        errs.append("product hunt: " + safe_err(e)[:60])
    if not watch and not funding and not showhn:
        raise RuntimeError(f"radar: nothing {errs[:3]}")
    # 每類最多 4 筆，避免單一類洗版
    per, fsel = {}, []
    for f in funding:
        if per.get(f["cat"], 0) < 4:
            per[f["cat"]] = per.get(f["cat"], 0) + 1; fsel.append(f)
    return {"watch": watch, "funding": fsel[:14], "showhn": showhn[:8], "ph": ph[:8], "errs": errs[:6]}


# ---------- 第三批（免新金鑰）：標案 / 設計廣告媒體 / 地震 / 台電 / 桃機 ----------
# 看政府把錢花在哪些產業方向（不是找案子）：關鍵字數量維持 5 個，不增加抓取次數
PCC_KW = ["人工智慧", "長照", "淨零", "觀光", "運動"]
PCC_EXCLUDE = ("拆除", "租賃", "印刷", "清潔", "保全")
PCC_CACHE = DATA / "pcc_cache.json"
_pcc_search_cache: dict = {}


def _pcc_search(kw):
    if kw not in _pcc_search_cache:
        _pcc_search_cache[kw] = _cffi_json("https://pcc-api.openfun.app/api/searchbytitle", query=kw, page=1)
        time.sleep(1)
    return _pcc_search_cache[kw]


def p_tenders():
    """政府採購網（g0v 鏡像）：關鍵字命中的最新招標公告，補預算金額。"""
    cache = {}
    if PCC_CACHE.exists():
        try:
            cache = json.loads(PCC_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    found, errs = {}, []
    for kw in PCC_KW:
        try:
            js = _pcc_search(kw)
            for r in js.get("records", []):
                b = r.get("brief") or {}
                typ = b.get("type") or ""
                if "決標" in typ or not any(k in typ for k in ("招標公告", "公開取得", "限制性招標", "公開評選", "公開徵求")):
                    continue
                if any(x in (b.get("title") or "") for x in PCC_EXCLUDE):
                    continue
                key = f'{r.get("unit_id")}/{r.get("job_number")}'
                if key in found:
                    found[key]["kw"].append(kw); continue
                found[key] = {"key": key, "title": (b.get("title") or "")[:60], "unit": (r.get("unit_name") or "")[:18],
                              "date": str(r.get("date") or ""), "type": typ[:6], "kw": [kw],
                              "url": f'https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={r.get("unit_id")}&job_number={r.get("job_number")}'}
        except Exception as e:  # noqa: BLE001
            log("pcc", kw, e); errs.append(f"{kw}: {safe_err(e)}")
        time.sleep(1)
    items = sorted(found.values(), key=lambda x: x["date"], reverse=True)[:14]
    # 預算：每輪最多補 6 筆新的，其餘用快取
    filled = 0
    for it in items:
        if it["key"] in cache:  # 值可能是 None（抓不到預算），也算查過
            it["budget"] = cache[it["key"]]; continue
        if filled >= 6:
            continue
        try:
            time.sleep(1)
            uid, job = it["key"].split("/", 1)
            d = _cffi_json("https://pcc-api.openfun.app/api/tender", unit_id=uid, job_number=job)
            det = ((d.get("records") or [{}])[0].get("detail") or {})
            raw = det.get("採購資料:預算金額") or det.get("已公開閱覽資料:預算金額") or det.get("招標資料:預算金額") or ""
            m = re.search(r"[\d,]+", str(raw).replace("元", ""))
            it["budget"] = int(m.group(0).replace(",", "")) if m else None
            cache[it["key"]] = it["budget"]; filled += 1
        except Exception as e:  # noqa: BLE001
            log("pcc detail", it["key"], e); it["budget"] = None
    if len(cache) > 600:
        cache = dict(list(cache.items())[-400:])
    write_json(PCC_CACHE, cache)
    if not items:
        raise RuntimeError(f"pcc: nothing errs={errs[:3]}")
    return {"items": items, "keywords": PCC_KW, "errs": errs[:4]}


# ---------- 地圖「標案」視角：每天所有採購公告，依發包機關歸到縣市、鄉鎮 ----------
PCC_DAYS = DATA / "pcc_days.json"
_UNIT_SKIP_KEYS = {"北市", "中市", "南市", "竹市", "嘉市", "桃市", "竹縣", "嘉縣"}


def _unit_place(name: str):
    """機關名稱 → (縣市, 鄉鎮)。縣市政府、區公所、市立學校看得出來；部會、國營事業等中央機關回傳 ("", "")。"""
    n = str(name or "").replace("台", "臺")
    c = next((k for k in TW_COUNTIES if k in n), "")
    if not c:
        for k, (_, _, keys) in TW_COUNTIES.items():
            if any(len(x) >= 2 and x not in _UNIT_SKIP_KEYS and x.replace("台", "臺") in n for x in keys):
                c = k; break
    if not c:
        return "", ""
    if c not in n:          # 只看得出縣市（國立臺東大學這類），不猜鄉鎮
        return c, ""
    rest = n.split(c, 1)[1]
    towns = [t for (lo, la, cc, t) in TOWNS.values() if cc == c]
    t = next((t for t in towns if t in rest), "")
    if not t:
        t = next((t for t in towns if len(t) >= 3 and t[:-1] in rest and len(t[:-1]) >= 2), "")
    return c, t


def _pcc_day(d: str):
    """一天的公告 → 各縣市、各鄉鎮的新招標／決標件數、得標廠商、幾筆最新案名。"""
    from curl_cffi import requests as cffi
    r = cffi.get("https://pcc-api.openfun.app/api/listbydate", params={"date": d}, impersonate="chrome", timeout=120)
    r.raise_for_status()
    try:
        recs = (r.json() or {}).get("records") or []
    except ValueError:      # 假日沒有公告時不是 JSON（連假、週末）
        return {"total": 0, "c": {}, "t": {}, "empty": len(r.content), "v": 2}
    C, T, per_unit = {}, {}, {}
    for x in recs:
        b = x.get("brief") or {}
        typ = b.get("type") or ""
        un0 = x.get("unit_name") or ""
        if "合作社" in un0:            # 員工消費合作社一天上千筆進貨，不是公共工程或採購訊號
            continue
        per_unit[un0] = per_unit.get(un0, 0) + 1
        if per_unit[un0] > 40:          # 單一機關一天最多算 40 件，避免批次上架灌爆
            continue
        if any(k in typ for k in ("更正", "撤銷", "無法決標", "定期彙送", "公開閱覽", "資訊公告")):
            continue
        kind = "a" if "決標" in typ else "n" if any(k in typ for k in ("招標", "公開取得", "公開評選", "公開徵求")) else ""
        if not kind:
            continue
        c, t = _unit_place(x.get("unit_name"))
        k = c or "中央"
        e = C.setdefault(k, {"n": 0, "a": 0, "w": {}, "r": [], "u": {}})
        e[kind] += 1
        un = (x.get("unit_name") or "")[:24]
        e["u"][un] = e["u"].get(un, 0) + 1
        if kind == "a":
            nk = (b.get("companies") or {}).get("name_key") or {}
            for nm, keys in (nk.items() if isinstance(nk, dict) else []):
                if any("得標廠商" in str(z) and "未得標" not in str(z) for z in (keys or [])):
                    e["w"][nm] = e["w"].get(nm, 0) + 1
        elif len(e["r"]) < 6:
            e["r"].append([(b.get("title") or "")[:50], (x.get("unit_name") or "")[:20],
                           f'https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={x.get("unit_id")}&job_number={x.get("job_number")}'])
        if c and t:
            f = T.setdefault(c + t, {"n": 0, "a": 0, "r": []})
            f[kind] += 1
            if kind == "n" and len(f["r"]) < 3:
                f["r"].append([(b.get("title") or "")[:50], (x.get("unit_name") or "")[:20],
                               f'https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={x.get("unit_id")}&job_number={x.get("job_number")}'])
    return {"total": len(recs), "c": C, "t": T, "v": 2}


def p_tendermap():
    """近 7 天 vs 前 7 天。每天的結果快取（已過去的日子不會再變），只重抓最近兩天。"""
    try:
        cache = json.loads(PCC_DAYS.read_text(encoding="utf-8")) if PCC_DAYS.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    cache = {d: v for d, v in cache.items() if v.get("v") == 2}   # 舊格式（沒排除合作社、沒有機關統計）重抓
    today = NOW.astimezone(TPE).date()
    days = [(today - timedelta(days=i)).strftime("%Y%m%d") for i in range(1, 24)]   # 連假多時，前一週也要湊得到 7 個有公告的日子
    errs, fetched = [], 0
    for i, d in enumerate(days):
        if d in cache and i >= 2:
            continue
        if fetched >= 8:      # 第一次跑最多補 8 天，其他的下輪再補
            break
        try:
            cache[d] = _pcc_day(d); fetched += 1
        except Exception as e:  # noqa: BLE001
            errs.append(f"{d}: {safe_err(e)}")
        time.sleep(1.5)
    cache = {d: cache[d] for d in days if d in cache}
    write_json(PCC_DAYS, cache, separators=(",", ":"))
    have = [d for d in days if d in cache and (cache[d].get("total") or 0) > 0]
    if not have:
        raise RuntimeError("tendermap: nothing " + "; ".join(errs)[:160])
    wk, prev = have[:7], have[7:14]      # 7 個有公告的日子（假日沒有）
    if len(prev) < 3:
        prev = []
    def agg(ds, key):
        out = {}
        for d in ds:
            for k, v in (cache[d].get(key) or {}).items():
                o = out.setdefault(k, {"n": 0, "a": 0, "w": {}, "r": [], "u": {}})
                o["n"] += v.get("n", 0); o["a"] += v.get("a", 0)
                for nm, c in (v.get("u") or {}).items():
                    o["u"][nm] = o["u"].get(nm, 0) + c
                for nm, c in (v.get("w") or {}).items():
                    o["w"][nm] = o["w"].get(nm, 0) + c
                if len(o["r"]) < 6:
                    o["r"].extend(v.get("r", [])[:6 - len(o["r"])])
        return out
    cw, cp, tw, tp = agg(wk, "c"), agg(prev, "c"), agg(wk, "t"), agg(prev, "t")
    counties = {k: {"n": v["n"], "a": v["a"], "np": (cp.get(k) or {}).get("n", 0), "ap": (cp.get(k) or {}).get("a", 0),
                    "win": sorted(v["w"].items(), key=lambda kv: -kv[1])[:5], "recent": v["r"][:6],
                    "units": sorted(v["u"].items(), key=lambda kv: -kv[1])[:5]} for k, v in cw.items()}
    towns = []
    for k, v in tw.items():
        if k in TOWNS:
            lo, la, c, t = TOWNS[k]
            towns.append([c, t, v["n"], v["a"], (tp.get(k) or {}).get("n", 0), v["r"][:3]])
    towns.sort(key=lambda r: -(r[2] + r[3]))
    return {"days": [wk[-1], wk[0]], "prev_days": [prev[-1], prev[0]] if prev else [], "counties": counties, "towns": towns,
            "src": "政府電子採購網（g0v pcc-api 鏡像），依發包機關名稱歸到縣市與鄉鎮", "errs": errs[:4]}


DESIGN_FEEDS = [("https://www.dezeen.com/feed/", "Dezeen", "site:dezeen.com"),
                (("https://www.itsnicethat.com/rss", "https://www.itsnicethat.com/feed", "https://www.itsnicethat.com/articles.rss"), "INT", "site:itsnicethat.com"),
                ("https://campaignbriefasia.com/feed/", "CB Asia", "site:campaignbriefasia.com"),
                ("https://www.creativereview.co.uk/feed/", "CR", "site:creativereview.co.uk")]


def p_design():
    items, errs = [], []
    for url, src, q in DESIGN_FEEDS:
        got, last_e = [], None
        for u in (url if isinstance(url, tuple) else (url,)):
            try:
                got = _rss(u, src, 5)
                if got:
                    break
            except Exception as e:  # noqa: BLE001
                last_e = e
        if not got:
            log("design rss", src, last_e); errs.append(f"{src}: 官方 RSS 抓不到，改用 Google News")
            try:
                got = _rss("https://news.google.com/rss/search", src, 4, q=q, hl="en-US", gl="US", ceid="US:en")
            except Exception as e2:  # noqa: BLE001
                log("design gnews", src, e2)
        items += got
    fresh_cut = (NOW - timedelta(days=30)).isoformat()
    items = _dedupe_sort([i for i in items if (i.get("at") or "") >= fresh_cut], 14)
    if not items:
        raise RuntimeError(f"design: nothing errs={errs[:3]}")
    return {"items": items, "errs": errs[:4]}


def p_quake():
    """氣象署顯著有感地震報告（近 5 筆）。"""
    rec = cwa("E-A0015-001", limit=6)
    out = []
    for q in rec.get("Earthquake", []):
        info = q.get("EarthquakeInfo") or {}
        mag = ((info.get("EarthquakeMagnitude") or {}).get("MagnitudeValue"))
        epi = info.get("Epicenter") or {}
        t = (info.get("OriginTime") or "").replace("/", "-")
        at = ""
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(t[:25], fmt)
                dt = dt if dt.tzinfo else dt.replace(tzinfo=TPE)
                at = dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"); break
            except Exception:
                continue
        # 最大震度：Intensity.ShakingArea[].AreaIntensity
        mx = ""
        for a in ((q.get("Intensity") or {}).get("ShakingArea") or []):
            v = a.get("AreaIntensity") or ""
            if v and (not mx or v > mx):
                mx = v
        out.append({"at": at, "mag": num(mag), "loc": (epi.get("Location") or "")[:40], "depth": num(info.get("FocalDepth")),
                    "lat": num(epi.get("EpicenterLatitude")), "lon": num(epi.get("EpicenterLongitude")),
                    "intensity": mx[:4], "url": q.get("Web") or "https://scweb.cwa.gov.tw/", "no": q.get("EarthquakeNo")})
    out.sort(key=lambda x: x["at"], reverse=True)
    if not out:
        raise RuntimeError("no quake records")
    return {"items": out[:5]}


def p_power():
    """台電今日電力資訊（d006020）：目前用電、預估尖峰負載與備轉容量率。單位萬瓩→MW。"""
    js, last = None, None
    prev = load_prev("power") or {}
    slow_at = prev.get("_slow_at")
    if slow_at and NOW - datetime.fromisoformat(slow_at.replace("Z", "+00:00")) < timedelta(minutes=45) and prev.get("reserve_pct") is not None:
        return {k: v for k, v in prev.items() if k not in ("error", "updatedAt")}  # 台電剛剛很慢：45 分鐘內不再等，沿用上一輪
    for attempt in range(2):  # 台電這台主機偶爾很慢：25 秒逾時、重試一次（以前 3×40 秒，一輪最多卡 2 分鐘）
        try:
            from curl_cffi import requests as cffi
            r = cffi.get("https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json", impersonate="chrome", timeout=25)
            r.raise_for_status(); js = r.json(); break
        except Exception as e:  # noqa: BLE001
            last = e; time.sleep(2)
    if js is None:
        if prev.get("reserve_pct") is not None and prev.get("updatedAt"):
            log("taipower carry-over", last)
            return {**{k: v for k, v in prev.items() if k not in ("error", "updatedAt")}, "_slow_at": NOW_ISO}  # 沿用上一輪，不標失敗
        raise last
    rec = {}
    for r in js.get("records") or []:
        rec.update(r)
    mw = lambda k: (num(rec.get(k)) or 0) * 10 or None  # noqa: E731
    reserve = num(rec.get("fore_peak_resv_rate"))
    if reserve is None and rec.get("curr_load") is None:
        raise RuntimeError(f"taipower fields: {list(rec)[:8]}")
    ind = {"G": "綠", "Y": "黃", "O": "橘", "R": "紅"}.get(str(rec.get("fore_peak_resv_indicator") or "").upper(), "")
    level = ind or ("綠" if (reserve or 0) >= 10 else "黃" if (reserve or 0) >= 6 else "橘" if (reserve or 0) >= 3 else "紅")
    hist_put("power", "reserve", TODAY_TPE.isoformat(), reserve)
    return {"curr_mw": mw("curr_load"), "util_pct": num(rec.get("curr_util_rate")), "peak_mw": mw("fore_peak_dema_load"),
            "reserve_pct": reserve, "reserve_mw": mw("fore_peak_resv_capacity"), "level": level, "peak_hours": rec.get("fore_peak_hour_range", ""),
            "yday_reserve_pct": num(rec.get("yday_peak_resv_rate")), "spark": hist_get("power", "reserve", 30), "asof": str(rec.get("publish_time") or "")[:20]}


# ---------- 全球大盤 / 美股板塊輪動 / 恐慌結構 ----------

# Stooq（免金鑰日線 CSV）：Yahoo 掛掉時的備援。鍵＝Yahoo 代碼，值＝Stooq 代碼
STOOQ = {"^GSPC": "^spx", "^IXIC": "^ndq", "^DJI": "^dji", "^N225": "^nkx", "^HSI": "^hsi", "000001.SS": "^shc",
         "^KS11": "^kospi", "^NSEI": "^nifty50", "^GDAXI": "^dax", "^STOXX50E": "^stoxx50e", "^VIX": "^vix",
         "SPY": "spy.us", "XLK": "xlk.us", "XLC": "xlc.us", "XLY": "xly.us", "XLF": "xlf.us", "XLV": "xlv.us", "XLI": "xli.us",
         "XLP": "xlp.us", "XLE": "xle.us", "XLU": "xlu.us", "XLRE": "xlre.us", "XLB": "xlb.us",
         "MC.PA": "mc.fr", "KER.PA": "ker.fr", "RMS.PA": "rms.fr", "ITX.MC": "itx.es", "9983.T": "9983.jp", "NKE": "nke.us",
         "1913.HK": "1913.hk", "BRBY.L": "brby.uk"}
_stooq_cache: dict = {}


def stooq_daily(code: str):
    """回 [(date, close, volume)]，最近 ~70 個交易日。"""
    if code in _stooq_cache:
        return _stooq_cache[code]
    r = get("https://stooq.com/q/d/l/", params={"s": code, "i": "d"}, headers={"Referer": "https://stooq.com/"})
    rows = []
    for line in r.text.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 5 and num(parts[4]) is not None:
            rows.append((parts[0], num(parts[4]), num(parts[5]) if len(parts) > 5 else None))
    rows = rows[-70:]
    _stooq_cache[code] = rows
    time.sleep(0.5)
    return rows


def yahoo_daily(sym: str, rng="3mo"):
    """日線收盤＋成交量＋是否盤中（chart API 一次拿完）。"""
    key = "daily:" + sym
    if key in _yahoo_cache:
        return _yahoo_cache[key]
    source, meta, is_open = "yahoo", {}, False
    try:
        j = _yahoo_get(sym, {"range": rng, "interval": "1d", "includePrePost": "false"})
        res = j["chart"]["result"][0]; meta = res["meta"]
        q = res["indicators"]["quote"][0]
        closes, vols, ts = q.get("close") or [], q.get("volume") or [], res.get("timestamp") or []
        off = meta.get("gmtoffset") or 0
        rows = [(datetime.fromtimestamp(t + off, tz=timezone.utc).date().isoformat(), c, v) for t, c, v in zip(ts, closes, vols) if c is not None]
        reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
        now_ts = int(NOW.timestamp())
        is_open = bool(reg) and reg.get("start", 0) <= now_ts < reg.get("end", 0)
    except Exception as e:  # noqa: BLE001
        if sym not in STOOQ:
            raise
        log("yahoo→stooq", sym, e)
        rows = stooq_daily(STOOQ[sym]); source = "stooq"
        if not rows:
            raise
    price = rows[-1][1] if rows else None
    prev = rows[-2][1] if len(rows) >= 2 else None
    def pct(a, b):
        return (a - b) / b * 100 if a is not None and b else None
    out = {"price": price, "chg_pct": pct(price, prev), "chg5_pct": pct(price, rows[-6][1]) if len(rows) >= 6 else None,
           "asOf": rows[-1][0] if rows else None, "open": is_open, "ccy": meta.get("currency"), "source": source,
           "closes": [c for _, c, _ in rows], "vols": [v for _, _, v in rows], "dates": [d for d, _, _ in rows]}
    _yahoo_cache[key] = out
    return out


WORLD = [("^GSPC", "S&P 500", "美"), ("^IXIC", "Nasdaq", "美"), ("^DJI", "道瓊", "美"), ("^N225", "日經 225", "日"),
         ("^HSI", "恆生", "港"), ("000001.SS", "上證", "中"), ("^KS11", "KOSPI", "韓"), ("^NSEI", "Nifty 50", "印"),
         ("^GDAXI", "DAX", "德"), ("^STOXX50E", "STOXX 50", "歐")]


def p_world():
    items, errs = [], []
    for sym, name, flag in WORLD:
        try:
            q = yahoo_daily(sym, "2mo")
        except Exception as e:  # noqa: BLE001
            log("world", sym, e); errs.append(f"{name}: {safe_err(e)}"); continue
        items.append({"sym": sym, "name": name, "flag": flag, "price": q["price"], "chg_pct": q["chg_pct"], "chg5_pct": q["chg5_pct"],
                      "open": q["open"], "asOf": q["asOf"], "spark": q["closes"][-30:], "src": q["source"]})
    if not items:
        raise RuntimeError(f"world: nothing {errs[:2]}")
    return {"items": items, "errs": errs[:3], "label": "Stooq 備援" if any(i["src"] == "stooq" for i in items) else ""}


US_SECTORS = [("XLK", "科技"), ("XLC", "通訊"), ("XLY", "非必需"), ("XLF", "金融"), ("XLV", "醫療"), ("XLI", "工業"),
           ("XLP", "必需"), ("XLE", "能源"), ("XLU", "公用"), ("XLRE", "地產"), ("XLB", "原物料")]


SECTOR_PE_CACHE = DATA / "sector_pe_cache.json"
_SSGA_PE = re.compile(r"Price/Earnings( Ratio FY1)?\s*</th>\s*<td[^>]*>\s*([\d.,]+)")
FACTSET_PDF = "https://advantage.factset.com/hubfs/Website/Resources%20Section/Research%20Desk/Earnings%20Insight/EarningsInsight_{:%m%d%y}.pdf"


def _sector_pe():
    """美股類股預估本益比（12/23 Vin 核准）。主資料：道富 SPDR 類股 ETF 頁面的「Price/Earnings Ratio FY1」（今年度預估獲利，每天更新）。
    對照：FactSet 每週五 Earnings Insight PDF 的大盤未來 12 個月本益比與 5 年、10 年均值（只取大盤；類股數字印在圖片裡讀不到）。
    兩者算法不同，數字不會一樣。p_sectors 每輪都跑，所以這裡自己快取 12 小時；單一來源失敗沿用上次。"""
    c = {}
    try:
        c = json.loads(SECTOR_PE_CACHE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    if time.time() - c.get("ts", 0) < 12 * 3600:
        return c.get("out")
    out = dict(c.get("out") or {})
    items, errs = dict(out.get("items") or {}), []
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for sym in [x[0] for x in US_SECTORS] + ["SPY"]:
        try:
            url = "https://www.ssga.com/us/en/intermediary/etfs/spdr-sp-500-etf-trust-spy" if sym == "SPY" else f"https://www.sectorspdrs.com/mainfund/{sym}"
            v = {("fy1" if m.group(1) else "ttm"): num(m.group(2)) for m in _SSGA_PE.finditer(get(url, timeout=40).text)}
            if not v.get("fy1") or not 2 < v["fy1"] < 120:
                raise RuntimeError("讀不到預估本益比")
            items[sym] = {"fy1": v["fy1"], "ttm": v.get("ttm"), "d": today}
            hist_put("sector_pe", sym, today, v["fy1"])
        except Exception as e:  # noqa: BLE001
            errs.append(f"{sym}: {safe_err(e)}")
        time.sleep(0.6)
    out["items"] = items
    try:
        d = datetime.now(timezone.utc).date()
        while d.weekday() != 4:
            d -= timedelta(days=1)
        fs = out.get("factset") or {}
        for k in range(3):
            x = d - timedelta(days=7 * k)
            if fs.get("date") and fs["date"] >= x.isoformat():
                break
            r = requests.get(FACTSET_PDF.format(x), headers={"User-Agent": UA}, timeout=60)
            if r.status_code != 200 or not r.content.startswith(b"%PDF"):
                continue
            import pypdf
            t = " ".join((pg.extract_text() or "") for pg in pypdf.PdfReader(io.BytesIO(r.content)).pages[:14])
            t = re.sub(r"(?<=\d) (?=[\d.])", "", re.sub(r"\s+", " ", t))   # pypdf 會把數字拆開（「2 2.6」）
            m = re.search(r"forward 12-?\s?month P/E ratio (?:for the S&P 500 )?is ([\d.]+), which is (?:above|below|equal to) the 5-year average \(([\d.]+)\) (?:and|but) (?:above|below|equal to) the 10-year average \(([\d.]+)\)", t)
            if m and 5 < float(m.group(1)) < 60:
                out["factset"] = {"date": x.isoformat(), "pe": float(m.group(1)), "avg5": float(m.group(2)), "avg10": float(m.group(3))}
                hist_put("sector_pe", "factset_spx", x.isoformat(), float(m.group(1)))
                break
    except Exception as e:  # noqa: BLE001
        errs.append("FactSet: " + safe_err(e))
    out["errs"] = errs[:4]
    write_json(SECTOR_PE_CACHE, {"ts": time.time() if items else time.time() - 11 * 3600, "out": out})
    return out


def p_sectors():
    spy = yahoo_daily("SPY")
    items, errs = [], []
    for sym, name in US_SECTORS:
        try:
            q = yahoo_daily(sym)
        except Exception as e:  # noqa: BLE001
            log("sector", sym, e); errs.append(f"{sym}: {safe_err(e)}"); continue
        vols = [v for v in q["vols"] if v]
        # 相對成交量：今天（或最近一根完整日）÷ 前 20 日均量；盤中那根量不完整，用前一根
        idx = -2 if q["open"] and len(vols) >= 22 else -1
        base = vols[idx - 20:idx] if len(vols) >= 21 else []
        rvol = (vols[idx] / (sum(base) / len(base))) if base and vols[idx] else None
        items.append({"sym": sym, "name": name, "chg_pct": q["chg_pct"], "chg5_pct": q["chg5_pct"],
                      "rel5_pct": (q["chg5_pct"] - spy["chg5_pct"]) if q["chg5_pct"] is not None and spy["chg5_pct"] is not None else None,
                      "rvol": round(rvol, 2) if rvol else None})
    if not items:
        raise RuntimeError(f"sectors: nothing {errs[:2]}")
    items.sort(key=lambda x: (x["rel5_pct"] if x["rel5_pct"] is not None else -999), reverse=True)
    # 風險偏好：XLY/XLP 比值 30 天
    ratio = []
    try:
        y, p_ = yahoo_daily("XLY"), yahoo_daily("XLP")
        n = min(len(y["closes"]), len(p_["closes"]))
        ratio = [round(a / b, 4) for a, b in zip(y["closes"][-n:], p_["closes"][-n:])][-30:]
    except Exception as e:  # noqa: BLE001
        log("risk ratio", e)
    pe = None
    try:
        raw = _sector_pe() or {}
        pi = raw.get("items") or {}
        if pi:
            for it in items:
                it["pe"] = (pi.get(it["sym"]) or {}).get("fy1")
            ser = lambda k: [v for _, v in (HISTORY.get("sector_pe", {}).get(k) or [])][-60:]
            pe = {"spy": (pi.get("SPY") or {}).get("fy1"), "asOf": max((v.get("d") or "") for v in pi.values()), "factset": raw.get("factset"),
                  "spy_series": ser("SPY"), "errs": raw.get("errs") or []}
    except Exception as e:  # noqa: BLE001
        log("sector pe", e)
    return {"spy_chg_pct": spy["chg_pct"], "spy_chg5_pct": spy["chg5_pct"], "open": spy["open"], "asOf": spy["asOf"],
            "items": items, "risk_ratio": ratio, "pe": pe, "errs": errs[:3], "label": "Stooq 備援" if spy["source"] == "stooq" else ""}


FEAR = [("^VIX", "VIX", "波動", (15, 25)), ("^VVIX", "VVIX", "波動的波動", (110, 135)),
        ("^SKEW", "SKEW", "尾部厚度", (130, 145))]
FEAR_MEAN = {"VIX": 19, "VVIX": 86, "SKEW": 100, "VIX/VIX3M": 0.9}  # 長期參照：VIX 均值、VVIX 均值、SKEW=100 為常態分布


CBOE = "https://cdn.cboe.com/api/global/us_indices/daily_prices/"


CBOE_CACHE = DATA / "cboe_cache.json"


def cboe_hist(name: str, n=60):
    """CBOE 官方每日收盤 CSV → [(date, close)]。VIX/VIX3M 是 OHLC，VVIX/SKEW 是兩欄。
    整檔從 1990 起數百 KB，一天只抓一次（快取 6 小時），盤中由 Yahoo 補最後一點。"""
    cache = {}
    if CBOE_CACHE.exists():
        try:
            cache = json.loads(CBOE_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    c = cache.get(name)
    if c and (NOW - datetime.fromisoformat(c["at"].replace("Z", "+00:00"))) < timedelta(hours=6):
        return [tuple(x) for x in c["rows"]][-n:]
    r = get(CBOE + f"{name}_History.csv", headers={"Referer": "https://www.cboe.com/"})
    rows = []
    for line in r.text.strip().splitlines()[1:]:
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 2:
            d = parts[0]
            try:
                d = datetime.strptime(d, "%m/%d/%Y").date().isoformat()
            except Exception:
                pass
            v = num(parts[-1])
            if v is not None:
                rows.append((d, v))
    cache[name] = {"at": NOW_ISO, "rows": rows[-120:]}
    try:
        write_json(CBOE_CACHE, cache, separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        log("cboe cache", e)
    return rows[-n:]


def p_fear():
    items, errs, src = [], [], "CBOE"
    yahoo_live = {}
    for sym, name, sub, (lo, hi) in FEAR:
        hist = []
        try:
            hist = cboe_hist(name)
        except Exception as e:  # noqa: BLE001
            log("cboe", name, e); errs.append(f"CBOE {name}: " + safe_err(e))
        live = None
        try:  # 盤中值：Yahoo 比 CBOE 日檔新的話才用
            q = yahoo_daily(sym, "1mo")
            if q["asOf"] and (not hist or q["asOf"] > hist[-1][0]):
                live = (q["asOf"], q["price"])
            if not hist:
                hist = list(zip(q["dates"], q["closes"])); src = "Yahoo"
        except Exception as e:  # noqa: BLE001
            log("fear yahoo", sym, e)
        if not hist:
            errs.append(f"{name}: 無資料"); continue
        series = hist + ([live] if live else [])
        v, prev = series[-1][1], series[-2][1] if len(series) >= 2 else None
        for d, c in hist:
            hist_put("fear", name, d, c)
        v5 = series[-6][1] if len(series) >= 6 else None
        items.append({"sym": sym, "name": name, "sub": sub, "value": v, "chg_pct": (v - prev) / prev * 100 if prev else None,
                      "chg5": round(v - v5, 2) if v5 is not None else None, "mean": FEAR_MEAN.get(name),
                      "level": "green" if v < lo else "yellow" if v < hi else "red", "lo": lo, "hi": hi,
                      "spark": [c for _, c in series[-30:]], "asOf": series[-1][0], "live": bool(live)})
        yahoo_live[name] = series
    # 期限結構：VIX / VIX3M，>1 = backwardation（近月比遠月貴，恐慌當下而非預期）
    try:
        v3 = cboe_hist("VIX3M")
        vix = yahoo_live.get("VIX") or []
        dv = dict(vix); d3 = dict(v3)
        common = [d for d in dv if d in d3]
        series = [round(dv[d] / d3[d], 3) for d in common]
        if vix and v3 and vix[-1][0] > v3[-1][0]:  # VIX 有盤中值但 VIX3M 只有昨收 → 用 Yahoo 的 VIX3M 補
            try:
                q3 = yahoo_daily("^VIX3M", "1mo")
                if q3["price"]:
                    series.append(round(vix[-1][1] / q3["price"], 3)); common.append(vix[-1][0])
            except Exception:
                pass
        r = series[-1] if series else None
        items.append({"sym": "^VIX/^VIX3M", "name": "VIX/VIX3M", "sub": "期限結構", "value": r, "chg_pct": None, "mean": 0.9,
                      "level": "green" if r is not None and r < 0.9 else "yellow" if r is not None and r < 1.0 else "red",
                      "lo": 0.9, "hi": 1.0, "spark": series[-30:], "asOf": common[-1] if common else None})
    except Exception as e:  # noqa: BLE001
        log("fear term", e); errs.append("VIX3M: " + safe_err(e))
    if not items:
        raise RuntimeError(f"fear: nothing {errs[:2]}")
    # 組合判讀（優先序由上而下）
    by = {i["name"]: i for i in items}
    vix, vvix, skew, term = by.get("VIX"), by.get("VVIX"), by.get("SKEW"), by.get("VIX/VIX3M")
    lv = lambda i: i["level"] if i else None  # noqa: E731
    regime, why, tone = "中性", "指標互相抵銷，沒有一致方向", "flat"
    if term and term["level"] == "red":
        regime, why, tone = "恐慌當下", f"VIX/VIX3M {term['value']} > 1：近月比遠月貴，避險需求集中在現在，不是預期", "red"
    elif lv(vix) == "red":
        regime, why, tone = "恐慌區", f"VIX {vix['value']:.1f} 已過 25", "red"
    elif vix and vvix and (vix.get("chg5") or 0) > 0 and (vvix.get("chg5") or 0) > 0 and lv(vvix) != "green":
        regime, why, tone = "波動放大中", f"VIX 與 VVIX 近 5 日同步上升（+{vix['chg5']}、+{vvix['chg5']}），VVIX {vvix['value']:.0f} 過門檻，通常不是一日行情", "yellow"
    elif lv(vix) in ("green", "yellow") and (lv(vvix) == "red" or lv(skew) == "red"):
        parts = []
        if lv(vvix) == "red":
            parts.append(f"VVIX {vvix['value']:.0f}")
        if lv(skew) == "red":
            parts.append(f"SKEW {skew['value']:.0f}（常態 100）")
        regime, why, tone = "暴風雨前的平靜", f"VIX {vix['value']:.1f} 不高，但 {'、'.join(parts)} 顯示有人在買尾部保護", "yellow"
    elif all(lv(i) == "green" for i in (vix, vvix, skew) if i):
        regime, why, tone = "風平浪靜", "三個指標都在低檔，市場沒在防守", "green"
    return {"items": items, "errs": errs[:3], "label": src, "regime": regime, "why": why, "tone": tone}


# ---------- 美債殖利率：財政部官方曲線（比 FRED 早一天）、實質利率、期限溢酬（FRED）、MOVE（只給百分位）、標售結果 ----------
UST_CACHE = DATA / "ust_cache.json"
UST_TENORS = [("1M", "1 Mo"), ("3M", "3 Mo"), ("6M", "6 Mo"), ("1Y", "1 Yr"), ("2Y", "2 Yr"), ("3Y", "3 Yr"), ("5Y", "5 Yr"), ("7Y", "7 Yr"),
              ("10Y", "10 Yr"), ("20Y", "20 Yr"), ("30Y", "30 Yr")]
UST_AUC_TERMS = ["2-Year", "3-Year", "5-Year", "7-Year", "10-Year", "20-Year", "30-Year"]


def _ust_csv(year, kind):
    """財政部每日殖利率 CSV（kind：daily_treasury_yield_curve 名目／daily_treasury_real_yield_curve 實質）→ {日期: {欄位: 值}}"""
    r = get(f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{year}/all",
            params={"type": kind, "field_tdr_date_value": str(year), "page": "", "_format": "csv"}, timeout=60)
    rows = list(csv.reader(io.StringIO(r.text.lstrip("﻿"))))
    if len(rows) < 2:
        raise RuntimeError(f"treasury {kind} {year}: empty")
    head = [h.strip() for h in rows[0]]
    out = {}
    for row in rows[1:]:
        try:
            d = datetime.strptime(row[0].strip(), "%m/%d/%Y").date().isoformat()
        except Exception:  # noqa: BLE001
            continue
        out[d] = {h.upper(): num(v) for h, v in zip(head[1:], row[1:]) if num(v) is not None}
    return out


def _ust_auctions():
    since = (TODAY_TPE - timedelta(days=420)).isoformat()
    j = gjson("https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query",
              params={"sort": "-auction_date", "page[size]": "300", "filter": f"security_type:in:(Note,Bond),auction_date:gte:{since}"}, timeout=60)
    rows = []
    for a in j.get("data") or []:
        btc = num(a.get("bid_to_cover_ratio"))
        if btc is None or str(a.get("inflation_index_security")).lower() == "yes" or str(a.get("floating_rate")).lower() == "yes":
            continue   # 還沒開標、抗通膨債、浮動利率都不算
        term = a.get("original_security_term") or a.get("security_term") or ""
        if term not in UST_AUC_TERMS:
            continue
        comp, ind = num(a.get("comp_accepted")) or num(a.get("total_accepted")), num(a.get("indirect_bidder_accepted"))
        dlr = num(a.get("primary_dealer_accepted"))
        rows.append({"date": a.get("auction_date"), "term": term.replace("-Year", " 年"), "y": num(a.get("high_yield")), "btc": round(btc, 2),
                     "ind": round(ind / comp * 100, 1) if ind is not None and comp else None,
                     "dlr": round(dlr / comp * 100, 1) if dlr is not None and comp else None, "reopen": str(a.get("reopening")).lower() == "yes"})
    # Fiscal Data 的開標結果要晚幾天才補上；最近 90 天改用 TreasuryDirect（開標當天就有），同一天同天期以 TreasuryDirect 為準
    try:
        td = []
        for typ in ("Note", "Bond"):
            td += gjson("https://www.treasurydirect.gov/TA_WS/securities/auctioned", params={"format": "json", "type": typ, "days": "90"}, timeout=60) or []
        for a in td:
            btc = num(a.get("bidToCoverRatio"))
            if btc is None or str(a.get("inflationProtected")).lower() == "yes" or str(a.get("floatingRate")).lower() == "yes":
                continue
            term = a.get("originalSecurityTerm") or a.get("securityTerm") or ""
            if term not in UST_AUC_TERMS:
                continue
            d, t = str(a.get("competitiveAuctionCloseDate") or a.get("auctionDate") or "")[:10], term.replace("-Year", " 年")
            if not d:
                continue
            # 欄位名稱跟 Fiscal Data 不同：得標都看競標部分（2026-10 實測）
            comp = num(a.get("subtotalCompetitiveParAwardedInsideOfOfferingAmount"))
            ind, dlr = num(a.get("indirectBiddersCompetitiveParAwarded")), num(a.get("primaryDealersCompetitiveParAwarded"))
            r = {"date": d, "term": t, "y": num(a.get("highYield")), "btc": round(btc, 2), "ind": round(ind / comp * 100, 1) if ind is not None and comp else None,
                 "dlr": round(dlr / comp * 100, 1) if dlr is not None and comp else None, "reopen": str(a.get("reopening")).lower() == "yes", "td": 1}
            rows = [x for x in rows if (x["date"], x["term"]) != (d, t)] + [r]
    except Exception as e:  # noqa: BLE001
        log("ust treasurydirect", e)
    rows.sort(key=lambda r: r["date"], reverse=True)
    latest, seen = [], set()
    for r in rows:   # 每個天期最新一次，跟同天期前 6 次平均比
        if r["term"] in seen:
            continue
        seen.add(r["term"])
        prev = [x for x in rows if x["term"] == r["term"] and x["date"] < r["date"]][:6]
        avg = lambda k: round(sum(x[k] for x in prev if x[k] is not None) / max(1, sum(1 for x in prev if x[k] is not None)), 2) if prev else None
        r = {**r, "btc_avg": avg("btc"), "ind_avg": avg("ind"), "n_prev": len(prev)}
        r["stale"] = r["date"] < (TODAY_TPE - timedelta(days=45)).isoformat()
        r["weak"] = bool(prev) and ((r["btc_avg"] is not None and r["btc"] < r["btc_avg"] - 0.15) or (r["ind"] is not None and r["ind_avg"] is not None and r["ind"] < r["ind_avg"] - 5))
        r["strong"] = bool(prev) and not r["weak"] and r["btc_avg"] is not None and r["btc"] > r["btc_avg"] + 0.15
        latest.append(r)
    order = {t.replace("-Year", " 年"): i for i, t in enumerate(UST_AUC_TERMS)}
    latest.sort(key=lambda r: order.get(r["term"], 99))
    return latest, rows[:12]


def p_ust():
    errs = []
    yr = TODAY_TPE.year
    try:
        cache = json.loads(UST_CACHE.read_text(encoding="utf-8")) if UST_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    nom, real = {}, {}
    # 去年整年一週抓一次就好；今年每輪抓
    if cache.get("year") != yr - 1 or (NOW - datetime.fromisoformat(cache.get("at", "2000-01-01T00:00:00+00:00"))).days >= 7:
        try:
            cache = {"year": yr - 1, "at": NOW.isoformat(), "nom": _ust_csv(yr - 1, "daily_treasury_yield_curve"),
                     "real": _ust_csv(yr - 1, "daily_treasury_real_yield_curve")}
            write_json(UST_CACHE, cache, separators=(",", ":"))
        except Exception as e:  # noqa: BLE001
            errs.append("去年曲線: " + safe_err(e))
    nom.update(cache.get("nom") or {}); real.update(cache.get("real") or {})
    nom.update(_ust_csv(yr, "daily_treasury_yield_curve"))
    try:
        real.update(_ust_csv(yr, "daily_treasury_real_yield_curve"))
    except Exception as e:  # noqa: BLE001
        errs.append("實質利率: " + safe_err(e))
    days = sorted(d for d in nom if nom[d].get("10 YR") is not None)
    if len(days) < 30:
        raise RuntimeError(f"ust: only {len(days)} days")
    cur = days[-1]
    pick = lambda back: next((d for d in reversed(days) if d <= (date_of(cur) - timedelta(days=back)).isoformat()), days[0])
    curve = lambda d: {"date": d, "v": [nom[d].get(col.upper()) for _, col in UST_TENORS]}
    y10 = lambda d: nom[d].get("10 YR")
    sp = lambda d, a: round(nom[d]["10 YR"] - nom[d][a], 2) if nom[d].get(a) is not None else None
    one_y = [d for d in days if d >= (date_of(cur) - timedelta(days=372)).isoformat()]
    spreads = [[d, sp(d, "2 YR"), sp(d, "3 MO")] for d in one_y]
    def flip(idx):   # 正負號剛翻轉，而且翻之前連續 5 個交易日都是另一邊（避免在 0 附近來回洗）
        s = [r[idx] for r in spreads if r[idx] is not None]
        if len(s) < 7:
            return None
        if (s[-1] >= 0) != (s[-2] >= 0) and all((x >= 0) == (s[-2] >= 0) for x in s[-7:-1]):
            return "轉正" if s[-1] >= 0 else "倒掛"
        return None
    def since(idx):   # 目前這一邊已經維持多久
        s = [(r[0], r[idx]) for r in spreads if r[idx] is not None]
        if not s:
            return None
        sign, start = s[-1][1] >= 0, None
        for d, v in reversed(s):
            if (v >= 0) != sign:
                return start   # 翻到這一邊的第一天
            start = d
        return None   # 一整年都在同一邊
    prev = days[-2]
    d1bp = round((y10(cur) - y10(prev)) * 100)
    # 10 年 = 實質利率 + 預期通膨（同一天的名目減實質）
    rd = sorted(d for d in real if real[d].get("10 YR") is not None and d in nom)
    rd1 = [d for d in rd if d >= (date_of(cur) - timedelta(days=372)).isoformat()]
    decomp = [[d, real[d]["10 YR"], round(nom[d]["10 YR"] - real[d]["10 YR"], 2)] for d in rd1[::3]]
    if rd1 and (not decomp or decomp[-1][0] != rd1[-1]):
        d = rd1[-1]; decomp.append([d, real[d]["10 YR"], round(nom[d]["10 YR"] - real[d]["10 YR"], 2)])
    m1 = pick(30)
    rm1 = next((d for d in reversed(rd) if d <= m1), None)
    drv = None
    if rd and rm1:
        dr, db = real[rd[-1]]["10 YR"] - real[rm1]["10 YR"], (nom[rd[-1]]["10 YR"] - real[rd[-1]]["10 YR"]) - (nom[rm1]["10 YR"] - real[rm1]["10 YR"])
        drv = {"real_bp": round(dr * 100), "be_bp": round(db * 100)}
    out = {"asof": cur, "tenors": [t for t, _ in UST_TENORS], "now": curve(cur), "m1": curve(m1), "y1": curve(pick(365)),
           "y10": y10(cur), "d1bp": d1bp, "m1bp": round((y10(cur) - y10(m1)) * 100),
           "s2": spreads[-1][1], "s3m": spreads[-1][2], "spreads": spreads, "s2_since": since(1), "s3m_since": since(2),
           "real10": real[rd[-1]]["10 YR"] if rd else None, "be10": decomp[-1][2] if decomp else None, "decomp": decomp, "drv": drv}
    for k, v in (("10y", out["y10"]), ("2s10s", out["s2"]), ("3m10y", out["s3m"]), ("real10", out["real10"]), ("be10", out["be10"])):
        hist_put("ust", k, cur, v)
    # 期限溢酬（紐約聯準會 ACM 模型，FRED）
    if FRED_KEY:
        try:
            tp = fred("THREEFYTP10", n=400)
            base = next((v for d, v in reversed(tp) if d <= (datetime.fromisoformat(tp[-1][0]) - timedelta(days=365)).date().isoformat()), None)
            out["tp"] = {"v": round(tp[-1][1], 2), "asof": tp[-1][0], "chg1y": round(tp[-1][1] - base, 2) if base is not None else None,
                         "series": [[d, round(v, 3)] for d, v in tp[-260::5]]}
            hist_put("ust", "tp10", tp[-1][0], tp[-1][1])
        except Exception as e:  # noqa: BLE001
            errs.append("期限溢酬: " + safe_err(e))
    # MOVE：ICE 授權的指數，只給 5 年百分位，不給原始值
    try:
        mv = [c for c in yahoo_daily("^MOVE", "5y")["closes"] if c]
        rank = lambda x: round(sum(1 for c in mv if c <= x) / len(mv) * 100)
        out["move"] = {"pct": rank(mv[-1]), "pct_m1": rank(mv[-22]) if len(mv) > 22 else None, "pct_w1": rank(mv[-6]) if len(mv) > 6 else None, "n": len(mv)}
    except Exception as e:  # noqa: BLE001
        errs.append("MOVE: " + safe_err(e))
    try:   # 盤中 10 年（Yahoo，延遲報價）
        q = yahoo_daily("^TNX", "5d")
        out["live10"] = {"v": round(q["price"], 3), "asof": q["asOf"], "open": q["open"]}
    except Exception as e:  # noqa: BLE001
        errs.append("盤中: " + safe_err(e))
    try:
        out["auctions"], out["auc_recent"] = _ust_auctions()
    except Exception as e:  # noqa: BLE001
        errs.append("標售: " + safe_err(e))
    # 警報條件（notify 讀）：10 年單日 ±15 個基點；10 減 2 年、10 減 3 個月轉正或倒掛
    out["alerts"] = [a for a in [
        {"key": f"ust10:{cur}", "title": f"美債 10 年單日 {'+' if d1bp > 0 else ''}{d1bp} 個基點", "body": f"{cur} 收 {y10(cur):.2f}%（前一交易日 {y10(prev):.2f}%）。"} if abs(d1bp) >= 15 else None,
        *[{"key": f"ustflip:{nm}:{cur}", "title": f"美債殖利率曲線 {nm} {f}", "body": f"{cur}：{nm} {spreads[-1][i]:+.2f} 個百分點，前 6 個交易日都在另一邊。"}
          for i, nm in ((1, "10 年減 2 年"), (2, "10 年減 3 個月")) for f in [flip(i)] if f]] if a]
    out["errs"] = errs
    return out


def date_of(s):
    return datetime.fromisoformat(s).date()


# ---------- 全球總經（FRED） ----------
GMACRO = [  # (group, label, series, kind) kind: yoy=指數換年增, level=直接值, pct=已是百分比
    ("美國", "CPI 年增", "CPIAUCSL", "yoy"), ("美國", "核心 PCE 年增", "PCEPILFE", "yoy"), ("美國", "失業率", "UNRATE", "pct"),
    ("美國", "聯邦資金利率", "DFF", "pct"), ("美國", "10 年公債", "DGS10", "pct"), ("美國", "2 年公債", "DGS2", "pct"),
    ("美國", "GDP 季增年率", "A191RL1Q225SBEA", "pct"), ("美國", "初領失業金", "ICSA", "k"), ("美國", "密大消費信心", "UMCSENT", "level"),
    ("美國", "費城聯準會製造業", "GACDFSA066MSFRBPHI", "level"), ("美國", "紐約聯準會製造業", "GACDISA066MSFRBNY", "level"), ("美國", "CFNAI 全國活動", "CFNAI", "level2"),
    ("歐元區", "HICP 年增", "CP0000EZ19M086NEST", "yoy"), ("歐元區", "ECB 存款利率", "ECBDFR", "pct"),
    ("日本", "政策利率", "IRSTCI01JPM156N|IRSTCB01JPM156N", "pct|pct"),
    # 日本／中國 CPI：FRED 的 OECD 系列 2025 起停更，免費且免金鑰的官方 API 目前沒有，先不放
]
GMACRO_MAX_AGE_DAYS = 200  # FRED 上 OECD 系列常停更；太舊就不顯示，免得誤導


def p_gmacro():
    if not FRED_KEY:
        raise RuntimeError("no FRED_API_KEY")
    items, errs = [], []
    for group, label, sids, kinds in GMACRO:
        try:
            obs, sid, kind = [], None, None
            for sid, kind in zip(sids.split("|"), kinds.split("|")):  # 依序試候選系列，取最新且沒停更的
                try:
                    cand = fred(sid, 30)
                except Exception as e:  # noqa: BLE001
                    log("gmacro cand", sid, e); continue
                if cand and (NOW.date() - datetime.fromisoformat(cand[-1][0]).date()).days <= GMACRO_MAX_AGE_DAYS:
                    obs = cand; break
            if not obs:
                raise RuntimeError("停更或無資料")
            if kind == "yoy":
                # 月資料：與 12 期前比
                vals = [(d, (v / obs[i - 12][1] - 1) * 100) for i, (d, v) in enumerate(obs) if i >= 12 and obs[i - 12][1]]
            else:
                vals = obs
            if not vals:
                raise RuntimeError("too short")
            d, v = vals[-1]; pv = vals[-2][1] if len(vals) >= 2 else None
            if kind == "k":
                txt, ptxt = f"{v / 1000:.0f}k", f"{pv / 1000:.0f}k" if pv is not None else ""
            elif kind == "level":
                txt, ptxt = f"{v:.1f}", f"{pv:.1f}" if pv is not None else ""
            elif kind == "level2":
                txt, ptxt = f"{v:+.2f}", f"{pv:+.2f}" if pv is not None else ""
            else:
                txt, ptxt = f"{v:.2f}%", f"{pv:.2f}%" if pv is not None else ""
            if sid == "A191RL1Q225SBEA" or sid.endswith("Q"):
                per = f"{d[:4]}Q{(int(d[5:7]) - 1) // 3 + 1}"
            elif sid in ("ICSA", "DFF") or "DGS" in sid or sid.startswith("T10Y"):
                per = d[:10]
            else:
                per = d[:7]
            items.append({"group": group, "label": label, "value": txt, "raw": round(v, 3), "prev": ptxt, "period": per,
                          "delta": round(v - pv, 3) if pv is not None else None, "spark": [round(x, 3) for _, x in vals[-18:]],
                          "dot": ("up" if v > 0 else "down") if sid in ("GACDFSA066MSFRBPHI", "GACDISA066MSFRBNY", "CFNAI") else None})
        except Exception as e:  # noqa: BLE001
            log("gmacro", sid, e); errs.append(f"{group}{label}: {safe_err(e)}")
        time.sleep(0.3)
    # ISM PMI：官網新聞稿（擋爬蟲機率高，抓到才顯示）
    for name, path in (("ISM 製造業 PMI", "pmi"), ("ISM 服務業 PMI", "services")):
        try:
            from curl_cffi import requests as cffi
            r = cffi.get(f"https://www.ismworld.org/supply-management-news-and-reports/reports/ism-report-on-business/{path}/", impersonate="chrome", timeout=25)
            r.raise_for_status()
            txt = re.sub(r"<[^>]+>", " ", r.text)
            m = re.search(r"(?:PMI|Services PMI)[^\d]{0,40}(\d{2}\.\d)\s*percent", txt, re.I) or re.search(r"registered\s+(\d{2}\.\d)\s*percent", txt, re.I)
            mo = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d\d)", txt)
            if m:
                v = float(m.group(1))
                items.insert(0, {"group": "美國", "label": name, "value": f"{v:.1f}", "raw": v, "prev": "", "period": f"{mo.group(2)}-{mo.group(1)[:3]}" if mo else "",
                                 "delta": None, "spark": [], "dot": "up" if v >= 50 else "down"})
        except Exception as e:  # noqa: BLE001
            log("ism", path, e); errs.append(f"{name}: 官網擋爬，改看聯準會區域指數")
    # 英國 CPI：FRED 的 OECD 系列停更，改用 ONS 官方 API（免金鑰）
    try:
        js = gjson("https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data", headers={"Accept": "application/json"})
        ms = [(m["date"], num(m["value"])) for m in js.get("months", []) if num(m.get("value")) is not None]
        if ms:
            v, pv = ms[-1][1], ms[-2][1] if len(ms) >= 2 else None
            items.append({"group": "英國", "label": "CPI 年增", "value": f"{v:.2f}%", "raw": v, "prev": f"{pv:.2f}%" if pv is not None else "",
                          "period": ms[-1][0], "delta": round(v - pv, 3) if pv is not None else None, "spark": [x for _, x in ms[-18:]]})
    except Exception as e:  # noqa: BLE001
        log("ons cpi", e); errs.append("英國 CPI: " + safe_err(e))
    # 利差：10Y − 2Y
    d10 = next((i for i in items if i["label"] == "10 年公債"), None); d2 = next((i for i in items if i["label"] == "2 年公債"), None)
    if d10 and d2:
        sp = round(d10["raw"] - d2["raw"], 2)
        items.insert(items.index(d2) + 1, {"group": "美國", "label": "10Y−2Y 利差", "value": f"{sp:+.2f}%", "raw": sp, "prev": "", "period": d10["period"],
                                           "delta": None, "spark": [round(a - b, 3) for a, b in zip(d10["spark"], d2["spark"])], "tone": "down" if sp < 0 else ""})
    if not items:
        raise RuntimeError(f"gmacro: nothing {errs[:2]}")
    return {"items": items, "errs": errs[:4]}


# ---------- YouTube 發燒榜（Data API v3，每次 1 單位） ----------
YT_CATS = [("all", "全部", None), ("music", "音樂", "10"), ("ent", "娛樂", "24"), ("news", "新聞", "25")]


def _yt_popular(region, category=None, n=10):
    params = {"part": "snippet,statistics", "chart": "mostPopular", "regionCode": region, "maxResults": n, "key": YOUTUBE_KEY}
    if category:
        params["videoCategoryId"] = category
    js = gjson("https://www.googleapis.com/youtube/v3/videos", params=params)
    out = []
    for v in js.get("items", []):
        sn, st = v.get("snippet") or {}, v.get("statistics") or {}
        out.append({"id": v.get("id"), "title": (sn.get("title") or "")[:70], "channel": (sn.get("channelTitle") or "")[:20],
                    "views": num(st.get("viewCount")), "likes": num(st.get("likeCount")), "at": sn.get("publishedAt"),
                    "url": f"https://www.youtube.com/watch?v={v.get('id')}"})
    return out


def p_youtube():
    if not YOUTUBE_KEY:
        raise RuntimeError("no YOUTUBE_API_KEY")
    tw, errs = {}, []
    for key, label, cat in YT_CATS:
        try:
            tw[key] = _yt_popular("TW", cat, 10)
        except Exception as e:  # noqa: BLE001
            log("yt", key, e); errs.append(f"TW {label}: {safe_err(e)}")
    us = []
    try:
        us = _yt_popular("US", None, 5)
    except Exception as e:  # noqa: BLE001
        log("yt us", e); errs.append("US: " + safe_err(e))
    if not tw.get("all") and not us:
        raise RuntimeError(f"youtube: nothing {errs[:2]}")
    return {"tw": tw, "us": us, "cats": [(k, l) for k, l, _ in YT_CATS], "errs": errs[:3]}


# ---------- 事件行事曆 / 決標公告 / 供應鏈與通路 ----------
FOMC_2026 = ["2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"]  # 決議日（Fed 公布時程）
FRED_RELEASES = {"Consumer Price Index": "美國 CPI", "Employment Situation": "美國非農就業", "Gross Domestic Product": "美國 GDP",
                 "Personal Income and Outlays": "美國 PCE", "Producer Price Index": "美國 PPI", "Advance Monthly Sales for Retail and Food Services": "美國零售銷售",
                 "Surveys of Consumers": "密大消費信心", "Job Openings and Labor Turnover Survey": "美國 JOLTS"}


def _third_thursday(y, m):
    from calendar import monthrange
    d1 = datetime(y, m, 1).weekday()  # Mon=0
    first_thu = 1 + (3 - d1) % 7
    return datetime(y, m, first_thu + 14).date()


def p_calendar():
    today = TODAY_TPE
    horizon = today + timedelta(days=21)
    ev = []
    def add(d, label, region, approx=False, kind=""):
        if isinstance(d, str):
            d = datetime.fromisoformat(d).date()
        if today <= d <= horizon:
            ev.append({"date": d.isoformat(), "label": label, "region": region, "approx": approx, "kind": kind})
    # 美國：FRED 發布時程（官方）
    errs = []
    if FRED_KEY:
        try:
            j = gjson("https://api.stlouisfed.org/fred/releases/dates", params={"api_key": FRED_KEY, "file_type": "json", "realtime_start": today.isoformat(),
                      "realtime_end": horizon.isoformat(), "include_release_dates_with_no_data": "true", "limit": 1000, "sort_order": "asc"})
            for r in j.get("release_dates", []):
                name = (r.get("release_name") or "").strip()
                lab = FRED_RELEASES.get(name)
                if lab:
                    add(r["date"], lab, "美", kind="data")
        except Exception as e:  # noqa: BLE001
            log("fred releases", e); errs.append("FRED: " + safe_err(e))
    for d in FOMC_2026:
        add(d, "FOMC 利率決議", "美", kind="cb")
    # 台灣：固定時程（主計總處／央行／國發會／中經院），標「約」
    for mo in (today.month, (today.month % 12) + 1):
        y = today.year + (1 if mo < today.month else 0)
        from calendar import monthrange
        last = monthrange(y, mo)[1]
        add(datetime(y, mo, 1).date(), "台灣 PMI／NMI（中經院）", "台", kind="data")
        add(datetime(y, mo, 6).date(), "台灣 CPI／PPI（主計總處）", "台", approx=True, kind="data")
        add(datetime(y, mo, 20).date(), "外銷訂單（經濟部）", "台", approx=True, kind="data")
        add(datetime(y, mo, 22).date(), "失業率（主計總處）", "台", approx=True, kind="data")
        add(datetime(y, mo, 27).date(), "景氣燈號（國發會）", "台", approx=True, kind="data")
        if mo in (1, 4, 7, 10):
            add(datetime(y, mo, last).date(), "GDP 概估（主計總處）", "台", approx=True, kind="data")
        if mo in (3, 6, 9, 12):
            add(_third_thursday(y, mo), "央行理監事會", "台", approx=True, kind="cb")
    # 台股休市（證交所 openapi）
    try:
        for r in gjson("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"):
            raw = str(r.get("Date") or r.get("日期") or "")
            d = roc_to_iso(raw) if raw and not raw.startswith("20") else raw[:10]
            if d:
                if datetime.fromisoformat(d).weekday() < 5:  # 週末本來就不開盤，不列
                    add(d, f"台股休市：{(r.get('Name') or r.get('名稱') or '')[:12]}", "台", kind="holiday")
    except Exception as e:  # noqa: BLE001
        log("twse holidays", e); errs.append("休市: " + safe_err(e))
    # 去重、排序
    seen, out = set(), []
    for e in sorted(ev, key=lambda x: (x["date"], x["region"])):
        k = (e["date"], e["label"])
        if k not in seen:
            seen.add(k); out.append(e)
    if not out:
        raise RuntimeError(f"calendar: nothing {errs[:2]}")
    return {"items": out, "from": today.isoformat(), "to": horizon.isoformat(), "errs": errs[:3]}


# ---------- 市場行事曆（像彭博的 ECO／休市表）：數據公布時間＋前值／預測、各交易所休市、結算日、法說會、新股 ----------
# 免費、不用金鑰：Forex Factory 週行事曆 JSON（本週＋下週，有台北時間、重要性、前值、預測）
# 休市：python holidays 套件的交易所行事曆（紐約、東京、香港、上海、首爾、倫敦、法蘭克福、新加坡）＋證交所官方休市表
FF_WEEKS = ("https://nfs.faireconomy.media/ff_calendar_thisweek.json",)   # nextweek 檔 2026-10 起 404，拿掉
FF_CUR = {"USD": "美", "EUR": "歐", "GBP": "英", "JPY": "日", "CNY": "中", "AUD": "澳", "CAD": "加", "CHF": "瑞士", "NZD": "紐"}
FF_BASE = {
    "CPI": "CPI", "Core CPI": "核心 CPI", "PPI": "PPI", "Core PPI": "核心 PPI", "CPI Flash Estimate": "CPI 快報", "Core CPI Flash Estimate": "核心 CPI 快報",
    "Non-Farm Employment Change": "非農就業人數", "Unemployment Rate": "失業率", "Average Hourly Earnings": "平均時薪", "Unemployment Claims": "初領失業救濟金",
    "ADP Non-Farm Employment Change": "ADP 就業人數", "JOLTS Job Openings": "JOLTS 職缺", "Employment Change": "就業人數", "Claimant Count Change": "失業金申請人數",
    "Average Earnings Index": "平均薪資", "Wage Price Index": "薪資物價指數",
    "Retail Sales": "零售銷售", "Core Retail Sales": "核心零售銷售", "GDP": "GDP", "Core PCE Price Index": "核心 PCE 物價", "PCE Price Index": "PCE 物價",
    "Personal Spending": "個人消費支出", "Personal Income": "個人所得",
    "ISM Manufacturing PMI": "ISM 製造業 PMI", "ISM Services PMI": "ISM 服務業 PMI", "Manufacturing PMI": "製造業 PMI", "Services PMI": "服務業 PMI",
    "Non-Manufacturing PMI": "非製造業 PMI", "Caixin Manufacturing PMI": "財新製造業 PMI", "Caixin Services PMI": "財新服務業 PMI",
    "UoM Consumer Sentiment": "密大消費信心", "UoM Inflation Expectations": "密大通膨預期", "CB Consumer Confidence": "經濟諮商局消費信心",
    "Crude Oil Inventories": "EIA 原油庫存", "Natural Gas Storage": "天然氣庫存",
    "Building Permits": "建築許可", "Housing Starts": "新屋開工", "Existing Home Sales": "成屋銷售", "New Home Sales": "新屋銷售", "Pending Home Sales": "成屋待完成銷售",
    "Durable Goods Orders": "耐久財訂單", "Core Durable Goods Orders": "核心耐久財訂單", "Industrial Production": "工業生產", "Factory Orders": "工廠訂單",
    "Empire State Manufacturing Index": "紐約州製造業指數", "Philly Fed Manufacturing Index": "費城聯儲製造業指數", "Richmond Manufacturing Index": "里奇蒙製造業指數",
    "Trade Balance": "貿易收支", "Import Prices": "進口物價", "Federal Budget Balance": "聯邦預算收支", "Beige Book": "褐皮書", "Treasury Currency Report": "美國匯率報告",
    "Federal Funds Rate": "聯準會利率決議", "FOMC Statement": "FOMC 聲明", "FOMC Press Conference": "FOMC 記者會", "FOMC Meeting Minutes": "FOMC 會議紀要", "FOMC Economic Projections": "FOMC 經濟預測",
    "Main Refinancing Rate": "歐洲央行利率決議", "ECB Press Conference": "歐洲央行記者會", "Monetary Policy Statement": "貨幣政策聲明", "Monetary Policy Meeting Accounts": "歐洲央行會議紀要",
    "BOJ Policy Rate": "日銀利率決議", "BOJ Press Conference": "日銀記者會", "BOJ Outlook Report": "日銀展望報告", "Monetary Policy Meeting Minutes": "貨幣政策會議紀要",
    "Official Bank Rate": "英國央行利率決議", "MPC Official Bank Rate Votes": "英國央行投票結果", "Monetary Policy Summary": "英國央行政策摘要",
    "Cash Rate": "澳洲央行利率決議", "RBA Rate Statement": "澳洲央行聲明", "Overnight Rate": "加拿大央行利率決議", "BOC Rate Statement": "加拿大央行聲明",
    "SNB Policy Rate": "瑞士央行利率決議", "EU Economic Summit": "歐盟經濟峰會", "G7 Meetings": "G7 會議", "G20 Meetings": "G20 會議", "OPEC Meetings": "OPEC 會議", "IMF Meetings": "IMF 年會", "Official Cash Rate": "紐西蘭央行利率決議",
    "Tokyo Core CPI": "東京核心 CPI", "National Core CPI": "全國核心 CPI", "Bank Holiday": "銀行假日", "Ifo Business Climate": "ifo 商業景氣", "ZEW Economic Sentiment": "ZEW 經濟景氣",
    "Fixed Asset Investment": "固定資產投資", "New Loans": "新增貸款", "M2 Money Supply": "M2 貨幣供給", "Tankan Manufacturing Index": "短觀製造業指數",
    "Current Account": "經常帳", "Consumer Confidence": "消費者信心", "Prelim Industrial Production": "工業生產 初值",
}
FF_CTY = {"German": "德國", "French": "法國", "Italian": "義大利", "Spanish": "西班牙", "Tokyo": "東京"}
FF_WHO = [("Fed Chairman", "聯準會主席"), ("Fed Vice Chairman", "聯準會副主席"), ("SNB Chairman", "瑞士央行總裁"), ("RBNZ Gov", "紐西蘭央行總裁"), ("ECB Vice President", "歐洲央行副總裁"), ("BOJ Deputy Gov", "日銀副總裁"), ("Fed Chair", "聯準會主席"), ("FOMC Member", "聯準會官員"), ("Fed Vice Chair", "聯準會副主席"), ("ECB President", "歐洲央行總裁"), ("BOJ Gov", "日銀總裁"),
          ("BOE Gov", "英國央行總裁"), ("RBA Gov", "澳洲央行總裁"), ("BOC Gov", "加拿大央行總裁"), ("President", "總統"), ("Treasury Secretary", "美國財長")]


def ff_zh(t: str) -> str:
    """Forex Factory 英文標題 → 台灣用語。翻不出來就留英文。"""
    s = t.strip()
    m = re.match(r"^(.*?) Speaks$", s)
    if m:
        who = m.group(1)
        for a, b in sorted(FF_WHO, key=lambda x: -len(x[0])):
            if who.startswith(a):
                return f"{b} {who[len(a):].strip()} 談話".replace("  ", " ")
        return who + " 談話"
    m = re.match(r"^(\d+)-y (Bond|Note) Auction$", s)
    if m:
        return f"{m.group(1)} 年期公債標售"
    suf = ""
    m = re.search(r"\s+(m/m|y/y|q/q|ytd/y|3m/y|q/y|w/e)$", s)
    if m:
        suf = {"m/m": "月增", "y/y": "年增", "q/q": "季增", "ytd/y": "年初至今", "3m/y": "三個月年增", "q/y": "年增", "w/e": "週"}[m.group(1)]
        s = s[:m.start()]
    pre = ""
    for a, b in FF_CTY.items():
        if s.startswith(a + " "):
            pre, s = b + " ", s[len(a) + 1:]
            break
    tag = ""
    for a, b in (("Prelim ", "初值"), ("Flash ", "快報"), ("Final ", "終值"), ("Revised ", "修正值"), ("Advance ", "初值")):
        if s.startswith(a):
            tag, s = b, s[len(a):]
            break
    base = FF_BASE.get(s)
    if not base:
        return t
    return " ".join(x for x in (pre + base, tag, suf) if x).replace("  ", " ")


MKT_EX = [("TWSE", "台股", "台"), ("XNYS", "美股", "美"), ("XJPX", "日股", "日"), ("XHKG", "港股", "港"), ("XSHG", "陸股", "中"),
          ("XKRX", "韓股", "韓"), ("XLON", "英股", "英"), ("XETR", "德股", "德"), ("XSES", "新加坡股", "星"), ("XNSE", "印度股", "印")]
HOL_ZH = {"New Year's Day": "元旦", "Christmas Day": "聖誕節", "Christmas Eve": "平安夜", "Boxing Day": "節禮日", "Good Friday": "耶穌受難日", "Easter Monday": "復活節翌日",
          "Thanksgiving Day": "感恩節", "Labor Day": "勞動節", "Labour Day": "勞動節", "Memorial Day": "陣亡將士紀念日", "Independence Day": "獨立紀念日",
          "Juneteenth National Independence Day": "六月節", "Martin Luther King Jr. Day": "金恩紀念日", "Washington's Birthday": "總統日", "Culture Day": "文化之日",
          "Labor Thanksgiving Day": "勤勞感謝日", "Coming of Age Day": "成人之日", "Bank Holiday": "年末年初休市", "National Day": "國慶", "Diwali": "排燈節",
          "End of Year Holiday": "年末休市", "New Year's Eve": "除夕（跨年）", "Second Day of Christmas": "聖誕節次日", "Spring Festival": "春節", "Chinese New Year": "春節",
          "Lunar New Year": "農曆新年", "Mid-Autumn Festival": "中秋節", "Dragon Boat Festival": "端午節", "Tomb-Sweeping Day": "清明節", "Ching Ming Festival": "清明節",
          "Double Ninth Festival": "重陽節", "Hangul Day": "韓文日", "National Foundation Day": "開天節", "Buddha's Birthday": "佛誕", "Chuseok": "中秋節",
          "Early May Bank Holiday": "五月初銀行假日", "Deepavali": "排燈節", "Hari Raya Puasa": "開齋節", "Hari Raya Haji": "哈芝節", "Vesak Day": "衛塞節", "Labor Day Holiday": "勞動節", "Children's Day": "兒童節", "Constitution Memorial Day": "憲法紀念日", "Greenery Day": "綠之日", "Marine Day": "海之日", "Mountain Day": "山之日", "Respect for the Aged Day": "敬老之日", "Autumnal Equinox Day": "秋分", "Vernal Equinox Day": "春分", "Showa Day": "昭和之日", "Emperor's Birthday": "天皇誕生日", "National Foundation Day (Japan)": "建國紀念日", "Sports Day": "體育之日", "German Unity Day": "德國統一日", "Whit Monday": "聖靈降臨節翌日", "Day of Christmas": "聖誕節", "Chinese New Year's Eve": "除夕", "Korean New Year": "春節", "The day preceding Chuseok": "中秋連假", "The second day of Chuseok": "中秋連假", "The second day of Korean New Year": "春節連假", "Independence Movement Day": "三一節", "Liberation Day": "光復節", "Constitution Day": "憲法紀念日", "Foundation Day": "建國紀念日", "Substitute Holiday": "補假", "Spring Bank Holiday": "春季銀行假日", "Summer Bank Holiday": "夏季銀行假日"}


def hol_zh(name: str) -> str:
    out = []
    for part in name.split("; "):
        obs = " (observed)" in part or "(Adjusted" in part or "The day following" in part or part.startswith("Alternative holiday for ")
        p0 = re.sub(r"\s*\((observed|Adjusted Holiday)\)", "", part).replace("The day following ", "").replace("Alternative holiday for ", "").strip()
        z = HOL_ZH.get(p0) or next((v for k, v in HOL_ZH.items() if k in p0), None) or p0
        out.append(z + ("（補假）" if obs else ""))
    return "；".join(dict.fromkeys(out))


def _nth_weekday(y, m, wd, n):
    """某月第 n 個星期幾（wd：週一＝0）。"""
    d1 = datetime(y, m, 1).weekday()
    return datetime(y, m, 1 + (wd - d1) % 7 + 7 * (n - 1)).date()


def p_mktcal():
    from zoneinfo import ZoneInfo
    tz_tpe, tz_ny = ZoneInfo("Asia/Taipei"), ZoneInfo("America/New_York")
    today = TODAY_TPE
    horizon, hol_to = today + timedelta(days=28), today + timedelta(days=120)
    ev, errs, keys = [], [], set()

    def add(d, name, r, k, imp=1, t=None, ts=None, ap=False, **x):
        if isinstance(d, str):
            d = datetime.fromisoformat(d[:10]).date()
        if not (today - timedelta(days=1) <= d <= horizon):
            return
        key = (d.isoformat(), name)
        if key in keys:
            return
        keys.add(key)
        ev.append({"d": d.isoformat(), "t": t, "ts": ts, "r": r, "n": name, "k": k, "imp": imp, "ap": ap, **{a: b for a, b in x.items() if b not in (None, "")}})

    def at_tpe(dt):
        z = dt.astimezone(tz_tpe)
        return z.date(), z.strftime("%H:%M"), int(z.timestamp() * 1000)

    # 1) 全球數據與央行：Forex Factory（本週＋下週）
    ff_until = None
    for u in FF_WEEKS:
        try:
            rows = gjson(u, timeout=40, headers={"User-Agent": "Mozilla/5.0 (personal dashboard)"})
        except Exception as e:  # noqa: BLE001
            errs.append(f"FF {u.rsplit('_', 1)[-1]}: {safe_err(e)}"); continue
        for r in rows if isinstance(rows, list) else []:
            cur, imp = r.get("country") or "", (r.get("impact") or "").lower()
            if cur not in FF_CUR or imp not in ("high", "medium", "holiday"):
                continue
            try:
                dt = datetime.fromisoformat(r["date"])
            except Exception:
                continue
            title = (r.get("title") or "").strip()
            if imp == "holiday":
                add(dt.date(), f"{FF_CUR[cur]} 銀行假日（外匯清算）", FF_CUR[cur], "bank", 1, cur=cur)
                continue
            d, t, ts = at_tpe(dt)
            k = "cb" if re.search(r"Rate$|Rate Statement|Policy|FOMC|Press Conference|Monetary|Beige|Minutes|Votes|Outlook Report", title) else "speech" if title.endswith("Speaks") else "auction" if "Auction" in title else "data"
            add(d, ff_zh(title), FF_CUR[cur], k, 3 if imp == "high" else 2, t, ts, en=title, cur=cur, fc=r.get("forecast"), pv=r.get("previous"))
            ff_until = max(ff_until or d, d)
    # 2) 美國：FRED 官方發布日（Forex Factory 涵蓋不到的週），時間用美東慣例換成台北時間
    US_T = {"美國 CPI": "08:30", "美國非農就業": "08:30", "美國 GDP": "08:30", "美國 PCE": "08:30", "美國 PPI": "08:30", "美國零售銷售": "08:30", "密大消費信心": "10:00", "美國 JOLTS": "10:00"}
    if FRED_KEY:
        try:
            j = gjson("https://api.stlouisfed.org/fred/releases/dates", params={"api_key": FRED_KEY, "file_type": "json", "realtime_start": today.isoformat(),
                      "realtime_end": horizon.isoformat(), "include_release_dates_with_no_data": "true", "limit": 1000, "sort_order": "asc"})
            for r in j.get("release_dates", []):
                lab = FRED_RELEASES.get((r.get("release_name") or "").strip())
                if not lab:
                    continue
                d0 = datetime.fromisoformat(r["date"]).date()
                if ff_until and d0 <= ff_until:
                    continue
                hh, mm = map(int, US_T.get(lab, "08:30").split(":"))
                d, t, ts = at_tpe(datetime(d0.year, d0.month, d0.day, hh, mm, tzinfo=tz_ny))
                add(d, lab.replace("美國 ", ""), "美", "data", 3 if lab in ("美國 CPI", "美國非農就業") else 2, t, ts, src="FRED")
        except Exception as e:  # noqa: BLE001
            errs.append("FRED: " + safe_err(e))
    for d0 in FOMC_2026:
        d0 = datetime.fromisoformat(d0).date()
        if ff_until and d0 <= ff_until:
            continue
        d, t, ts = at_tpe(datetime(d0.year, d0.month, d0.day, 14, 0, tzinfo=tz_ny))
        add(d, "聯準會利率決議", "美", "cb", 3, t, ts)
    # 3) 台灣：固定時程（官方行事曆不開放抓取，日期標「約」）
    from calendar import monthrange
    for i in range(2):
        y, mo = (today.year + (today.month + i - 1) // 12), (today.month + i - 1) % 12 + 1
        last = monthrange(y, mo)[1]
        add(datetime(y, mo, 1).date(), "PMI／NMI（中經院）", "台", "data", 2, ap=True)
        add(datetime(y, mo, 6).date(), "CPI／PPI（主計總處）", "台", "data", 3, ap=True)
        add(datetime(y, mo, 20).date(), "外銷訂單（經濟部）", "台", "data", 2, ap=True)
        add(datetime(y, mo, 22).date(), "失業率（主計總處）", "台", "data", 1, ap=True)
        add(datetime(y, mo, 27).date(), "景氣燈號（國發會）", "台", "data", 2, ap=True)
        if mo in (1, 4, 7, 10):
            add(datetime(y, mo, last).date(), "GDP 概估（主計總處）", "台", "data", 3, ap=True)
        if mo in (3, 6, 9, 12):
            add(_third_thursday(y, mo), "央行理監事會", "台", "cb", 3, "16:00", ap=True)
    # 4) 休市：證交所官方＋各交易所行事曆
    hol = []
    tw_off = set()
    try:
        for r in gjson("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"):
            raw = str(r.get("Date") or r.get("日期") or "")
            d = roc_to_iso(raw) if raw and not raw.startswith("20") else raw[:10]
            nm = str(r.get("Name") or r.get("名稱") or "").strip()
            if d and re.match(r"\d{4}-\d\d-\d\d$", d) and not re.search(r"開始交易|最後交易|結算", nm):
                dd = datetime.fromisoformat(d).date()
                if dd.weekday() < 5 and today <= dd <= hol_to:
                    tw_off.add(dd); hol.append({"d": d, "ex": "TWSE", "m": "台股", "r": "台", "n": nm[:16]})
    except Exception as e:  # noqa: BLE001
        errs.append("證交所休市: " + safe_err(e))
    try:
        import holidays as _hol
        for ex, mk, r in MKT_EX:
            try:
                h = _hol.financial_holidays(ex, years=sorted({today.year, hol_to.year}), **({} if ex in ("TWSE", "XHKG") else {"language": "en_US"}))
            except Exception as e:  # noqa: BLE001
                errs.append(f"{ex}: {safe_err(e)}"); continue
            for d, nm in sorted(h.items()):
                if today <= d <= hol_to and d.weekday() < 5 and not (ex == "TWSE" and tw_off):
                    hol.append({"d": d.isoformat(), "ex": ex, "m": mk, "r": r, "n": hol_zh(nm)})
                    if ex == "TWSE":
                        tw_off.add(d)
    except ImportError:
        errs.append("holidays 套件沒裝")
    hol.sort(key=lambda x: (x["d"], x["ex"]))
    for x in hol:
        add(x["d"], f"{x['m']}休市：{x['n']}", x["r"], "holiday", 2 if x["ex"] in ("TWSE", "XNYS") else 1, ex=x["ex"])
    # 5) 結算日：台指期（每月第三個週三，遇休市順延）、美股月選擇權（第三個週五，遇休市提前）、日股 SQ（第二個週五）
    ny_off = {datetime.fromisoformat(x["d"]).date() for x in hol if x["ex"] == "XNYS"}
    for i in range(3):
        y, mo = (today.year + (today.month + i - 1) // 12), (today.month + i - 1) % 12 + 1
        d = _nth_weekday(y, mo, 2, 3)
        while d in tw_off or d.weekday() >= 5:
            d += timedelta(days=1)
        add(d, "台指期／台指選擇權 月結算", "台", "expiry", 2, "13:30")
        d = _nth_weekday(y, mo, 4, 3)
        while d in ny_off:
            d -= timedelta(days=1)
        quad = mo in (3, 6, 9, 12)
        dt = datetime(d.year, d.month, d.day, 16, 0, tzinfo=tz_ny)
        dd, t, ts = at_tpe(dt)
        add(d, "美股四巫日（期貨、選擇權同時到期）" if quad else "美股月選擇權到期", "美", "expiry", 3 if quad else 2, t, ts)
        add(_nth_weekday(y, mo, 4, 2), "日股 SQ 結算" + ("（大 SQ）" if quad else ""), "日", "expiry", 2 if quad else 1, "08:00")
    # 6) 台股公司：法說會（排除受邀參加論壇的例行行程）、新股上市與抽籤
    corp = RESULTS.get("corp") or load_prev("corp") or {}
    for c in corp.get("conf") or []:
        if c.get("routine"):
            continue
        add(c["date"], f"{c['name']}（{c['code']}）法說會", "台", "conf", 1, (c.get("time") or None), code=c["code"], ind=c.get("ind"), s=(c.get("summary") or "")[:60])
    for c in corp.get("ipo") or []:
        if c.get("list"):
            add(c["list"], f"{c['name']}（{c['code']}）{c.get('mk', '')}掛牌", "台", "ipo", 1, "09:00", code=c["code"], ind=c.get("ind"), px=c.get("price"))
        if c.get("draw"):
            add(c["draw"], f"{c['name']}（{c['code']}）公開申購抽籤", "台", "ipo", 1, code=c["code"])
    ev.sort(key=lambda x: (x["d"], x["t"] or "99:99", -x["imp"]))
    if not ev:
        raise RuntimeError(f"mktcal: nothing {errs[:3]}")
    return {"items": ev, "hol": hol, "from": today.isoformat(), "to": horizon.isoformat(), "ff_until": ff_until.isoformat() if ff_until else None,
            "n": len(ev), "errs": errs[:6], "src": "Forex Factory 週行事曆、FRED、證交所、交易所行事曆（holidays 套件）、公開資訊觀測站"}


AWARD_CACHE = DATA / "award_cache.json"


def p_awards():
    """決標公告：產業方向關鍵字（AI、長照、淨零、觀光、運動）誰得標、決標金額。"""
    cache = {}
    if AWARD_CACHE.exists():
        try:
            cache = json.loads(AWARD_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    found, errs = {}, []
    for kw in PCC_KW:
        try:
            js = _pcc_search(kw)
            for r in js.get("records", []):
                b = r.get("brief") or {}
                typ = b.get("type") or ""
                if "決標公告" not in typ or "無法決標" in typ:
                    continue
                title = b.get("title") or ""
                if any(x in title for x in PCC_EXCLUDE):
                    continue
                key = f'{r.get("unit_id")}/{r.get("job_number")}'
                if key in found:
                    continue
                comp = b.get("companies") or r.get("companies") or {}
                names = []
                if isinstance(comp, dict):
                    names = comp.get("names") or comp.get("name") or []
                    if isinstance(names, dict):
                        names = list(names.values())
                elif isinstance(comp, list):
                    names = [c.get("name") if isinstance(c, dict) else str(c) for c in comp]
                found[key] = {"key": key, "title": title[:60], "unit": (r.get("unit_name") or "")[:18], "date": str(r.get("date") or ""),
                              "winner": "、".join(str(n_)[:16] for n_ in names[:2]) if names else "",
                              "url": f'https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={r.get("unit_id")}&job_number={r.get("job_number")}'}
        except Exception as e:  # noqa: BLE001
            log("awards", kw, e); errs.append(f"{kw}: {safe_err(e)}")
        time.sleep(1)
    items = sorted(found.values(), key=lambda x: x["date"], reverse=True)[:14]
    filled = 0
    for it in items:
        if it["key"] in cache:
            c = cache[it["key"]] or {}
            it["amount"], it["winner"] = c.get("amount"), it["winner"] or c.get("winner", ""); continue
        if filled >= 6:
            continue
        try:
            time.sleep(1)
            uid, job = it["key"].split("/", 1)
            d = _cffi_json("https://pcc-api.openfun.app/api/tender", unit_id=uid, job_number=job)
            recs = d.get("records") or []
            det = {}
            for rec in recs:  # 取最新的決標公告那份 detail
                if "決標" in ((rec.get("brief") or {}).get("type") or ""):
                    det = rec.get("detail") or {}
            det = det or (recs[-1].get("detail") if recs else {}) or {}
            amt = None
            for k, v in det.items():
                if "決標金額" in k or "總決標金額" in k:
                    m = re.search(r"[\d,]+", str(v).replace("元", ""))
                    if m:
                        amt = int(m.group(0).replace(",", "")); break
            if not it["winner"]:
                for k, v in det.items():
                    if "得標廠商" in k and "名稱" in k and v:
                        it["winner"] = str(v)[:16]; break
            it["amount"] = amt
            cache[it["key"]] = {"amount": amt, "winner": it["winner"]}; filled += 1
        except Exception as e:  # noqa: BLE001
            log("award detail", it["key"], e); it["amount"] = None
    if len(cache) > 600:
        cache = dict(list(cache.items())[-400:])
    write_json(AWARD_CACHE, cache)
    if not items:
        raise RuntimeError(f"awards: nothing errs={errs[:3]}")
    return {"items": items, "errs": errs[:3]}


RETAIL_CSV = ("https://service.moea.gov.tw/EE520/opendata/%E7%B6%93%E6%BF%9F%E9%83%A8%E7%B5%B1%E8%A8%88%E8%99%95_%E6%89%B9%E7%99%BC%E3%80%81"
              "%E9%9B%B6%E5%94%AE%E5%8F%8A%E9%A4%90%E9%A3%B2%E6%A5%AD%E7%87%9F%E6%A5%AD%E9%A1%8D%E6%8C%87%E6%95%B8.csv")
RETAIL_WATCH = ["零售業", "超級市場", "便利商店", "百貨公司", "電子購物", "化粧品", "家庭器具", "布疋及服飾品零售", "餐飲業"]


def _ndc_pmi(page):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        pat = r"擴張（Expansion）(?:\s*\d+\s*)*?(\d+\.\d+)\s*%"  # 刻度是整數、數值帶小數，不綁刻度數量
        txt, inds = "", []
        for _load in range(2):  # 圖表是 JS 晚畫的：每次載入最多等 4×2.5 秒，還沒有就整頁重載一次
            pg = b.new_page(user_agent=UA, locale="zh-TW")
            try:
                pg.goto(f"https://index.ndc.gov.tw/n/zh_tw/{page}", wait_until="networkidle", timeout=60000)
            except Exception:  # noqa: BLE001
                pass
            for _ in range(4):
                pg.wait_for_timeout(2500)
                txt = pg.inner_text("body")
                if re.search(pat, txt):
                    break
            if re.search(pat, txt) and not inds:  # 各產業：同一頁的 JSON 介面（要帶頁面上的 csrf token）；data[0]＝產業指數、data[1]＝新增訂單
                try:
                    raw = pg.evaluate(_NDC_JS, f"/n/json/data/{page}/industry")
                    for ln in (json.loads(raw).get("line") or {}).values():
                        ser = (ln.get("data") or [[]])[0] or []
                        od = (ln.get("data") or [[], []])[1] if len(ln.get("data") or []) > 1 else []
                        if len(ser) < 2:
                            continue
                        nm = str(ln.get("name") or "")
                        nm = nm[:-1] if nm.endswith("不動產業") else nm[:-2] if nm.endswith("產業") else nm[:-1] if nm.endswith("業") else nm
                        inds.append({"name": nm, "value": ser[-1].get("y"), "prev": ser[-2].get("y"), "period": str(ser[-1].get("x") or ""),
                                     "orders": od[-1].get("y") if od else None, "spark": [x.get("y") for x in ser[-13:]]})
                except Exception as e:  # noqa: BLE001
                    log("ndc industry", page, e)
            pg.close()
            if re.search(pat, txt):
                break
        b.close()
    head = re.search(pat, txt)
    orders = re.search(r"新增訂單[^\n]*\n(?:\s*\d+\s*\n){4}\s*(\d+\.?\d*)\s*%", txt)
    ym = re.search(r"(20\d\d)\n(\d{1,2})月", txt)
    chg = re.search(r"較上月變化\s*([+-]?\d+(?:\.\d+)?)\s*百分點", txt)
    nxt = re.search(r"下次發布日期\s*:\s*(\d{4}-\d{2}-\d{2})", txt)
    if not head:
        npct = len(re.findall(r"\d+\.\d+\s*%", txt))
        raise RuntimeError(f"ndc {page} parse (len={len(txt)}, axis={'擴張（Expansion）' in txt}, pct={npct})")
    return {"value": float(head.group(1)), "orders": float(orders.group(1)) if orders else None,
            "period": f"{ym.group(1)}-{int(ym.group(2)):02d}" if ym else "", "chg": float(chg.group(1)) if chg else None,
            "next": nxt.group(1) if nxt else "", "inds": inds}


_NDC_JS = """async (u) => { const t=(document.querySelector('meta[name=csrf-token]')||{}).content||'';
  const r=await fetch(u,{method:'POST',headers:{'X-CSRF-TOKEN':t,'X-Requested-With':'XMLHttpRequest'}}); return await r.text(); }"""


def p_supply():
    out, errs = {"pmi": None, "nmi": None, "retail": []}, []
    for key, page in (("pmi", "PMI"), ("nmi", "NMI")):
        try:
            out[key] = _ndc_pmi(page)
            if out[key]["period"]:
                hist_put("supply", key, out[key]["period"], out[key]["value"])
            out[key]["spark"] = hist_get("supply", key, 24)
        except Exception as e:  # noqa: BLE001
            log("ndc", page, e); errs.append(f"{page}: {safe_err(e)}")
            prev = (load_prev("supply") or {}).get(key)
            if not prev:  # 上一輪也沒有：從歷史序列補最後一個值
                sp = hist_get("supply", key, 24)
                if sp:
                    prev = {"value": sp[-1], "orders": None, "period": "", "chg": round(sp[-1] - sp[-2], 1) if len(sp) > 1 else None,
                            "next": "", "spark": sp}
            if prev:  # 抓不到就沿用上一次的值，標成舊值，不讓數字消失
                out[key] = {**prev, "stale": True}
    # 經濟部零售業營業額指數（分業別）→ 年增率
    try:
        txt = _moea_text(RETAIL_CSV, "moea_retail", headers={"Referer": "https://data.gov.tw/"})
        import csv as _csv
        rows = list(_csv.reader(txt.splitlines()))
        hdr = rows[0]
        ci = {h: i for i, h in enumerate(hdr)}
        def col(*names):
            for n_ in names:
                for h, i in ci.items():
                    if n_ in h:
                        return i
            return None
        c_ind, c_per, c_val = col("行業別"), col("資料期"), col("統計值")
        series = {}
        for row in rows[1:]:
            if len(row) <= max(c_ind, c_per, c_val):
                continue
            ind, per, val = row[c_ind].strip(), row[c_per].strip(), num(row[c_val])
            m = re.match(r"^(\d{2,3})(\d{2})$", per) or re.match(r"(\d{2,3})\D+(\d{1,2})", per)  # 11508＝民國 115 年 8 月
            if not m or val is None:
                continue
            y = int(m.group(1)); y = y + 1911 if y < 1911 else y
            series.setdefault(ind, {})[f"{y}-{int(m.group(2)):02d}"] = val
        for w in RETAIL_WATCH:
            name = next((k for k in series if k.startswith(w) or w in k), None)
            if not name:
                continue
            ser = sorted(series[name].items())
            if len(ser) < 13:
                continue
            (p_last, v_last) = ser[-1]
            y, m_ = p_last.split("-")
            prev_year = f"{int(y) - 1}-{m_}"
            v_prev = series[name].get(prev_year)
            if (TODAY_TPE - datetime.fromisoformat(p_last + "-01").date()).days > 150:
                errs.append(f"零售指數停在 {p_last}"); break
            if v_prev:
                out["retail"].append({"name": name[:10], "period": p_last, "yoy": round((v_last / v_prev - 1) * 100, 1),
                                      "spark": [v for _, v in ser[-13:]]})
        if out["retail"]:
            last = max(r_["period"] for r_ in out["retail"])
            expect = (TODAY_TPE.replace(day=1) - timedelta(days=1)).replace(day=1)  # 上個月
            if TODAY_TPE.day >= 25:
                expect = TODAY_TPE.replace(day=1)
            expect_p = (expect.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")  # 經濟部約每月 23 日公布「上上個月」
            if last < expect_p:
                out["retail_lag"] = {"have": last, "expect": expect_p}
                news = _try("retail news", _gnews, "零售業營業額 年增 經濟部統計處", "", 6)
                news = [n_ for n_ in news if (n_.get("at") or "") >= (NOW - timedelta(days=20)).isoformat() and re.search(r"零售|營業額", n_.get("title") or "")]
                if news:
                    out["retail_news"] = news[0]
        if not out["retail"]:
            errs.append(f"零售: 行業={list(series)[:6]} sample={rows[1][:6] if len(rows) > 1 else None} last={rows[-1][:6]} nrows={len(rows)}")
    except Exception as e:  # noqa: BLE001
        log("retail csv", e); errs.append("零售指數: " + safe_err(e))
    if not out["pmi"] and not out["nmi"] and not out["retail"]:
        raise RuntimeError(f"supply: nothing {errs[:3]}")
    return {**out, "errs": errs[:4]}


# ---------- 美元流動性（NY Fed API ＋ FRED） ----------
def p_liquidity():
    if not FRED_KEY:
        raise RuntimeError("no FRED_API_KEY")
    errs, out = [], {}
    # 利率：NY Fed 官方 API（免金鑰），失敗退 FRED
    rates = {}
    try:
        js = gjson("https://markets.newyorkfed.org/api/rates/all/latest.json", headers={"Accept": "application/json"})
        for r in js.get("refRates", []) + js.get("unsecuredRates", []) + js.get("securedRates", []):
            t = (r.get("type") or "").upper()
            if t in ("SOFR", "EFFR") and num(r.get("percentRate")) is not None:
                rates[t] = {"value": num(r.get("percentRate")), "date": r.get("effectiveDate")}
    except Exception as e:  # noqa: BLE001
        log("nyfed rates", e); errs.append("NY Fed rates: " + safe_err(e))
    for t in ("SOFR", "EFFR"):
        if t not in rates:
            try:
                obs = fred(t, 5); rates[t] = {"value": obs[-1][1], "date": obs[-1][0]}
            except Exception as e:  # noqa: BLE001
                errs.append(f"{t}: {safe_err(e)}")
    try:
        obs = fred("IORB", 5); rates["IORB"] = {"value": obs[-1][1], "date": obs[-1][0]}
    except Exception as e:  # noqa: BLE001
        errs.append("IORB: " + safe_err(e))
    out["rates"] = rates
    if "SOFR" in rates and "IORB" in rates:
        out["sofr_iorb"] = round(rates["SOFR"]["value"] - rates["IORB"]["value"], 3)
    # 數量：FRED（十億美元）
    def ser(sid, n=60, scale=1.0):
        obs = fred(sid, n)
        return [(d, v * scale) for d, v in obs]
    try:
        rrp = ser("RRPONTSYD", 80)            # ON RRP，十億，日
        out["rrp"] = {"value": rrp[-1][1], "date": rrp[-1][0], "spark": [v for _, v in rrp[-40:]]}
        hist_put("liq", "rrp", rrp[-1][0], rrp[-1][1])
    except Exception as e:  # noqa: BLE001
        errs.append("RRP: " + safe_err(e)); rrp = []
    try:
        srf = ser("RPONTSYD", 20)
        out["srf"] = {"value": srf[-1][1], "date": srf[-1][0]}
    except Exception as e:  # noqa: BLE001
        log("srf", e)
    try:
        walcl = ser("WALCL", 40, 0.001)        # 百萬→十億，週三
        tga = ser("WTREGEN", 40, 0.001)        # 百萬→十億，週三
        res = ser("WRESBAL", 40, 0.001)        # 百萬→十億，週三
        out["walcl"] = {"value": walcl[-1][1], "date": walcl[-1][0], "spark": [v for _, v in walcl[-30:]]}
        out["tga"] = {"value": tga[-1][1], "date": tga[-1][0], "spark": [v for _, v in tga[-30:]]}
        out["reserves"] = {"value": res[-1][1], "date": res[-1][0], "spark": [v for _, v in res[-30:]]}
        # 淨流動性 = 資產 − TGA − RRP，按 WALCL 的週三對齊（RRP 取該日或之前最近一筆）
        tga_d = dict(tga); rrp_sorted = rrp
        def rrp_at(d):
            best = None
            for dd, v in rrp_sorted:
                if dd <= d:
                    best = v
            return best
        net = []
        for d, a in walcl[-30:]:
            t_, r_ = tga_d.get(d), rrp_at(d)
            if t_ is not None and r_ is not None:
                net.append((d, round(a - t_ - r_, 1)))
        if net:
            out["net"] = {"value": net[-1][1], "date": net[-1][0], "spark": [v for _, v in net],
                          "chg4w": round(net[-1][1] - net[-5][1], 1) if len(net) >= 5 else None}
    except Exception as e:  # noqa: BLE001
        errs.append("FRED weekly: " + safe_err(e))
    if not out.get("rrp") and not out.get("net"):
        raise RuntimeError(f"liquidity: nothing {errs[:2]}")
    return {**out, "errs": errs[:4]}

# ---------- run ----------

# ---------- 新品牌雷達：每月新設立公司／商業登記、同業新設、得標排行 ----------
BRAND_CATS = [
    ("外商在台", r"^(香港商|新加坡商|美商|日商|英商|德商|法商|韓商|澳商|英屬|開曼|薩摩亞|塞席爾|馬來西亞商|越南商|荷蘭商|瑞士商)"),
    ("設計創意", r"設計|創意|影像|影音|影視|品牌|行銷|廣告|文創|傳播|傳媒|媒體|製作|攝影|藝術|視覺|動畫|內容|策展|整合行銷|創藝|彩藝|花藝|手作"),
    ("科技 AI", r"科技|資訊|智能|智慧|數位|軟體|網路|雲端|資安|電子|AI|人工智慧|機器人|半導體|系統|算力|通訊"),
    ("生技健康", r"生技|生醫|醫療|健康|藥|保健|醫學|診所|長照|照護|婦幼"),
    ("美容養生", r"美容|美學|美甲|美睫|化粧|化妝|保養|醫美|髮|美妝|紋繡|SPA|養生|推拿|整復|按摩|足體|美研"),
    ("餐飲", r"餐飲|咖啡|茶|烘焙|料理|小吃|飲|麵|甜點|酒|餐|食堂|廚房|便當|酥雞|滷味|肉飯|鍋物|火鍋|牛排|蔬食|冰品|豆花|餃子|炸雞|雞排|美食|食坊|小館|飯館|河粉|湯包|魚焿|蛋糕|食品|膳"),
    ("農漁食材", r"農產|水產|蔬果|果園|農場|漁業|水果|果行|鮮魚|苗園|草本|茶園"),
    ("零售選物", r"選物|選品|嚴選|生活館|小舖|本舖|販賣|專賣|百貨|用品|禮品|玩具|娃娃|商店|雜貨|貿易|進出口|商貿|電商|網購|物流"),
    ("時尚服飾", r"服飾|時尚|成衣|鞋|皮件|珠寶|精品|服裝|織|衣"),
    ("不動產營建", r"建設|營造|不動產|開發|地產|室內裝修|裝潢|工程|建築|物業|租賃住宅|包租|代管|租管|建材|五金|住宅|家居|冷氣|軟裝|水電|消防|機電|空調|耐火"),
    ("工業製造", r"工業|精密|機械|金屬|材料|鋼鐵|電機|自動化|動力|製造|製所|包裝|供應鏈|塑膠|化工|模具"),
    ("汽車交通", r"車業|汽車|車體|車修|車行|輪胎|通運|停車|機車|運輸|貨運|交通"),
    ("能源綠色", r"能源|綠能|太陽能|光電|儲能|電力|環保|回收|碳|永續|水務"),
    ("教育文化", r"教育|文教|補習|才藝|藝文|文化|音樂|歌唱|書院|學苑|語言"),
    ("休閒旅宿", r"旅行|旅遊|民宿|旅館|酒店|觀光|露營|渡假|運動|健身|瑜珈|休閒|娛樂|遊戲|高爾夫|匹克|體能|體育|育樂"),
    ("生活服務", r"人力|派遣|保全|清潔|禮儀|生命|病媒|洗衣|搬家|寵物|毛孩|照相|維修"),
    ("顧問服務", r"顧問|諮詢|管理|財務|會計|法律|專利|策略"),
    ("投資控股", r"投資|資產|控股|創投|資本"),
]


BIZ_TOWNS_PATH = DATA / "biz_towns.json"


def biz_towns(month, cur, prv, gone=(), gone_k=None):
    """地圖「新公司」視角：每個鄉鎮這個月新設立幾家、比上個月、主要產業、資本額最大的幾家（只用登記地址，不另外查 API）。
    gone＝同一個月的公司解散清冊；列尾多兩欄：[這個月新設的「公司」家數, 解散家數]（商業登記沒有解散清冊，所以淨增只算公司）。"""
    T, C = {}, {}
    G, GC = {}, {}
    for x in gone:
        if x.get("town"):
            G[x["town"]] = G.get(x["town"], 0) + 1
        c = (x.get("city") or "")[:3]
        if c in TW_COUNTIES:
            GC[c] = GC.get(c, 0) + 1
    for which, lst in (("n", cur), ("p", prv)):
        for x in lst:
            k = x.get("town") or ""
            c = (x.get("city") or "")[:3]
            if c in TW_COUNTIES:
                C.setdefault(c, {"n": 0, "p": 0})[which] += 1
            if not k:
                continue
            t = T.setdefault(k, {"n": 0, "p": 0, "cats": {}, "top": []})
            t[which] += 1
            if which == "n":
                t["cats"][x["cat"]] = t["cats"].get(x["cat"], 0) + 1
                if x["kind"] == "公司":
                    t["top"].append(x)
    rows = []
    for k, t in T.items():
        lo, la, c, tn = TOWNS[k]
        cats = sorted([kv for kv in t["cats"].items() if kv[0] != "名稱看不出產業"], key=lambda kv: -kv[1])[:3]
        top = sorted(t["top"], key=lambda x: -(x["cap"] or 0))[:5]
        rows.append([c, tn, t["n"], t["p"], cats, t["cats"].get("設計創意", 0), [[x["name"], x["cap"], x["cat"], x["date"]] for x in top],
                     sum(1 for x in cur if x.get("town") == k and x["kind"] == "公司") if gone else None, G.get(k, 0) if gone else None])
    if gone:   # 只有解散、沒有新設的鄉鎮也要列
        for k, g in G.items():
            if k not in T and k in TOWNS:
                lo, la, c, tn = TOWNS[k]
                rows.append([c, tn, 0, 0, [], 0, [], 0, g])
        for c, g in GC.items():
            C.setdefault(c, {"n": 0, "p": 0})["gone"] = g
    rows.sort(key=lambda r: -r[2])
    located = sum(1 for x in cur if x.get("town"))
    write_json(BIZ_TOWNS_PATH, {"month": month, "total": len(cur), "located": located, "counties": C, "towns": rows,
                                "gone_month": gone_k if gone else None, "gone_total": len(gone),
                                "src": "經濟部商業司 公司／商業登記（data.gov.tw），依登記地址歸到鄉鎮市區", "updatedAt": NOW.isoformat()},
               separators=(",", ":"))
    return located


def _brand_cat(name):
    if re.search(r"消防|機電|水電|空調|冷凍|結構|土木|測量|環境工程", name or ""):
        return "不動產營建"
    if re.search(r"生命禮儀|禮儀", name or ""):
        return "生活服務"
    for c, pat in BRAND_CATS:
        if re.search(pat, name or ""):
            return c
    return "名稱看不出產業"


def _roc_date(s):
    s = str(s or "").strip()
    m = re.match(r"^(\d{2,3})(\d{2})(\d{2})$", s)
    return f"{int(m.group(1)) + 1911}-{m.group(2)}-{m.group(3)}" if m else ""


def _gov_dists(ds):
    """data.gov.tw 資料集的各月份下載連結，回傳 [(說明, url)]，新的在後。"""
    j = gjson(f"https://data.gov.tw/api/v2/rest/dataset/{ds}", timeout=40)
    out = []
    for d in (j.get("result") or {}).get("distribution") or []:
        u = d.get("resourceDownloadUrl") or d.get("downloadURL")
        if u:
            out.append((d.get("resourceDescription") or "", u))
    def ym(desc):
        m = re.search(r"(\d{4})年(\d{1,2})月", desc)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    out.sort(key=lambda x: ym(x[0]))
    return out


def _csv_rows(url, timeout=120):
    import csv, io
    b = get(url, timeout=timeout).content
    for enc in ("utf-8-sig", "big5", "cp950"):
        try:
            t = b.decode(enc); break
        except Exception:
            t = None
    return list(csv.DictReader(io.StringIO(t or b.decode("utf-8", "ignore"))))


AW_LOG = DATA / "awards_log.json"


def p_brands():
    errs = []
    months = {}
    for ds, kind, name_k, date_k, addr_k in ((6047, "公司", "公司名稱", "核准設立日期", "公司所在地"), (6668, "商業", "商業名稱", "設立日期", "商業所在地")):
        try:
            dists = _gov_dists(ds)[-2:]
            for desc, u in dists:
                m = re.search(r"(\d{4})年(\d{1,2})月", desc)
                key = f"{m.group(1)}-{int(m.group(2)):02d}" if m else desc
                rows = _csv_rows(u)
                for r in rows:
                    nm = (r.get(name_k) or "").strip()
                    if not nm:
                        continue
                    months.setdefault(key, []).append({"name": nm, "kind": kind, "cap": num(r.get("資本額")), "date": _roc_date(r.get(date_k)),
                                                       "city": ((r.get("縣市名稱") or r.get(addr_k) or "")[:3]).replace("台", "臺"), "cat": _brand_cat(nm),
                                                       "town": _addr_town(r.get(addr_k))})
                time.sleep(0.5)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{kind}: {safe_err(e)}")
    if not months:
        raise RuntimeError("; ".join(errs) or "no data")
    keys = sorted(months)
    cur_k = keys[-1]; prv_k = keys[-2] if len(keys) > 1 else None
    cur, prv = months[cur_k], months.get(prv_k, [])
    def cnt(lst):
        c = {}
        for x in lst:
            c[x["cat"]] = c.get(x["cat"], 0) + 1
        return c
    cc, pc = cnt(cur), cnt(prv)
    cats = []
    for c, _ in BRAND_CATS + [("名稱看不出產業", "")]:
        n_, p_ = cc.get(c, 0), pc.get(c, 0)
        hist_put("brands", c, cur_k, n_)
        if prv_k:
            hist_put("brands", c, prv_k, p_)
        cats.append({"cat": c, "n": n_, "prev": p_, "chg": round((n_ - p_) / p_ * 100, 1) if p_ else None, "spark": hist_get("brands", c, 12)})
    gone, gone_k = [], None
    try:   # 公司解散清冊：最新一個月，依公司所在地歸到鄉鎮（和新設同一個月才拿來相減）
        for desc, u in _gov_dists(6049)[-2:][::-1]:
            m = re.search(r"(\d{4})年(\d{1,2})月", desc)
            k = f"{m.group(1)}-{int(m.group(2)):02d}" if m else ""
            if k and k > cur_k:
                continue
            gone = [{"town": _addr_town(r.get("公司所在地")), "city": (r.get("公司所在地") or "")[:3].replace("台", "臺"), "name": (r.get("公司名稱") or "").strip(),
                     "cap": num(r.get("資本額"))} for r in _csv_rows(u)]
            gone_k = k
            break
    except Exception as e:  # noqa: BLE001
        errs.append(f"解散：{safe_err(e)}")
    try:
        biz_towns(cur_k, cur, prv, gone if gone_k == cur_k else [], gone_k)
    except Exception as e:  # noqa: BLE001
        errs.append(f"biz_towns: {safe_err(e)}")
    peers = sorted([x for x in cur if x["cat"] == "設計創意"], key=lambda x: (-(x["cap"] or 0), x["date"]))[:30]
    big = sorted([x for x in cur if x["kind"] == "公司" and (x["cap"] or 0) >= 5e7], key=lambda x: -(x["cap"] or 0))[:12]
    # 得標排行：累積決標紀錄（滾動 180 天）＋ 決標金額快取
    log_ = {}
    if AW_LOG.exists():
        try:
            log_ = json.loads(AW_LOG.read_text(encoding="utf-8"))
        except Exception:
            log_ = {}
    for it in (RESULTS.get("awards") or {}).get("items", []):
        if it.get("key") and it.get("winner"):
            log_[it["key"]] = {"d": it.get("date"), "w": it.get("winner"), "a": it.get("amount"), "t": it.get("title")}
    cut = (TODAY_TPE - timedelta(days=180)).strftime("%Y%m%d")
    log_ = {k: v for k, v in log_.items() if (v.get("d") or "99999999") >= cut}
    write_json(AW_LOG, log_, separators=(",", ":"))
    try:
        cache = json.loads(AWARD_CACHE.read_text(encoding="utf-8")) if AWARD_CACHE.exists() else {}
    except Exception:
        cache = {}
    board = {}
    for k in set(log_) | set(cache):
        v = log_.get(k) or {}
        c = cache.get(k) or {}
        w = v.get("w") or c.get("winner") or ""
        a = v.get("a") if v.get("a") is not None else c.get("amount")
        for nm in [x.strip() for x in re.split(r"[、,，]", w) if x.strip()]:
            b = board.setdefault(nm, {"name": nm, "n": 0, "amt": 0})
            b["n"] += 1
            b["amt"] += num(a) or 0
    top = sorted(board.values(), key=lambda b: (-b["n"], -b["amt"]))[:10]
    return {"month": cur_k, "prev_month": prv_k, "total": len(cur), "total_prev": len(prv),
            "companies": sum(1 for x in cur if x["kind"] == "公司"), "businesses": sum(1 for x in cur if x["kind"] == "商業"),
            "cats": cats, "peers": peers, "big": big, "board": top, "board_n": len(set(log_) | set(cache)), "errs": errs}


# ---------- 集資雷達：嘖嘖等平台擋爬，改看新聞（爆案）與操盤代理商動態 ----------
CROWD_Q = ['嘖嘖 集資', '嘖嘖 募資', '集資 破百萬 OR 破千萬', '募資 天破百萬 OR 小時破百萬', '群眾募資 突破 OR 達標', '集資 達標',
           'Kickstarter 台灣 募資', 'Kickstarter 台灣團隊 OR 台灣品牌', 'flyingV 募資', '貝殼放大', '挖貝 集資', '群眾集資 趨勢 OR 報告 OR 年報']
CROWD_MUST = re.compile(r"集資|群募|群眾募資|嘖嘖|flyingV|貝殼放大|Kickstarter|挖貝|募資平台|募資計畫|募資專案"
                        r"|募資.{0,8}(破|達標|首日|突破)", re.I)
CROWD_NOISE = re.compile(r"港股|IPO|新股|招股|上市|ETF|彩券|樂透|創投|估值|融資|人民幣|基金|詐|股價|億美元|香港|拉皮|都更|勸募|侵占|不起訴", re.I)
CROWD_SRC_BLOCK = re.compile(r"香港|HKET|on\.cc|東網|文匯|信報|TVB|Now |電台|大公|新華|人民網|中新|環球|央視|觀察者|新浪|搜狐|網易|鳳凰", re.I)
CROWD_PRO = re.compile(r"貝殼放大|挖貝|年報|報告|數據|趨勢|產業|併購|海外|攻略|心法|操盤|排行|總額|累積")


def _crowd_amt(t: str):
    m = re.search(r"\d[\d,]*(?:\.\d+)?\s*(?:億|千萬|百萬|萬)(?:美元|日圓|港元)?", t)
    return m.group(0).replace(" ", "") if m else None


KS_PWL_FEED = "https://www.kickstarter.com/projects/feed.atom"  # 官方 Atom：Projects We Love 新案
KICKTRAQ_HOT = "https://www.kicktraq.com/hot/"  # robots 允許、Crawl-Delay 6；每 3 小時只讀這一頁


def _ks_hot():
    t = get(KICKTRAQ_HOT, headers={"Referer": "https://www.kicktraq.com/"}).text
    out = []
    for blk in re.findall(r'<div class="listentry-mini(?: dark)?"><div class="listentry-mini rank">(.*?)<div class="clear">', t, re.S):
        rank = re.match(r"(\d+)", blk)
        a = re.search(r'<a href="/projects/([^"]+?)/?" title="([^"]+)"', blk)
        if not rank or not a:
            continue
        mv = re.search(r"\(([+-]\d+)\)", blk)
        cat = re.search(r'class="listentry-mini cat">(.*?)</div>', blk)
        out.append({"rank": int(rank.group(1)), "title": html_mod.unescape(a.group(2))[:70],
                    "url": "https://www.kickstarter.com/projects/" + a.group(1).strip("/"),
                    "move": int(mv.group(1)) if mv else None, "new": "title=\"new\"" in blk and not mv,
                    "cat": html_mod.unescape(cat.group(1)).replace(" > ", "／") if cat else ""})
    return out[:10]


def _ks_pwl():
    root = ET.fromstring(get(KS_PWL_FEED).content)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in root.findall("a:entry", ns):
        title = (e.findtext("a:title", "", ns) or "").strip()
        title = re.split(r" by ", title)[0][:70]
        link = e.find("a:link", ns)
        body = html_mod.unescape(e.findtext("a:content", "", ns) or "")
        blurb = re.sub(r"<[^>]+>", " ", body.split("<br />")[-1] if "<br />" in body else body)
        out.append({"title": title, "url": link.get("href") if link is not None else "", "blurb": re.sub(r"\s+", " ", blurb).strip()[:110],
                    "at": _rss_date(e.findtext("a:published", "", ns) or "")})
    out.sort(key=lambda x: x["at"], reverse=True)
    return out[:8]


def p_crowd():
    """集資雷達：嘖嘖等平台擋程式讀取，改看近 60 天報導。專案爆案 vs 平台／操盤方動態依標題分流。"""
    cut = (NOW - timedelta(days=60)).isoformat().replace("+00:00", "Z")
    seen, hot, pro, errs = set(), [], [], []
    for q in CROWD_Q:
        try:
            got = _gnews(q + " when:60d", limit=15)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{q[:12]}: {safe_err(e)}"); continue
        for it in got:
            t = it["title"]
            if not CROWD_MUST.search(t) or CROWD_NOISE.search(t) or CROWD_SRC_BLOCK.search(it.get("source", "")):
                continue
            if it.get("at") and it["at"] < cut:
                continue
            k = re.sub(r"\W", "", t)[:20]
            if k in seen:
                continue
            seen.add(k)
            it["amt"] = _crowd_amt(t)
            project = it["amt"] and re.search(r"破|達標|突破|紀錄|首日|小時|天", t)
            (hot if project or not CROWD_PRO.search(t) else pro).append(it)
        time.sleep(0.4)
    hot.sort(key=lambda x: x.get("at") or "", reverse=True)
    pro.sort(key=lambda x: x.get("at") or "", reverse=True)
    ks_hot, ks_pwl = [], []
    for name, fn in (("Kicktraq", _ks_hot), ("Kickstarter feed", _ks_pwl)):
        try:
            got = fn()
            if name == "Kicktraq":
                ks_hot = got
            else:
                ks_pwl = got
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}")
    if not hot and not pro and not ks_hot and not ks_pwl:
        raise RuntimeError("crowd: nothing " + "; ".join(errs)[:160])
    cats = {}
    for x in ks_hot:
        c = x["cat"].split("／")[0] if x["cat"] else "其他"
        cats[c] = cats.get(c, 0) + 1
    return {"hot": hot[:14], "pro": pro[:10], "ks_hot": ks_hot, "ks_cats": sorted(cats.items(), key=lambda kv: -kv[1]),
            "ks_pwl": ks_pwl, "errs": errs}


# ---------- 注意力流向：電影票房、App Store 台灣免費榜（YouTube／趨勢／維基沿用既有面板） ----------
BOX_CACHE = DATA / "box_cache.json"


def p_attention():
    errs, out = [], {}
    try:
        j = gjson("https://boxofficetw.tfai.org.tw/OpenData/statistic/since2016", timeout=90)
        end = (j.get("End") or "")[:10]
        cut = (datetime.fromisoformat(end) - timedelta(days=70)).date().isoformat() if end else ""
        films = [f for f in j.get("List") or [] if (f.get("ReleaseDate") or "")[:10] >= cut and (f.get("TotalAmounts") or 0) > 0]
        cache = json.loads(BOX_CACHE.read_text(encoding="utf-8")) if BOX_CACHE.exists() else {}
        cache[end] = {f["Name"]: f.get("TotalAmounts") or 0 for f in films}
        keep = sorted(cache)[-6:]
        cache = {k: cache[k] for k in keep}
        write_json(BOX_CACHE, cache, separators=(",", ":"))
        prev = cache.get(keep[-2]) if len(keep) > 1 else None
        rows = []
        for f in films:
            tot = f.get("TotalAmounts") or 0
            gain = (tot - prev[f["Name"]]) if prev and f["Name"] in prev else (tot if prev is not None else None)
            rows.append({"name": f["Name"], "country": f.get("Country"), "release": (f.get("ReleaseDate") or "")[:10], "total": tot,
                         "tickets": f.get("TotalTickets"), "theaters": f.get("TheaterCount"), "week": gain})
        rows.sort(key=lambda r: -(r["week"] if r["week"] is not None else r["total"]))
        out["box"] = {"asOf": end, "weekly": prev is not None, "items": rows[:10]}
    except Exception as e:  # noqa: BLE001
        errs.append(f"票房: {safe_err(e)}")
    try:
        try:
            j = gjson("https://rss.marketingtools.apple.com/api/v2/tw/apps/top-free/25/apps.json", timeout=45)
        except Exception:  # 這個端點偶爾逾時或 502，等一下再試一次
            time.sleep(3)
            j = gjson("https://rss.marketingtools.apple.com/api/v2/tw/apps/top-free/25/apps.json", timeout=45)
        prev = {a["id"]: a["rank"] for a in ((load_prev("attention") or {}).get("apps") or {}).get("items", [])}
        apps = []
        for i, a in enumerate(j["feed"]["results"], 1):
            apps.append({"id": a["id"], "rank": i, "name": a["name"], "dev": a.get("artistName"), "url": a.get("url"),
                         "prev": prev.get(a["id"]), "new": bool(prev) and a["id"] not in prev})
        out["apps"] = {"asOf": j["feed"].get("updated"), "items": apps}
    except Exception as e:  # noqa: BLE001
        errs.append(f"App Store: {safe_err(e)}")
        old = (load_prev("attention") or {}).get("apps")
        if old:
            out["apps"] = old
    if not out:
        raise RuntimeError("; ".join(errs))
    out["errs"] = errs
    return out


# ---------- 消費溫度計：電子發票各行業金額（月）、零售業態客單價 ----------
CONSUME_FOCUS = ["零售業", "餐飲業", "住宿業", "旅行及相關服務業", "運動、娛樂及休閒服務業", "創作及藝術表演業", "個人及家庭用品維修業",
                 "醫療保健業", "教育業", "電信業", "航空運輸業", "陸上運輸業", "不動產經營及相關服務業", "專門設計業", "廣告業及市場研究業", "資訊服務業"]


def _ym_shift(ym, k):
    y, m = int(ym[:4]), int(ym[4:])
    m += k
    while m <= 0:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return f"{y}{m:02d}"


def p_consume():
    rows = _csv_rows("https://dataset.einvoice.nat.gov.tw/ods/portal/ODS303W/download/0DBDAF6E-5E44-49A8-8528-E22648B2F32E/17/4A1A0DA1-9C2B-4871-9B49-B742136B052D/0/?fileType=csv", timeout=180)
    agg = {}
    for r in rows:
        k = (r.get("行業別") or "").strip()
        ym = (r.get("發票年月") or "").strip()
        a = num(r.get("電子發票金額"))
        if not k or not ym or a is None:
            continue
        agg.setdefault(k, {}).setdefault(ym, 0.0)
        agg[k][ym] += a
    months = sorted({ym for v in agg.values() for ym in v})
    if not months:
        raise RuntimeError("電子發票資料空白")
    last = months[-1]
    def item(k):
        s = agg.get(k) or {}
        cur, yo, mo = s.get(last), s.get(_ym_shift(last, -12)), s.get(_ym_shift(last, -1))
        spark = [round(s.get(_ym_shift(last, -i), 0) / 1e8, 2) for i in range(12, -1, -1)]
        return {"name": k, "amt": cur, "yoy": round((cur / yo - 1) * 100, 1) if cur and yo else None,
                "mom": round((cur / mo - 1) * 100, 1) if cur and mo else None, "spark": spark}
    write_json(DATA / "consume_series.json", {"last": last, "s": {k: {m: round(v / 1e6, 1) for m, v in s.items() if m >= _ym_shift(last, -27)} for k, s in agg.items()}}, separators=(",", ":"))   # 各行業發票金額（百萬元），給「台灣內需產業」用
    focus = [item(k) for k in CONSUME_FOCUS if k in agg]
    allind = sorted([item(k) for k in agg], key=lambda x: -(x["yoy"] if x["yoy"] is not None else -999))
    # 製造、批發、工程等 B2B 行業的發票受大單影響大，年增常是幾倍，不適合當消費訊號
    movers = [x for x in allind if x["yoy"] is not None and (x["amt"] or 0) > 1e9 and not re.search(r"製造|批發|工程|礦|金融|證券|保險|電力|燃氣|用水|廢棄物|污染|公共行政|機械|維修及安裝|企業總管理|倉儲|未分類", x["name"])]
    retail = []
    try:
        rr = _csv_rows("https://dataset.einvoice.nat.gov.tw/ods/portal/ODS303W/download/3886F055-EB77-4DF9-98E2-F3F49A7D3434/1/6E5DA78C-2586-4CBE-B73D-65B80F67AE2A/0/?fileType=csv", timeout=120)
        tk = {}
        for r in rr:
            k, ym = r.get("行業名稱"), r.get("發票年月")
            c, a = num(r.get("平均開立張數")), num(r.get("平均開立金額"))
            if k and ym and c and a:
                t = tk.setdefault(k, {}).setdefault(ym, [0.0, 0.0])
                t[0] += a; t[1] += c
        lm = max(ym for v in tk.values() for ym in v)
        for k, v in tk.items():
            cur = v.get(lm); yo = v.get(_ym_shift(lm, -12))
            ct = cur[0] / cur[1] if cur and cur[1] else None
            cy = yo[0] / yo[1] if yo and yo[1] else None
            retail.append({"name": k, "ticket": round(ct) if ct else None, "yoy": round((ct / cy - 1) * 100, 1) if ct and cy else None,
                           "spark": [round(v[_ym_shift(lm, -i)][0] / v[_ym_shift(lm, -i)][1]) if v.get(_ym_shift(lm, -i)) and v[_ym_shift(lm, -i)][1] else None for i in range(12, -1, -1)]})
        retail.sort(key=lambda x: -(x["ticket"] or 0))
        retail_m = lm
    except Exception as e:  # noqa: BLE001
        retail_m = None; log("consume retail", e)
    return {"month": f"{last[:4]}-{last[4:]}", "focus": focus, "up": movers[:6], "down": movers[-6:][::-1],
            "retail": retail, "retail_month": f"{retail_m[:4]}-{retail_m[4:]}" if retail_m else None}



# ========== 錢往哪走、哪裡會先斷：信用利差、美國政策源頭、台灣出口結構、企業壓力、全球物流 ==========
CREDIT = [("BAMLH0A0HYM2", "高收益債", "信用最差的一群公司借錢要多付多少"), ("BAMLH0A3HYC", "CCC 級", "高收益債裡最弱的一段，通常最先動"),
          ("BAMLC0A0CM", "投資級", "體質好的公司，動得慢；一起擴大才是真的緊")]


def _pctile(xs, v):
    return round(100 * sum(1 for x in xs if x <= v) / len(xs)) if xs else None


def p_credit():
    """美國公司債利差（ICE BofA，經 FRED）。ICE 授權不得重製數值：網站只放「在近 3 年的第幾百分位」與狀態，原始數字不存、不輸出。"""
    if not FRED_KEY:
        raise RuntimeError("no FRED_API_KEY")
    rows, errs, alert = [], [], None
    for sid, name, what in CREDIT:
        try:
            pairs = fred(sid, n=1000); obs = [v for _, v in pairs]
            ds = [pairs[-1][0]] if pairs else []
            if len(obs) < 200:
                raise RuntimeError("太短")
            p_now = _pctile(obs, obs[-1]); p20 = _pctile(obs, obs[-21]); p60 = _pctile(obs, obs[-61])
            trend = [_pctile(obs, x) for x in obs[-120:][::3]]
            d20 = obs[-1] - obs[-21]; d5 = obs[-1] - obs[-6]   # 只在程式裡判斷用，不輸出
            st = ("壓力大" if p_now >= 90 else "偏緊" if p_now >= 70 else "正常" if p_now >= 30 else "很鬆")
            fast = (sid != "BAMLC0A0CM" and (d20 >= 0.75 or d5 >= 0.4)) or (sid == "BAMLC0A0CM" and (d20 >= 0.3 or d5 >= 0.15))
            if fast and alert is None:
                alert = {"sid": sid, "name": name, "date": ds[0] if ds else "", "p": p_now, "p20": p20}
            rows.append({"id": sid, "name": name, "what": what, "pct": p_now, "pct20": p20, "pct60": p60, "state": st, "fast": fast,
                         "trend": trend, "asof": ds[0] if ds else "", "n_years": round(len(obs) / 252, 1)})
            hist_put("credit_pct", sid, ds[0] if ds else TODAY_TPE.isoformat(), p_now)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}")
    if not rows:
        raise RuntimeError("credit: " + "; ".join(errs))
    hy = next((r for r in rows if r["id"] == "BAMLH0A0HYM2"), rows[0])
    ig = next((r for r in rows if r["id"] == "BAMLC0A0CM"), None)
    if alert:
        verdict, tone = f"{alert['name']}利差短時間快速擴大（百分位 {alert['p20']} → {alert['p']}）", "red"
    elif hy["pct"] >= 70 and ig and ig["pct"] >= 70:
        verdict, tone = "高收益和投資級一起偏寬：資金在避險，不只是個別公司出事", "red"
    elif hy["pct"] - hy["pct20"] >= 25:
        verdict, tone = "高收益債利差這個月明顯往上，先看 CCC 級是不是一起動", "amber"
    elif hy["pct"] <= 20:
        verdict, tone = "利差在 3 年低檔：市場願意借錢給體質差的公司，風險被定價得很便宜", "green"
    else:
        verdict, tone = "利差在正常區間，債市沒有在防守", "green"
    return {"rows": rows, "verdict": verdict, "tone": tone, "alert": alert, "errs": errs,
            "src": "ICE BofA 美國公司債選擇權調整利差（經 FRED）；依 ICE 授權只顯示近 3 年百分位，不顯示原始數值"}


# ---------- 美國政策源頭：Federal Register（USTR、商務部 BIS／ITA）＋ USTR 新聞稿 ＋ 國會涉台法案 ----------
CONGRESS_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()
CONGRESS_ON = True   # 國會涉台法案：2026-10-16 Vin 核准
CONGRESS_CACHE = DATA / "congress_bills.json"
CG_TW = re.compile(r"Taiwan", re.I)
CG_TECH = re.compile(r"\bsemiconductors?\b|\bchips?\b|\bCHIPS\b|export control", re.I)
CG_NOISE = re.compile(r"potato chip|chocolate chip|wood chip", re.I)
CG_CN = re.compile(r"\bChina\b|\bChinese\b|People's Republic", re.I)
CG_CN2 = re.compile(r"\bAI\b|artificial intelligence|\bchips?\b|semiconductor|tariff|export|trade|technolog|supply chain", re.I)
USP_AG = [("trade-representative-office-of-united-states", "USTR"), ("industry-and-security-bureau", "BIS"), ("international-trade-administration", "ITA")]
USP_KW = re.compile(r"Taiwan|semiconductor|chip|Section 232|Section 301|tariff|export control|Entity List|Mexico|USMCA|China|PRC|wafer|integrated circuit|server|artificial intelligence|AI diffusion", re.I)
USP_HOT = re.compile(r"Taiwan|semiconductor|wafer|integrated circuit|Section 232|Entity List|Mexico|USMCA", re.I)
USP_NOISE = re.compile(r"Information Collection|Sunshine Act|Privacy Act|Paperwork Reduction|Agency Information|Meeting of the|Advisory Committee", re.I)


def p_uspolicy():
    items, errs = [], []
    for ag, short in USP_AG:
        try:
            j = gjson("https://www.federalregister.gov/api/v1/documents.json",
                      params={"conditions[agencies][]": ag, "per_page": 60, "order": "newest",
                              "fields[]": ["title", "publication_date", "type", "abstract", "html_url", "document_number"]}, timeout=40)
            for d in j.get("results") or []:
                t, ab = d.get("title") or "", d.get("abstract") or ""
                if USP_NOISE.search(t) or not (USP_HOT if short == "ITA" else USP_KW).search(t + " " + ab):   # ITA 每天幾十件反傾銷，只留跟台灣、半導體、墨西哥有關的
                    continue
                kind = {"Rule": "規則", "Proposed Rule": "草案", "Notice": "公告", "Presidential Document": "總統文件"}.get(d.get("type"), d.get("type") or "")
                items.append({"src": short, "kind": kind, "title": t[:220], "date": d.get("publication_date"), "url": d.get("html_url"),
                              "hot": bool(USP_HOT.search(t + " " + ab)), "tw": bool(re.search(r"Taiwan", t + " " + ab, re.I))})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{short}: {safe_err(e)}")
    try:
        for it in _rss_items(get("https://ustr.gov/rss.xml", timeout=40).content)[:20]:
            t = it["title"]
            items.append({"src": "USTR 新聞稿", "kind": "新聞稿", "title": t[:220], "date": (it.get("at") or "")[:10], "url": it["url"],
                          "hot": bool(USP_HOT.search(t + " " + it.get("desc", ""))), "tw": bool(re.search(r"Taiwan", t + " " + it.get("desc", ""), re.I))})
    except Exception as e:  # noqa: BLE001
        errs.append("USTR 新聞稿: " + safe_err(e))
    bills = []
    if CONGRESS_KEY and CONGRESS_ON:
        try:   # 每輪抓近 2 天有更新的法案，標題比對；比對到的存進快取，之後每天跟著它的最新動作
            cache = json.loads(CONGRESS_CACHE.read_text(encoding="utf-8")) if CONGRESS_CACHE.exists() else {}
            got, off = [], 0
            back, cap = (2, 1500) if cache else (30, 3500)   # 第一次：往回補 30 天，之後每輪只看近 2 天
            while off < cap:
                j = gjson("https://api.congress.gov/v3/bill", params={"api_key": CONGRESS_KEY, "format": "json", "limit": 250, "offset": off, "sort": "updateDate desc",
                                                                      "fromDateTime": (NOW - timedelta(days=back)).strftime("%Y-%m-%dT00:00:00Z"), "toDateTime": NOW.strftime("%Y-%m-%dT%H:%M:%SZ")}, timeout=40)
                bs = j.get("bills") or []; got += bs
                if len(bs) < 250:
                    break
                off += 250
            for b in got:
                t = b.get("title") or ""
                tw = bool(CG_TW.search(t)); tech = bool(CG_TECH.search(t)) and not CG_NOISE.search(t); cn = bool(CG_CN.search(t) and CG_CN2.search(t))
                if not (tw or tech or cn) or int(b.get("congress") or 0) < 119:
                    continue
                k = f"{b.get('congress')}-{b.get('type')}-{b.get('number')}"; la = b.get("latestAction") or {}
                ch = "house" if str(b.get("originChamberCode") or b.get("type", "")).upper().startswith("H") else "senate"
                kind = {"HR": "眾院法案", "S": "參院法案", "HRES": "眾院決議", "SRES": "參院決議", "HCONRES": "共同決議", "SCONRES": "共同決議", "HJRES": "聯合決議", "SJRES": "聯合決議"}.get(str(b.get("type")).upper(), b.get("type"))
                tp = {"HR": "house-bill", "S": "senate-bill", "HRES": "house-resolution", "SRES": "senate-resolution", "HCONRES": "house-concurrent-resolution",
                      "SCONRES": "senate-concurrent-resolution", "HJRES": "house-joint-resolution", "SJRES": "senate-joint-resolution"}.get(str(b.get("type")).upper(), ch + "-bill")
                old = cache.get(k) or {}
                cache[k] = {"src": "國會", "kind": f"{kind} {b.get('number')}", "title": t[:220], "date": la.get("actionDate") or "", "action": (la.get("text") or "")[:200],
                            "url": f"https://www.congress.gov/bill/{b.get('congress')}th-congress/{tp}/{b.get('number')}", "tw": tw, "hot": tw or tech,
                            "first": old.get("first") or TODAY_TPE.isoformat(), "moved": (la.get("actionDate") or "") != old.get("date") and bool(old)}
            cut = (TODAY_TPE - timedelta(days=365)).isoformat()
            cache = {k: v for k, v in cache.items() if (v.get("date") or "") >= cut or v.get("tw")}
            write_json(CONGRESS_CACHE, cache)
            m30 = (TODAY_TPE - timedelta(days=30)).isoformat()
            bills = sorted(cache.values(), key=lambda x: (not x["tw"], (x.get("date") or "") < m30, -(int((x.get("date") or "0000-00-00").replace("-", "")))))
            for b in bills:
                b["active"] = (b.get("date") or "") >= m30; b["id"] = b["url"].rsplit("/", 2)[-2] + "-" + b["url"].rsplit("/", 1)[-1]
        except Exception as e:  # noqa: BLE001
            errs.append("國會: " + safe_err(e))
    items.sort(key=lambda x: x["date"] or "", reverse=True)
    items = items[:40]
    zh = _zh_translate([x["title"] for x in items + bills] + [x.get("action", "") for x in bills if x.get("action")], kind="美國政府公告或法案標題")
    for x in items + bills:
        x["zh"] = zh.get(x["title"], "")
        if x.get("action"):
            x["action_zh"] = zh.get(x["action"], "")
    wk = (TODAY_TPE - timedelta(days=7)).isoformat()
    return {"items": items, "bills": bills[:20], "n_week": sum(1 for x in items if (x["date"] or "") >= wk), "n_hot_week": sum(1 for x in items if x["hot"] and (x["date"] or "") >= wk),
            "congress": bool(CONGRESS_KEY and CONGRESS_ON), "errs": errs[:5],
            "src": "Federal Register API（USTR、商務部 BIS、ITA，依關鍵字篩）、USTR 新聞稿 RSS" + ("、Congress.gov API" if CONGRESS_KEY and CONGRESS_ON else "")}


# ---------- 台灣出口結構：財政部統計資料庫（對六大市場×貨品，月資料）＋ 國別總表（墨西哥、歐洲） ----------
EXP_MKT = [("fld2", "美國"), ("fld1", "中國大陸及香港"), ("fld6", "東協"), ("fld3", "日本"), ("fld4", "南韓"), ("fld5", "德國")]
MOF_Q = "https://web02.mof.gov.tw/njswww/webMain.aspx?sys=220&ym={ym}&kind=21&type=4&funid={fid}&cycle=41&outmode=12&compmode=00&outkind={ok}&{extra}&utf=1"


def _mof_rows(url):
    t = get(url, timeout=60).content.decode("utf-8-sig", "replace")
    rows = list(csv.reader(io.StringIO(t)))
    return rows[0], [r for r in rows[1:] if r and re.match(r"\d+年\s*\d+月", r[0].strip())]


def _roc_ym(s):   # "115年 9月" → "2026-09"
    m = re.match(r"(\d+)年\s*(\d+)月", s.strip())
    return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}" if m else None


def _yoy(cur, prev):
    return round((cur / prev - 1) * 100, 1) if cur and prev else None


def p_exports():
    errs, mkts, month = [], [], None
    ym0 = f"{TODAY_TPE.year - 1911 - 2}00"
    for fld, name in EXP_MKT:
        try:
            head, rows = _mof_rows(MOF_Q.format(ym=ym0, fid="op8201", ok=12, extra=f"{fld}=1&codspc0=0,20,"))
            ser = {_roc_ym(r[0]): [num(x.replace(",", "")) for x in r[1:]] for r in rows}
            ks = sorted(k for k in ser if k)
            last = ks[-1]; month = max(month or "", last)
            ly = f"{int(last[:4]) - 1}{last[4:]}"
            tot = lambda k: (ser.get(k) or [None])[0]
            i16 = next(i for i, h in enumerate(head[1:]) if h.startswith("16."))
            m16 = lambda k: (ser.get(k) or [None] * 30)[i16]
            k3 = ks[-3:]; k3l = [f"{int(k[:4]) - 1}{k[4:]}" for k in k3]
            s3, s3l = sum(tot(k) or 0 for k in k3), sum(tot(k) or 0 for k in k3l)
            for k in ks:
                hist_put("exports", name, k, round((tot(k) or 0) / 1000, 1))
            mkts.append({"name": name, "month": last, "v": round(tot(last) / 1e5, 1), "yoy": _yoy(tot(last), tot(ly)), "yoy3": _yoy(s3, s3l),
                         "ee_share": round(100 * m16(last) / tot(last), 1) if m16(last) and tot(last) else None, "ee_yoy": _yoy(m16(last), m16(ly)),
                         "nonee_yoy3": _yoy(sum((tot(k) or 0) - (m16(k) or 0) for k in k3), sum((tot(k) or 0) - (m16(k) or 0) for k in k3l)),   # 非機電（塑化、金屬、紡織…）：對中港這一項當中國內需的外部代理
                         "spark": [round((tot(k) or 0) / 1e5, 1) for k in ks[-13:]]})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}")
    goods, nonel = [], None
    try:
        head, rows = _mof_rows(MOF_Q.format(ym=ym0, fid="i8121", ok=1, extra="fld0=1&codlst0=1101111010100011110111100111110110100"))
        ser = {_roc_ym(r[0]): [num(x.replace(",", "")) for x in r[1:]] for r in rows}
        ks = sorted(k for k in ser if k); last = ks[-1]; ly = f"{int(last[:4]) - 1}{last[4:]}"
        names = [re.sub(r"^\(?\d+[.)]\s*", "", re.sub(r"^.*?/\s*", "", h).strip()) for h in head[1:]]
        for want, label in (("電子零組件", "電子零組件"), ("資通與視聽產品", "資通與視聽"), ("機械", "機械"), ("基本金屬及其製品", "基本金屬"), ("塑膠、橡膠及其製品", "塑橡膠")):
            i = next((i for i, n in enumerate(names) if n == want), None)
            if i is None:
                continue
            cur, prv = ser[last][i], (ser.get(ly) or [None] * 60)[i]
            k3 = ks[-3:]; s3 = sum((ser[k][i] or 0) for k in k3); s3l = sum(((ser.get(f"{int(k[:4]) - 1}{k[4:]}") or [0] * 60)[i] or 0) for k in k3)
            goods.append({"name": label, "month": last, "v": round(cur / 100, 1) if cur else None, "yoy": _yoy(cur, prv), "yoy3": _yoy(s3, s3l),
                          "share": round(100 * cur / ser[last][0], 1) if cur and ser[last][0] else None, "spark": [round((ser[k][i] or 0) / 100, 1) for k in ks[-13:]]})
            for k in ks:
                hist_put("exports_goods", label, k, round((ser[k][i] or 0) / 1e3, 2))
        ie = [next((i for i, n in enumerate(names) if n == w), None) for w in ("電子零組件", "資通與視聽產品")]
        if None not in ie:   # 非電子出口＝總出口扣掉電子零組件、資通與視聽（論點「非 AI 經濟偏弱」用）
            ne = lambda k: (ser.get(k) or [None])[0] and ser[k][0] - sum((ser[k][i] or 0) for i in ie)
            k3 = ks[-3:]; s3 = sum(ne(k) or 0 for k in k3); s3l = sum(ne(f"{int(k[:4]) - 1}{k[4:]}") or 0 for k in k3)
            nonel = {"month": last, "v": round(ne(last) / 100, 1) if ne(last) else None, "yoy": _yoy(ne(last), ne(ly)), "yoy3": _yoy(s3, s3l),
                     "share": round(100 * ne(last) / ser[last][0], 1) if ne(last) else None, "spark": [round((ne(k) or 0) / 100, 1) for k in ks[-13:]]}
    except Exception as e:  # noqa: BLE001
        errs.append("主要貨品: " + safe_err(e))
    extra = []
    try:   # 國別總表（開放資料，通常晚 2～3 個月）：墨西哥、歐洲、印度、越南
        b_ = get("https://service.mof.gov.tw/public/data/statistic/trade/u2010ex.csv", timeout=60).content
        try:
            t = b_.decode("utf-8-sig")
        except UnicodeDecodeError:
            t = b_.decode("cp950", "replace")
        rows = list(csv.reader(io.StringIO(t))); head = [re.sub(r"\(千元\)", "", h).strip() for h in rows[0]]
        mrows = [r for r in rows[1:] if r and re.match(r"\d{4}年\d+月", r[0])]
        ym = lambda s: (lambda m: f"{m.group(1)}-{int(m.group(2)):02d}")(re.match(r"(\d{4})年(\d+)月", s))
        ser = {ym(r[0]): r for r in mrows}; ks = sorted(ser); last = ks[-1]; ly = f"{int(last[:4]) - 1}{last[4:]}"
        for c in ("墨西哥", "歐洲", "越南", "印度", "加拿大"):
            if c not in head:
                continue
            i = head.index(c); v = lambda k, i=i: (lambda r: num(str(r[i]).replace(",", "")) if r and i < len(r) else None)(ser.get(k))
            k3 = ks[-3:]; s3 = sum(v(k) or 0 for k in k3); s3l = sum(v(f"{int(k[:4]) - 1}{k[4:]}") or 0 for k in k3)
            extra.append({"name": c, "month": last, "v": round(v(last) / 1e5, 1) if v(last) else None, "yoy": _yoy(v(last), v(ly)), "yoy3": _yoy(s3, s3l),
                          "spark": [round((v(k) or 0) / 1e5, 1) for k in ks[-13:]]})
            for k in ks[-36:]:
                hist_put("exports", c, k, round((v(k) or 0) / 1e3, 1))
    except Exception as e:  # noqa: BLE001
        errs.append("國別總表: " + safe_err(e))
    if not mkts and not goods:
        raise RuntimeError("exports: " + "; ".join(errs))
    us = next((m for m in mkts if m["name"] == "美國"), None); cn = next((m for m in mkts if m["name"] == "中國大陸及香港"), None)
    note = ""
    if us and cn and us["v"] and cn["v"]:
        note = f"對美出口是對中港的 {us['v'] / cn['v']:.1f} 倍" if us["v"] > cn["v"] else f"對中港出口仍是對美的 {cn['v'] / us['v']:.1f} 倍"
    return {"month": month, "unit": "億美元", "markets": mkts, "goods": goods, "nonel": nonel, "extra": extra, "note": note, "errs": errs[:5],
            "src": "財政部統計資料庫（出口按國家×主要貨品、出口按主要貨品）、財政部進出口貿易值國別總表（開放資料，較晚更新）"}


# ---------- 誰在擴張（勞動硬數據，克強式）：勞保投保人數（月）、職位空缺（季）、積欠工資墊償（月），勞動部統計月報 xlsx ----------
# 2026-11 拿掉 104 後的替代：不看求職網刊登，看真的有在上班、有投保的人和官方調查的職缺
MOL_MON = "https://statdb.mol.gov.tw/html/mon/{}.xlsx"
_XM = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _xlsx_rows(b: bytes):
    """最小的 xlsx 讀取（不用 openpyxl）：第一張工作表 → [{欄字母: 字串}]。"""
    z = zipfile.ZipFile(io.BytesIO(b))
    ss = []
    if "xl/sharedStrings.xml" in z.namelist():
        ss = ["".join(t.text or "" for t in si.iter(_XM + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(_XM + "si")]
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    rows = []
    for r in ET.fromstring(z.read(sheet)).iter(_XM + "row"):
        d = {}
        for c in r.findall(_XM + "c"):
            v = c.find(_XM + "v")
            x = v.text if v is not None else ""
            if c.get("t") == "s" and x:
                x = ss[int(x)]
            d[re.sub(r"\d", "", c.get("r"))] = x or ""
        rows.append(d)
    return rows


_nz = lambda s: re.sub(r"[\s　]+", "", str(s or "")).replace("；強制性社會安全", "")


def _mol_ym_rows(rows, col_a="A"):
    """月報的列標籤：「114年底」「8月底」「115年3月底」「115年」「  8月」→ 依序帶出年份，回傳 [(YYYY-MM, row)]；年度彙總列略過。"""
    out, yr = [], None
    for d in rows:
        lab = _nz(d.get(col_a))
        m = re.match(r"^(\d{2,3})年(?:底)?$", lab)
        if m:
            yr = int(m.group(1)) + 1911; continue
        m = re.match(r"^(?:(\d{2,3})年)?(\d{1,2})月(?:底)?$", lab)
        if m:
            if m.group(1):
                yr = int(m.group(1)) + 1911
            if yr:
                out.append((f"{yr}-{int(m.group(2)):02d}", d))
    return out


def _mol_heads(rows, must):
    """找到含 must 的表頭列，回傳 {欄字母: 行業名}（同一列有兩段表也一起收）。"""
    for d in rows:
        if any(must in _nz(v) for v in d.values()):
            return {k: _nz(v) for k, v in d.items() if _nz(v) and not _nz(v).startswith("年月底別")}
    return {}


def _col_next(c):
    n = 0
    for ch in c:
        n = n * 26 + ord(ch) - 64
    n += 1
    s = ""
    while n:
        n, r = divmod(n - 1, 26); s = chr(65 + r) + s
    return s


def p_labor():
    errs = []
    # 1) 勞保投保人數－按行業（表 6-1）：最近 13 個月的月底人數
    ins_rows = _xlsx_rows(get(MOL_MON.format("26010"), timeout=60).content)
    heads = _mol_heads(ins_rows, "總計")
    ym = _mol_ym_rows(ins_rows)
    if len(ym) < 13:
        raise RuntimeError(f"labor: 投保表只有 {len(ym)} 個月")
    ins = {}   # 行業 → {YYYY-MM: 人數}
    for col, name in heads.items():
        pc = _col_next(col)   # 人數在「單位數」的下一欄
        for k, d in ym:
            v = num(d.get(pc))
            if v:
                ins.setdefault(name, {})[k] = v
    last = max(k for k, _ in ym)
    prev = sorted(k for k, _ in ym)[-2]
    ly = f"{int(last[:4]) - 1}{last[4:]}"
    pct = lambda a, b: round((a / b - 1) * 100, 2) if a and b else None
    for name, s in ins.items():
        for k, v in s.items():
            hist_put("labor_ins", name, k, v)
    # 2) 職位空缺－按行業（表 2-12，每季）
    vac, vac_rate, vlast, vly = {}, {}, None, None
    try:
        vr = _xlsx_rows(get(MOL_MON.format("22120"), timeout=60).content)
        vh = _mol_heads(vr, "總計")
        vym = _mol_ym_rows(vr)
        for col, name in vh.items():
            rc = _col_next(col)
            for k, d in vym:
                v = num(d.get(col))
                if v is not None:
                    vac.setdefault(name, {})[k] = v
                    vac_rate.setdefault(name, {})[k] = num(d.get(rc))
        vlast = max(k for k, _ in vym)
        vly = f"{int(vlast[:4]) - 1}{vlast[4:]}"
        for name, s in vac.items():
            for k, v in s.items():
                hist_put("labor_vac", name, k, v)
    except Exception as e:  # noqa: BLE001
        errs.append("職位空缺: " + safe_err(e))
    rows = []
    for name, s in ins.items():
        if name == "總計":
            continue
        v_s, r_s = vac.get(name) or {}, vac_rate.get(name) or {}
        iy, im = pct(s.get(last), s.get(ly)), pct(s.get(last), s.get(prev))
        vy = pct(v_s.get(vlast), v_s.get(vly)) if vlast else None
        if iy is None:
            verdict = ""
        elif vy is not None and iy > 1 and vy > 5:
            verdict = "擴張"
        elif vy is not None and vy > 10 and iy <= 0.5:
            verdict = "缺工"        # 職缺變多、人卻沒增加：招不到人
        elif iy < -1 and (vy is None or vy < -5):
            verdict = "收縮"
        elif iy > 1:
            verdict = "加人"
        elif iy < -1:
            verdict = "減人"
        else:
            verdict = "持平"
        rows.append({"name": name, "ins": s.get(last), "ins_yoy": iy, "ins_mom": im,
                     "spark": [s[k] for k in sorted(s)][-13:], "vac": v_s.get(vlast), "vac_yoy": vy, "vac_rate": r_s.get(vlast), "verdict": verdict})
    rows.sort(key=lambda r: -(r["ins_yoy"] if r["ins_yoy"] is not None else -99))
    tot, vt = ins.get("總計") or {}, vac.get("總計") or {}
    total = {"ins": tot.get(last), "ins_yoy": pct(tot.get(last), tot.get(ly)), "ins_mom": pct(tot.get(last), tot.get(prev)),
             "spark": [tot[k] for k in sorted(tot)][-13:], "vac": vt.get(vlast) if vlast else None,
             "vac_yoy": pct(vt.get(vlast), vt.get(vly)) if vlast else None, "vac_rate": (vac_rate.get("總計") or {}).get(vlast) if vlast else None,
             "vac_series": [[k, vt[k]] for k in sorted(vt)][-12:]}
    # 3) 積欠工資墊償（表 4-4，每月）：公司付不出薪水、基金先墊付
    arrears = None
    try:
        ar_raw = _xlsx_rows(get(MOL_MON.format("24040"), timeout=60).content)
        ar = _mol_ym_rows(ar_raw)
        offi = {}   # 表上官方算好的比較（%）：本月與上年同月、本年累計與上年同期
        for d in ar_raw:
            lab = _nz(d.get("A"))
            if lab.startswith("本月與上年同月比較"):
                offi["yoy"] = num(d.get("D"))
            elif lab.startswith("本年累計與上年同期比較"):
                offi["ytd_yoy"] = num(d.get("D"))
        ser = {k: {"units": num(d.get("C")), "persons": num(d.get("D")), "amt": num(d.get("E"))} for k, d in ar if num(d.get("D")) is not None}
        for k, v in ser.items():
            hist_put("labor_arrears", "persons", k, v["persons"]); hist_put("labor_arrears", "units", k, v["units"])
        h = dict(HISTORY.get("labor_arrears", {}).get("persons", []))   # 表上只有最近 13 個月；累積歷史才能比更早
        am = max(ser)
        aly = f"{int(am[:4]) - 1}{am[4:]}"
        ytd = sum((ser.get(f"{am[:4]}-{m:02d}") or {}).get("persons") or 0 for m in range(1, int(am[5:]) + 1))
        yoy = offi.get("yoy") if offi.get("yoy") is not None else pct(ser[am]["persons"], (ser.get(aly) or {}).get("persons") or h.get(aly))
        arrears = {"month": am, **ser[am], "yoy": yoy, "ytd": ytd, "ytd_yoy": offi.get("ytd_yoy"),
                   "series": [[k, ser[k]["persons"], ser[k]["units"]] for k in sorted(ser)][-13:]}
    except Exception as e:  # noqa: BLE001
        errs.append("積欠工資墊償: " + safe_err(e))
    cnt = {}
    for r in rows:
        cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
    return {"asof_ins": last, "asof_vac": vlast, "total": total, "rows": rows, "verdicts": cnt, "arrears": arrears, "errs": errs,
            "src": "勞動部統計月報：表 6-1 勞保投保人數（按行業）、表 2-12 廠商職位空缺（每季）、表 4-4 積欠工資墊償"}


# ---------- 保險流向：人在買什麼保險（壽險公會月報）、保險公司把風險分給誰（保發中心年報、觀測站季報） ----------
TII_API = "https://openapi.tii.org.tw/TIIOPENDATA/API/CSV_EXPORT?TableID="
_RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _col_i(c):
    n = 0
    for ch in c:
        n = n * 26 + ord(ch) - 64
    return n


def _xlsx_book(b: bytes):
    """xlsx 全部工作表 → {表名: [{欄字母: 字串}]}（_xlsx_rows 只讀第一張）。"""
    z = zipfile.ZipFile(io.BytesIO(b))
    ss = []
    if "xl/sharedStrings.xml" in z.namelist():
        ss = ["".join(t.text or "" for t in si.iter(_XM + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(_XM + "si")]
    rid = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    out = {}
    for sh in ET.fromstring(z.read("xl/workbook.xml")).iter(_XM + "sheet"):
        t = rid.get(sh.get(_RID)) or ""
        path = t.lstrip("/") if t.startswith("/") else "xl/" + t
        if path not in z.namelist():
            continue
        rows = []
        for r in ET.fromstring(z.read(path)).iter(_XM + "row"):
            d = {}
            for c in r.findall(_XM + "c"):
                if c.get("t") == "inlineStr":
                    x = "".join(t.text or "" for t in c.iter(_XM + "t"))
                else:
                    v = c.find(_XM + "v")
                    x = v.text if v is not None else ""
                    if c.get("t") == "s" and x:
                        x = ss[int(x)]
                d[re.sub(r"\d", "", c.get("r"))] = x or ""
            rows.append(d)
        out[sh.get("name")] = rows
    return out


_LIA_ROW = re.compile(r"^(?:(\S.*?)\s+)?(傳統型|投資型|小\s*計|總\s*計)\s+(-?[\d,]+)\s+(-?[\d,]+)\s+(-?[\d.]+)\s*$")


def _lia_table(block):
    """壽險公會業績統計的表格（pypdf 抽出的文字）：{分組: {傳統型/投資型/小計/總計: [今年累計, 去年同期, 成長率]}}。"""
    out, grp = {}, None
    for ln in block.splitlines():
        s = ln.strip()
        if not s:
            continue
        m = _LIA_ROW.match(s)
        if m:
            g = re.sub(r"\s+", "", m.group(1)) if m.group(1) else grp
            if m.group(1):
                grp = g
            out.setdefault(g or "", {})[re.sub(r"\s+", "", m.group(2))] = [num(m.group(3)), num(m.group(4)), num(m.group(5))]
        elif re.fullmatch(r"[一-鿿 ]{2,6}", s):
            grp = re.sub(r"\s+", "", s)
    return out


def _lia_parse(txt):
    m = re.search(r"(\d{3})\s*年\s*1\s*[~～\-－]\s*(\d{1,2})\s*月\s*壽險業?績統計", txt)
    if not m:
        raise RuntimeError("壽險公會月報：找不到期間")
    ym = f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}"
    parts = re.split(r"保費收入統計表\s*（含非保險合約）", txt, maxsplit=1)
    core, incl = parts[0], (parts[1] if len(parts) > 1 else "")

    def seg(s, a, b=None):
        if a not in s:
            return ""
        s = s.split(a, 1)[1]
        return s.split(b, 1)[0] if b else s
    t1 = _lia_table(seg(core, "保費收入統計表", "各險別"))
    t2 = _lia_table(seg(core, "各險別初年度保費收入統計表", "綜觀"))
    if not t1.get("初年度") or not t2:
        raise RuntimeError("壽險公會月報：表格解析失敗")
    ch, chp = {}, {}
    for ln in seg(core, "來源別統計表", "").splitlines():
        r = re.match(r"^\s*(保費收入|個人壽險|個人年金|投資型保險|個人傷害、健康)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)", ln)
        if r:
            ch[r.group(1)] = [num(r.group(i)) for i in range(2, 6)]
    i1 = _lia_table(incl.split("各險別", 1)[0]) if incl else {}
    i2 = _lia_table(seg(incl, "各險別初年度保費收入統計表", "")) if incl else {}
    fy = t1["初年度"]
    # 自我驗算：公會改版面時數字可能錯位。傳統型＋投資型要等於小計、各險別加總要等於初年度小計，不符就整份不用（沿用上次）
    for a, b in ((fy.get("傳統型"), fy.get("投資型")),):
        if not (a and b and fy.get("小計")) or abs(a[0] + b[0] - fy["小計"][0]) > 3 or abs(a[1] + b[1] - fy["小計"][1]) > 3:
            raise RuntimeError("壽險公會月報：傳統型＋投資型不等於小計")
    ln_sum = sum((v or [0])[0] or 0 for gn, g in t2.items() if gn != "合計" for k, v in g.items() if k in ("傳統型", "投資型"))
    if abs(ln_sum - fy["小計"][0]) > max(6, fy["小計"][0] * 0.001):
        raise RuntimeError("壽險公會月報：各險別加總不等於初年度小計")
    lines = []
    for g, k, nm in (("壽險", "傳統型", "傳統壽險"), ("壽險", "投資型", "投資型壽險"), ("年金險", "投資型", "投資型年金"), ("年金險", "傳統型", "傳統年金"),
                     ("健康險", "傳統型", "健康險"), ("傷害險", "傳統型", "傷害險")):
        v = (t2.get(g) or {}).get(k)
        if v:
            lines.append({"name": nm, "cur": v[0], "ly": v[1], "g": v[2]})
    tot = ch.get("保費收入")
    out = {"ym": ym, "unit": "百萬元",
           "fy": {k: {"cur": v[0], "ly": v[1], "g": v[2]} for k, v in fy.items()},
           "renew": {k: {"cur": v[0], "ly": v[1], "g": v[2]} for k, v in (t1.get("續年度") or {}).items()},
           "total": {k: {"cur": v[0], "ly": v[1], "g": v[2]} for k, v in (t1.get("合計") or {}).items()},
           "lines": lines,
           "channel": ({"names": ["壽險公司自己的業務員", "銀行與銀行系經代", "傳統經紀人、代理人"], "total": tot,
                        "rows": {k: v for k, v in ch.items() if k != "保費收入"}} if tot else None)}
    if i1.get("初年度"):
        out["fy_incl"] = {k: {"cur": v[0], "ly": v[1], "g": v[2]} for k, v in i1["初年度"].items()}
        a = (i2.get("年金險") or {}).get("投資型")
        if a:
            out["annuity_inv_incl"] = {"cur": a[0], "ly": a[1], "g": a[2]}
    return out


def _tii_lines(rows):
    """保發中心保費統計表：表頭列有「險 別」，下一列是項目；資料列第一格是「114年」。回傳 {險別: {年: [簽單, 再保費收入, 再保費支出, 自留]}}。"""
    res, hdr = {}, {}
    for d in rows:
        cells = {c: str(v).strip() for c, v in d.items() if str(v).strip()}
        if any(_nz(v) == "險別" for v in cells.values()):
            hdr = {}
            for c, v in cells.items():
                nm = re.split(r"\s{2,}|\s+(?=[A-Za-z(（])", v)[0].strip()
                if _nz(nm) in ("險別", "") or re.match(r"[A-Za-z]", nm):
                    continue
                hdr[_col_i(c)] = (c, _nz(nm))
            continue
        if not hdr:
            continue
        yl = {_col_i(c): int(m.group(1)) + 1911 for c, v in cells.items() if (m := re.match(r"^(\d{3})年$", _nz(v)))}
        if not yl:
            continue
        for ci, (c, nm) in hdr.items():
            left = [k for k in yl if k < ci]
            if not left:
                continue
            y = yl[max(left)]
            vals = [num(d.get(_i2col(ci + j))) for j in range(4)]
            if vals[0] is not None:
                res.setdefault(nm, {})[y] = vals
    return res


def _i2col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _tii_companies(rows):
    """各公司保費（本國／外商工作表）：公司名在 A 欄、合計的簽單／再保費收入／再保費支出／自留在 B–E。"""
    out = []
    for d in rows:
        nm = _nz(d.get("A"))
        if not nm or re.search(r"公司|項目|險別|^\d{3}年$|註", nm):
            continue
        v = [num(d.get(c)) for c in "BCDE"]
        if v[0] is None or v[2] is None:
            continue
        out.append({"name": nm, "direct": v[0], "re_in": v[1] or 0, "ceded": v[2], "retained": v[3]})
    return out


def p_insure():
    errs, out = [], {}
    prev = load_prev("insure") or {}
    # 1) 人在買什麼保險：壽險公會「壽險業業績統計」PDF（每月約 20 號公布 1 月到上個月的累計）
    try:
        h = get("https://www.lia-roc.org.tw/?catg_id=10", timeout=40).text
        url = next((m.group(1) for m in re.finditer(r'<a\b[^>]*href="([^"]+?\.pdf)"[^>]*>(.*?)</a>', h, re.S)
                    if "壽險業業績統計" in re.sub(r"<[^>]+>", "", m.group(0))), None)
        if not url:
            raise RuntimeError("找不到壽險業業績統計連結")
        if (prev.get("life") or {}).get("url") == url and (prev.get("life") or {}).get("fy"):
            out["life"] = prev["life"]
        else:
            import pypdf
            rd = pypdf.PdfReader(io.BytesIO(get(url, timeout=60).content))
            life = _lia_parse("\n".join((p.extract_text() or "") for p in rd.pages))
            life["url"] = url
            out["life"] = life
        L = out["life"]
        ym = L["ym"]
        for k in ("傳統型", "投資型", "小計"):
            hist_put("insure", "fy_" + {"傳統型": "trad", "投資型": "inv", "小計": "total"}[k], ym, (L["fy"].get(k) or {}).get("cur"))
        if L.get("channel"):
            t = L["channel"]["total"]
            for i, k in enumerate(("self", "bank", "broker")):
                hist_put("insure", "ch_" + k, ym, round(t[i] / t[3] * 100, 2) if t[3] else None)
        # 單月＝這個月累計減上個月累計（同一年才減；1 月本身就是單月）
        def monthly(key):
            s = dict(HISTORY.get("insure", {}).get(key, []))
            res = []
            for k in sorted(s):
                y, m = int(k[:4]), int(k[5:])
                pk = f"{y}-{m - 1:02d}"
                if m == 1:
                    res.append([k, s[k]])
                elif pk in s:
                    res.append([k, round(s[k] - s[pk], 1)])
            return res[-13:]
        L["monthly"] = {"total": monthly("fy_total"), "inv": monthly("fy_inv")}
        ft, fi = L["fy"].get("小計") or {}, L["fy"].get("投資型") or {}
        L["inv_share"] = round(fi["cur"] / ft["cur"] * 100, 1) if ft.get("cur") and fi.get("cur") is not None else None
        L["inv_share_ly"] = round(fi["ly"] / ft["ly"] * 100, 1) if ft.get("ly") and fi.get("ly") is not None else None
        hist_put("insure", "inv_share", ym, L["inv_share"])
    except Exception as e:  # noqa: BLE001
        errs.append("壽險公會月報: " + safe_err(e))
        if prev.get("life"):
            out["life"] = prev["life"]
    # 2) 壽險公司的錢放哪：保發中心開放資料 I171 人身保險業資金運用（每月）
    try:
        rows = list(csv.DictReader(io.StringIO(get(TII_API + "I171", timeout=60).content.decode("utf-8-sig", "replace"))))
        mon = [r for r in rows if (r.get("月") or "").strip()]
        yr = sorted((r for r in rows if not (r.get("月") or "").strip() and (r.get("年") or "").isdigit()), key=lambda r: r["年"])
        last = max(mon, key=lambda r: (r["年"], r["月"]))
        ye = yr[-1] if yr else None
        k = f"{last['年']}-{int(last['月']):02d}"
        pick = lambda r, f: num((r or {}).get(f + "_占率"))
        out["funds"] = {"ym": k, "ye": ye and ye["年"], "total": num(last.get("資金運用總額_金額")),
                        "items": [{"name": nm, "now": pick(last, f), "ye": pick(ye, f)} for nm, f in
                                  (("國外投資", "國外投資"), ("股票", "股票"), ("國內公債", "公債及國庫券"), ("公司債", "公司債"),
                                   ("不動產", "不動產"), ("保單貸款", "壽險貸款"), ("放款", "放款"), ("銀行存款", "銀行存款"))]}
        hist_put("insure", "foreign_share", k, pick(last, "國外投資"))
        hist_put("insure", "stock_share", k, pick(last, "股票"))
        # 年底值另外放（跟月值接在同一條線，間距不等會看錯斜率）；11/11 那版混進月序列的 2025 以前年底值清掉
        G = HISTORY.get("insure", {})
        if G.get("foreign_share"):
            G["foreign_share"] = [x for x in G["foreign_share"] if not (x[0].endswith("-12") and x[0][:4] <= "2025")]
        out["funds"]["foreign_series"] = G.get("foreign_share", [])[-24:]
        out["funds"]["years"] = [[int(r["年"]), pick(r, "國外投資"), pick(r, "股票")] for r in yr[-12:]]
    except Exception as e:  # noqa: BLE001
        errs.append("資金運用: " + safe_err(e))
    # 3) 地震險投保率：I26 住宅地震保險（每月）
    try:
        rows = list(csv.DictReader(io.StringIO(get(TII_API + "I26", timeout=60).content.decode("utf-8-sig", "replace"))))
        mon = sorted(((f"{r['年']}-{int(r['月']):02d}", r) for r in rows if (r.get("月") or "").strip()), key=lambda x: x[0])
        for k, r in mon:
            hist_put("insure", "quake_rate", k, num(r.get("投保率")))
        k, r = mon[-1]
        ly = dict(mon).get(f"{int(k[:4]) - 1}{k[4:]}")
        out["quake"] = {"ym": k, "rate": num(r.get("投保率")), "rate_ly": num((ly or {}).get("投保率")), "policies": num(r.get("有效件數")),
                        "series": [[a, num(b.get("投保率"))] for a, b in mon][-24:]}
    except Exception as e:  # noqa: BLE001
        errs.append("地震險: " + safe_err(e))
    # 4) 保險公司把風險分出去多少：保發中心統計年報 6-1 產險保費統計表（每年 7 月）
    try:
        h = get("https://www.tii.org.tw/tii/information/information1/000006.html", timeout=40).text
        m = re.search(r'href="([^"]*/files/6-1[^"]*\.xlsx)"', h)
        if not m:
            raise RuntimeError("找不到 6-1 保費統計表")
        url = "https://www.tii.org.tw" + m.group(1) if m.group(1).startswith("/") else m.group(1)
        if (prev.get("pc") or {}).get("url") == url and (prev.get("pc") or {}).get("lines"):
            out["pc"] = prev["pc"]
        else:
            book = _xlsx_book(get(url, timeout=90).content)
            tot = next((v for k, v in book.items() if "總表" in k), None)
            L = _tii_lines(tot or [])
            if not L.get("合計"):
                raise RuntimeError("6-1 總表解析失敗")
            y = max(L["合計"])
            share = lambda v: round(v[2] / (v[0] + v[1]) * 100, 1) if v and (v[0] + v[1]) else None
            lines = []
            for nm, s in L.items():
                v, pv = s.get(y), s.get(y - 1)
                if not v or nm == "合計" or (v[0] or 0) + (v[1] or 0) < 3e5:   # 一年不到 3 億的小險種略過
                    continue
                lines.append({"name": nm, "prem": v[0] + v[1], "ceded": v[2], "share": share(v), "share_ly": share(pv)})
            lines.sort(key=lambda x: -x["ceded"])
            cos = []
            for k, rows in book.items():
                if "本國" in k or "外商" in k:
                    for c in _tii_companies(rows):
                        g = c["direct"] + c["re_in"]
                        if g > 0:
                            cos.append({"name": c["name"], "foreign": "外商" in k, "prem": g, "ceded": c["ceded"], "share": round(c["ceded"] / g * 100, 1)})
            cos.sort(key=lambda x: -x["prem"])
            t, tp = L["合計"][y], L["合計"].get(y - 1)
            out["pc"] = {"url": url, "year": y, "total": {"direct": t[0], "re_in": t[1], "ceded": t[2], "retained": t[3], "share": share(t), "share_ly": share(tp)},
                         "lines": lines, "companies": cos}
        hist_put("insure", "pc_ceded_share", f"{out['pc']['year']}-12", out["pc"]["total"]["share"])
    except Exception as e:  # noqa: BLE001
        errs.append("產險保費統計表: " + safe_err(e))
        if prev.get("pc"):
            out["pc"] = prev["pc"]
    # 5) 在台灣註冊的專業再保公司收了多少：K01 再保費統計表（每年）
    try:
        rows = list(csv.DictReader(io.StringIO(get(TII_API.replace("TIIOPENDATA", "TIIOpenData") + "K01", timeout=60).content.decode("utf-8-sig", "replace"))))
        rows = sorted((r for r in rows if (r.get("西元年") or "").isdigit()), key=lambda r: r["西元年"])
        r, rp = rows[-1], (rows[-2] if len(rows) > 1 else None)
        f = lambda x, k: num((x or {}).get(k))
        life_in = (f(r, "人壽保險再保費收入") or 0) + (f(r, "（傷害險，健康險及學生團體險）再保費收入") or 0)
        out["re"] = {"year": int(r["西元年"]), "in": f(r, "再保費收入合計"), "in_ly": f(rp, "再保費收入合計"), "life_in": life_in,
                     "nonlife_in": (f(r, "再保費收入合計") or 0) - life_in,
                     "lines": [{"name": nm, "in": f(r, nm + "再保費收入")} for nm in ("火災保險", "汽車保險", "其他財產保險", "貨物運輸保險", "船體保險", "人壽保險")]
                     + [{"name": "傷害、健康險", "in": f(r, "（傷害險，健康險及學生團體險）再保費收入")}]}
        pc = out.get("pc") or {}
        if pc.get("year") == out["re"]["year"]:
            T = pc["total"]
            # 估算：產險公司分出的再保費，扣掉在台註冊專業再保收的產險部分、扣掉產險公司之間互相收的，剩下的流向沒在台灣註冊的再保公司（多半在海外）
            off = T["ceded"] - out["re"]["nonlife_in"] - T["re_in"]
            # 這是下限：在台專業再保收的錢裡有海外來的業務，而且它們自己還會再轉分到海外，兩者都讓真實比例更高
            out["re"]["offshore_est"] = {"amt": off, "share": round(off / T["ceded"] * 100) if T["ceded"] else None, "floor": True}
    except Exception as e:  # noqa: BLE001
        errs.append("專業再保: " + safe_err(e))
    # 6) 中再保（台灣唯一本土專業再保）月營收
    try:
        r = next((x for x in gjson("https://openapi.twse.com.tw/v1/opendata/t187ap05_L") if x.get("公司代號") == "2851"), None)
        if r:
            out["centralre"] = {"ym": roc_ym(r.get("資料年月")), "rev": num(r.get("營業收入-當月營收")), "yoy": num(r.get("營業收入-去年同月增減(%)"))}
        elif prev.get("centralre"):   # 每月初證交所清單換月，公司還沒申報時查不到，沿用上個月
            out["centralre"] = prev["centralre"]
    except Exception as e:  # noqa: BLE001
        errs.append("中再保營收: " + safe_err(e))
    if not (out.get("life") or out.get("pc")):
        raise RuntimeError("; ".join(errs)[:300])
    out["errs"] = errs
    out["src"] = "壽險公會壽險業業績統計（每月）、保發中心開放資料 I171／I26／K01、保發中心統計年報 6-1、證交所月營收"
    return out

# ---------- 台海徵候（12/27 Vin 核准）：把互不相干的公開訊號放在一起看，同時異常才算數 ----------
# 門檻 12/27 定下來就不改；之後每次實際發生演習，回頭記錄提前多久、有沒有漏報。
WATCH_CACHE = DATA / "twwatch_cache.json"
WATCH_NEAR = re.compile(r"TAIWAN|EAST CHINA SEA|LUZON STRAIT|BASHI|FORMOSA|YONAGUNI|MIYAKO|SAKISHIMA|PRATAS|PENGHU|FUJIAN|ZHEJIANG", re.I)
WATCH_PM = re.compile(r"invade Taiwan|blockade[s]? Taiwan|Taiwan military clash", re.I)


def p_twwatch():
    c = {}
    try:
        c = json.loads(WATCH_CACHE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    seen = c.setdefault("seen", {})      # 第一次看到某則公告的時間（用來算「48 小時內新增」）
    first_run = not seen
    now_ts, today = time.time(), NOW.astimezone(TPE).strftime("%Y-%m-%d")
    sig, major, errs = [], [], []

    def mark(k):
        if k not in seen:
            seen[k] = 0 if first_run else now_ts      # 第一輪看到的都當舊的，不算新增
        return now_ts - seen[k] < 48 * 3600

    def S(sid, name, value, base, abn, note, items=None, src=""):
        sig.append({"id": sid, "name": name, "value": value, "base": base, "abn": bool(abn), "note": note, "items": (items or [])[:5], "src": src})

    # 1) 國防部每日共機（本輪 plaact）：超過 30 天平均 2 倍且至少 20 架次（跟 Slack 第 4 條同一個門檻）
    try:
        pl = RESULTS.get("plaact") or load_prev("plaact") or {}
        L, a30 = pl.get("latest") or {}, (pl.get("avg30") or {}).get("air") or 0
        if L.get("air") is not None:
            S("pla", "共機架次", L["air"], round(a30, 1), L["air"] >= 20 and L["air"] > 2 * a30, f"{L.get('date', '')[5:]} 公布 · 共艦 {L.get('ship', 0)}、越中線 {L.get('cross', 0)}", src="國防部")
    except Exception as e:  # noqa: BLE001
        errs.append("共機: " + safe_err(e))
    # 2) 日本統合幕僚監部：跟中國有關的公告，近 7 天則數 vs 前 28 天的每週平均；超過 2 倍且至少 6 則
    try:
        h = get("https://www.mod.go.jp/js/press/index.html", timeout=40).content.decode("utf-8", "replace")
        rows = [(d, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t)).strip()) for d, t in
                re.findall(r'<time datetime="(\d{4}-\d\d-\d\d)">.*?<h5>(.*?)</h5>', h, re.S)]
        cn = [(d, t) for d, t in rows if "中国" in t]
        if not rows:
            raise RuntimeError("讀不到清單")
        d7, d35 = (NOW - timedelta(days=7)).strftime("%Y-%m-%d"), (NOW - timedelta(days=35)).strftime("%Y-%m-%d")
        n7 = sum(1 for d, _ in cn if d > d7)
        wk = sum(1 for d, _ in cn if d35 < d <= d7) / 4
        hist_put("twwatch", "jso_cn7", today, n7)
        S("jso", "日本通報中國軍機艦", n7, round(wk, 1), n7 >= 6 and n7 > 2 * wk, "近 7 天則數 · 對照前 4 週每週平均",
          [{"d": d[5:], "t": t} for d, t in sorted(cn, reverse=True)[:5]], "日本統合幕僚監部")
    except Exception as e:  # noqa: BLE001
        errs.append("日本統幕: " + safe_err(e))
    # 3) 中國海警公告：標題提到台灣（金門常態巡查不算），48 小時內新增就算異常
    try:
        h = get("https://www.ccg.gov.cn/wqzf/", timeout=40).content.decode("utf-8", "replace")
        rows = [(re.sub(r"\s+", "", t), d) for t, d in re.findall(r'<p class="title">\s*<a[^>]*>(.*?)</a>\s*</p>\s*<p class="time">\s*([\d-]+)', h, re.S)]
        if not rows:
            raise RuntimeError("讀不到清單")
        tw = [(t, d) for t, d in rows if re.search(r"台湾|台岛|澎湖|马祖|东引|乌坵", t) and not re.fullmatch(r".*金门附近海域.*常态执法巡查", t)]
        new = [(t, d) for t, d in tw if mark("ccg:" + t + d)]
        S("ccg", "中國海警點名台灣", len(new), 0, len(new) >= 1, f"48 小時內新公告 · 清單裡共 {len(tw)} 則提到台灣（金門常態巡查不算）",
          [{"d": d[5:], "t": t} for t, d in (new or tw)[:5]], "中國海警局")
    except Exception as e:  # noqa: BLE001
        errs.append("海警: " + safe_err(e))
    # 4) 航行警告（日本海上保安廳 NAVAREA XI，西太平洋）：演習類、地點在台灣周邊，48 小時內新增 3 則以上
    try:
        r = requests.post("https://www1.kaiho.mlit.go.jp/TUHO/keiho/cgi/warnings.cgi", data=f"YEAR={NOW.year}&TYPE=NAVAREA11&LANG=EG",
                          headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"}, timeout=40)
        ms = [dict(re.findall(r"<(categoly|number|tana|title)>([^<]*)</\1>", m)) for m in re.findall(r"<Member>(.*?)</Member>", r.text, re.S)]
        if r.status_code != 200 or "<" not in r.text:
            raise RuntimeError(f"HTTP {r.status_code}")
        ex = [m for m in ms if m.get("categoly") == "Exercises"]
        near = [m for m in ex if WATCH_NEAR.search(m.get("title", ""))]
        new = [m for m in near if mark("nav:" + m.get("tana", ""))]
        hist_put("twwatch", "nav_near", today, len(near))
        S("nav", "台灣周邊演習航行警告", len(near), None, len(new) >= 3, f"生效中 · 48 小時內新增 {len(new)} 則 · 西太平洋演習類共 {len(ex)} 則",
          [{"d": "NO." + m.get("number", ""), "t": m.get("title", "")[:70]} for m in (new or near or ex)[:5]], "日本海上保安廳 NAVAREA XI")
    except Exception as e:  # noqa: BLE001
        errs.append("航行警告: " + safe_err(e))
    # 5) 預測市場（Polymarket）：入侵、封鎖、軍事衝突題目，任一題比 24 小時前高 3 個百分點以上
    try:
        ev = gjson("https://gamma-api.polymarket.com/events?closed=false&limit=50&tag_slug=taiwan", timeout=40)
        ms, pmh = [], c.setdefault("pm", {})
        for e in ev:
            for m in e.get("markets") or []:
                q = m.get("question") or ""
                if m.get("closed") or not WATCH_PM.search(q + " " + (e.get("title") or "")):
                    continue
                pr = num(json.loads(m.get("outcomePrices") or "[]")[0]) if m.get("outcomePrices") else None
                if pr is None:
                    continue
                k, v = m.get("slug") or q, round(pr * 100, 2)
                h_ = [x for x in pmh.get(k, []) if now_ts - x[0] < 3 * 86400]
                old = max((x for x in h_ if now_ts - x[0] >= 20 * 3600), key=lambda x: x[0], default=[0, None])[1] if h_ else None   # 至少 20 小時前、最近的一筆
                if not h_ or now_ts - h_[-1][0] >= 3000:
                    h_.append([round(now_ts), v])
                pmh[k] = h_
                ms.append({"q": q, "p": v, "chg": None if old is None else round(v - old, 2), "vol": round(num(m.get("volume")) or 0), "end": (m.get("endDate") or "")[:10]})
        if not ms:
            raise RuntimeError("找不到題目")
        ms.sort(key=lambda x: -x["p"])
        top = ms[0]
        up = max((x["chg"] for x in ms if x["chg"] is not None), default=None)
        hist_put("twwatch", "pm_max", today, top["p"])
        S("pm", "預測市場", top["p"], None, up is not None and up >= 3, "最高的一題（%）" + ("" if up is None else f" · 24 小時最大升幅 {up:+.1f} 點"),
          [{"d": f"{x['p']:.1f}%", "t": x["q"] + (f"（{x['chg']:+.1f}）" if x["chg"] else "")} for x in ms[:5]], "Polymarket")
    except Exception as e:  # noqa: BLE001
        errs.append("預測市場: " + safe_err(e))
    # 6) 台灣對外網路（IODA 的 BGP 路由數）：最新值低於 24 小時中位數的 90%
    try:
        t1 = int(now_ts)
        j = gjson(f"https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/country/TW?from={t1 - 86400}&until={t1}&datasource=bgp", timeout=40)
        vals = [v for g in j.get("data") or [] for s_ in g if s_.get("datasource") == "bgp" for v in (s_.get("values") or []) if v is not None]
        if len(vals) < 20:
            raise RuntimeError("資料點不足")
        med, last = sorted(vals)[len(vals) // 2], vals[-1]
        S("net", "台灣對外網路", round(last / med * 100, 1) if med else None, 100, med and last < 0.9 * med, "可見路由數相對 24 小時中位數（%）", src="IODA")
    except Exception as e:  # noqa: BLE001
        errs.append("網路: " + safe_err(e))

    # 重大層：四國對台旅遊警示。平常都在最低級；只要有一國調高就算
    def M(cc, name, level, text, date, abn):
        major.append({"cc": cc, "name": name, "level": level, "text": text, "date": date, "abn": bool(abn)})
    try:
        x = get("https://travel.state.gov/_res/rss/TAsTWs.xml", timeout=40).text
        m = re.search(r"<title>\s*Taiwan\s*-\s*Level (\d):\s*([^<]*)</title>.*?<pubDate>([^<]*)</pubDate>", x, re.S)
        if not m:
            raise RuntimeError("找不到台灣")
        M("US", "美國", int(m.group(1)), f"第 {m.group(1)} 級（共 4 級）", m.group(3).strip()[5:], int(m.group(1)) >= 2)
    except Exception as e:  # noqa: BLE001
        errs.append("美國警示: " + safe_err(e))
    try:
        u = gjson("https://www.gov.uk/api/content/foreign-travel-advice/taiwan", timeout=40)
        al = (u.get("details") or {}).get("alert_status") or []
        M("UK", "英國", len(al), "建議避免前往" if al else "沒有警示", (u.get("public_updated_at") or "")[:10], bool(al))
    except Exception as e:  # noqa: BLE001
        errs.append("英國警示: " + safe_err(e))
    try:
        x = get("https://www.ezairyu.mofa.go.jp/opendata/country/0886A.xml", timeout=60).content[:20000].decode("utf-8", "replace")
        lv = [int(v) for v in re.findall(r"<riskLevel\d>(\d)</riskLevel\d>", x)]
        if len(lv) < 4:
            raise RuntimeError("讀不到等級")
        top = max((i for i, v in zip((4, 3, 2, 1), lv) if v), default=0)
        M("JP", "日本", top, f"危險等級 {top}" if top else "沒有危險情報", (re.search(r'lastModified="([\d/]+)', x) or [0, ""])[1], top >= 1)
    except Exception as e:  # noqa: BLE001
        errs.append("日本警示: " + safe_err(e))
    try:
        t = (gjson("https://data.international.gc.ca/travel-voyage/index-alpha-eng.json", timeout=60).get("data") or {}).get("TW") or {}
        st = int(t.get("advisory-state") or 0)
        M("CA", "加拿大", st, ["正常防範", "高度謹慎", "避免非必要旅行", "避免所有旅行"][min(st, 3)], ((t.get("date-published") or {}).get("date") or "")[:10],
          st >= 1 or t.get("has-advisory-warning") or t.get("has-regional-advisory"))
    except Exception as e:  # noqa: BLE001
        errs.append("加拿大警示: " + safe_err(e))

    if not sig and not major:
        raise RuntimeError("; ".join(errs)[:300])
    for k in [k for k, v in seen.items() if v and now_ts - v > 30 * 86400]:
        seen.pop(k, None)
    write_json(WATCH_CACHE, c)
    n_abn, n_major = sum(1 for x in sig if x["abn"]), sum(1 for x in major if x["abn"])
    level = "red" if n_major or n_abn >= 3 else "yellow" if n_abn >= 1 else "green"
    hist_put("twwatch", "n_abn", today, n_abn)
    return {"level": level, "n_abn": n_abn, "n_sig": len(sig), "n_major": n_major, "signals": sig, "major": major, "errs": errs,
            "series": [v for _, v in (HISTORY.get("twwatch", {}).get("n_abn") or [])][-60:],
            "rule": "日常訊號同時 3 項異常，或任一國調高對台旅遊警示，才發警報。門檻 2026/12/27 定案，不事後調整。",
            "src": "國防部、日本統合幕僚監部、中國海警局、日本海上保安廳、Polymarket、IODA；美、英、日、加外交部門"}

# ---------- 企業壓力：退票（央行）＋ 減班休息（勞動部每月兩次公布；官方沒有結構化資料，從新聞標題抽數字） ----------
def p_stress():
    errs, out = [], {}
    try:
        t = get("https://www.cbc.gov.tw/public/data/OpenData/經研處/EF70M01.csv", timeout=60).content.decode("utf-8-sig", "replace")
        rows = [r for r in csv.reader(io.StringIO(t)) if r and re.match(r"\d{4}M\d\d", r[0])]
        S = {f"{r[0][:4]}-{r[0][5:]}": {"n": num(r[3]), "amt": num(r[4]), "rn": num(r[5]), "ra": num(r[6])} for r in rows}
        ks = sorted(S); last = ks[-1]; ly = f"{int(last[:4]) - 1}{last[4:]}"
        ra = [S[k]["ra"] for k in ks[-12:-1] if S[k]["ra"] is not None]   # 前 11 個月
        a3 = sum(S[k]["amt"] or 0 for k in ks[-3:]); a3l = sum((S.get(f"{int(k[:4]) - 1}{k[4:]}") or {}).get("amt") or 0 for k in ks[-3:])
        for k in ks[-60:]:
            hist_put("stress", "bounce_ra", k, S[k]["ra"]); hist_put("stress", "bounce_amt", k, S[k]["amt"])
        out["bounce"] = {"month": last, "ratio_amt": S[last]["ra"], "ratio_n": S[last]["rn"], "amt": S[last]["amt"], "n": S[last]["n"],
                         "amt_yoy": _yoy(S[last]["amt"], (S.get(ly) or {}).get("amt")), "amt3_yoy": _yoy(a3, a3l),
                         "hi12": bool(ra) and S[last]["ra"] is not None and S[last]["ra"] > max(ra),
                         "spark": [S[k]["ra"] for k in ks[-24:]], "spark_m": ks[-24:]}
    except Exception as e:  # noqa: BLE001
        errs.append("退票: " + safe_err(e))
    try:
        news = _gnews("減班休息 OR 無薪假 勞動部 人數 when:60d", limit=30)
        obs = []
        for n in news:
            t = n["title"]
            if not re.search(r"減班|無薪假", t):
                continue
            m = re.search(r"(\d[\d,]{2,6})\s*人", t)
            if m:
                v = int(m.group(1).replace(",", ""))
                if 50 <= v <= 300000:
                    obs.append({"v": v, "at": n.get("at") or "", "title": t, "url": n.get("url"), "source": n.get("source")})
        obs.sort(key=lambda x: x["at"], reverse=True)
        H = dict(HISTORY.get("stress", {}).get("furlough") or [])
        for o in obs[:6]:   # 同一期公布會有多家媒體報導：以日期歸成一筆
            d = (o["at"] or "")[:10]
            if d and not any(abs((date_from(d) - date_from(k)).days) <= 3 for k in H if k != d):
                hist_put("stress", "furlough", d, o["v"]); H[d] = o["v"]
        fs = sorted(H.items())[-12:]
        out["furlough"] = {"latest": obs[0] if obs else None, "series": fs,
                           "chg": (fs[-1][1] - fs[-2][1]) if len(fs) >= 2 else None, "up2": len(fs) >= 3 and fs[-1][1] > fs[-2][1] > fs[-3][1],
                           "news": [{k: o[k] for k in ("title", "url", "source", "at")} for o in obs[:5]]}
        if not obs:
            errs.append("減班休息：近 60 天新聞標題沒有抽到人數")
    except Exception as e:  # noqa: BLE001
        errs.append("減班休息: " + safe_err(e))
    if not out:
        raise RuntimeError("stress: " + "; ".join(errs))
    b, f = out.get("bounce") or {}, out.get("furlough") or {}
    sig = []
    if b.get("hi12"):
        sig.append("退票金額比率創 12 個月新高")
    if (b.get("amt3_yoy") or 0) >= 20:
        sig.append(f"退票金額近 3 月比去年多 {b['amt3_yoy']:.0f}%")
    if f.get("up2"):
        sig.append("減班休息人數連兩期增加")
    out.update({"signals": sig, "verdict": "、".join(sig) if sig else "退票和減班都沒有異常", "tone": "amber" if sig else "green", "errs": errs[:5],
                "src": "中央銀行 票據交換及存款不足退票（月資料）；勞動部減班休息人數（每月 1、16 日前後公布，從新聞標題擷取，以勞動部新聞稿為準）"})
    return out


# ---------- 全球物流：運價（Drewry WCI 分航線、Freightos FBX 變動）＋ 全球風暴對主要港口 ＋ 物流媒體 ----------
PORTS = [("上海洋山", 122.07, 30.62), ("寧波舟山", 121.85, 29.93), ("深圳", 114.27, 22.57), ("廣州南沙", 113.6, 22.75), ("青島", 120.3, 36.07), ("天津", 117.78, 38.98),
         ("廈門", 118.07, 24.47), ("香港", 114.15, 22.3), ("高雄", 120.28, 22.6), ("基隆／台北", 121.74, 25.15), ("台中", 120.5, 24.27), ("釜山", 129.05, 35.08),
         ("東京灣", 139.8, 35.6), ("大阪神戶", 135.2, 34.65), ("新加坡", 103.8, 1.26), ("巴生", 101.3, 3.0), ("林查班", 100.88, 13.08), ("胡志明／蓋梅", 107.03, 10.55),
         ("馬尼拉", 120.95, 14.6), ("可倫坡", 79.85, 6.95), ("孟買新港", 72.95, 18.95), ("杰貝阿里", 55.05, 25.01), ("鹿特丹", 4.05, 51.95), ("安特衛普", 4.3, 51.28),
         ("漢堡", 9.95, 53.53), ("洛杉磯／長灘", -118.25, 33.74), ("奧克蘭", -122.3, 37.8), ("西雅圖／塔科馬", -122.4, 47.27), ("溫哥華", -123.1, 49.29),
         ("曼薩尼約（墨）", -104.3, 19.07), ("拉薩羅卡德納斯（墨）", -102.18, 17.94), ("韋拉克魯斯（墨）", -96.13, 19.2), ("休士頓", -95.0, 29.6), ("薩凡納", -81.1, 32.08),
         ("紐約／紐澤西", -74.1, 40.67), ("巴拿馬運河", -79.7, 9.1), ("桑托斯", -46.3, -23.95)]
FBX_ZH = {"FBX": "全球綜合", "FBX01": "中國→美西", "FBX02": "美西→中國", "FBX03": "中國→美東", "FBX04": "美東→中國", "FBX11": "中國→北歐", "FBX12": "北歐→中國",
          "FBX13": "中國→地中海", "FBX14": "地中海→中國", "FBX21": "美東→北歐", "FBX22": "北歐→美東", "FBX24": "北歐→南美東", "FBX26": "北歐→南美西"}
LOGI_FEEDS = [("FreightWaves", "https://www.freightwaves.com/feed"), ("Supply Chain Dive", "https://www.supplychaindive.com/feeds/news/"), ("The Loadstar", "https://theloadstar.com/feed/")]
LOGI_HOT = re.compile(r"\b(?:Mexic\w*|Laredo|nearshor\w*|ports?|strikes?|closures?|congest\w*|Red Sea|Suez|Panama|tariffs?|Taiwan|semiconductors?|shortages?|blank sailings?|freight rates?|spot rates?|disrupt\w*)\b", re.I)


def _km(a, b):
    import math
    D = math.pi / 180
    s = math.sin((b[1] - a[1]) * D / 2) ** 2 + math.cos(a[1] * D) * math.cos(b[1] * D) * math.sin((b[0] - a[0]) * D / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(s)))


def p_logistics():
    errs, out = [], {}
    try:   # Drewry：頁面上的分航線句子（WCI 綜合指數本身已在原物料面板）
        html = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", get("https://www.drewry.co.uk/supply-chain-advisors/supply-chain-expertise/world-container-index-assessed-by-drewry").text))
        lanes = []
        for m in re.finditer(r"(Shanghai|Rotterdam|Los Angeles|New York|Genoa)\s+to\s+(Shanghai|Rotterdam|Los Angeles|New York|Genoa)\s+(?:\w+\s+){0,3}?(increased|decreased|rose|fell|grew|gained|slipped|inched up|inched down|dropped|climbed|declined|remained stable|was stable|stayed stable)(?:\s+(?:by\s+)?(\d+(?:\.\d+)?)%)?(?:\s+to\s+\$([\d,]+))?", html, re.I):
            a, b, verb, pct, val = m.groups()
            if any(x["from"] == a and x["to"] == b for x in lanes):
                continue
            up = re.search(r"increase|rose|up|climb|grew|gain", verb, re.I); dn = re.search(r"decrease|fell|down|drop|declin|slip", verb, re.I)
            lanes.append({"from": a, "to": b, "chg": (num(pct) or 0) * (1 if up else -1 if dn else 0) if pct else 0.0, "v": num(val.replace(",", "")) if val else None})
        zh = {"Shanghai": "上海", "Rotterdam": "鹿特丹", "Los Angeles": "洛杉磯", "New York": "紐約", "Genoa": "熱那亞"}
        for x in lanes:
            x["name"] = f"{zh.get(x['from'], x['from'])}→{zh.get(x['to'], x['to'])}"
            if x["v"]:
                hist_put("shipping", "WCI " + x["name"], TODAY_TPE.isoformat(), x["v"])
        out["drewry"] = {"lanes": lanes[:8], "wci": ((load_prev("commodities") or {}).get("shipping") or [None])[0]}
    except Exception as e:  # noqa: BLE001
        errs.append("Drewry: " + safe_err(e))
    try:   # FBX：首頁跑馬燈裡的數字。Freightos 的報價不重製：只留它自己公布的變動百分比，報價本身不存、不輸出
        t = get("https://fbx.freightos.com/").text
        m = re.search(r"frProductIntroTickerData\[[^\]]+\]\s*=\s*(\[.*?\]);", t, re.S)
        arr = json.loads(m.group(1)) if m else []
        fbx = []
        for x in arr:
            lab = x.get("label"); chg = num(str(x.get("change", "")).replace("%", "").replace("+", ""))
            if lab and chg is not None:
                fbx.append({"code": lab, "name": FBX_ZH.get(lab, lab), "chg": chg})
        out["fbx"] = fbx
        if not fbx:
            errs.append("FBX：頁面格式變了，沒抓到數字")
    except Exception as e:  # noqa: BLE001
        errs.append("FBX: " + safe_err(e))
    storms = []
    try:   # GDACS：全球所有洋區的熱帶氣旋（含西太平洋颱風），附警戒等級
        j = gjson("https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH", params={"eventlist": "TC", "alertlevel": "Green;Orange;Red"}, timeout=40)
        cut = (NOW - timedelta(days=2)).isoformat()[:19]
        for f in j.get("features") or []:
            pr = f.get("properties") or {}
            if str(pr.get("iscurrent", "true")).lower() == "false" or (pr.get("todate") or "") < cut:
                continue
            c = (f.get("geometry") or {}).get("coordinates") or []
            if len(c) < 2:
                continue
            ll = (float(c[0]), float(c[1]))
            near = sorted(((round(_km(ll, (p[1], p[2]))), p[0]) for p in PORTS))[:3]
            storms.append({"name": re.sub(r"-\d\d$", "", re.sub(r"^Tropical Cyclone\s+", "", pr.get("name") or pr.get("eventname") or "")), "level": pr.get("alertlevel"),
                           "ll": [round(ll[0], 2), round(ll[1], 2)], "from": (pr.get("fromdate") or "")[:16], "to": (pr.get("todate") or "")[:16],
                           "sev": ((pr.get("severitydata") or {}).get("severitytext") or "")[:120], "url": ((pr.get("url") or {}).get("report") or ""),
                           "near": [{"port": n, "km": d} for d, n in near if d <= 800], "id": f"{pr.get('eventid')}-{pr.get('episodeid')}"})
        lv = {"Red": 0, "Orange": 1, "Green": 2}
        storms.sort(key=lambda s: (lv.get(s["level"], 3), (s["near"] or [{"km": 9999}])[0]["km"]))
    except Exception as e:  # noqa: BLE001
        errs.append("GDACS: " + safe_err(e))
    out["storms"] = storms[:12]
    out["ports"] = [{"name": p[0], "ll": [p[1], p[2]]} for p in PORTS]
    news = []
    for src, u in LOGI_FEEDS:
        try:
            for it in _rss_items(get(u, timeout=40).content)[:12]:
                news.append({"source": src, "title": it["title"][:200], "url": it["url"], "at": it.get("at") or "", "hot": bool(LOGI_HOT.search(it["title"] + " " + it.get("desc", "")))})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{src}: {safe_err(e)}")
    news.sort(key=lambda x: x["at"], reverse=True)
    news = news[:24]
    zh = _zh_translate([n["title"] for n in news], kind="物流與供應鏈新聞標題")
    for n in news:
        n["zh"] = zh.get(n["title"], "")
    out["news"] = news
    threat = [s for s in storms if s["level"] in ("Red", "Orange") and s["near"] and s["near"][0]["km"] <= 300]
    out["threat"] = [{"storm": s["name"], "level": s["level"], "port": s["near"][0]["port"], "km": s["near"][0]["km"], "id": s["id"], "url": s["url"]} for s in threat]
    out["errs"] = errs[:6]
    out["src"] = "Drewry World Container Index（分航線）、Freightos FBX（只顯示變動，不顯示報價）、GDACS 全球熱帶氣旋（歐盟 JRC）、FreightWaves／Supply Chain Dive／The Loadstar"
    if not (out.get("drewry") or out.get("fbx") or storms or news):
        raise RuntimeError("logistics: " + "; ".join(errs))
    return out




# ---------- dalta 領先指標：7 個訊號等權合成（2026-10-17 回測：1990–2018 定規則，2019–2026 最後考試贏國發會 3～6 個月後的相關與出來的時間） ----------
DLEAD_SPEC = [   # (key, 名稱, 來源, 形式, 方向, 月底後幾天公布)
    ("taiex", "台股加權", "^TWII", "yoy", 1, -1), ("kospi", "韓國股市", "^KS11", "yoy", 1, -1), ("sox", "費城半導體", "^SOX", "yoy", 1, -1),
    ("m1b_m2", "M1B 減 M2 年增", "cbc", "level", 1, 25), ("empire", "紐約聯準會製造業", "GACDISA066MSFRBNY", "level", 1, -15),
    ("philly_no", "費城聯準會新訂單", "NOCDFSA066MSFRBPHI", "level", 1, -12), ("us_baa", "美國公司債利差（反向）", "BAA10Y", "level", -1, 0)]
DLEAD_EXAM = {"period": "2019–2026", "corr": {"3": [0.771, 0.759], "4": [0.789, 0.706], "5": [0.789, 0.634], "6": [0.772, 0.55]},
              "turns": {"caught": [3, 4], "of": 5, "lead": [5.3, 2.8], "false": [2, 1]}, "avail_days": [0, 27]}


def _ym_add2(ym, k):
    y, m = int(ym[:4]), int(ym[4:]); m += k; y += (m - 1) // 12; m = (m - 1) % 12 + 1
    return f"{y}{m:02d}"


def _dl_turns(s, w=6, amp=None):
    import math
    ks = sorted(s); vals = [s[k] for k in ks]
    if amp is None:
        m = sum(vals) / len(vals); amp = 0.6 * math.sqrt(sum((x - m) ** 2 for x in vals) / len(vals))
    out = []
    for i in range(w, len(ks) - w):
        v = vals[i]; win = vals[i - w:i + w + 1]
        if v == max(win) and v - min(win) >= amp:
            out.append((ks[i], "峰"))
        elif v == min(win) and max(win) - v >= amp:
            out.append((ks[i], "谷"))
    return out, amp


def p_dlead():
    import math
    errs, raw = [], {}
    for key, name, src, form, sign, lag in DLEAD_SPEC:
        try:
            if src.startswith("^"):
                res = _yahoo_get(src, {"range": "max", "interval": "1mo", "includePrePost": "false"})["chart"]["result"][0]
                raw[key] = {datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m"): c for t, c in zip(res.get("timestamp") or [], res["indicators"]["quote"][0].get("close") or []) if c}
            elif src == "cbc":
                j = gjson("https://cpx.cbc.gov.tw/API/DataAPI/Get?FileName=EF15M01")
                labels = [l.get("data", l) if isinstance(l, dict) else l for l in j["data"]["structure"]["Table1"]]
                rows = [r for r in j["data"]["dataSets"] if r and re.match(r"\d{4}M\d\d", r[0])]
                def col(p):
                    fw = p.replace("M", "Ｍ").replace("1", "１").replace("2", "２").replace("B", "Ｂ")
                    return 2 + 2 * [k for k, l in enumerate(labels) if str(l).endswith(fw) or str(l).endswith(p)][0]
                c1, c2 = col("M1B"), col("M2")
                raw[key] = {r[0].replace("M", ""): num(r[c1]) - num(r[c2]) for r in rows if num(r[c1]) is not None and num(r[c2]) is not None}
            else:
                if not FRED_KEY:
                    raise RuntimeError("no FRED key")
                mm = {}
                for d, v in fred(src, n=20000):
                    mm.setdefault(d[:4] + d[5:7], []).append(v)
                raw[key] = {k: sum(v) / len(v) for k, v in mm.items()}
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {safe_err(e)}")
    yoy = lambda s: {k: 100 * (v / s[_ym_add2(k, -12)] - 1) for k, v in s.items() if s.get(_ym_add2(k, -12))}
    ma3 = lambda s: {k: (s[k] + s[_ym_add2(k, -1)] + s[_ym_add2(k, -2)]) / 3 for k in s if _ym_add2(k, -1) in s and _ym_add2(k, -2) in s}
    Z, last_raw = {}, {}
    cur_ym = TODAY_TPE.strftime("%Y%m")
    for key, name, src, form, sign, lag in DLEAD_SPEC:
        s = raw.get(key)
        if not s:
            continue
        f = ma3(yoy(s)) if form == "yoy" else ma3(s)
        sh = 0 if lag <= 0 else (1 if lag <= 30 else 2)
        f = {_ym_add2(k, sh): v for k, v in f.items()}   # 對齊成「這個月底手上拿得到什麼」
        base = [v for t, v in f.items() if "199001" <= t <= "201812"]
        if len(base) < 60:
            errs.append(f"{name}: 基準期資料不足"); continue
        m = sum(base) / len(base); sd = math.sqrt(sum((x - m) ** 2 for x in base) / len(base)) or 1
        Z[key] = {t: sign * (v - m) / sd for t, v in f.items() if t <= cur_ym}
    if len(Z) < 4:
        raise RuntimeError("dlead: 成分不足 " + "; ".join(errs))
    months = sorted(set().union(*[set(z) for z in Z.values()]))
    B = {}
    for t in months:
        vals = [Z[k][t] for k in Z if t in Z[k]]
        if len(vals) >= 4:
            B[t] = sum(vals) / len(vals)
    ks = sorted(B); last = ks[-1]
    for t in ks[-36:]:
        hist_put("dlead", "B", f"{t[:4]}-{t[4:]}", round(B[t], 3))
    # 國發會領先、同時（不含趨勢）也換成 z 分數，好放同一張圖
    try:
        ls = json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))
        def zser(rows, shift):
            d = {_ym_add2(k, shift): v for k, v in rows}
            base = [v for t, v in d.items() if "199001" <= t <= "201812"]; m = sum(base) / len(base); sd = math.sqrt(sum((x - m) ** 2 for x in base) / len(base)) or 1
            return {t: (v - m) / sd for t, v in d.items()}
        NDC, COIN = zser(ls["lead"], 1), zser(ls["coin"], 0)
        coin_raw = dict(ls["coin"])
    except Exception as e:  # noqa: BLE001
        NDC, COIN, coin_raw = {}, {}, {}; errs.append("國發會序列: " + safe_err(e))
    turns, amp = _dl_turns(B)
    # 進行中的轉折：近 12 個月的高（低）點已過 3 個月以上、之後連續往反方向走，但還沒滿 6 個月確認
    w12 = ks[-13:]; hi_t = max(w12, key=lambda t: B[t]); lo_t = min(w12, key=lambda t: B[t])
    mo = lambda a, b: (int(b[:4]) * 12 + int(b[4:])) - (int(a[:4]) * 12 + int(a[4:]))
    status, pending = "", None
    d3 = B[last] - B[ks[-4]] if len(ks) >= 4 else 0
    if hi_t != last and mo(hi_t, last) >= 3 and B[hi_t] - B[last] >= 0.5 * amp:
        pending = {"kind": "峰", "month": hi_t, "since": mo(hi_t, last), "drop": round(B[hi_t] - B[last], 2)}
        status = f"疑似高點（{hi_t[:4]}/{int(hi_t[4:])}），之後連 {mo(hi_t, last)} 個月往下；滿 6 個月才確認"
    elif lo_t != last and mo(lo_t, last) >= 3 and B[last] - B[lo_t] >= 0.5 * amp:
        pending = {"kind": "谷", "month": lo_t, "since": mo(lo_t, last), "rise": round(B[last] - B[lo_t], 2)}
        status = f"疑似低點（{lo_t[:4]}/{int(lo_t[4:])}），之後連 {mo(lo_t, last)} 個月往上；滿 6 個月才確認"
    else:
        status = "往上" if d3 > 0.1 else "往下" if d3 < -0.1 else "持平"
    confirmed = turns[-1] if turns else None
    # 歷史：模型 B 的轉折後 3～9 個月內，同時指標出現同方向轉折的比例（1990 起）
    ct = _dl_turns({k: v for k, v in coin_raw.items()}, 6, 1.5)[0] if coin_raw else []
    hit = n = 0; leads = []
    for t, kind in turns:
        if t < "199001" or mo(t, cur_ym) < 9:
            continue
        n += 1
        m_ = [c for c, k2 in ct if k2 == kind and 0 <= mo(t, c) <= 12]
        if m_:
            hit += 1; leads.append(mo(t, m_[0]))
    comps = []
    for key, name, src, form, sign, lag in DLEAD_SPEC:
        z = Z.get(key) or {}
        if not z:
            continue
        zk = sorted(t for t in z if t <= last); lt = zk[-1] if zk else None   # 次月才公布的成分：用最近一個拿得到的月份
        zl = z.get(lt) if lt else None; z3 = z.get(_ym_add2(lt, -3)) if lt else None
        comps.append({"key": key, "name": name, "z": round(zl, 2) if zl is not None else None, "chg3": round(zl - z3, 2) if zl is not None and z3 is not None else None,
                      "form": "年增" if form == "yoy" else "水準", "avail": "當月" if lag <= 0 else "次月下旬", "asof": f"{lt[:4]}-{lt[4:]}" if lt else None})
    comps.sort(key=lambda c: -(c["z"] or 0))
    tl = ks[-48:]
    return {"month": f"{last[:4]}-{last[4:]}", "value": round(B[last], 2), "chg3": round(d3, 2), "status": status, "pending": pending,
            "confirmed": {"kind": confirmed[1], "month": f"{confirmed[0][:4]}-{confirmed[0][4:]}"} if confirmed else None,
            "turn_hit": {"n": n, "hit": hit, "rate": round(hit / n, 2) if n else None, "avg_lead": round(sum(leads) / len(leads), 1) if leads else None},
            "series": {"t": [f"{t[:4]}-{t[4:]}" for t in tl], "B": [round(B[t], 2) for t in tl], "ndc": [round(NDC[t], 2) if t in NDC else None for t in tl],
                       "coin": [round(COIN[t], 2) if t in COIN else None for t in tl]},
            "components": comps, "exam": DLEAD_EXAM, "errs": errs[:5],
            "src": "台股、韓股、費半（Yahoo 月線）・央行 M1B／M2・紐約與費城聯準會製造業調查・Moody's Baa 公司債利差（FRED）；z 分數以 1990–2018 為基準，等權平均"}



# ---------- AI 循環：上游（雲端業者資本支出＋指引）→ 中游（台灣 AI 供應鏈月營收、資通與視聽出口）→ 溫度計（DRAM 現貨漲跌） ----------
AI_CAPEX = [("MSFT", "微軟", 789019), ("GOOGL", "Google", 1652044), ("AMZN", "亞馬遜", 1018724), ("META", "Meta", 1326801), ("ORCL", "甲骨文", 1341439)]
AI_CAPEX_CONCEPTS = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets", "PaymentsForProceedsFromProductiveAssets",
                     "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets")
AI_TW = [("2330", "台積電"), ("2317", "鴻海"), ("2382", "廣達"), ("3231", "緯創"), ("6669", "緯穎"), ("2308", "台達電")]
AI_GUIDE_CACHE = DATA / "ai_guide_cache.json"


def _sec_quarters(units):
    """XBRL 現金流量表多半是年初累計：同一個起日的累計值相減，得到每一季；以季末月份對到日曆季。"""
    from datetime import date as _d
    seen, rows = set(), []
    for x in units:
        if x.get("form") not in ("10-Q", "10-K", "10-K/A", "10-Q/A"):
            continue
        k = (x["start"], x["end"])
        if k in seen:
            continue
        seen.add(k); rows.append((x["start"], x["end"], x["val"]))
    dur = lambda a, b: (_d.fromisoformat(b) - _d.fromisoformat(a)).days
    q = {}
    for s, e, v in rows:
        if 80 <= dur(s, e) <= 100:
            q[e] = v
    by_start = {}
    for s, e, v in rows:
        by_start.setdefault(s, []).append((e, v))
    for s, lst in by_start.items():
        lst.sort()
        prev_e, prev_v = None, None
        for e, v in lst:
            if dur(s, e) <= 100:
                prev_e, prev_v = e, v; continue
            if prev_e and 80 <= dur(prev_e, e) <= 100 and e not in q:
                q[e] = v - prev_v
            prev_e, prev_v = e, v
    out = {}
    for e, v in q.items():
        y, m = int(e[:4]), int(e[5:7])
        if int(e[8:10]) < 15:   # 季末落在月初（例如 1/1）算上個月
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        out[f"{y}Q{(m - 1) // 3 + 1}"] = v
    return out


def p_aicycle():
    errs, out = [], {}
    contact = os.environ.get("SEC_CONTACT", "").strip()
    hdr = {"User-Agent": f"intel-terminal {contact}" if "@" in contact else "intel-terminal personal research", "Accept": "application/json"}
    per = {}
    for tk, name, cik in AI_CAPEX:
        best = None
        for con in AI_CAPEX_CONCEPTS:
            try:
                r = S.get(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{con}.json", headers=hdr, timeout=40); time.sleep(0.2)
                if r.status_code != 200:
                    continue
                qs = _sec_quarters(r.json().get("units", {}).get("USD", []))
                if qs and (best is None or max(qs) > max(best)):
                    best = qs
            except Exception as e:  # noqa: BLE001
                errs.append(f"SEC {tk}: {safe_err(e)}")
        if best:
            per[tk] = best
    if per:
        allq = sorted(set().union(*[set(v) for v in per.values()]))
        cur_q = f"{TODAY_TPE.year}Q{(TODAY_TPE.month - 1) // 3 + 1}"
        qs = [q for q in allq if q < cur_q]
        def tot(q, need=None):
            ks = need or [t for t in per if q in per[t]]
            return sum(per[t][q] for t in ks if q in per[t]) if all(q in per[t] for t in ks) else None
        rows, partial = [], None
        for q in qs[-13:]:
            ly = f"{int(q[:4]) - 1}{q[4:]}"
            common = [t for t in per if q in per[t] and ly in per[t]]   # 同一批公司才比年增
            a, b = sum(per[t][q] for t in common), sum(per[t][ly] for t in common)
            row = {"q": q, "total": round(sum(per[t][q] for t in per if q in per[t]) / 1e9, 1), "yoy": round(100 * (a / b - 1), 1) if b else None,
                   "n": sum(1 for t in per if q in per[t]), "by": {t: round(per[t][q] / 1e9, 1) for t in per if q in per[t]}}
            if row["n"] >= len(per) - 1:   # 至少四家都公布了才算完整的一季
                rows.append(row)
            else:
                partial = row
        rows = rows[-12:]
        for q in qs:
            hist_put("ai_capex", "total", q, round(sum(per[t][q] for t in per if q in per[t]) / 1e9, 2))
        out["capex"] = {"rows": rows, "partial": partial, "names": {tk: nm for tk, nm, _ in AI_CAPEX if tk in per}, "missing": [nm for tk, nm, _ in AI_CAPEX if tk not in per]}
    # 指引：財報後新聞標題，Gemini 擷取（翻過的標題存快取）
    try:
        cache = json.loads(AI_GUIDE_CACHE.read_text(encoding="utf-8")) if AI_GUIDE_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    heads = []
    for tk, name, _ in AI_CAPEX:
        q = {"MSFT": "Microsoft", "GOOGL": "Alphabet", "AMZN": "Amazon", "META": "Meta", "ORCL": "Oracle"}[tk]
        try:
            for n in _gnews(f'{q} capex OR "capital expenditures" guidance when:120d', limit=8, lang="en"):
                heads.append((tk, n))
        except Exception as e:  # noqa: BLE001
            errs.append(f"指引新聞 {tk}: {safe_err(e)}")
    todo = [(tk, n) for tk, n in heads if n["title"] not in cache][:40]
    if todo and GEMINI_KEY:
        lines = "\n".join(f"{i}. [{tk}] {n['title']}" for i, (tk, n) in enumerate(todo))
        prompt = ("下面是美國雲端業者財報相關新聞標題。逐則判斷有沒有明確寫出「資本支出（capex）的金額指引或方向」。\n"
                  "amount：標題裡的資本支出金額，單位十億美元（例如 $205 billion 就填 205），沒有寫就 null；year：指的是哪一年（例如 2026），不確定就 null；"
                  "dir：上調｜維持｜下調｜無（標題沒講方向就無）；zh：一句繁體中文摘要，20 字內。\n"
                  "只回 JSON：{\"items\": [{\"i\": 編號, \"amount\": 數字或 null, \"year\": 數字或 null, \"dir\": \"\", \"zh\": \"\"}]}\n\n" + lines)
        try:
            data, _m = _gemini_json(prompt, max_tokens=4000, timeout=60, lite_first=True, max_models=2)
            for r in _items_of(data):
                try:
                    tk, n = todo[int(r.get("i"))]
                except (TypeError, ValueError, IndexError):
                    continue
                cache[n["title"]] = {"tk": tk, "amount": num(r.get("amount")), "year": r.get("year"), "dir": str(r.get("dir") or "無"), "zh": str(r.get("zh") or "")[:40],
                                     "at": n.get("at") or "", "url": n.get("url"), "source": n.get("source")}
        except Exception as e:  # noqa: BLE001
            errs.append("指引判讀: " + safe_err(e))
        cache = dict(list(cache.items())[-400:])
        write_json(AI_GUIDE_CACHE, cache)
    guide = {}
    for t, g in cache.items():
        if g.get("dir") in ("上調", "維持", "下調") or g.get("amount"):
            cur = guide.get(g["tk"])
            if not cur or (g.get("at") or "") > (cur.get("at") or ""):
                guide[g["tk"]] = {**g, "title": t}
    out["guide"] = [{"name": nm, **guide[tk]} for tk, nm, _ in AI_CAPEX if tk in guide]
    # 台灣 AI 供應鏈月營收
    try:
        headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"} if FINMIND_TOKEN else {}
        ser = {}
        for code, name in AI_TW:
            j = gjson("https://api.finmindtrade.com/api/v4/data", params={"dataset": "TaiwanStockMonthRevenue", "data_id": code, "start_date": "2014-01-01"}, headers=headers)
            for r in j.get("data") or []:
                ser.setdefault(code, {})[f"{r['revenue_year']}{r['revenue_month']:02d}"] = r["revenue"]
            time.sleep(0.3)
        common = sorted(set.intersection(*[set(v) for v in ser.values()])) if ser else []
        last = common[-1]
        def ymd(ym, k):
            y, m = int(ym[:4]), int(ym[4:]) + k; y += (m - 1) // 12; m = (m - 1) % 12 + 1; return f"{y}{m:02d}"
        T = {m: sum(ser[c][m] for c in ser) for m in common}
        yoy = lambda m: round(100 * (T[m] / T[ymd(m, -12)] - 1), 1) if ymd(m, -12) in T else None
        y3 = lambda m: round(100 * (sum(T[ymd(m, -i)] for i in range(3)) / sum(T[ymd(m, -12 - i)] for i in range(3)) - 1), 1) if all(ymd(m, -12 - i) in T for i in range(3)) else None
        firms = []
        for code, name in AI_TW:
            s = ser.get(code, {})
            if last in s and ymd(last, -12) in s:
                f3 = 100 * (sum(s.get(ymd(last, -i), 0) for i in range(3)) / max(1, sum(s.get(ymd(last, -12 - i), 0) for i in range(3))) - 1)
                firms.append({"code": code, "name": name, "yoy": round(100 * (s[last] / s[ymd(last, -12)] - 1), 1), "yoy3": round(f3, 1), "v": round(s[last] / 1e8)})
        for m in common[-60:]:
            if yoy(m) is not None:
                hist_put("ai_tw", "yoy", f"{m[:4]}-{m[4:]}", yoy(m))
        out["tw"] = {"month": f"{last[:4]}-{last[4:]}", "total": round(T[last] / 1e8), "yoy": yoy(last), "yoy3": y3(last),
                     "spark": [y3(m) for m in common[-24:]], "firms": sorted(firms, key=lambda f: -f["yoy3"])}
        # 驗證：雲端資本支出年增 vs 台灣 AI 供應鏈營收年增，誰領先幾季（2014 起）
        if per:
            capq = {}
            for q in sorted(set().union(*[set(v) for v in per.values()])):
                ly = f"{int(q[:4]) - 1}{q[4:]}"; cm = [t for t in per if q in per[t] and ly in per[t]]
                if len(cm) >= 3:
                    capq[q] = 100 * (sum(per[t][q] for t in cm) / sum(per[t][ly] for t in cm) - 1)
            twq = {}
            for m in common:
                q = f"{m[:4]}Q{(int(m[4:]) - 1) // 3 + 1}"
                if int(m[4:]) % 3 == 0 and yoy(m) is not None and y3(m) is not None:
                    twq[q] = y3(m)
            def qadd(q, k):
                y, n = int(q[:4]), int(q[5:]) - 1 + k; return f"{y + n // 4}Q{n % 4 + 1}"
            res = []
            for lag in range(0, 5):
                ks = [q for q in capq if qadd(q, lag) in twq]
                if len(ks) >= 16:
                    a = [capq[q] for q in ks]; b = [twq[qadd(q, lag)] for q in ks]
                    ma, mb = sum(a) / len(a), sum(b) / len(b)
                    va = sum((x - ma) ** 2 for x in a) ** .5; vb = sum((y - mb) ** 2 for y in b) ** .5
                    res.append({"lag": lag, "corr": round(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb), 2) if va and vb else None, "n": len(ks)})
            out["leadtest"] = res
    except Exception as e:  # noqa: BLE001
        errs.append("台灣供應鏈營收: " + safe_err(e))
    # DRAM 現貨（集邦科技 DRAMeXchange 首頁）：只留漲跌幅，不重製報價
    try:
        t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", get("https://www.dramexchange.com/").text))
        dram = []
        for nm in ("DDR5 16Gb (2Gx8) 4800/5600", "DDR4 16Gb (2Gx8) 3200", "DDR4 8Gb (1Gx8) 3200", "DDR5 RDIMM 32GB"):
            i = t.find(nm)
            if i < 0:
                continue
            m = re.search(r"(-?\d+(?:\.\d+)?)\s*%", t[i:i + 400])
            if m:
                dram.append({"name": nm.split(" (")[0].replace(" 4800/5600", ""), "chg": num(m.group(1))})
        upd = re.search(r"Last Update:\s*([A-Za-z]{3}\.?\s*\d{1,2}\s*\d{4})", t)
        out["dram"] = {"items": dram, "asof": upd.group(1) if upd else ""}
        if not dram:
            errs.append("DRAM：頁面格式變了")
    except Exception as e:  # noqa: BLE001
        errs.append("DRAM: " + safe_err(e))
    if not out:
        raise RuntimeError("aicycle: " + "; ".join(errs))
    cx = (out.get("capex") or {}).get("rows") or []
    tw = out.get("tw") or {}
    gd = [g for g in out.get("guide") or [] if g.get("dir") == "下調"]
    if gd:
        verdict, tone = f"{'、'.join(g['name'] for g in gd)}下調資本支出指引：上游燃料開始收，留意台灣供應鏈 1～2 季後放緩", "red"
    elif cx and (cx[-1].get("yoy") or 0) > 30 and (tw.get("yoy3") or 0) > 20:
        verdict, tone = f"上游還在加速（資本支出年增 {cx[-1]['yoy']:.0f}%），台灣供應鏈營收近 3 月年增 {tw['yoy3']:.0f}%：循環仍在擴張", "green"
    elif cx and len(cx) >= 2 and (cx[-1].get("yoy") or 0) < (cx[-2].get("yoy") or 0) - 10:
        verdict, tone = "資本支出年增明顯放慢：成長還在、但速度在降，這通常是循環轉折的第一步", "amber"
    else:
        verdict, tone = "循環平穩", "green"
    out.update({"verdict": verdict, "tone": tone, "errs": errs[:6],
                "src": "SEC 財報 XBRL（微軟、Google、亞馬遜、Meta、甲骨文購置不動產廠房設備）、財報後新聞（AI 擷取指引）、FinMind 月營收、DRAMeXchange（只放漲跌）"})
    return out



# ---------- 論點追蹤：每天把各論點的證據對一次，主論點的推翻條件觸發才發 Slack；能量化的寫進預測帳本 ----------
THESES_STATE = DATA / "theses_state.json"
TIER_NAME = {"main": "主論點", "watch": "觀察", "keep": "保留"}
THESES = [  # id, 層級, 範圍, 標題, 主張, 推翻條件（文字）
    ("t1", "main", "全球", "AI 資本支出到 2027 上半年不收手", "雲端五大的資本支出年增維持在 20% 以上，台灣供應鏈營收跟著走", "兩家以上下調資本支出指引，或最新一季資本支出年增跌破 20%"),
    ("t3", "main", "全球", "信用風險從最弱一端累積", "CCC 級利差先擴大，壓力會一路傳到高收益債、投資級和台灣企業", "CCC 級利差跌回近 3 年第 50 百分位以下"),
    ("t2", "main", "台灣", "非 AI 經濟偏弱", "電子出口很強，但非電子出口、公司新設、就業偏弱，是兩速經濟", "非電子出口（總出口扣掉電子零組件、資通與視聽）近 3 月年增連兩個月超過 10%，而且公司新設轉為年增"),
    ("t6", "main", "台灣", "民間消費降級", "錢往便宜的通路走，百貨和非必需品落後整體", "刷卡百貨類追上整體，而且非必需品不再落後食品"),
    ("t13", "main", "台灣", "台股跑在實體經濟前面", "加權指數漲幅遠大於景氣同時指標，股價先反映了還沒發生的成長", "加權指數 1 年漲幅減景氣同時指標年增，差距縮到 20 個百分點以下"),
    ("t5", "watch", "全球", "美國把供應鏈推往墨西哥／本土", "台灣對美、墨出口持續超過對中港，政策面還在推", "對美出口近 3 月年增落後中港 10 個百分點以上"),
    ("t10", "watch", "全球", "關稅讓美國核心通膨再起", "核心 PCE 停在 3% 以上，而且往上", "核心 PCE 跌破 2.7%，而且 3 個月往下"),
    ("t12", "watch", "全球", "貨櫃運價年底前上漲", "Drewry WCI 到年底高於 10 月中（4,485 美元）", "WCI 比起始值低 15% 以上"),
    ("g1", "watch", "全球", "日本升息與套利交易回補", "日銀繼續升息、日圓轉強，借日圓買資產的錢會被迫回補", "日銀半年沒升息，而且日圓 3 個月貶超過 3%"),
    ("t9", "watch", "台灣", "電力成為台灣 AI 瓶頸", "夏季尖峰備轉容量率常掉到 6% 以下，用電成長追不上", "2027 夏季（6～9 月）備轉從沒低於 10%"),
    ("t4", "keep", "台灣", "景氣年底見頂", "dalta 領先指標 6 月見高，同時指標年底前後轉弱", "dalta 領先指標再創新高"),
    ("t7", "keep", "台灣", "房市量縮價撐", "買賣棟數縮，房價沒跟著跌", "台北房價指數半年跌超過 3%，或全台買賣棟數近 3 月年增超過 5%"),
    ("t8", "keep", "台灣", "出生數再創新低", "近 12 個月出生數比前 12 個月少", "近 12 個月出生數轉為年增"),
    ("t11", "keep", "全球", "美國勞動市場放緩不衰退", "失業率緩升、初領失業金低，沒進衰退", "失業率觸發 Sahm 規則（3 月平均比 12 個月低點高 0.5）"),
    ("t14", "keep", "全球", "開源 AI 帶動 AI 新公司", "開源模型降低門檻，軟體與 AI 服務的新公司和營收變多", "資訊服務業營收轉為年減"),
    ("t15", "keep", "台灣", "醫美抗老擴張", "醫美皮膚診所營業中家數持續增加", "醫美皮膚營業中家數半年減少（累積滿半年紀錄前，改用新開家數，而且去年同期至少 20 家才判）"),
    ("g2", "keep", "全球", "中國內需弱", "中國國內需求疲弱，從外面買的原料和材料跟著弱（李克強指數思路，不用官方數字）", "台灣對中港非機電出口近 3 月年增超過 5%，而且銅價半年漲超過 10%"),
    ("g3", "keep", "全球", "美元走弱週期", "美元指數半年往下，資金往美國以外走", "美元指數半年漲超過 5%"),
]
THESES_PRED = {  # 論點 → 寫進預測帳本的一條可驗證預測（指標名、比較、門檻、到期、機率、文字）；門檻 None＝用寫入當下的值
    "t1": ("ai_capex_yoy", ">", 20, "2027-03-31", 0.65, "雲端五大 2027 年第 1 季資本支出年增仍高於 20%"),
    "t3": ("ccc_pct", ">=", 70, "2027-01-15", 0.6, "2027/1/15 CCC 級利差仍在近 3 年第 70 百分位以上"),
    "t2": ("nonel_exp", "<", 10, "2026-12-01", 0.45, "2026 年 12 月非電子出口近 3 月年增低於 10%"),
    "t6": ("dept_rel", "<", 0, "2026-12-01", 0.65, "2026 年 12 月刷卡百貨類年增仍落後整體"),
    "t13": ("tx_gap", "<", None, "2027-04-15", 0.65, "2027/4/15 台股年漲幅減景氣同時指標年增的差距比現在小"),
    "t5": ("us_cn", ">", 1, "2026-12-01", 0.75, "2026 年 12 月台灣對美出口仍高於對中港"),
    "t10": ("core_pce", ">=", 3, "2026-12-01", 0.5, "美國 2026 年 12 月核心 PCE 年增在 3% 以上"),
    "t12": ("wci", ">", None, "2026-12-31", 0.55, "2026/12/31 Drewry WCI 高於現在"),
    "g1": ("boj", ">", None, "2027-01-01", 0.6, "2027 年 1 月日銀政策利率高於現在"),
    "t9": ("pw_low6", ">=", 3, "2027-09-30", 0.4, "2027 年 9 月底前，當年備轉容量率低於 6% 的天數達 3 天"),
    "t7": ("tpe6", ">", -3, "2027-03-01", 0.7, "2027 年 3 月台北房價指數半年跌幅不超過 3%"),
    "t8": ("births_yoy", "<", 0, "2026-12-01", 0.85, "到 2026 年 12 月，近 12 個月出生數仍比前 12 個月少"),
    "t11": ("us_unemp", "<=", 4.6, "2027-02-01", 0.75, "美國 2027 年 2 月失業率不超過 4.6%"),
    "t15": ("aes_active", ">", None, "2027-04-17", 0.6, "2027/4/17 醫美皮膚營業中診所比現在多"),
    "g3": ("dxy", "<", None, "2027-04-17", 0.5, "2027/4/17 美元指數低於現在"),
    "g2": ("cn_nonee", "<", 5, "2027-03-01", 0.6, "2027 年 3 月台灣對中港非機電出口近 3 月年增仍低於 5%"),
}


def _th_yq(st, sym, rng="2y", interval="1wk"):
    """Yahoo 歷史收盤（6 小時快取在 theses_state；本輪時間不夠就只用快取）。回傳 [(YYYY-MM-DD, close)]"""
    c = st.setdefault("yq", {}).get(sym) or {}
    fresh = c.get("at") and (NOW - datetime.fromisoformat(c["at"].replace("Z", "+00:00"))) < timedelta(hours=6)
    if not fresh and time.time() < SOFT_DEADLINE - 30:
        try:
            j = _yahoo_get(sym, {"range": rng, "interval": interval})["chart"]["result"][0]
            ts, cl = j.get("timestamp") or [], (j["indicators"]["quote"][0].get("close") or [])
            ser = [(datetime.fromtimestamp(t, TPE).strftime("%Y-%m-%d"), round(v, 4)) for t, v in zip(ts, cl) if v is not None]
            if len(ser) >= 20:
                c = {"at": NOW_ISO, "s": ser}; st["yq"][sym] = c
        except Exception as e:  # noqa: BLE001
            log("theses yahoo", sym, safe_err(e))
    return [tuple(x) for x in c.get("s") or []]


def _th_chg(ser, days):
    """序列最後一點對 days 天前的漲跌 %"""
    if len(ser) < 2:
        return None
    d0 = (date_from(ser[-1][0]) - timedelta(days=days)).isoformat()
    base = next((v for d, v in reversed(ser) if d <= d0), None)
    return round((ser[-1][1] / base - 1) * 100, 1) if base else None


def _th_jgb(st):
    """日本 10 年公債殖利率（財務省公開 CSV，免金鑰）：歷史檔一週抓一次、當月檔 6 小時一次，合併成近 400 天序列"""
    c = st.setdefault("jgb", {"s": [], "all_at": None, "at": None})
    def parse(txt):
        out = []
        for ln in txt.splitlines():
            p = ln.split(",")
            if len(p) > 10 and re.match(r"\d{4}/\d{1,2}/\d{1,2}$", p[0]) and re.match(r"-?\d", p[10] or ""):
                y, m, d = p[0].split("/"); out.append([f"{y}-{int(m):02d}-{int(d):02d}", float(p[10])])
        return out
    base = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/"
    old = lambda k, h: not c.get(k) or (NOW - datetime.fromisoformat(c[k].replace("Z", "+00:00"))) > timedelta(hours=h)
    try:
        if time.time() < SOFT_DEADLINE - 30:
            rows = dict(map(tuple, c["s"]))
            if old("all_at", 24 * 7):
                rows.update(dict(map(tuple, parse(get(base + "historical/jgbcme_all.csv", timeout=60).content.decode("utf-8", "replace"))))); c["all_at"] = NOW_ISO
            if old("at", 6):
                rows.update(dict(map(tuple, parse(get(base + "jgbcme.csv", timeout=30).content.decode("utf-8", "replace"))))); c["at"] = NOW_ISO
            c["s"] = [list(x) for x in sorted(rows.items())][-400:]
    except Exception as e:  # noqa: BLE001
        log("theses jgb", safe_err(e))
    return [tuple(x) for x in c["s"]]


def p_theses():
    try:
        st = json.loads(THESES_STATE.read_text(encoding="utf-8")) if THESES_STATE.exists() else {}
    except Exception:  # noqa: BLE001
        st = {}
    R = lambda k: RESULTS.get(k) or load_prev(k) or {}
    today = TODAY_TPE.isoformat()
    M = lambda key, d, v: hist_put("thesis_m", key, d, v)   # 論點用的指標存成序列，帳本到期就用它對答案
    def E(name, txt, s, note=""):
        return {"name": name, "txt": txt, "s": s, "note": note}
    pos = lambda v, hi, lo: None if v is None else (1 if v >= hi else (-1 if v <= lo else 0))   # 越大越支持
    neg = lambda v, lo, hi: None if v is None else (1 if v <= lo else (-1 if v >= hi else 0))   # 越小越支持
    f1 = lambda v, u="%": "—" if v is None else f"{v:+.1f}{u}"
    gm = {(i.get("group"), i.get("label")): i for i in (R("gmacro").get("items") or [])}
    ev, kill, data_note = {}, {}, {}

    # t1 AI 資本支出
    AC = R("aicycle"); rows = (AC.get("capex") or {}).get("rows") or []
    for r in rows:
        y, q = int(r["q"][:4]), int(r["q"][-1])
        M("ai_capex_yoy", f"{y}-{q * 3:02d}-{[31, 30, 30, 31][q - 1]}", r.get("yoy"))
    lq = rows[-1] if rows else {}
    gd = AC.get("guide") or []
    latest = {}
    for g in sorted(gd, key=lambda g: g.get("at") or ""):
        latest[g.get("tk")] = g.get("dir")
    cut = sum(1 for v in latest.values() if v == "下調"); upg = sum(1 for v in latest.values() if v == "上調")
    tw = AC.get("tw") or {}
    sox = _th_yq(st, "^SOX"); sox1y = _th_chg(sox, 365)
    ev["t1"] = [E(f"雲端五大資本支出（{lq.get('q', '—')}）", f"年增 {f1(lq.get('yoy'))}", pos(lq.get("yoy"), 20, 5)),
                E("財報後指引", f"上調 {upg} 家、下調 {cut} 家（共 {len(latest)} 家）", -1 if cut else (1 if upg else 0)),
                E("台灣 AI 供應鏈月營收", f"近 3 月年增 {f1(tw.get('yoy3'))}", pos(tw.get("yoy3"), 15, 0)),
                E("費城半導體 1 年", f1(sox1y), pos(sox1y, 0, -20))]
    kill["t1"] = cut >= 2 or (lq.get("yoy") is not None and lq["yoy"] < 20)

    # t3 信用風險
    UST = R("ust"); UTP = UST.get("tp") or {}
    CR = {r["id"]: r for r in (R("credit").get("rows") or [])}
    ccc, hy, ig = CR.get("BAMLH0A3HYC") or {}, CR.get("BAMLH0A0HYM2") or {}, CR.get("BAMLC0A0CM") or {}
    if ccc.get("pct") is not None:
        M("ccc_pct", ccc.get("asof") or today, ccc["pct"])
    SB = (R("stress").get("bounce") or {}); SF = (R("stress").get("furlough") or {})
    gap = ccc["pct"] - hy["pct"] if ccc.get("pct") is not None and hy.get("pct") is not None else None
    ev["t3"] = [E("CCC 級利差", f"近 3 年第 {ccc.get('pct', '—')} 百分位（一個月前 {ccc.get('pct20', '—')}）", pos(ccc.get("pct"), 80, 50)),
                E("弱端領先（CCC 減高收益債）", "—" if gap is None else f"差 {gap:+.0f} 個百分位", None if gap is None else (1 if gap >= 15 else 0)),
                E("投資級利差", f"第 {ig.get('pct', '—')} 百分位", None if ig.get("pct") is None else (1 if ig["pct"] >= 80 else 0), "到 80 以上＝已擴散到體質好的公司"),
                E("台灣退票金額比率", f"{SB.get('ratio_amt', '—')}%（{'創 12 個月新高' if SB.get('hi12') else '沒創新高'}，金額 3 月年增 {f1(SB.get('amt3_yoy'))}）",
                  None if not SB else (1 if SB.get("hi12") or (SB.get("amt3_yoy") or 0) >= 10 else 0)),
                E("減班休息", f"{(SF.get('latest') or {}).get('v', '—')} 人（{'連兩期增加' if SF.get('up2') else '沒有連增'}）", None if not SF else (1 if SF.get("up2") else 0)),
                E("美債期限溢酬", "—" if not UTP else f"{UTP['v']:.2f}%（1 年 {f1(UTP.get('chg1y'), ' 個百分點')}）", None if not UTP or UTP.get("chg1y") is None else pos(UTP["chg1y"], 0.3, -0.2),
                  "往上＝借長錢更貴，最弱的公司再融資最先撐不住")]
    kill["t3"] = ccc.get("pct") is not None and ccc["pct"] < 50

    # t2 非 AI 經濟
    EX = R("exports"); G = {g["name"]: g for g in (EX.get("goods") or [])}
    tr = [G[k]["yoy3"] for k in ("機械", "基本金屬", "塑橡膠") if k in G and G[k].get("yoy3") is not None]
    el = [G[k]["yoy3"] for k in ("電子零組件", "資通與視聽") if k in G and G[k].get("yoy3") is not None]
    tra = round(sum(tr) / len(tr), 1) if len(tr) == 3 else None
    ela = round(sum(el) / len(el), 1) if len(el) == 2 else None
    if tra is not None and EX.get("month"):
        M("nonai_exp", EX["month"] + "-01", tra)
    BZ, TX = R("bizlife"), R("taxreg")
    NE = EX.get("nonel") or {}
    nel = NE.get("yoy3")
    if nel is not None and NE.get("month"):
        M("nonel_exp", NE["month"] + "-01", nel)
    ev["t2"] = [E("非電子出口（扣掉電子零組件、資通與視聽）", f"近 3 月年增 {f1(nel)}，占總出口 {NE.get('share', '—')}%", neg(nel, 5, 10)),
                E("台灣隱形冠軍營收（運動鞋、自行車、高爾夫等 8 類，含海外工廠）", f"近 3 月年增 {f1(R('champions').get('index'))}（{R('champions').get('up_n', '—')}／{R('champions').get('n', '—')} 類成長）", neg(R("champions").get("index"), 0, 8), "出口統計看不到台商海外生產，這項補上"),
                E("傳產三類（機械、基本金屬、塑橡膠）", f"近 3 月年增平均 {f1(tra)}", None, "參考用：機械含半導體設備、基本金屬有價格因素"),
                E("電子與非電子的出口差距", "—" if nel is None or ela is None else f"電子 {ela:+.0f}% vs 非電子 {nel:+.0f}%", None if nel is None or ela is None else (1 if ela - nel >= 20 else (-1 if ela - nel < 5 else 0))),
                E("公司新設", f"近 3 月年增 {f1(BZ.get('new_y3'))}，解散 {f1(BZ.get('close_y3'))}", neg(BZ.get("new_y3"), -3, 3)),
                E("營業登記新設（近 6 月）", f"年增 {f1(TX.get('raw_yoy'))}", neg(TX.get("raw_yoy"), -3, 3)),
                E("減班休息", f"{(SF.get('latest') or {}).get('v', '—')} 人，比上期 {'+' if (SF.get('chg') or 0) >= 0 else ''}{SF.get('chg', '—')}", None if not SF else (1 if SF.get("up2") else 0))]
    ne = hist_get("thesis_m", "nonel_exp", 2)
    if nel is None:
        data_note["t2"] = "非電子出口（新指標）下一次抓出口資料後出現，在那之前先不判斷"
    kill["t2"] = len(ne) == 2 and min(ne) > 10 and (BZ.get("new_y3") or -1) > 0

    # t6 消費降級
    CD = {r["cat"]: r for r in (R("cards").get("rows") or [])}
    dept = (CD.get("百貨") or {}).get("rel")
    disc = [CD[k]["rel"] for k in ("百貨", "衣", "文教康樂") if (CD.get(k) or {}).get("rel") is not None]
    food = (CD.get("食") or {}).get("rel")
    dgap = round(sum(disc) / len(disc) - food, 1) if len(disc) == 3 and food is not None else None
    if dept is not None and R("cards").get("month"):
        M("dept_rel", R("cards")["month"] + "-01", dept)
    RT = {r["name"]: r for r in (R("consume").get("retail") or [])}
    dtk, hyp = (RT.get("百貨公司") or {}).get("yoy"), (RT.get("零售式量販店") or {}).get("yoy")
    up = next((u for u in (TX.get("up") or []) if u.get("code") == "471912"), None)
    car = (R("cars").get("car") or {})
    ev["t6"] = [E("刷卡百貨類 vs 整體", f"相對 {f1(dept, ' 個百分點')}", neg(dept, -3, 0)),
                E("非必需（百貨、衣、文教康樂）vs 食", f"{f1(dgap, ' 個百分點')}", neg(dgap, -2, 2)),
                E("百貨公司客單價", f"年增 {f1(dtk)}（量販 {f1(hyp)}）", neg(dtk, -2, 2)),
                E("量販店新設登記", "—" if not up else f"近 6 月 {up['n6']} 家，去年 {up['ly6']} 家", None if not up else (1 if up["n6"] > up["ly6"] * 1.2 else 0)),
                E("新車掛牌", f"近 3 月年增 {f1(car.get('y3'))}", neg(car.get("y3"), 0, 5), "大額消費")]
    kill["t6"] = dept is not None and dept > 0 and dgap is not None and dgap >= 0

    # t13 台股跑在實體前面
    twii = _th_yq(st, "^TWII"); tx1y = _th_chg(twii, 365)
    coin_yoy = None
    try:
        coin = dict(json.loads((DATA / "lead_series.json").read_text(encoding="utf-8"))["coin"]); cm = max(coin); cp = f"{int(cm[:4]) - 1}{cm[4:]}"
        coin_yoy = round((coin[cm] / coin[cp] - 1) * 100, 1) if cp in coin else None
    except Exception:  # noqa: BLE001
        cm = None
    txg = round(tx1y - coin_yoy, 1) if tx1y is not None and coin_yoy is not None else None
    if txg is not None:
        M("tx_gap", today, txg)
    DL = R("dlead"); hi52 = max((v for d, v in twii if d >= (TODAY_TPE - timedelta(days=365)).isoformat()), default=None)
    off = round((twii[-1][1] / hi52 - 1) * 100, 1) if twii and hi52 else None
    dl_hi = max((v for v in ((DL.get("series") or {}).get("B") or []) if v is not None), default=None)
    ev["t13"] = [E("加權指數 1 年漲幅", f1(tx1y), pos(tx1y, 30, 10)),
                 E("景氣同時指標年增", f"{f1(coin_yoy)}（{cm[:4] + '/' + cm[4:] if cm else '—'}）", None),
                 E("股價減景氣的差距", f1(txg, " 個百分點"), pos(txg, 30, 10)),
                 E("dalta 領先指標", f"{DL.get('value', '—')}，3 個月 {f1(DL.get('chg3'), '')}", None if DL.get("chg3") is None else (1 if DL["chg3"] < 0 else -1), DL.get("status") or ""),
                 E("離 1 年高點", f1(off), None, "回落 15% 以上＝差距正在被修正"),
                 E("美債 10 年實質利率", "—" if R("ust").get("real10") is None else f"{R('ust')['real10']:.2f}%", pos(R("ust").get("real10"), 2.0, 1.0),
                   "實質利率高、股價還在漲＝估值更撐不住")]
    INS = R("insure"); _fi = {x.get("name"): x for x in ((INS.get("funds") or {}).get("items") or [])}; _st = _fi.get("股票") or {}
    _std = None if _st.get("now") is None or _st.get("ye") is None else round(_st["now"] - _st["ye"], 1)
    _ivs, _ivl = (INS.get("life") or {}).get("inv_share"), (INS.get("life") or {}).get("inv_share_ly")
    ev["t13"] += [E("壽險資金的股票占比", "—" if _std is None else f"{_st['now']:.1f}%（比去年底 {_std:+.1f} 點）", pos(_std, 1.0, -1.0),
                    "保險公司把錢搬進股市＝資金推著股價走，不是獲利"),
                  E("新保單裡投資型占比", "—" if _ivs is None else f"{_ivs:.0f}%" + ("" if _ivl is None else f"（去年同期 {_ivl:.0f}%）"), pos(_ivs, 30, 15),
                    "一般人透過保險追股市的程度")]
    kill["t13"] = txg is not None and txg < 20

    # t5 供應鏈往美墨
    MK = {m["name"]: m for m in (EX.get("markets") or [])}; XT = {m["name"]: m for m in (EX.get("extra") or [])}
    us, cn, mx = MK.get("美國") or {}, MK.get("中國大陸及香港") or {}, XT.get("墨西哥") or {}
    ratio = round(us["v"] / cn["v"], 2) if us.get("v") and cn.get("v") else None
    if ratio is not None and EX.get("month"):
        M("us_cn", EX["month"] + "-01", ratio)
    d30 = (TODAY_TPE - timedelta(days=30)).isoformat()
    usp = [x for x in (R("uspolicy").get("items") or []) if x.get("hot") and (x.get("date") or "") >= d30 and x.get("src") in ("BIS", "USTR 新聞稿", "USTR")]
    ygap = round(us["yoy3"] - cn["yoy3"], 1) if us.get("yoy3") is not None and cn.get("yoy3") is not None else None
    ev["t5"] = [E("對美 vs 對中港出口", "—" if ratio is None else f"{us['v']:.0f} vs {cn['v']:.0f} 億美元（{ratio:.2f} 倍）", None if ratio is None else (1 if ratio >= 1.1 else (-1 if ratio < 0.9 else 0))),
                E("近 3 月年增差（美減中港）", f1(ygap, " 個百分點"), pos(ygap, 5, -5)),
                E("對墨西哥出口", f"近 3 月年增 {f1(mx.get('yoy3'))}", pos(mx.get("yoy3"), 15, 0)),
                E("美國貿易政策（近 30 天 BIS／USTR 重點）", f"{len(usp)} 則", 1 if len(usp) >= 3 else 0)]
    kill["t5"] = ygap is not None and ygap <= -10

    # t10 美國核心通膨
    pce, cpi = gm.get(("美國", "核心 PCE 年增")) or {}, gm.get(("美國", "CPI 年增")) or {}
    ps = [v for v in (pce.get("spark") or []) if v is not None]
    p3 = round(ps[-1] - ps[-4], 2) if len(ps) >= 4 else None
    if pce.get("raw") is not None and pce.get("period"):
        M("core_pce", pce["period"][:7] + "-01", pce["raw"])
    ev["t10"] = [E("核心 PCE 年增", f"{pce.get('value', '—')}（{pce.get('period', '')}）", pos(pce.get("raw"), 3.0, 2.6)),
                 E("核心 PCE 3 個月變化", f1(p3, " 個百分點"), pos(p3, 0.1, -0.1)),
                 E("CPI 年增", f"{cpi.get('value', '—')}（比上月 {f1(cpi.get('delta'), '')}）", None if cpi.get("raw") is None else (1 if cpi["raw"] >= 3 and (cpi.get("delta") or 0) > 0 else (-1 if cpi["raw"] < 2.5 else 0)))]
    kill["t10"] = pce.get("raw") is not None and pce["raw"] < 2.7 and p3 is not None and p3 < 0

    # t12 貨櫃運價
    LG = R("logistics"); wci = ((LG.get("drewry") or {}).get("wci") or {})
    wv = wci.get("value")
    if wv:
        try:
            M("wci", datetime.strptime(wci["date"], "%d %b %Y").date().isoformat(), wv)
        except Exception:  # noqa: BLE001
            M("wci", today, wv)
    base = st.setdefault("base", {}).setdefault("wci", wv) if wv else (st.get("base") or {}).get("wci")
    w4 = hist_get("thesis_m", "wci", 5)
    w4c = round((w4[-1] / w4[0] - 1) * 100, 1) if len(w4) >= 3 else wci.get("chg_pct")
    lanes = (LG.get("drewry") or {}).get("lanes") or []
    fbx = next((x for x in (LG.get("fbx") or []) if x.get("code") == "FBX"), {})
    nup, ndn = sum(1 for x in lanes if (x.get("chg") or 0) > 0), sum(1 for x in lanes if (x.get("chg") or 0) < 0)
    ev["t12"] = [E("Drewry WCI", "—" if not wv else f"{wv:,.0f} 美元／40 呎（起始 {base:,.0f}）", None if not wv or not base else (1 if wv > base * 1.03 else (-1 if wv < base * 0.97 else 0))),
                 E("WCI 近幾週", f1(w4c), pos(w4c, 0.5, -3)),
                 E("Freightos FBX 全球", f1(fbx.get("chg")), pos(fbx.get("chg"), 0.5, -3)),
                 E("Drewry 主要航線", f"{nup} 條漲、{ndn} 條跌", None if not lanes else (1 if nup > ndn else (-1 if ndn > nup else 0))),
                 E("風暴逼近港口", f"{len(LG.get('threat') or [])} 個", 1 if LG.get("threat") else 0, "會短暫推高運價")]
    kill["t12"] = bool(wv and base and wv < base * 0.85)

    # g1 日本
    bj = gm.get(("日本", "政策利率")) or {}; bs = [v for v in (bj.get("spark") or []) if v is not None]
    b6 = round(bs[-1] - bs[-7], 2) if len(bs) >= 7 else None
    if bj.get("raw") is not None and bj.get("period"):
        M("boj", bj["period"][:7] + "-01", bj["raw"])
    jpy = _th_yq(st, "JPY=X"); j3 = _th_chg(jpy, 91)
    jgb = _th_jgb(st); jg3 = None
    if jgb:
        M("jgb10", jgb[-1][0], jgb[-1][1])
        d0 = (date_from(jgb[-1][0]) - timedelta(days=91)).isoformat(); b0 = next((v for d, v in reversed(jgb) if d <= d0), None)
        jg3 = round(jgb[-1][1] - b0, 2) if b0 is not None else None
    vix = next((x for x in (R("fear").get("items") or []) if x.get("sym") == "^VIX"), {})
    ev["g1"] = [E("日銀政策利率", f"{bj.get('value', '—')}，半年 {f1(b6, ' 個百分點')}", None if b6 is None else (1 if b6 >= 0.2 else (-1 if b6 <= 0 else 0))),
                E("日本 10 年公債殖利率", "—" if not jgb else f"{jgb[-1][1]:.2f}%（3 個月 {f1(jg3, ' 個百分點')}）", pos(jg3, 0.2, -0.1), "往上＝日本利率正常化，借日圓的成本變高"),
                E("美元兌日圓 3 個月", "—" if not jpy else f"{jpy[-1][1]:.1f}（{f1(j3)}）", neg(j3, -3, 3), "往下＝日圓轉強，套利交易有回補壓力"),
                E("VIX", f"{vix.get('value', '—')}", None if vix.get("value") is None else (1 if vix["value"] >= 25 and (j3 or 0) < 0 else 0), "日圓急升又碰上 VIX 跳高＝回補正在發生")]
    kill["g1"] = b6 is not None and b6 <= 0 and j3 is not None and j3 > 3

    # t9 電力
    PW = R("power")
    if PW.get("yday_reserve_pct") is not None:
        M("pw_res", (TODAY_TPE - timedelta(days=1)).isoformat(), PW["yday_reserve_pct"])
    pr = HISTORY.get("thesis_m", {}).get("pw_res") or []
    yr = str(TODAY_TPE.year)
    low6 = sum(1 for d, v in pr if d.startswith(yr) and v < 6)
    M("pw_low6", today, low6)
    sm = [v for v in (PW.get("spark") or []) if v is not None]
    summer = 6 <= TODAY_TPE.month <= 9
    ev["t9"] = [E("近期備轉容量率最低", "—" if not sm else f"{min(sm):.1f}%", None if not sm else (1 if min(sm) < 6 else (-1 if min(sm) > 10 and summer else 0)), "" if summer else "秋冬淡季，關鍵在明年 6～9 月"),
                E(f"{yr} 年備轉低於 6% 的天數", f"{low6} 天（從開始記錄算）", 1 if low6 >= 3 else 0),
                E("供電燈號", f"{PW.get('level', '—')}燈，尖峰 {(PW.get('peak_mw') or 0):,.0f} MW", None if not PW.get("level") else (1 if PW["level"] in ("橙", "紅", "黑") else 0))]
    kill["t9"] = TODAY_TPE.month >= 10 and TODAY_TPE.year >= 2027 and not any(v < 10 for d, v in pr if d.startswith(yr) and "06" <= d[5:7] <= "09")

    # t4 景氣見頂
    pend, conf = DL.get("pending") or {}, DL.get("confirmed") or {}
    LD = (R("lead").get("lead") or {})
    ev["t4"] = [E("dalta 領先指標", DL.get("status") or "—", 1 if pend.get("kind") == "峰" or conf.get("kind") == "峰" else (-1 if (DL.get("chg3") or 0) > 0 else 0)),
                E("國發會領先指標", f"{LD.get('value', '—')}，連 {LD.get('streak', '—')} 個月{'升' if (LD.get('streak') or 0) > 0 else '降'}", None if LD.get("streak") is None else (-1 if LD["streak"] >= 3 else (1 if LD["streak"] <= -2 else 0)), "國發會比 dalta 晚約 3 個月"),
                E("景氣燈號", f"{LD.get('signal', '—')}燈 {LD.get('score', '')} 分", None if not LD.get("signal") else (1 if LD["signal"] == "紅" else 0), "紅燈＝過熱")]
    kill["t4"] = DL.get("value") is not None and dl_hi is not None and DL["value"] >= dl_hi

    # t7 房市
    HF = R("housefc")
    if HF.get("tpe_6m") is not None and HF.get("tpe_month"):
        M("tpe6", f"{HF['tpe_month'][:4]}-{HF['tpe_month'][4:]}-01", HF["tpe_6m"])
    ev["t7"] = [E("全台買賣棟數", f"近 3 月年增 {f1(HF.get('vol_yoy3'))}", neg(HF.get("vol_yoy3"), -5, 5)),
                E("台北房價指數", f"半年 {f1(HF.get('tpe_6m'))}、1 年 {f1(HF.get('tpe_12m'))}", None if HF.get("tpe_12m") is None else (1 if HF["tpe_12m"] > -1 else (-1 if HF["tpe_12m"] < -3 else 0))),
                E("新增房貸金額", f"近 3 月年增 {f1(HF.get('mort_amt_y3'))}", neg(HF.get("mort_amt_y3"), 0, 10))]
    kill["t7"] = (HF.get("tpe_6m") is not None and HF["tpe_6m"] < -3) or (HF.get("vol_yoy3") is not None and HF["vol_yoy3"] > 5)

    # t8 出生數
    BR = R("births"); tw_ = BR.get("towns") or []
    n12, p12 = sum(t[2] for t in tw_ if len(t) > 3 and t[2]), sum(t[3] for t in tw_ if len(t) > 3 and t[3])
    by = round((n12 / p12 - 1) * 100, 1) if n12 and p12 and BR.get("prev_ok") else None
    if by is not None and BR.get("month"):
        M("births_yoy", f"{BR['month'][:4]}-{BR['month'][4:]}-01", by)
    ev["t8"] = [E("近 12 個月出生數", "—" if by is None else f"{n12:,} 人，前 12 個月 {p12:,}（{by:+.1f}%）", neg(by, -1, 1))]
    kill["t8"] = by is not None and by > 0

    # t11 美國勞動
    ue, cl = gm.get(("美國", "失業率")) or {}, gm.get(("美國", "初領失業金")) or {}
    us_ = [v for v in (ue.get("spark") or []) if v is not None]
    sahm = None
    if len(us_) >= 14:
        ma = [sum(us_[i - 2:i + 1]) / 3 for i in range(2, len(us_))]
        sahm = round(ma[-1] - min(ma[-13:-1]), 2)
    if ue.get("raw") is not None and ue.get("period"):
        M("us_unemp", ue["period"][:7] + "-01", ue["raw"])
    u12 = round(us_[-1] - us_[-13], 1) if len(us_) >= 13 else None
    ev["t11"] = [E("失業率", f"{ue.get('value', '—')}，1 年 {f1(u12, ' 個百分點')}", None if u12 is None else (1 if 0 <= u12 < 0.5 else (-1 if u12 >= 0.5 else 0)), "微升＝放緩；降＝還很緊"),
                 E("Sahm 規則", "—" if sahm is None else f"{sahm:+.2f}（到 +0.5 觸發）", None if sahm is None else (1 if sahm < 0.3 else (-1 if sahm >= 0.5 else 0))),
                 E("初領失業金", f"{cl.get('value', '—')}", None if cl.get("raw") is None else (1 if cl["raw"] < 260000 else (-1 if cl["raw"] > 300000 else 0)))]
    kill["t11"] = sahm is not None and sahm >= 0.5

    # t14 開源 AI
    CF = {x["name"]: x for x in ((R("consume").get("focus") or []) + (R("consume").get("up") or []))}
    sw, info = (CF.get("電腦程式設計、諮詢及相關服務業") or {}).get("yoy"), (CF.get("資訊服務業") or {}).get("yoy")
    oss = R("ossuse"); hot2 = sum(1 for h in (oss.get("hot") or []) if (h.get("sig") or 0) >= 2)
    sw_reg = next((u for u in (TX.get("up") or []) if u.get("code") == "483112"), None)
    ev["t14"] = [E("資訊服務業營收", f"年增 {f1(info)}", pos(info, 10, 0)),
                 E("程式設計與諮詢營收", f"年增 {f1(sw)}", pos(sw, 15, 0), "統一發票，只算台灣"),
                 E("市場重要的開源專案", f"這輪 {hot2} 個（重要性 2 分以上）", None, "看量的變化，不單獨判斷"),
                 E("電腦套裝軟體零售新設", "—" if not sw_reg else f"近 6 月 {sw_reg['n6']} 家，去年 {sw_reg['ly6']}", None if not sw_reg else (1 if sw_reg["n6"] > sw_reg["ly6"] * 1.2 else 0))]
    kill["t14"] = info is not None and info < 0

    # t15 醫美
    cg = next((g for g in (R("clinics").get("groups") or []) if g.get("g") == "醫美皮膚"), {})
    if cg.get("yoy") is not None:
        M("aes_yoy", today, cg["yoy"])
    if cg.get("active"):
        M("aes_active", today, cg["active"])
    act = HISTORY.get("thesis_m", {}).get("aes_active") or []
    a6 = next((v for d, v in reversed(act) if d <= (TODAY_TPE - timedelta(days=182)).isoformat()), None)
    a6c = round((act[-1][1] / a6 - 1) * 100, 1) if a6 and act else None
    ev["t15"] = [E("醫美皮膚新開診所", "—" if not cg else f"今年 {cg['new']} 家，去年同期 {cg['new_ly']}（{cg['yoy']:+.0f}%）", pos(cg.get("yoy"), 5, -10)),
                 E("醫美皮膚營業中", "—" if not cg else f"{cg['active']:,} 家" + (f"，半年 {a6c:+.1f}%" if a6c is not None else f"（{len(act)} 天紀錄，滿半年才比）"), None if a6c is None else (1 if a6c > 0 else -1))]
    kill["t15"] = (a6c < 0) if a6c is not None else (cg.get("yoy") is not None and cg["yoy"] < -10 and (cg.get("new_ly") or 0) >= 20)

    # g2 中國內需弱：李克強指數的思路，不看中國官方數字，看外面賣給中國的原料與材料（越弱越支持）
    cne = cn.get("nonee_yoy3")
    if cne is not None and EX.get("month"):
        M("cn_nonee", EX["month"] + "-01", cne)
    cu, fe = _th_yq(st, "HG=F"), _th_yq(st, "TIO=F")
    cu6, fe6 = _th_chg(cu, 182), _th_chg(fe, 182)
    cny = _th_yq(st, "CNY=X"); cny3 = _th_chg(cny, 91)
    ev["g2"] = [E("台灣對中港非機電出口（塑化、金屬、紡織…）", f"近 3 月年增 {f1(cne)}", neg(cne, 0, 5), "中國內需實際在買的材料，扣掉被 AI 伺服器墊高的機電"),
                E("銅價半年", f1(cu6), neg(cu6, 0, 10)),
                E("鐵礦砂半年", f1(fe6), neg(fe6, 0, 10), "中國蓋房子、基建的需求"),
                E("人民幣 3 個月（美元兌人民幣）", f1(cny3), None if cny3 is None else (1 if cny3 > 1 else (-1 if cny3 < -1 else 0)), "往上＝人民幣變弱"),
                E("台灣對中港總出口", f"近 3 月年增 {f1(cn.get('yoy3'))}", None, "參考用：被 AI 伺服器拉高")]
    kill["g2"] = cne is not None and cne > 5 and cu6 is not None and cu6 > 10
    if cne is None and cu6 is None:
        data_note["g2"] = "對中非機電出口下一次抓出口資料後出現"

    # g3 美元
    dxy = _th_yq(st, "DX-Y.NYB"); d6 = _th_chg(dxy, 182)
    if dxy:
        M("dxy", dxy[-1][0], dxy[-1][1])
    ma40 = sum(v for _, v in dxy[-40:]) / len(dxy[-40:]) if len(dxy) >= 40 else None
    usd = next((x for x in (R("fx").get("items") or []) if x.get("code") == "USD"), {})
    ts_ = [v for v in (usd.get("spark") or []) if v]
    t1m = round((ts_[-1] / ts_[0] - 1) * 100, 1) if len(ts_) >= 2 else None
    ev["g3"] = [E("美元指數半年", "—" if not dxy else f"{dxy[-1][1]:.1f}（{f1(d6)}）", neg(d6, -3, 3)),
                E("美元指數 vs 40 週均線", "—" if not ma40 else f"{(dxy[-1][1] / ma40 - 1) * 100:+.1f}%", None if not ma40 else (1 if dxy[-1][1] < ma40 else -1)),
                E("新台幣（美元兌台幣近一個月）", f"{usd.get('mid', 0):.2f}（{f1(t1m)}）" if usd else "—", neg(t1m, -1, 1), "往下＝台幣升值")]
    kill["g3"] = d6 is not None and d6 > 5

    # 子彈圖：現在的位置 vs 推翻線（side＝論點站得住的是哪一側：+1 在線上方、-1 在線下方）
    def GG(now, k, side, label, unit="", d=1):
        return {"now": round(now, 3), "kill": round(k, 3), "side": side, "label": label, "unit": unit, "d": d} if now is not None and k is not None else None
    gauge = {
        "t1": GG(lq.get("yoy"), 20, 1, "雲端資本支出年增", "%"),
        "t3": GG(ccc.get("pct"), 50, 1, "CCC 利差百分位", "", 0),
        "t2": GG(nel, 10, -1, "非電子出口近 3 月年增", "%"),
        "t6": GG(dept, 0, -1, "百貨刷卡比整體", " 個百分點"),
        "t13": GG(txg, 20, 1, "股價減景氣年增的差距", " 個百分點"),
        "t5": GG(ygap, -10, 1, "對美減對中港年增", " 個百分點"),
        "t10": GG(pce.get("raw"), 2.7, 1, "核心 PCE 年增", "%", 2),
        "t12": GG(wv, base * 0.85 if base else None, 1, "Drewry WCI", "", 0),
        "g1": GG(j3, 3, -1, "美元兌日圓 3 個月", "%"),
        "t9": dict(GG(min(sm), 10, -1, "近期備轉容量率最低", "%"), off=not summer, off_txt="淡季：要到 2027 年 6～9 月才判") if sm else None,
        "t4": GG(DL.get("value"), dl_hi, -1, "dalta 領先指標（推翻線＝前高）", "", 2),
        "t7": GG(HF.get("vol_yoy3"), 5, -1, "全台買賣棟數近 3 月年增（量縮那半）", "%"),
        "t8": GG(by, 0, -1, "近 12 月出生數年增", "%"),
        "t11": GG(sahm, 0.5, -1, "Sahm 規則", "", 2),
        "t14": GG(info, 0, 1, "資訊服務業營收年增", "%"),
        "t15": GG(a6c, 0, 1, "醫美皮膚營業中半年", "%") if a6c is not None else GG(cg.get("yoy"), -10, 1, "醫美皮膚新開診所年增（暫用）", "%", 0),
        "g3": GG(d6, 5, -1, "美元指數半年", "%"),
        "g2": GG(cne, 5, -1, "對中港非機電出口近 3 月年增", "%"),
    }
    # 判斷狀態、歷史、升降級建議
    H = st.setdefault("hist", {})
    out, preds = [], []
    for tid, tier, reg, title, claim, kill_txt in THESES:
        es = ev.get(tid) or []
        sc = [e["s"] for e in es if e["s"] is not None]
        score, n_ = sum(sc), len(sc)
        if tid in data_note or n_ == 0:
            code = "pending"
        elif kill.get(tid):
            code = "kill"
        elif score >= max(1, -(-n_ * 3 // 10)):
            code = "ok"
        elif score <= -1:
            code = "weak"
        else:
            code = "mixed"
        h = H.setdefault(tid, [])
        if h and h[-1][0] == today:
            h[-1] = [today, code, score]
        else:
            h.append([today, code, score])
        del h[:-400]
        streak = 0
        for d_, c_, _ in reversed(h):
            if c_ != code:
                break
            streak += 1
        span = (date_from(today) - date_from(h[-streak][0])).days + 1 if streak else 0
        hint = None
        if tier == "watch" and code == "ok" and span >= 14:
            hint = f"證據連續 {span} 天支持：可以考慮升成主論點"
        elif tier == "main" and code in ("weak", "kill") and span >= 30:
            hint = f"連續 {span} 天轉弱：可以考慮降成觀察"
        elif tier == "keep" and code == "ok" and span >= 30:
            hint = f"證據連續 {span} 天支持：可以考慮升成觀察"
        q0 = f"{TODAY_TPE.year}-{(TODAY_TPE.month - 1) // 3 * 3 + 1:02d}-01"
        qs = next((x for x in h if x[0] >= q0), None)
        row = {"id": tid, "tier": tier, "region": reg, "title": title, "claim": claim, "kill_txt": kill_txt, "status": code, "score": score, "n": n_,
               "since": h[-streak][0] if streak else today, "days": span, "ev": es, "hint": hint, "q_start": qs[1] if qs else None, "q_score0": qs[2] if qs else None}
        if tid in data_note:
            row["note"] = data_note[tid]
        if gauge.get(tid):
            row["gauge"] = gauge[tid]
        pr_ = THESES_PRED.get(tid)
        if pr_:
            key, op, tgt, due, pb, txt = pr_
            fixed = tgt is not None
            cur_ = HISTORY.get("thesis_m", {}).get(key) or []
            if tgt is None and cur_:
                tgt = cur_[-1][1]
                txt += f"（{tgt:,.2f}）" if abs(tgt) < 100 else f"（{tgt:,.0f}）"
            if tgt is not None and today < due:
                preds.append({"tid": tid, "metric": key, "op": op, "target": tgt, "due": due, "prob": pb, "text": f"【{title}】{txt}", "fixed": fixed})
            row["pred"] = {"text": txt, "due": due, "prob": pb, "now": cur_[-1][1] if cur_ else None}
        out.append(row)
    # 季度檢討：每季第一輪把上一季的狀態變化存起來
    qk = f"{TODAY_TPE.year}Q{(TODAY_TPE.month - 1) // 3 + 1}"
    if st.get("q") and st["q"] != qk:
        rv = {"q": st["q"], "at": today, "rows": []}
        for r in out:
            hq = [x for x in H.get(r["id"], []) if x[0] < today and x[0] >= st.get("q_from", "0")]
            if hq:
                cnt = {}
                for x in hq:
                    cnt[x[1]] = cnt.get(x[1], 0) + 1
                rv["rows"].append({"id": r["id"], "title": r["title"], "tier": r["tier"], "from": hq[0][1], "to": hq[-1][1], "days": cnt})
        st.setdefault("reviews", []).append(rv); del st["reviews"][:-8]
        st["q_from"] = today
    if not st.get("q"):
        st["q_from"] = today
    st["q"] = qk
    write_json(THESES_STATE, st)
    nq = TODAY_TPE.month + 3 - (TODAY_TPE.month - 1) % 3
    next_rev = f"{TODAY_TPE.year + (nq > 12)}-{(nq - 1) % 12 + 1:02d}-01"
    cnt = {}
    for r in out:
        if r["tier"] == "main":
            cnt[r["status"]] = cnt.get(r["status"], 0) + 1
    return {"rows": out, "preds": preds, "main": cnt, "next_review": next_rev, "review": (st.get("reviews") or [None])[-1],
            "src": "全部用情報站其他面板的資料自動判斷；美元指數、日圓、費半、加權指數來自 Yahoo Finance"}


# ---------- 民調：從新聞標題擷取正式民調（抽樣過的民意），對照社群情緒 ----------
POLLS_CACHE = DATA / "polls_cache.json"
POLL_Q = ["民調 when:14d", "民意基金會 民調 when:30d", "TVBS 民調 when:30d", "美麗島電子報 國政民調 when:30d", "民調 滿意度 when:30d", "民調 支持度 when:30d", "民調 贊成 反對 when:30d"]


def p_polls():
    try:
        C = json.loads(POLLS_CACHE.read_text(encoding="utf-8")) if POLLS_CACHE.exists() else {}
    except Exception:  # noqa: BLE001
        C = {}
    seen, heads, errs = C.setdefault("seen", {}), [], []
    for q in POLL_Q:
        try:
            for it in _gnews(q, limit=25):
                k = re.sub(r"\W+", "", it["title"])[:40]
                if k and k not in seen and "民調" in it["title"] + q and re.search(r"\d", it["title"]):
                    seen[k] = 1; heads.append(it)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{q}: {safe_err(e)}")
    new = []
    for i in range(0, min(len(heads), 80), 40):
        chunk = heads[i:i + 40]
        prompt = ("以下是台灣新聞標題。請找出「有具體民調數字」的標題，擷取成 JSON 陣列，每筆："
                  '{"i": 標題編號, "org": "調查單位（例如 台灣民意基金會、TVBS、美麗島電子報；不知道寫空字串）", '
                  '"subject": "對象（人名、政黨或政策，越短越好，例如 賴清德、國民黨、核三重啟）", '
                  '"metric": "指標（例如 施政滿意度、聲望、好感度、支持度、贊成、不信任）", "value": 百分比數字, '
                  '"kind": "比例 或 差距（標題只說誰領先誰幾個百分點就是差距）", "vs": "差距時，被領先的一方；否則空字串", '
                  '"race": "只有候選人的支持度、看好度、差距才填選區，寫完整職位（例如 台北市長、彰化縣長）；施政滿意度、政黨認同等都填空字串", "zh": "一句話描述，20 字內，台灣用語"}。'
                  "一個標題可以有多筆（例如兩位候選人各自的支持度）。沒有具體百分比的、國外民調、民調以外的數字都不要。只輸出 JSON 陣列。\n\n"
                  + "\n".join(f"{j}. {h['title']}" for j, h in enumerate(chunk)))
        try:
            data, _m = _gemini_json(prompt, max_tokens=5000, timeout=60, lite_first=True, max_models=2)
            for d in (data if isinstance(data, list) else []):
                h = chunk[int(d.get("i", -1))] if str(d.get("i", "")).lstrip("-").isdigit() and 0 <= int(d["i"]) < len(chunk) else None
                v = num(d.get("value"))
                if not h or v is None or not (0 < v <= 100) or not d.get("subject"):
                    continue
                new.append({"org": str(d.get("org") or "")[:16], "subject": str(d["subject"])[:16], "metric": str(d.get("metric") or "")[:12], "value": round(v, 1), "kind": "差距" if "差" in str(d.get("kind") or "") else "比例", "vs": str(d.get("vs") or "")[:12],
                            "race": str(d.get("race") or "")[:12], "zh": str(d.get("zh") or "")[:30], "title": h["title"], "url": h["url"], "src": h["source"], "at": h["at"]})
        except Exception as e:  # noqa: BLE001
            errs.append("AI 擷取: " + safe_err(e))
    rows = C.get("rows", []) + new
    cut = (TODAY_TPE - timedelta(days=200)).isoformat()
    rows = [r for r in rows if (r.get("at") or "") >= cut]
    rows.sort(key=lambda r: r.get("at") or "", reverse=True)
    C["rows"] = rows[:600]
    if len(seen) > 4000:
        C["seen"] = dict(list(seen.items())[-3000:])
    write_json(POLLS_CACHE, C)
    # 追蹤序列：同一個「對象＋指標」出現 3 次以上就畫走勢
    ser = {}
    for r in sorted(rows, key=lambda r: r.get("at") or ""):
        if r["race"] or r.get("kind") == "差距":
            continue
        ser.setdefault((r["subject"], r["metric"]), []).append({"at": (r.get("at") or "")[:10], "v": r["value"], "org": r["org"]})
    tracks = sorted([{"subject": s, "metric": m, "pts": p[-20:], "n": len(p)} for (s, m), p in ser.items() if len(p) >= 3], key=lambda t: -t["n"])[:8]
    races = {}
    for r in rows:
        if r["race"] and (r.get("at") or "") >= (TODAY_TPE - timedelta(days=45)).isoformat():
            races.setdefault(r["race"], []).append(r)
    return {"latest": rows[:25], "tracks": tracks, "races": {k: v[:8] for k, v in list(races.items())[:6]}, "n_new": len(new), "n_rows": len(rows),
            "errs": errs[:5], "src": "Google 新聞標題（AI 擷取民調數字，以原新聞與調查單位公布為準）"}


# ---------- 論壇：Mobile01 熱門討論（中年男性：車、房、3C、時事；robots 允許熱門頁） ----------
def p_forums():
    from curl_cffi import requests as cffi
    r = cffi.get("https://www.mobile01.com/hottopics.php", impersonate="chrome", timeout=30)
    r.raise_for_status()
    t = r.text; seen, items = set(), []
    for href, title in re.findall(r'<a[^>]+href="(topicdetail\.php\?f=\d+&(?:amp;)?t=\d+)"[^>]*>([^<]{6,90})</a>', t):
        tid = re.search(r"t=(\d+)", href).group(1)
        if tid in seen:
            continue
        seen.add(tid)
        items.append({"title": html_mod.unescape(title.strip()), "url": "https://www.mobile01.com/" + html_mod.unescape(href), "f": int(re.search(r"f=(\d+)", href).group(1))})
    if len(items) < 5:
        raise RuntimeError(f"Mobile01 熱門只解析到 {len(items)} 則")
    hist_put("forums", "m01_n", TODAY_TPE.isoformat(), len(items))
    return {"m01": items[:30], "src": "Mobile01 熱門討論（公開頁面）"}


# ---------- 台灣隱形冠軍：稱霸全球但工廠多在海外的非 AI 製造業（出口統計看不到，月營收看得到） ----------
CHAMP = [  # (經濟體, 上游訊號說明, [(代號, 名稱)])
    ("運動鞋", "品牌庫存（Nike、Deckers）", [("9904", "寶成"), ("9910", "豐泰"), ("9802", "鈺齊")]),
    ("機能布料", "品牌庫存、美國服飾消費", [("1476", "儒鴻"), ("1477", "聚陽")]),
    ("自行車", "Shimano 營收與庫存", [("9921", "巨大"), ("9914", "美利達")]),
    ("高爾夫", "Acushnet、Callaway 庫存", [("8924", "大田"), ("6670", "復盛應用"), ("8938", "明安")]),
    ("被動元件", "手機、車用、工業需求（AI 伺服器也大量用，近期被 AI 拉抬，不算進指數）", [("2327", "國巨"), ("2492", "華新科")]),
    ("汽車售後零件", "美國里程數、車齡", [("1319", "東陽"), ("1522", "堤維西"), ("6605", "帝寶")]),
    ("健身器材", "居家與健身房支出", [("1736", "喬山"), ("1598", "岱宇")]),
    ("螺絲", "美國新屋開工", [("2012", "春雨")]),
    ("航太零件", "波音、空巴交機", [("2634", "漢翔")]),
]


CHAMP_AI = {"被動元件"}   # 近期被 AI 伺服器拉抬：照列，但不算進非 AI 指數


def p_champions():
    headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"} if FINMIND_TOKEN else {}
    ser, errs = {}, []
    for _, _, firms in CHAMP:
        for code, name in firms:
            try:
                j = gjson("https://api.finmindtrade.com/api/v4/data", params={"dataset": "TaiwanStockMonthRevenue", "data_id": code, "start_date": "2017-01-01"}, headers=headers)
                for r in j.get("data") or []:
                    ser.setdefault(code, {})[f"{r['revenue_year']}{r['revenue_month']:02d}"] = r["revenue"]
                time.sleep(0.3)
            except Exception as e:  # noqa: BLE001
                errs.append(f"{name}: {safe_err(e)}")
    if len(ser) < 10:
        raise RuntimeError(f"月營收只抓到 {len(ser)} 家")
    def ymd(ym, k):
        y, m = int(ym[:4]), int(ym[4:]) + k; y += (m - 1) // 12; m = (m - 1) % 12 + 1; return f"{y}{m:02d}"
    def y3(codes, m):
        cs = [c for c in codes if all(ymd(m, -i) in ser.get(c, {}) and ymd(m, -12 - i) in ser.get(c, {}) for i in range(3))]
        if not cs:
            return None
        a = sum(ser[c][ymd(m, -i)] for c in cs for i in range(3)); b = sum(ser[c][ymd(m, -12 - i)] for c in cs for i in range(3))
        return round(100 * (a / b - 1), 1) if b else None
    months = sorted({m for v in ser.values() for m in v})
    last = max(m for m in months if sum(1 for v in ser.values() if m in v) >= len(ser) * 0.7)   # 七成公司都公布了的最新月份
    rows, idx = [], {}
    for name, up, firms in CHAMP:
        codes = [c for c, _ in firms]
        spark = [y3(codes, m) for m in months if m <= last][-24:]
        rows.append({"name": name, "up": up, "yoy3": y3(codes, last), "spark": spark, "ai": name in CHAMP_AI,
                     "firms": [{"code": c, "name": n, "yoy3": y3([c], last)} for c, n in firms]})
    for m in [m for m in months if m <= last][-60:]:   # 合成指數：各經濟體近 3 月年增等權平均（不讓寶成、國巨這種大公司一家定江山）
        vs = [y3([c for c, _ in f], m) for nm, _, f in CHAMP if nm not in CHAMP_AI]
        vs = [v for v in vs if v is not None]
        if len(vs) >= 5:
            idx[m] = round(sum(vs) / len(vs), 1)
            hist_put("champions", "idx", f"{m[:4]}-{m[4:]}", idx[m])
    k = sorted(idx)
    up_n = sum(1 for r in rows if (r["yoy3"] or 0) > 0 and not r["ai"])
    return {"month": f"{last[:4]}-{last[4:]}", "index": idx.get(last), "index_spark": [idx[m] for m in k[-36:]], "index_t": [f"{m[:4]}-{m[4:]}" for m in k[-36:]],
            "rows": sorted(rows, key=lambda r: -(r["yoy3"] if r["yoy3"] is not None else -999)), "up_n": up_n, "n": len(rows) - len(CHAMP_AI), "errs": errs[:5],
            "src": "FinMind 上市櫃月營收（含海外子公司）；寶成含中國運動用品零售（寶勝）"}


# ---------- 台灣內需產業：同一把尺量各行業（統一發票營業額＋新設登記），對照 AI 循環與隱形冠軍 ----------
SECTORS = [  # (名稱, 發票行業名稱 regex, 新設登記代碼前綴, 說明)
    ("營建與居家", r"建築工程業|土木工程業|專門營造業|不動產開發業|不動產經營", ("41", "42", "43", "68", "740100"), "蓋房子、賣房子、裝修"),
    ("影視與演出", r"影片|聲音錄製|創作及藝術表演|廣播、電視", ("59", "60", "90"), "影片製作、音樂、表演"),
    ("運動健身", r"運動、娛樂及休閒", ("931", "8593", "4763"), "運動場館、健身、運動教學"),
    ("廣告與設計", r"廣告業及市場研究|專門設計", ("73", "7409", "702012"), "dalta 自己的產業"),
    ("餐飲", r"^餐飲業", ("56",), "餐廳、小吃、飲料店"),
    ("觀光旅宿", r"住宿業|旅行及相關", ("55", "79"), "旅館、民宿、旅行社"),
]


def p_tw_sectors():
    try:
        CS = json.loads((DATA / "consume_series.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        CS = {}
    try:
        TC = json.loads(TAXREG_CODES.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        TC = {}
    S, last, codes, base6 = CS.get("s") or {}, CS.get("last"), TC.get("codes") or {}, TC.get("base6") or 1
    if not S or not last:
        raise RuntimeError("還沒有各行業發票資料（下一次抓消費資料後出現）")
    R = lambda k: RESULTS.get(k) or load_prev(k) or {}
    ms = lambda k: [_ym_shift(last, -i) for i in range(k)]
    rows = []
    for name, rx, pre, note in SECTORS:
        ks = [k for k in S if re.search(rx, k)]
        cur = sum(S[k].get(m, 0) for k in ks for m in ms(3)); ly = sum(S[k].get(_ym_shift(m, -12), 0) for k in ks for m in ms(3))
        yoy3 = round(100 * (cur / ly - 1), 1) if cur and ly else None
        spark = []
        for i in range(12, -1, -1):
            e = _ym_shift(last, -i); a = sum(S[k].get(_ym_shift(e, -j), 0) for k in ks for j in range(3)); b = sum(S[k].get(_ym_shift(e, -12 - j), 0) for k in ks for j in range(3))
            spark.append(round(100 * (a / b - 1), 1) if a and b else None)
        cs = [(c, v) for c, v in codes.items() if c.startswith(pre) and v[2] >= max(8, v[1] * 0.15)]   # 去年幾乎沒有的新代碼不算
        n6, l6 = sum(v[1] for _, v in cs), sum(v[2] for _, v in cs)
        new_yoy = round(100 * ((n6 / l6) / base6 - 1)) if l6 else None
        hot = sorted([v for _, v in cs if v[2] >= 15], key=lambda v: -(v[1] / v[2]))[:2]
        extra = []
        if name == "營建與居家":
            b = next((x for x in (R("permits").get("build") or []) if x.get("h") == "件數(件)"), {})
            if b.get("y3") is not None:
                extra.append(f"建照件數近 3 月 {b['y3']:+.0f}%（領先完工約 2 年）")
            hf = R("housefc")
            if hf.get("vol_yoy3") is not None:
                extra.append(f"買賣棟數近 3 月 {hf['vol_yoy3']:+.1f}%")
        elif name == "運動健身":
            g = next((x for x in (R("champions").get("rows") or []) if x.get("name") == "健身器材"), {})
            if g.get("yoy3") is not None:
                extra.append(f"健身器材廠營收 {g['yoy3']:+.1f}%（喬山、岱宇）")
        elif name == "餐飲":
            c = next((x for x in (R("cards").get("rows") or []) if x.get("cat") == "食"), {})
            if c.get("yoy3") is not None:
                extra.append(f"刷卡「食」近 3 月 {c['yoy3']:+.1f}%")
        elif name == "觀光旅宿":
            t = (R("tourism").get("inbound") or {})
            if t.get("yoy") is not None:
                extra.append(f"來台旅客 {t.get('year')} 年 {t['yoy']:+.1f}%（2019 的 {t.get('vs2019')}%）")
        if yoy3 is None:
            verdict = "資料不足"
        elif yoy3 >= 8 and (new_yoy or 0) >= 5:
            verdict = "錢和人都在進來"
        elif yoy3 >= 8:
            verdict = "錢變多，但開店的人沒跟上"
        elif yoy3 <= -3 and (new_yoy or 0) <= -5:
            verdict = "錢和人都在退"
        elif yoy3 <= -3:
            verdict = "錢變少"
        elif (new_yoy or 0) >= 15:
            verdict = "很多人進場，但營業額沒跟上：可能過熱"
        else:
            verdict = "持平"
        def p3(k):
            a_ = sum(S[k].get(m, 0) for m in ms(3)); b_ = sum(S[k].get(_ym_shift(m, -12), 0) for m in ms(3))
            return round(100 * (a_ / b_ - 1), 1) if a_ and b_ else None
        parts = [{"name": re.sub(r"業$", "", k.split("；")[0]).replace("及相關服務", "")[:10], "yoy3": p3(k)} for k in ks]
        rows.append({"name": name, "note": note, "yoy3": yoy3, "spark": spark, "new_yoy": new_yoy, "n6": n6, "inds": ks, "parts": parts,
                     "hot": [{"name": v[0], "n6": v[1], "ly6": v[2]} for v in hot], "extra": extra, "verdict": verdict})
        hist_put("sectors_tw", name, f"{last[:4]}-{last[4:]}", yoy3)
    return {"month": f"{last[:4]}-{last[4:]}", "rows": rows, "reg_win": TC.get("w6"),
            "src": "財政部電子發票各行業金額（近 3 月比去年同期）；財政部營業登記新設（近 6 月，已扣掉全體新設的變動）"}

# 104 職缺 2026-11 拿掉（API 自 10/22 起總數一律回 1001）：清掉留下的面板檔與歷史，重複執行無害
for _f in ("panels/jobs.json", "panels/jobtowns.json", "j104_area.json"):
    (DATA / _f).unlink(missing_ok=True)
HISTORY.pop("jobs", None)
run("pulse", p_pulse)
run("taiex", p_taiex)
run("tw_market", p_tw_market, keep_if_fresh_hours=0.5)
run("tw_stocks", p_tw_stocks)
run("fx", p_fx_any)
run("poly", p_poly, keep_if_fresh_hours=0.5)
run("tech", p_tech)
run("oss", p_oss, keep_if_fresh_hours=1)
run("ossuse", p_ossuse, keep_if_fresh_hours=6 if "hot" in (load_prev("ossuse") or {}) else 0)  # AI 與開源動態：六小時一次，新進的才判讀
run("trends", p_trends)
run("youtube", p_youtube, keep_if_fresh_hours=0.5)
run("attention", p_attention, keep_if_fresh_hours=3)
run("consume", p_consume, keep_if_fresh_hours=24 if (DATA / "consume_series.json").exists() else 0)  # 還沒有各行業序列時先重抓一次
run("luxury", p_luxury, keep_if_fresh_hours=3)
run("world", p_world, keep_if_fresh_hours=0.25)
run("usbig", p_usbig, keep_if_fresh_hours=0.25)
run("taifex", p_taifex, keep_if_fresh_hours=1)
run("sectors", p_sectors, keep_if_fresh_hours=0.5)
run("fear", p_fear, keep_if_fresh_hours=0.5)
run("commodities", p_commodities, keep_if_fresh_hours=3)
run("credit", p_credit, keep_if_fresh_hours=6)  # 五個新面板放前面，避免排在最後被本輪時限略過。信用利差：FRED 每天收盤後更新一次
run("ust", p_ust, keep_if_fresh_hours=3 if '"td"' in json.dumps(load_prev("ust") or {}) else 0)  # 美債殖利率：財政部收盤後一天更新一次，3 小時檢查一次；論點會用到，要在 theses 前面
run("uspolicy", p_uspolicy, keep_if_fresh_hours=2)  # 美國政策源頭：Federal Register 每個工作日早上出刊
run("exports", p_exports, keep_if_fresh_hours=24 if "nonee_yoy3" in json.dumps(load_prev("exports") or {}) else 0)  # 新增非電子出口時先重抓一次； 台灣出口結構：月資料，每月 9 日前後公布
run("stress", p_stress, keep_if_fresh_hours=12)  # 企業壓力：退票月資料、減班每月兩次
run("labor", p_labor, keep_if_fresh_hours=24)  # 誰在擴張：勞動部統計月報（投保人數、職位空缺、積欠工資墊償），月資料一天看一次就好
run("insure", p_insure, keep_if_fresh_hours=1 if (load_prev("insure") or {}).get("errs") or "inv_share" not in ((load_prev("insure") or {}).get("life") or {}) else 24)  # 保險流向：壽險公會月報（每月 20 號左右）、保發中心開放資料與年報；一天看一次就好
run("logistics", p_logistics, keep_if_fresh_hours=1)  # 全球物流：風暴要即時，運價週／日資料
run("aicycle", p_aicycle, keep_if_fresh_hours=6)
run("champions", p_champions, keep_if_fresh_hours=12)  # 台灣隱形冠軍：月營收，半天抓一次  # AI 循環：資本支出一季一次、營收每月、DRAM 每日
run("revenue", p_revenue, keep_if_fresh_hours=20)
run("etfholders", p_etfholders, keep_if_fresh_hours=12)
run("corp", p_corp, keep_if_fresh_hours=6)
run("policy", p_policy, keep_if_fresh_hours=6)
run("grants", p_grants, keep_if_fresh_hours=6)  # 政府補助與徵件：一天約 4 次，只判讀新標題
run("relay_stats", p_relay_stats, keep_if_fresh_hours=1 if '"est"' in json.dumps(load_prev("relay_stats") or {}) else 0)  # 抓取站官方統計的狀態摘要（除錯用）
run("prices", p_prices, keep_if_fresh_hours=1)  # 物價細項：月資料；全國版由台灣抓取站代抓，台北市版當備援
run("tourism", p_tourism, keep_if_fresh_hours=24)
run("clinics", p_clinics, keep_if_fresh_hours=20 if NHI_CODES_PATH.exists() and CLINIC_ADDR.exists() else 0)  # 診所：健保名冊每天更新，一天抓一次
run("aesthetic", p_aesthetic, keep_if_fresh_hours=24 * 7 if AES_ADDR.exists() else 0)  # 醫美：衛福部全機構名冊一年一版，一週檢查一次
run("villages", p_villages, keep_if_fresh_hours=24 * 30 if VILLAGES_PATH.exists() else 1)  # 村里中心點：一個月檢查一次
run("geocode", p_geocode, keep_if_fresh_hours=0.5)  # 地址轉座標：每輪補一點（OSM 一秒一筆）
run("migration", p_migration, keep_if_fresh_hours=1)  # 人口遷徙：每月資料；檔案年月已快取，平常只檢查有沒有新檔，第一次分幾輪補齊 12 個月  # 觀光：年資料＋台北旅館月資料，一天抓一次
run("ipr", p_ipr, keep_if_fresh_hours=72)
run("media", p_media, keep_if_fresh_hours=2)
# run("reddit", p_reddit, keep_if_fresh_hours=1)  # 改用 PTT；有金鑰再開
run("lyst", p_lyst, keep_if_fresh_hours=24 * 6)
run("macro", p_macro, keep_if_fresh_hours=6)
run("gmacro", p_gmacro, keep_if_fresh_hours=6)
run("liquidity", p_liquidity, keep_if_fresh_hours=3)
run("calendar", p_calendar, keep_if_fresh_hours=6)
run("mktcal", p_mktcal, keep_if_fresh_hours=3)  # Forex Factory 每 5 分鐘最多兩次，3 小時一次很安全
run("awards", p_awards, keep_if_fresh_hours=1)
run("brands", p_brands, keep_if_fresh_hours=12 if BIZ_TOWNS_PATH.exists() and '"gone_month"' in BIZ_TOWNS_PATH.read_text(encoding="utf-8") else 0)  # 地圖的鄉鎮統計檔還沒有時，這輪就重抓一次
run("taxreg", p_taxreg, keep_if_fresh_hours=72)
run("crowd", p_crowd, keep_if_fresh_hours=3)
_sp = load_prev("supply") or {}
_sp_next = min([x.get("next") for x in (_sp.get("pmi") or {}, _sp.get("nmi") or {}) if x.get("next")] or ["9999"])
run("supply", p_supply, keep_if_fresh_hours=1 if TODAY_TPE.isoformat() >= _sp_next else 6)  # 發布日起每小時重抓，抓到新月份 next 會往後推
run("weather", p_weather)
run("radar_wx", p_radar_wx, keep_if_fresh_hours=0.15)
run("typhoon", p_typhoon, keep_if_fresh_hours=0.5)
run("pressure", p_pressure, keep_if_fresh_hours=6)
run("ptt", p_ptt, keep_if_fresh_hours=0.5)
run("aiwire", p_aiwire, keep_if_fresh_hours=0.25)
run("devpulse", p_devpulse, keep_if_fresh_hours=1)
run("news", p_news, keep_if_fresh_hours=0.25)
run("worldnews", p_worldnews, keep_if_fresh_hours=1)
run("plaact", p_plaact, keep_if_fresh_hours=1)  # 台海：國防部每天早上公布前一天 06 時到今天 06 時
run("cables", p_cables, keep_if_fresh_hours=6)
run("twwatch", p_twwatch, keep_if_fresh_hours=1)  # 台海徵候：六個日常訊號＋四國旅遊警示，每小時；要在 plaact 後面
run("gap", p_gap, keep_if_fresh_hours=3)  # 台灣還沒報：三小時一次（每次新進來的才判讀，台灣報導數一天查一次）  # 海纜：路線一週更新一次，受損新聞每 6 小時
run("gtop", p_gtop, keep_if_fresh_hours=0.5)  # Google 焦點新聞：半小時一次
run("social", p_social, keep_if_fresh_hours=0.5)
run("radar", p_radar, keep_if_fresh_hours=2)
run("cofacts", p_cofacts, keep_if_fresh_hours=0.5)
run("polls", p_polls, keep_if_fresh_hours=3)  # 民調：新聞標題 AI 擷取，三小時一次（只送新標題）
# run("threads_g", p_threads_g, keep_if_fresh_hours=3)  # Custom Search JSON API 不收新客戶、Gemini grounding 免費層無額度（429）；Threads 暫無免費路徑
run("forums", p_forums, keep_if_fresh_hours=1)  # Mobile01 熱門：一小時一次，給情緒判讀用
run("mood", p_mood, keep_if_fresh_hours=1)
run("tenders", p_tenders, keep_if_fresh_hours=0.5)
run("tendermap", p_tendermap, keep_if_fresh_hours=2 if PCC_DAYS.exists() and len(json.loads(PCC_DAYS.read_text(encoding="utf-8") or "{}")) >= 20 else 0)   # 每天所有採購公告，依機關歸到縣市（地圖用）
run("design", p_design, keep_if_fresh_hours=1)
run("quake", p_quake)
run("flights", p_flights)
run("lightning", p_lightning, keep_if_fresh_hours=0.15)
run("house", p_house, keep_if_fresh_hours=24 * 5 if RENT_PATH.exists() and '"shops"' in RENT_PATH.read_text(encoding="utf-8") and PRESALE_PATH.exists() else 0)   # 租金檔還沒有店面時，這輪重抓一次
run("mops", p_mops, keep_if_fresh_hours=0.5)
run("power", p_power, keep_if_fresh_hours=0.25)
run("airport", p_airport, keep_if_fresh_hours=0.25)
run("alerts", p_alerts, keep_if_fresh_hours=0.15)
run("oil", p_oil, keep_if_fresh_hours=12)
run("localnews", p_localnews, keep_if_fresh_hours=1)
run("townnews", p_townnews, keep_if_fresh_hours=3)  # 地方新聞到鄉鎮，約 40 次 Google News 查詢，所以 3 小時一次
run("elect", p_elect, keep_if_fresh_hours=0.5)  # 要在新聞、地方新聞、PTT 之後
run("culture", p_culture, keep_if_fresh_hours=6)
run("veg", p_veg, keep_if_fresh_hours=6)
run("fish", p_fish, keep_if_fresh_hours=6)
run("fruit", p_fruit, keep_if_fresh_hours=6)
run("meat", p_meat, keep_if_fresh_hours=6)
run("cards", p_cards, keep_if_fresh_hours=24 if (load_prev("cards") or {}).get("counties") else 0)  # 還沒有縣市拆分時重抓一次
run("lead", p_lead, keep_if_fresh_hours=24)
run("dlead", p_dlead, keep_if_fresh_hours=12)  # dalta 領先指標：吃 lead_series.json，放在國發會領先指標後面
run("wiki", p_wiki, keep_if_fresh_hours=72)
run("tech2", p_tech2, keep_if_fresh_hours=24)
run("imports", p_imports, keep_if_fresh_hours=24 * 5)
run("metro", p_metro, keep_if_fresh_hours=72)
run("secwords", p_secwords, keep_if_fresh_hours=24)
# run("tiktok", p_tiktok, keep_if_fresh_hours=20)  # Creative Center 擋資料中心 IP，每輪白耗 60 秒，先停

DATA.mkdir(exist_ok=True)
run("think", p_think, keep_if_fresh_hours=2)
run("voice", p_voice, keep_if_fresh_hours=6 if not [k for k in (HISTORY.get("voice_news") or {}) if k not in {x["k"] for x in json.loads(VOICE_KW_PATH.read_text(encoding="utf-8"))["keywords"]}] else 0)  # 有該刪的舊序列就馬上重跑
run("pop", p_pop, keep_if_fresh_hours=3)
run("appstore", p_appstore, keep_if_fresh_hours=6)  # App Store 台灣三個榜；一天記一次排名算爬升
run("wind", p_wind, keep_if_fresh_hours=6)  # 消費風向：吃 pop、appstore、attention、trends、youtube、ptt、forums、gtop、media 的結果；6 小時一次（Gemini 1 次＋Google 新聞約 24 次）
run("roads", p_roads)
run("cctv", p_cctv, keep_if_fresh_hours=12 if CCTV_PATH.exists() and '"tc"' in CCTV_PATH.read_text(encoding="utf-8") else 1)   # 攝影機清單（地圖車流視角）
run("mapfeed", p_mapfeed, cheap=True)  # 吃本輪其他面板的結果，不打外部 API
run("insights_cat", p_insights_cat, keep_if_fresh_hours=1)  # 各分類洞見：每小時重寫最舊的一類
run("insights", p_insights, keep_if_fresh_hours=6 if (load_prev("insights") or {}).get("v") == 5 else 0)  # 本月洞見：6 小時重寫一次（一天約 4 次 Gemini），資料補齊後很快會反映
run("geo", p_geo, keep_if_fresh_hours=0.15)  # 最重，放最後；超過軟性期限就沿用上一輪
run("tw_pulse", p_tw_pulse)  # 吃地圖那輪的快取，幾乎不多打 API
run("housefc", p_housefc, keep_if_fresh_hours=24 if '"tpe_err"' in json.dumps(load_prev("housefc") or {}) else 0)  # 台北房價指數 10/30 被清空過：新版第一次一定重抓
run("demo", p_demo, keep_if_fresh_hours=24)
run("bizlife", p_bizlife, keep_if_fresh_hours=24)
run("births", p_births, keep_if_fresh_hours=24 if BIRTH_CACHE.exists() and len(json.loads(BIRTH_CACHE.read_text(encoding="utf-8") or "{}")) >= 25 else 0)  # 鄉鎮出生數：前幾輪每輪補 4 個月，補滿 25 個月後一天一次
run("cars", p_cars, keep_if_fresh_hours=24)
run("permits", p_permits, keep_if_fresh_hours=24)
run("renewal", p_renewal, keep_if_fresh_hours=24)  # 都更：資料一個月頂多更新一次，一天看一次就好
run("chain", p_chain, cheap=True)  # 主題鏈：吃本輪其他面板的結果，不打外部 API
run("twsectors", p_tw_sectors, cheap=True)  # 台灣內需產業：吃本輪消費、營業登記、建照等結果
run("theses", p_theses, cheap=True)  # 論點追蹤：吃本輪其他面板的結果（另打 4 個 Yahoo 歷史，6 小時快取），要在帳本前面
run("ledger", p_ledger, cheap=True)  # 預測帳本：放最後，吃本輪其他面板的結果
if load_prev("weekly"):  # 每週走向摘要由 weekly.yml 另外寫（Gemini 慢，不佔主迴圈時間），這裡只帶進 all.json
    RESULTS["weekly"] = load_prev("weekly")
FINISHED_ISO = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
try:
    write_json(HIST_PATH, HISTORY, separators=(",", ":"))
    write_json(DATA / "all.json", {"generatedAt": NOW_ISO, "finishedAt": FINISHED_ISO, "panels": RESULTS}, separators=(",", ":"))
    write_json(DATA / "timings.json", {"at": NOW_ISO, "total": round(time.time() - START_TS, 1), "panels": dict(sorted(TIMES.items(), key=lambda kv: -kv[1]))}, indent=0)
except ValueError as e:
    log("NaN in output, not writing:", e)
    sys.exit(1)
# 每日存檔：把當天出現過的頭條、熱詞、榜單累積起來，之後可以回查「那天發生什麼」
def archive_day():
    day = datetime.now(TPE).strftime("%Y-%m-%d")
    p = DATA / "archive" / f"{day}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        cur = {}
    def merge(key, items, idf, cap=300):
        seen = {idf(x) for x in cur.get(key, [])}
        lst = cur.get(key, [])
        for x in items or []:
            k = idf(x)
            if k and k not in seen:
                seen.add(k); lst.append(x)
        cur[key] = lst[-cap:]
    R = RESULTS
    pick = lambda it, *ks: {k: it.get(k) for k in ks if it.get(k) is not None}
    news = (R.get("news") or {})
    merge("news", [pick(x, "source", "title", "url", "at") for x in (news.get("tw") or []) + (news.get("intl") or [])], lambda x: x.get("title"))
    merge("ai", [pick(x, "source", "title", "url", "at", "vendor") for x in (R.get("aiwire") or {}).get("items", [])], lambda x: x.get("title"))
    merge("hot", [{"term": h.get("term"), "src": h.get("src"), "at": NOW_ISO} for h in ((news.get("signals") or {}).get("hot") or [])], lambda x: x.get("term"), 200)
    merge("ptt", [pick(x, "board", "title", "push", "url") for x in (R.get("ptt") or {}).get("items", [])], lambda x: x.get("title"))
    merge("trends", [pick(x, "title", "traffic") for x in (R.get("trends") or {}).get("items", [])], lambda x: x.get("title"), 200)
    merge("cofacts", [pick(x, "text", "verdict", "requests", "url") for x in (R.get("cofacts") or {}).get("hot", [])], lambda x: (x.get("text") or "")[:60], 100)
    merge("oss", [pick(x, "name", "desc", "zh", "stars", "today", "url") for x in (R.get("oss") or {}).get("trending", [])], lambda x: x.get("name"), 300)
    merge("radar", [pick(x, "company", "amount", "stage", "cat", "title", "url") for x in (R.get("radar") or {}).get("funding", [])], lambda x: x.get("company"), 100)
    merge("brands", [pick(x, "name", "date", "city", "cap", "cat") for x in (R.get("brands") or {}).get("peers", []) + (R.get("brands") or {}).get("big", [])], lambda x: x.get("name"), 400)
    md = R.get("mood") or {}
    cur["mood"] = {k: (md.get(k) or {}).get("score") for k in ("taiwan", "overseas")}
    tx = (R.get("taiex") or {})
    cur["close"] = {"taiex": tx.get("index"), "vix": next((f.get("value") for f in (R.get("fear") or {}).get("items", []) if f.get("sym") == "^VIX"), None)}
    cur["updatedAt"] = NOW_ISO
    write_json(p, cur, separators=(",", ":"))

try:
    archive_day()
except Exception as e:  # noqa: BLE001
    log("archive failed:", safe_err(e))

# ---------- 歷史資料庫：每輪把「這輪有更新、內容有變」的面板完整存到 Google Cloud ----------
# 存法：gs://<bucket>/raw/dt=YYYY-MM-DD/HHMMSS.ndjson.gz，每行 {ts, panel, doc}；BigQuery 外部表 intel.snapshots 直接查這些檔
# 新增的面板不用改這裡：只要進了 RESULTS 就會自動存。地圖、雷達圖、實價登錄明細也一起存。
_ITEM_TITLE = ("title", "t", "question", "headline", "jobName", "subject", "term", "text", "name")
_ITEM_URL = ("url", "u", "link", "href", "slug")
_ITEM_SRC = ("source", "s", "src", "co", "short", "unit", "venue", "place", "cat", "group", "board")


def _vault_items(pid, doc):
    """把面板裡「有標題的條目」攤平成一筆一筆（新聞、職缺、重訊、藝文、Polymarket…），給全文搜尋用。"""
    out = []

    def walk(o, path, depth):
        if depth > 6 or len(out) > 3000:
            return
        if isinstance(o, dict):
            tk = next((k for k in _ITEM_TITLE if isinstance(o.get(k), str) and len(o[k].strip()) >= 2 and not re.match(r"^\d{4}-\d\d-\d\d|^[\d\s:./-]+$", o[k].strip())), None)
            if tk:
                url = next((str(o[k]) for k in _ITEM_URL if isinstance(o.get(k), str) and o[k]), "")
                src = next((str(o[k]) for k in _ITEM_SRC if isinstance(o.get(k), (str, int, float)) and str(o[k]) and k != tk), "")
                extra = {k: v for k, v in o.items() if k not in (tk,) and isinstance(v, (str, int, float, bool)) and len(str(v)) < 300}
                out.append({"panel": pid, "path": path[:60], "title": o[tk].strip()[:300], "url": url[:500], "source": src[:60],
                            "extra": json.dumps(extra, ensure_ascii=False)[:1500]})
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v, f"{path}.{k}" if path else k, depth + 1)
        elif isinstance(o, list):
            for v in o[:500]:
                if isinstance(v, (dict, list)):
                    walk(v, path, depth + 1)
    walk(doc, "", 0)
    return out


def vault_push():
    bucket, project = os.environ.get("GCP_BUCKET"), os.environ.get("GCP_PROJECT")
    if not bucket or not project or not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return "skip: no gcp"
    import base64
    import gzip
    import hashlib
    st_p = DATA / "vault_state.json"
    try:
        state = json.loads(st_p.read_text(encoding="utf-8")) if st_p.exists() else {}
    except Exception:  # noqa: BLE001
        state = {}
    hashes = state.setdefault("h", {})
    lines, pending = [], {}

    kf = state.setdefault("kf", {})  # 每個面板上次整份寫入的時間（epoch）

    def add(name, doc_text, force=False):
        h = hashlib.sha1(doc_text.encode("utf-8")).hexdigest()
        if hashes.get(name) == h and not force:
            return
        pending[name] = h  # 上傳成功才記下，失敗下一輪會重存
        lines.append(json.dumps({"ts": NOW_ISO, "panel": name, "doc": doc_text}, ensure_ascii=False))

    items = []
    seen_p = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "vault_items_seen.txt"  # 同一條迴圈內去重（跨迴圈重複無妨，查詢時會合併）
    try:
        seen = set(seen_p.read_text(encoding="utf-8").split()) if seen_p.exists() else set()
    except Exception:  # noqa: BLE001
        seen = set()
    new_seen = []
    for pid, doc in RESULTS.items():
        if doc.get("updatedAt") != NOW_ISO:  # 這輪沒重抓（沿用舊值或失敗）就不存
            continue
        body = {k: v for k, v in doc.items() if k != "updatedAt"}
        add(pid, json.dumps(body, ensure_ascii=False, sort_keys=True))
        try:
            for it in _vault_items(pid, body):
                k = hashlib.sha1(f"{pid}|{it['title']}|{it['url']}".encode("utf-8")).hexdigest()[:16]
                if k in seen:
                    continue
                seen.add(k); new_seen.append(k)
                items.append(json.dumps({"ts": NOW_ISO, **it}, ensure_ascii=False))
        except Exception as e:  # noqa: BLE001
            log("vault items", pid, safe_err(e))
    extras = []
    if (RESULTS.get("geo") or {}).get("updatedAt") == NOW_ISO and (DATA / "geo.json").exists():
        extras.append(("geo_map", (DATA / "geo.json").read_text(encoding="utf-8")))
    if (RESULTS.get("radar_wx") or {}).get("updatedAt") == NOW_ISO and (DATA / "radar.png").exists():
        extras.append(("radar_png", json.dumps({"png_base64": base64.b64encode((DATA / "radar.png").read_bytes()).decode()})))
    if (RESULTS.get("house") or {}).get("updatedAt") == NOW_ISO and (DATA / "house").exists():
        for f in sorted((DATA / "house").glob("*.json")):
            extras.append((f"house_detail:{f.stem}", f.read_text(encoding="utf-8")))
    for name, text in extras:
        add(name, text)
    # 每日關鍵影格：沒變的面板也至少每 20 小時整份存一次，時光機只要掃前一天的檔就找得到每個面板
    for pid, doc in RESULTS.items():
        if pid in pending or time.time() - float(kf.get(pid) or 0) < 20 * 3600:
            continue
        body = {k: v for k, v in doc.items() if k != "updatedAt"}
        add(pid, json.dumps(body, ensure_ascii=False, sort_keys=True), force=True)
    # 先寫進本機暫存，每 3 小時合併上傳一次（GCS 寫入每月免費 5,000 次；每輪都傳一個月要六千多次）
    sys.path.insert(0, str(ROOT / "ops"))
    import vault_spool
    if lines or items:
        vault_spool.append(lines, items)
        hashes.update(pending)
        for name in pending:
            kf[name] = time.time()
        if new_seen:
            with open(seen_p, "a", encoding="utf-8") as f:
                f.write("\n".join(new_seen) + "\n")
    flushed = 0
    if vault_spool.due():
        flushed = vault_spool.flush(project, bucket)
        mon = NOW.astimezone(TPE).strftime("%Y-%m")
        ops = state.setdefault("ops", {})
        ops[mon] = ops.get(mon, 0) + flushed
        state["ops"] = {k: v for k, v in sorted(ops.items())[-3:]}
    if not lines and not flushed:
        write_json(st_p, state, separators=(",", ":"))
        return "nothing changed"
    if not state.get("bq_items"):
        try:
            from google.cloud import bigquery
            bq = bigquery.Client(project=project)
            tid = f"{project}.intel.items"
            try:
                bq.get_table(tid)
            except Exception:  # noqa: BLE001
                ext = bigquery.ExternalConfig("NEWLINE_DELIMITED_JSON")
                ext.source_uris = [f"gs://{bucket}/items/*"]
                ext.compression = "GZIP"
                hp = bigquery.HivePartitioningOptions()
                hp.mode = "AUTO"
                hp.source_uri_prefix = f"gs://{bucket}/items/"
                ext.hive_partitioning = hp
                t = bigquery.Table(tid, schema=[bigquery.SchemaField(n, "TIMESTAMP" if n == "ts" else "STRING")
                                                for n in ("ts", "panel", "path", "title", "url", "source", "extra")])
                t.external_data_configuration = ext
                bq.create_table(t)
            state["bq_items"] = 1
        except Exception as e:  # noqa: BLE001
            log("vault bq items", safe_err(e))
    if not state.get("bq_relay"):  # 彰化機房的明細（每站、每路段）另外一張表，避免主表越掃越大
        try:
            from google.cloud import bigquery
            bq = bigquery.Client(project=project)
            tid = f"{project}.intel.tw_detail"
            try:
                bq.get_table(tid)
            except Exception:  # noqa: BLE001
                ext = bigquery.ExternalConfig("NEWLINE_DELIMITED_JSON")
                ext.source_uris = [f"gs://{bucket}/relay/raw/*"]
                ext.compression = "GZIP"
                hp = bigquery.HivePartitioningOptions()
                hp.mode = "AUTO"
                hp.source_uri_prefix = f"gs://{bucket}/relay/raw/"
                ext.hive_partitioning = hp
                t = bigquery.Table(tid, schema=[bigquery.SchemaField("ts", "TIMESTAMP"), bigquery.SchemaField("src", "STRING"),
                                                bigquery.SchemaField("doc", "STRING")])
                t.external_data_configuration = ext
                bq.create_table(t)
            state["bq_relay"] = 1
        except Exception as e:  # noqa: BLE001
            log("vault bq relay", safe_err(e))
    if not state.get("bq_table"):
        try:
            from google.cloud import bigquery
            bq = bigquery.Client(project=project)
            tid = f"{project}.intel.snapshots"
            try:
                bq.get_table(tid)
            except Exception:  # noqa: BLE001
                ext = bigquery.ExternalConfig("NEWLINE_DELIMITED_JSON")
                ext.source_uris = [f"gs://{bucket}/raw/*"]
                ext.compression = "GZIP"
                hp = bigquery.HivePartitioningOptions()
                hp.mode = "AUTO"
                hp.source_uri_prefix = f"gs://{bucket}/raw/"
                ext.hive_partitioning = hp
                t = bigquery.Table(tid, schema=[bigquery.SchemaField("ts", "TIMESTAMP"), bigquery.SchemaField("panel", "STRING"),
                                                bigquery.SchemaField("doc", "STRING")])
                t.external_data_configuration = ext
                bq.create_table(t)
            state["bq_table"] = 1
        except Exception as e:  # noqa: BLE001
            log("vault bq", safe_err(e))
    state["last"] = {"at": NOW_ISO, "spooled": len(lines), "items": len(items), "flushed": flushed}
    write_json(st_p, state, separators=(",", ":"))
    return f"spooled {len(lines)} rows, {len(items)} items; flushed {flushed} objects"


# ---------- 異常警報：不尋常的事才推到 Slack（平常不吵）。每天最多 2 則，地震與停班停課例外；深夜（23～07 時）只推地震與停班停課 ----------
ALERT_STATE = DATA / "alerts_state.json"
SITE = "https://intel.daltatw.com/"


def notify():
    import hashlib, urllib.parse
    hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not hook:
        return "沒有 SLACK_WEBHOOK_URL，略過"
    try:
        st = json.loads(ALERT_STATE.read_text(encoding="utf-8")) if ALERT_STATE.exists() else {}
    except Exception:  # noqa: BLE001
        st = {}
    sent, last = st.setdefault("sent", {}), st.setdefault("last", {})
    R = lambda k: RESULTS.get(k) or load_prev(k) or {}
    link = lambda item, place="": f"<{SITE}?{urllib.parse.urlencode({'看': item, **({'地': place} if place else {})})}|在情報站看>"
    tpe = NOW.astimezone(TPE) if hasattr(NOW, "astimezone") else NOW
    today = tpe.strftime("%Y-%m-%d")
    cand = []   # (key, 緊急, 標題, 內文)
    # 1. 地震：規模 5.5 以上、3 小時內
    for q in (R("quake").get("items") or []):
        try:
            age = (NOW - datetime.fromisoformat(str(q["at"]).replace("Z", "+00:00"))).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            continue
        if (q.get("mag") or 0) >= 5.5 and age <= 3:
            loc = re.sub(r"\s+", " ", re.sub(r"^.*?\(位於", "", str(q.get("loc") or "")).rstrip(")"))
            cand.append((f"quake:{q.get('no') or q['at']}", True, f"規模 {q['mag']} 地震",
                         f"{loc}，深度 {q.get('depth')} 公里，最大震度 {q.get('intensity') or '—'}。\n{link('地震')}"))
    # 2. 停班停課
    sw = (R("alerts").get("stopwork") or {})
    if sw.get("items"):
        txt = "；".join(f"{x['area']}：{x['text']}" for x in sw["items"][:8])
        cand.append(("stop:" + hashlib.sha1(txt.encode()).hexdigest()[:10], True, "停班停課", f"{txt}\n{link('停班停課')}"))
    # 3. 颱風警報（氣象署發布海上／陸上颱風警報）
    for a in (R("alerts").get("alerts") or []):
        if re.search(r"颱風", str(a.get("cat") or "") + str(a.get("text") or "")[:20]) and re.search(r"警報", str(a.get("text") or "") + str(a.get("cat") or "")):
            cand.append((f"ty:{a.get('id')}", False, f"{a.get('cat') or '颱風警報'}", f"{str(a.get('text') or '')[:160]}\n{link('天氣')}"))
            break
    # 17. 台海徵候：日常訊號同時 3 項異常，或任一國調高對台旅遊警示
    tw = R("twwatch")
    if tw.get("level") == "red":
        ab = [x["name"] for x in tw.get("signals") or [] if x.get("abn")] + [x["name"] + "調高對台旅遊警示" for x in tw.get("major") or [] if x.get("abn")]
        cand.append((f"twwatch:{today}:{len(ab)}", True, f"台海徵候：{len(ab)} 項同時異常", "、".join(ab) + "。這是公開訊號的交叉比對，不是官方判斷。 " + link("台海徵候")))
    # 4. 台海：共機超過近 30 天平均 2 倍，而且至少 20 架次；或國防部發布演習、聯合戰備警巡
    pl = R("plaact")
    L, a30 = pl.get("latest") or {}, (pl.get("avg30") or {}).get("air") or 0
    if L and L.get("date") >= (TODAY_TPE - timedelta(days=1)).strftime("%Y-%m-%d") and (pl.get("n_days") or 0) >= 20 and L.get("air", 0) >= max(20, 2 * a30):
        cand.append((f"pla:{L['date']}", False, f"共機 {L['air']} 架次，是平常的 {L['air'] / max(a30, 1):.1f} 倍",
                     f"{L['date'][5:].replace('-', '/')} 06 時前 24 小時：共機 {L['air']} 架次（越中線 {L.get('cross', 0)}）、共艦 {L.get('ship', 0)} 艘，近 30 天平均 {a30} 架次。\n{link('台海')}"))
    for ev in (pl.get("events") or [])[:3]:
        if re.search(r"演習|演訓|戰備警巡|聯合利劍|海峽雷霆|圍台", ev.get("title", "")) and ev.get("date", "") >= (TODAY_TPE - timedelta(days=1)).strftime("%Y-%m-%d"):
            cand.append((f"plaev:{ev['url']}", False, "國防部：" + ev["title"][:30], f"<{ev['url']}|國防部原文>　{link('台海')}"))
    # 5. 海纜受損：24 小時內的新聞
    for n in (R("cables").get("news") or []):
        try:
            age = (NOW - datetime.fromisoformat(str(n.get("at")).replace("Z", "+00:00"))).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            continue
        if age <= 24 and re.search(r"斷|受損|中斷|破壞|故障", n.get("title", "")):
            cand.append(("cable:" + re.sub(r"\W+", "", n["title"])[:20], False, "海纜受損", f"{n['title']}（{n.get('source', '')}）\n<{n.get('url')}|新聞>　{link('海纜')}"))
            break
    # 6. 台股收盤漲跌超過 3%
    tx = R("taiex")
    hist = tx.get("history") or []
    if tx.get("date") == today and tx.get("index") and not tx.get("live") and hist:
        prev = next((v for d, v in reversed(hist) if d < today), None)
        if prev:
            pct = (tx["index"] / prev - 1) * 100
            if abs(pct) >= 3:
                cand.append((f"taiex:{today}", False, f"台股收盤{'大漲' if pct > 0 else '大跌'} {abs(pct):.1f}%",
                             f"加權指數收 {tx['index']:,.0f}（{'+' if pct > 0 else '−'}{abs(tx['index'] - prev):,.0f} 點）。\n{link('台股')}"))
    # 7. 景氣燈號換顏色
    lt = next((x for x in (R("macro").get("items") or []) if "燈號" in str(x.get("label"))), None)
    if lt and lt.get("value"):
        old = last.get("light")
        if old and old != lt["value"]:
            cand.append((f"light:{lt.get('period')}", False, f"景氣燈號 {old} → {lt['value']}", f"{lt.get('period')} 景氣對策信號 {lt.get('score', '')} 分。\n{link('景氣指標')}"))
        last["light"] = lt["value"]
    # 8. 供電警戒（備轉容量率橙燈以上）
    pw = R("power")
    if str(pw.get("level") or "") in ("橙", "紅", "黑"):
        cand.append((f"power:{today}:{pw['level']}", False, f"供電{pw['level']}燈", f"備轉容量率 {pw.get('reserve_pct')}%（{pw.get('asof', '')}）。\n{link('電力')}"))
    # 9. 信用利差快速擴大（百分位，不含原始數值）
    ca = R("credit").get("alert")
    if ca:
        cand.append((f"credit:{ca['sid']}:{ca['date']}", False, f"{ca['name']}利差快速擴大", f"在近 3 年的百分位：一個月前第 {ca['p20']} → 現在第 {ca['p']}。{R('credit').get('verdict', '')}\n{link('信用利差')}"))
    # 10. 風暴逼近主要貨櫃港（GDACS 橙色以上、300 公里內）
    for t in (R("logistics").get("threat") or [])[:2]:
        cand.append((f"storm:{t['id']}:{t['port']}", t["level"] == "Red", f"風暴 {t['storm']} 逼近{t['port']}港", f"GDACS {t['level']} 警戒，距港口約 {t['km']} 公里。\n<{t['url']}|GDACS>　{link('全球物流')}"))
    # 11. 美國政策：兩天內點名台灣，或 BIS 新規則涉及半導體／實體清單
    for x in (R("uspolicy").get("items") or [])[:20]:
        if (x.get("date") or "") >= (TODAY_TPE - timedelta(days=2)).isoformat() and (x.get("tw") or (x.get("src") == "BIS" and x.get("kind") == "規則" and x.get("hot"))):
            cand.append((f"usp:{x['url']}", False, f"美國 {x['src']}：{(x.get('zh') or x['title'])[:36]}", f"{x.get('zh') or x['title']}\n<{x['url']}|原文>　{link('美國政策')}"))
    for b in (R("uspolicy").get("bills") or [])[:20]:   # 涉台法案有新動作
        if b.get("tw") and b.get("moved") and (b.get("date") or "") >= (TODAY_TPE - timedelta(days=3)).isoformat():
            cand.append((f"bill:{b.get('id')}:{b.get('date')}", False, f"國會 {b['kind']}：{(b.get('zh') or b['title'])[:30]}", f"最新動作（{b['date']}）：{b.get('action_zh') or b.get('action')}\n<{b['url']}|Congress.gov>　{link('美國政策')}"))
    # 13. dalta 領先指標確認轉折（高低點後滿 6 個月才確認，一個轉折只推一次）
    dl = R("dlead"); cf = dl.get("confirmed") or {}
    if cf.get("month") and cf["month"] >= (TODAY_TPE - timedelta(days=270)).strftime("%Y-%m"):
        cand.append((f"dlead:{cf['kind']}:{cf['month']}", False, f"dalta 領先指標確認{'低點' if cf['kind'] == '谷' else '高點'}（{cf['month'].replace('-', '/')}）",
                     f"過去這個訊號之後 0～12 個月內景氣同方向轉折的比例 {int(100 * ((dl.get('turn_hit') or {}).get('rate') or 0))}%，平均提早 {(dl.get('turn_hit') or {}).get('avg_lead') or '—'} 個月。目前 {dl.get('value')}（0＝歷史平均）。\n{link('領先指標')}"))
    # 12. 企業壓力：減班休息連兩期增加、退票比率創 12 個月新高
    stv = R("stress")
    if (stv.get("furlough") or {}).get("up2") and (stv["furlough"].get("latest") or {}).get("at"):
        f = stv["furlough"]
        cand.append((f"furlough:{f['latest']['at'][:10]}", False, f"減班休息連兩期增加，最新 {f['latest']['v']:,} 人", f"{f['latest']['title']}\n{link('企業壓力')}"))
    if (stv.get("bounce") or {}).get("hi12"):
        b = stv["bounce"]
        cand.append((f"bounce:{b['month']}", False, f"退票金額比率 {b['ratio_amt']}% 創 12 個月新高", f"{b['month']} 存款不足退票金額比去年同月 {b.get('amt_yoy') or 0:+.0f}%。\n{link('企業壓力')}"))
    # 15～16. 美債：10 年單日 ±15 個基點；10 減 2 年、10 減 3 個月轉正或倒掛
    for al in (R("ust").get("alerts") or []):
        cand.append((al["key"], False, al["title"], f"{al['body']}\n<{SITE}terminal/|在情報站看>"))
    # 14. 主論點的推翻條件觸發（同一次觸發只推一次；觀察與保留層不推）
    for t in (R("theses").get("rows") or []):
        if t.get("tier") == "main" and t.get("status") == "kill":
            evs = "；".join(f"{e['name']} {e['txt']}" for e in (t.get("ev") or [])[:4])
            cand.append((f"thesis:{t['id']}:{t.get('since')}", False, f"主論點推翻條件觸發：{t['title']}", f"推翻條件：{t['kill_txt']}。\n{evs}\n{link('論點追蹤')}"))
    # 第一次接上：送一則確認，之後不再送
    if not st.get("hello"):
        r = requests.post(hook, json={"text": "*情報站・警報已接上*\n之後只有不尋常的事才會傳到這裡：地震 5.5 以上、停班停課、颱風警報、共機異常、海纜受損、台股收盤漲跌 3%、景氣燈號變色、供電警戒。一天最多 2 則（地震、停班停課例外），深夜只傳緊急的。"}, timeout=15)
        if r.status_code == 200:
            st["hello"] = NOW_ISO
    # 送出
    night = tpe.hour >= 23 or tpe.hour < 7
    n_today = sum(1 for v in sent.values() if v.get("day") == today and not v.get("urgent"))
    out = []
    for key, urgent, title, body in cand:
        if key in sent:
            continue
        if not urgent and (night or n_today >= 2):
            continue
        r = requests.post(hook, json={"text": f"*情報站・{title}*\n{body}"}, timeout=15)
        if r.status_code == 200:
            sent[key] = {"at": NOW_ISO, "day": today, "urgent": urgent}
            out.append(title)
            if not urgent:
                n_today += 1
        else:
            log("notify slack", r.status_code)
    cut = (TODAY_TPE - timedelta(days=30)).strftime("%Y-%m-%d")
    st["sent"] = {k: v for k, v in sent.items() if v.get("day", "") >= cut}
    write_json(ALERT_STATE, st)
    return f"候選 {len(cand)}、送出 {out}"


try:
    log("notify:", notify())
except Exception as e:  # noqa: BLE001
    log("notify failed:", safe_err(e))

try:
    log("vault:", vault_push())
except Exception as e:  # noqa: BLE001
    log("vault failed:", safe_err(e))

try:   # 這輪讀了抓取站幾次（GCS Class B），記月累計
    if _relay_cache.get("_reads"):
        _u = json.loads(RELAY_USAGE.read_text(encoding="utf-8")) if RELAY_USAGE.exists() else {}
        _m = NOW.astimezone(TPE).strftime("%Y-%m")
        _fr = _u.setdefault("fetch_reads", {})
        _fr[_m] = _fr.get(_m, 0) + _relay_cache["_reads"]
        _u["fetch_reads"] = dict(sorted(_fr.items())[-3:])
        write_json(RELAY_USAGE, _u)
except Exception as e:  # noqa: BLE001
    log("relay usage", safe_err(e))

ok = [k for k, v in RESULTS.items() if not v.get("error")]
bad = [k for k, v in RESULTS.items() if v.get("error")]
log(f"done ok={ok} failed={bad}")
