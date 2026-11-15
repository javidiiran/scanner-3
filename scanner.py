#!/usr/bin/env python3
"""Scanner 9 - rebuilt independently from the verified Scanner 7 signal rules.
BTC only: SQZMOM 15m (last 3 CLOSED bars) + Pure Momentum 30m (last CLOSED bar).
"""
from __future__ import annotations
import json, logging, math, os, sys, time
from dataclasses import dataclass
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import requests

BASE = "https://futures.kraken.com"
CHARTS = f"{BASE}/api/charts/v1/trade"
INSTRUMENTS = f"{BASE}/derivatives/api/v3/instruments"
TICKERS = f"{BASE}/derivatives/api/v3/tickers"
SQZ_TF, PMO_TF = "15m", "30m"
SQZ_MS, PMO_MS = 900_000, 1_800_000
CANDLE_LIMIT = 500
KC_LEN, PMO_LEN = 20, 45
PMO_UP, PMO_DOWN = 0.05, -0.05
STATE_FILE = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner9_rebuilt_sqzmom15m_pmo30m_v1"
WORKERS = max(2, min(16, int(os.getenv("SCAN_WORKERS", "8"))))
LOG = logging.getLogger("scanner9")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S UTC")
S = requests.Session()
S.headers.update({"User-Agent": "Scanner9-Rebuilt/1.0", "Accept": "application/json"})

@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def api(url: str, params: dict | None = None, attempts: int = 5) -> dict:
    err = None
    for n in range(attempts):
        try:
            r = S.get(url, params=params, timeout=30)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            d = r.json()
            if not isinstance(d, dict) or d.get("result") == "error":
                raise RuntimeError(f"Invalid Kraken response: {d}")
            return d
        except Exception as e:
            err = e
            if n + 1 < attempts:
                time.sleep(1.0 + n * 1.5)
    raise RuntimeError(f"Kraken request failed: {err}")


def get_instruments() -> list[dict]:
    rows = api(INSTRUMENTS).get("instruments", [])
    accepted = {"futures_inverse", "futures_vanilla", "flexible_futures"}
    out = [x for x in rows if str(x.get("type", "")).lower() in accepted
           and x.get("symbol") and x.get("tradeable") is not False and x.get("suspended") is not True]
    if not out:
        raise RuntimeError("No tradable Kraken Futures instruments returned")
    return out


def btc_symbol(instruments: list[dict]) -> str:
    symbols = {str(x["symbol"]).upper() for x in instruments}
    for x in ("PF_XBTUSD", "PI_XBTUSD", "FI_XBTUSD", "FF_XBTUSD", "PF_BTCUSD", "PI_BTCUSD"):
        if x in symbols:
            return x
    matches = sorted(x for x in symbols if "XBT" in x or "BTC" in x)
    if not matches:
        raise RuntimeError("BTC Futures contract not found")
    return matches[0]


def fetch_candles(symbol: str, tf: str, interval: int) -> list[Candle]:
    d = api(f"{CHARTS}/{symbol}/{tf}", {"count": CANDLE_LIMIT})
    now = int(time.time() * 1000)
    rows: dict[int, Candle] = {}
    for x in d.get("candles", []):
        try:
            ts = int(float(x["time"]))
            if ts < 100_000_000_000:
                ts *= 1000
            c = Candle(ts, float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]), float(x.get("volume", 0) or 0))
            if not all(math.isfinite(v) for v in (c.open,c.high,c.low,c.close)):
                continue
            if c.high < max(c.open,c.close,c.low) or c.low > min(c.open,c.close,c.high):
                continue
            if c.time + interval <= now:
                rows[c.time] = c
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return [rows[k] for k in sorted(rows)]


def stale(candles: list[Candle], interval: int) -> bool:
    if not candles:
        return True
    now = int(time.time() * 1000)
    expected = (now // interval) * interval - interval
    lag = expected - candles[-1].time
    return lag < 0 or lag > interval

# ---- LazyBear SQZMOM histogram ----
def sma(v: list[float | None], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(v)
    for i in range(n-1, len(v)):
        w = v[i-n+1:i+1]
        if all(x is not None for x in w):
            out[i] = sum(float(x) for x in w) / n
    return out


def rolling(v: list[float], n: int, high: bool) -> list[float | None]:
    f = max if high else min
    return [None if i < n-1 else f(v[i-n+1:i+1]) for i in range(len(v))]


def linreg0(v: list[float | None], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(v)
    xm = (n-1)/2
    den = sum((x-xm)**2 for x in range(n))
    for i in range(n-1, len(v)):
        w = v[i-n+1:i+1]
        if any(x is None for x in w):
            continue
        ym = sum(float(x) for x in w)/n
        slope = sum((j-xm)*(float(w[j])-ym) for j in range(n))/den
        out[i] = ym + slope*(n-1-xm)
    return out


def sqz_colors(candles: list[Candle]) -> list[str | None]:
    h = [x.high for x in candles]; l = [x.low for x in candles]; c = [x.close for x in candles]
    hh, ll, av = rolling(h, KC_LEN, True), rolling(l, KC_LEN, False), sma(c, KC_LEN)
    src: list[float | None] = [None] * len(candles)
    for i in range(len(candles)):
        if hh[i] is not None and ll[i] is not None and av[i] is not None:
            mid = (float(hh[i])+float(ll[i]))/2
            src[i] = c[i] - (mid+float(av[i]))/2
    hist = linreg0(src, KC_LEN)
    colors: list[str | None] = [None] * len(hist)
    for i, val in enumerate(hist):
        if val is None: continue
        prev = hist[i-1] if i else None
        prev = 0.0 if prev is None else float(prev)
        if val > 0: colors[i] = "LIGHT_GREEN" if val > prev else "DARK_GREEN"
        else: colors[i] = "LIGHT_RED" if val < prev else "DARK_RED"
    return colors

BUY_PATTERNS = {
    ("LIGHT_RED", "DARK_RED", "DARK_RED"),
    ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN"),
}
SELL_PATTERNS = {
    ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"),
    ("DARK_RED", "LIGHT_RED", "LIGHT_RED"),
}


def sqz_signal(candles: list[Candle]) -> tuple[str | None, tuple[str, ...] | None, str | None]:
    colors = sqz_colors(candles)
    last3 = colors[-3:]
    latest = colors[-1] if colors else None
    if len(last3) != 3 or any(x is None for x in last3):
        return None, None, latest
    p = tuple(str(x) for x in last3)
    if p in BUY_PATTERNS: return "BUY", p, latest
    if p in SELL_PATTERNS: return "SELL", p, latest
    return None, p, latest

# ---- Pure Momentum (MisinkoMaster) ----
def ema(v: list[float], n: int) -> list[float]:
    if not v: return []
    a = 2.0/(n+1.0); out = [v[0]]
    for x in v[1:]: out.append(a*x+(1-a)*out[-1])
    return out


def wma(v: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None]*len(v); den=n*(n+1)/2
    for i in range(n-1,len(v)):
        out[i]=sum((j+1)*v[i-n+1+j] for j in range(n))/den
    return out


def rma(v: list[float], n: int) -> list[float | None]:
    out: list[float | None]=[None]*len(v)
    if len(v)<n:return out
    cur=sum(v[:n])/n; out[n-1]=cur
    for i in range(n,len(v)):
        cur=(cur*(n-1)+v[i])/n; out[i]=cur
    return out


def pmo_colors(candles: list[Candle]) -> list[str | None]:
    if not candles:return []
    fields = {k:[getattr(c,k) for c in candles] for k in ("open","high","low","close")}
    doubled = {}
    for k, raw in fields.items():
        e=ema(raw,PMO_LEN); doubled[k]=[2*x-y for x,y in zip(raw,e)]
    cda=wma(doubled["close"],PMO_LEN)
    tr=[]
    for i,c in enumerate(candles):
        if i==0: tr.append(c.high-c.low)
        else:
            pc=candles[i-1].close
            tr.append(max(c.high-c.low,abs(c.high-pc),abs(c.low-pc)))
    atr=rma(tr,PMO_LEN)
    trend=0; out: list[str | None]=[None]*len(candles)
    for i in range(len(candles)):
        change=None
        if i and cda[i] is not None and cda[i-1] is not None and atr[i] not in (None,0):
            change=(float(cda[i])-float(cda[i-1]))/float(atr[i])
        if change is not None:
            if change>PMO_UP: trend=1
            elif change<PMO_DOWN: trend=-1
        out[i]="GREEN" if trend==1 else "RED"
    return out


def analyze_btc(symbol: str) -> dict[str, Any]:
    sqz=fetch_candles(symbol,SQZ_TF,SQZ_MS)
    pmo=fetch_candles(symbol,PMO_TF,PMO_MS)
    if len(sqz)<60 or len(pmo)<PMO_LEN+3:
        return {"reason":"insufficient_history","sqz_count":len(sqz),"pmo_count":len(pmo)}
    if stale(sqz,SQZ_MS): return {"reason":"stale_data","timeframe":SQZ_TF,"last_time":sqz[-1].time}
    if stale(pmo,PMO_MS): return {"reason":"stale_data","timeframe":PMO_TF,"last_time":pmo[-1].time}
    sqz_dir,pattern,last_sqz=sqz_signal(sqz)
    colors=pmo_colors(pmo); last_pmo=colors[-1] if colors else None
    pmo_dir="BUY" if last_pmo=="GREEN" else "SELL" if last_pmo=="RED" else None
    confirmed=sqz_dir if sqz_dir==pmo_dir else None
    return {"reason":"signal" if confirmed else "no_signal","direction":confirmed,
            "sqzmom_direction":sqz_dir,"sqzmom_pattern":list(pattern) if pattern else None,
            "last_sqzmom_color":last_sqz,"last_pmo_color":last_pmo,"pmo_direction":pmo_dir,
            "sqz_time":sqz[-1].time,"pmo_time":pmo[-1].time,
            "sqz_count":len(sqz),"pmo_count":len(pmo)}


def pct24(t: dict) -> float | None:
    try:
        if t.get("change24h") is not None:return float(t["change24h"])
        last=float(t["last"]); op=float(t["open24h"])
        return (last/op-1)*100 if op else None
    except (TypeError,ValueError,ZeroDivisionError): return None


def pct1h(candles: list[Candle], interval: int) -> float | None:
    count=3_600_000//interval
    need=count+1
    if len(candles)<need:return None
    w=candles[-need:]
    if any(w[i].time-w[i-1].time!=interval for i in range(1,len(w))):return None
    base,last=w[0].close,w[-1].close
    return (last/base-1)*100 if base else None


def rank_contracts(tickers: dict[str,dict], symbols: set[str], direction: str, btc: str) -> list[tuple[str,dict,float]]:
    rows=[]
    for sym,t in tickers.items():
        if sym==btc or sym not in symbols:continue
        ch=pct24(t)
        if ch is not None:rows.append((sym,t,ch))
    rows.sort(key=lambda x:x[2],reverse=(direction=="BUY"))
    return rows[:30]


def fmt(x: float | None) -> str:return "N/A" if x is None else f"{x:+.2f}%"


def send_telegram(msg: str) -> None:
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip(); chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:
        LOG.warning("Telegram secrets missing; report printed to Actions log")
        LOG.info("REPORT\n%s",msg);return
    chunks=[]; cur=""
    for line in msg.splitlines():
        candidate=f"{cur}\n{line}" if cur else line
        if len(candidate)>3900 and cur:chunks.append(cur);cur=line
        else:cur=candidate
    if cur:chunks.append(cur)
    for chunk in chunks:
        r=S.post(f"https://api.telegram.org/bot{token}/sendMessage",json={"chat_id":chat,"text":chunk,"disable_web_page_preview":True},timeout=25)
        r.raise_for_status();d=r.json()
        if not d.get("ok"):raise RuntimeError(f"Telegram send failed: {d}")


def load_state() -> dict:
    if not STATE_FILE.exists():return {STATE_KEY:{"last_signal_key":None}}
    d=json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(d,dict):raise RuntimeError("state.json must be a JSON object")
    d.setdefault(STATE_KEY,{"last_signal_key":None});d[STATE_KEY].setdefault("last_signal_key",None)
    return d


def save_state(d: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True,exist_ok=True)
    tmp=STATE_FILE.with_suffix(STATE_FILE.suffix+".tmp")
    tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding="utf-8");tmp.replace(STATE_FILE)


def run() -> int:
    state=load_state(); ss=state[STATE_KEY]
    instruments=get_instruments(); btc=btc_symbol(instruments)
    data=analyze_btc(btc)
    LOG.info("BTC_DIAGNOSTIC reason=%s sqzmom=%s pattern=%s PMO30m=%s confirmed=%s SQZ_time=%s PMO_time=%s bars=%s/%s",
             data.get("reason"),data.get("sqzmom_direction"),data.get("sqzmom_pattern"),data.get("last_pmo_color"),
             data.get("direction"),data.get("sqz_time"),data.get("pmo_time"),data.get("sqz_count"),data.get("pmo_count"))
    if data.get("reason")!="signal":
        LOG.info("No confirmed BTC signal; no Telegram report sent")
        return 0
    direction=data["direction"]
    signal_key=f"{direction}:{data['sqz_time']}:{data['pmo_time']}"
    if ss.get("last_signal_key")==signal_key:
        LOG.info("Duplicate confirmed signal already reported: %s",signal_key);return 0
    tickers={str(x.get("symbol","")).upper():x for x in api(TICKERS).get("tickers",[]) if x.get("symbol")}
    tradable={str(x.get("symbol","")).upper() for x in instruments}
    top=rank_contracts(tickers,tradable,direction,btc)
    rows=[]
    def get_one(sym: str) -> tuple[str,float|None]:
        cs=fetch_candles(sym,"15m",SQZ_MS)
        return sym,(pct1h(cs,SQZ_MS) if cs and not stale(cs,SQZ_MS) else None)
    one_hour={}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        fs={pool.submit(get_one,sym):(sym,ch) for sym,_t,ch in top}
        for f in as_completed(fs):
            sym,ch=fs[f]
            try:one_hour[sym]=f.result()[1]
            except Exception as e:LOG.warning("1h change unavailable %s: %s",sym,e);one_hour[sym]=None
    for sym,_t,ch in top:rows.append(f"{'🟢' if direction=='BUY' else '🔴'} {sym} | {direction} | 24h: {fmt(ch)} | 1h: {fmt(one_hour.get(sym))}")
    btc_t=tickers.get(btc,{})
    btc_cs=fetch_candles(btc,"15m",SQZ_MS)
    btc_1h=pct1h(btc_cs,SQZ_MS) if btc_cs and not stale(btc_cs,SQZ_MS) else None
    msg="\n".join(["Scanner 9 | Kraken Futures | SQZMOM 15m + Pure Momentum 30m","","BITCOIN SIGNAL",f"{'🟢' if direction=='BUY' else '🔴'} {btc} | {direction} | 24h: {fmt(pct24(btc_t))} | 1h: {fmt(btc_1h)}","",f"TOP 30 KRAKEN FUTURES — {direction} RELATIVE 24h RANKING",*(rows or ["No eligible contracts with 24h data."])])
    send_telegram(msg);ss["last_signal_key"]=signal_key;save_state(state)
    LOG.info("REPORT_SENT direction=%s btc=%s contracts=%d",direction,btc,len(rows))
    return 0

# deterministic checks independent of exchange/network

def self_test() -> None:
    expected={("LIGHT_RED","DARK_RED","DARK_RED"):"BUY",("DARK_GREEN","LIGHT_GREEN","LIGHT_GREEN"):"BUY",
              ("LIGHT_GREEN","DARK_GREEN","DARK_GREEN"):"SELL",("DARK_RED","LIGHT_RED","LIGHT_RED"):"SELL"}
    for p,d in expected.items():assert ("BUY" if p in BUY_PATTERNS else "SELL" if p in SELL_PATTERNS else None)==d
    up=[Candle(i*PMO_MS,100+i,101+i,99+i,100.5+i) for i in range(180)]
    dn=[Candle(i*PMO_MS,280-i,281-i,279-i,280.5-i) for i in range(180)]
    assert pmo_colors(up)[-1]=="GREEN" and pmo_colors(dn)[-1]=="RED"
    assert pct1h([Candle(i*SQZ_MS,100+i,101+i,99+i,100.5+i) for i in range(20)],SQZ_MS) is not None
    t={"A":{"change24h":5},"B":{"change24h":-7},"C":{"change24h":12}}
    assert [x[0] for x in rank_contracts(t,set(t),"BUY","BTC")]==["C","A","B"]
    assert [x[0] for x in rank_contracts(t,set(t),"SELL","BTC")]==["B","A","C"]
    print("Scanner 9 rebuilt self-tests: OK")

if __name__=="__main__":
    if "--self-test" in sys.argv:self_test()
    else:
        try:sys.exit(run())
        except Exception:LOG.exception("Scanner 9 crashed");sys.exit(1)
