#!/usr/bin/env python3
"""Scanner 7.2 - BTC-only Kraken Futures 15m SQZMOM signal scanner.

Signals use CLOSED 15m candles only. Supplementary reporting failures never
cancel a detected signal. Telegram signal is sent first; report details follow.
"""
from __future__ import annotations
import json, logging, math, os, sys, time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import requests

VERSION = "Scanner 7.2"
KRAKEN = "https://futures.kraken.com"
CHARTS = f"{KRAKEN}/api/charts/v1"
TICKERS = f"{KRAKEN}/derivatives/api/v3/tickers"
TV_SCAN = "https://scanner.tradingview.com/crypto/scan"
TF = "15m"
INTERVAL = 900_000
LIMIT = 500
BB_LENGTH, BB_MULT, KC_LENGTH, KC_MULT = 20, 2.0, 20, 1.5
USE_TRUE_RANGE = True
PMO_LENGTH, PMO_LONG, PMO_SHORT = 45, 0.05, -0.05
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner72_btc_sqzmom15m_v1"
# Each of the four approved 3-closed-candle patterns is compared separately.
BUY_PATTERN_1 = ("LIGHT_RED", "DARK_RED", "DARK_RED")
BUY_PATTERN_2 = ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN")
SELL_PATTERN_1 = ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN")
SELL_PATTERN_2 = ("DARK_RED", "LIGHT_RED", "LIGHT_RED")
COLORS = {
    "LIGHT_GREEN": "🟢", "DARK_GREEN": "🟩",
    "LIGHT_RED": "🔴", "DARK_RED": "🟥",
    "GREEN": "🟢", "RED": "🔴", None: "⚪",
}
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("scanner72")
S = requests.Session()
S.headers.update({"User-Agent": "Scanner72/1.0", "Accept": "application/json"})

@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

def get_json(url: str, params=None, attempts=3):
    err = None
    for i in range(attempts):
        try:
            r = S.get(url, params=params, timeout=12)
            r.raise_for_status(); data = r.json()
            if not isinstance(data, dict): raise RuntimeError("Unexpected API response")
            return data
        except Exception as e:
            err = e
            if i + 1 < attempts: time.sleep(.5 * (i + 1))
    raise RuntimeError(f"GET failed {url}: {err}")

def get_btc_symbol() -> str:
    data = get_json(f"{KRAKEN}/derivatives/api/v3/instruments")
    symbols = {str(x.get("symbol", "")).upper() for x in data.get("instruments", [])
               if x.get("tradeable") is not False and x.get("suspended") is not True}
    for candidate in ("PF_XBTUSD", "PI_XBTUSD", "PF_BTCUSD", "PI_BTCUSD"):
        if candidate in symbols: return candidate
    raise RuntimeError("Kraken BTC Futures symbol PF_XBTUSD not found")

def fetch_candles(symbol: str) -> list[Candle]:
    data = get_json(f"{CHARTS}/trade/{symbol}/{TF}", {"count": LIMIT})
    now = int(time.time() * 1000); by_time = {}
    for x in data.get("candles", []):
        try:
            t = int(float(x["time"])); t = t * 1000 if t < 100_000_000_000 else t
            c = Candle(t, float(x["open"]), float(x["high"]), float(x["low"]),
                       float(x["close"]), float(x.get("volume", 0) or 0))
            if c.time + INTERVAL <= now and all(math.isfinite(v) for v in (c.open,c.high,c.low,c.close)):
                if c.high >= max(c.open,c.close,c.low) and c.low <= min(c.open,c.close,c.high): by_time[t]=c
        except (KeyError, TypeError, ValueError): continue
    rows = [by_time[t] for t in sorted(by_time)]
    if len(rows) < 100: raise RuntimeError(f"Insufficient closed 15m candles: {len(rows)}")
    expected = (now // INTERVAL) * INTERVAL - INTERVAL
    if rows[-1].time != expected:
        raise RuntimeError(
            f"Latest closed BTC 15m candle is missing or delayed: expected={expected}, received={rows[-1].time}"
        )
    # The three bars used for pattern matching must be the actual latest
    # three closed 15m candles, consecutive in time.
    if len(rows) < 3 or any(rows[i].time - rows[i-1].time != INTERVAL for i in range(len(rows)-2, len(rows))):
        raise RuntimeError("Latest three closed BTC 15m candles are not consecutive")
    return rows

def sma(v, n):
    out=[None]*len(v)
    for i in range(n-1,len(v)):
        w=v[i-n+1:i+1]
        if all(x is not None for x in w): out[i]=sum(w)/n
    return out

def extreme(v,n,fn):
    out=[None]*len(v)
    for i in range(n-1,len(v)): out[i]=fn(v[i-n+1:i+1])
    return out

def linreg(v,n):
    out=[None]*len(v); xm=(n-1)/2; den=sum((x-xm)**2 for x in range(n))
    for i in range(n-1,len(v)):
        w=v[i-n+1:i+1]
        if any(x is None for x in w): continue
        ym=sum(w)/n; slope=sum((x-xm)*(w[x]-ym) for x in range(n))/den
        out[i]=ym+slope*(n-1-xm)
    return out

def sqzmom(c):
    hi=extreme([x.high for x in c],KC_LENGTH,max); lo=extreme([x.low for x in c],KC_LENGTH,min)
    av=sma([x.close for x in c],KC_LENGTH); src=[None]*len(c)
    for i in range(len(c)):
        if hi[i] is not None and lo[i] is not None and av[i] is not None:
            src[i]=c[i].close-(((hi[i]+lo[i])/2+av[i])/2)
    hist=linreg(src,KC_LENGTH); colors=[None]*len(c)
    for i,v in enumerate(hist):
        if v is None: continue
        # The first valid histogram value can follow several None values.
        # Match Pine's nz(hist[1], 0): never compare a float with None.
        prev = hist[i-1] if i and hist[i-1] is not None else 0.0
        colors[i] = ("LIGHT_GREEN" if v>prev else "DARK_GREEN") if v>0 else ("LIGHT_RED" if v<prev else "DARK_RED")
    return hist, colors

def ema(v,n):
    if not v:return []
    a=2/(n+1); out=[v[0]]
    for x in v[1:]:out.append(a*x+(1-a)*out[-1])
    return out

def wma(v,n):
    out=[None]*len(v); den=n*(n+1)/2
    for i in range(n-1,len(v)):
        w=v[i-n+1:i+1]
        if all(x is not None for x in w):out[i]=sum((j+1)*w[j] for j in range(n))/den
    return out

def rma(v,n):
    out=[None]*len(v)
    if len(v)<n:return out
    cur=sum(v[:n])/n;out[n-1]=cur
    for i in range(n,len(v)):cur=(cur*(n-1)+v[i])/n;out[i]=cur
    return out

def pmo_colors(c):
    n=len(c); raw={k:[getattr(x,k) for x in c] for k in ("open","high","low","close")}
    em={k:ema(v,PMO_LENGTH) for k,v in raw.items()}
    d={k:[2*v[i]-em[k][i] for i in range(n)] for k,v in raw.items()}
    cda=wma(d["close"],PMO_LENGTH); tr=[]
    for i,x in enumerate(c):
        tr.append(x.high-x.low if i==0 else max(x.high-x.low,abs(x.high-c[i-1].close),abs(x.low-c[i-1].close)))
    atr=rma(tr,PMO_LENGTH); trend=0; out=[]
    for i in range(n):
        change=None
        if i and cda[i] is not None and cda[i-1] is not None and atr[i] not in (None,0):change=(cda[i]-cda[i-1])/atr[i]
        if change is not None:
            if change>PMO_LONG:trend=1
            elif change<PMO_SHORT:trend=-1
        out.append("GREEN" if trend==1 else "RED")
    return out

def fmt(v): return "N/A" if v is None else f"{v:+.2f}%"
def dots(colors): return " ".join(COLORS.get(x,"⚪") for x in colors)
def detect_signal(last_three_colors):
    """Compare the last three CLOSED SQZMOM bars against four independent patterns."""
    bars = tuple(last_three_colors)
    if len(bars) != 3:
        return None
    if bars == BUY_PATTERN_1:
        return "BUY"
    if bars == BUY_PATTERN_2:
        return "BUY"
    if bars == SELL_PATTERN_1:
        return "SELL"
    if bars == SELL_PATTERN_2:
        return "SELL"
    return None

def signal_line(direction):
    # Signal direction comes exclusively from the SQZMOM pattern, never PMO.
    if direction == "BUY":
        return "<b><u>🟢 BITCOIN BUY SIGNAL</u></b>"
    if direction == "SELL":
        return "<b><u>🔴 BITCOIN SELL SIGNAL</u></b>"
    raise ValueError(f"Unsupported signal direction: {direction}")

def _ticker_change_percent(row):
    """Return a ticker's 24h percentage change, or None if unavailable."""
    try:
        if row.get("change24h") is not None:
            value = float(row["change24h"])
        else:
            last, opened = float(row["last"]), float(row["open24h"])
            if opened == 0:
                return None
            value = (last / opened - 1) * 100
        return value if math.isfinite(value) else None
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None

def ticker_changes(symbol):
    rows=get_json(TICKERS).get("tickers",[])
    row=next((x for x in rows if str(x.get("symbol","")).upper()==symbol),None)
    return _ticker_change_percent(row) if row else None

def rank_aligned_contracts(instruments, tickers, direction, btc_symbol, limit=30):
    """Rank tradable non-BTC Futures by 24h change in BTC signal direction."""
    allowed = set()
    for instrument in instruments:
        symbol = str(instrument.get("symbol", "")).upper()
        if not symbol or symbol == btc_symbol.upper():
            continue
        if instrument.get("tradeable") is False or instrument.get("suspended") is True:
            continue
        # Exclude every BTC/XBT contract, not just the selected BTC symbol.
        if "XBT" in symbol or "BTC" in symbol:
            continue
        allowed.add(symbol)

    ranked = []
    for row in tickers:
        symbol = str(row.get("symbol", "")).upper()
        if symbol not in allowed:
            continue
        change = _ticker_change_percent(row)
        if change is None:
            continue
        if direction == "BUY" and change > 0:
            ranked.append((symbol, change))
        elif direction == "SELL" and change < 0:
            ranked.append((symbol, change))

    # BUY: strongest positive daily gain first. SELL: strongest daily loss first.
    ranked.sort(key=lambda item: item[1], reverse=(direction == "BUY"))
    return ranked[:limit]

def top_aligned_contracts(direction, btc_symbol, limit=30):
    """Fetch and rank Kraken Futures contracts; report failures are non-fatal."""
    instruments_data = get_json(f"{KRAKEN}/derivatives/api/v3/instruments")
    tickers_data = get_json(TICKERS)
    instruments = instruments_data.get("instruments", [])
    tickers = tickers_data.get("tickers", [])
    if not isinstance(instruments, list) or not isinstance(tickers, list):
        raise RuntimeError("Kraken instruments/tickers response has an unexpected format")
    return rank_aligned_contracts(instruments, tickers, direction, btc_symbol, limit)

def change_1h(c):
    if len(c)<5:return None
    w=c[-5:]
    if any(w[i].time-w[i-1].time != INTERVAL for i in range(1,5)):return None
    return (w[-1].close/w[0].close-1)*100 if w[0].close else None

def tradingview_ratings():
    """Read TradingView's public crypto screener rating fields (if available)."""
    # TradingView exposes its Technical Ratings through the same public scanner
    # fields used by its screener. A failure here is supplementary only.
    columns=[]
    for tf in ("5", "15", "60"):
        columns += [f"Recommend.All|{tf}", f"Recommend.MA|{tf}", f"Recommend.Other|{tf}"]
    payload={"symbols":{"tickers":["KRAKEN:BTCUSD"],"query":{"types":[]}},"columns":columns}
    r=S.post(TV_SCAN,json=payload,timeout=7);r.raise_for_status();data=r.json()
    vals=data.get("data",[])
    if not vals:raise RuntimeError("TradingView did not return BTC rating fields")
    d=vals[0].get("d",[]); out=[]
    for i,tf in enumerate(("5m","15m","1h")):
        allv=d[i*3] if len(d)>i*3 else None
        mav=d[i*3+1] if len(d)>i*3+1 else None
        osc=d[i*3+2] if len(d)>i*3+2 else None
        def label(v):
            if not isinstance(v,(int,float)):return "N/A"
            return "STRONG BUY" if v>=0.5 else "BUY" if v>=0.1 else "NEUTRAL" if v>-0.1 else "SELL" if v>-0.5 else "STRONG SELL"
        out.append(f"{tf}: Summary {label(allv)} | Moving Averages {label(mav)} | Oscillators {label(osc)}")
    return out

def send_telegram(text):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip(); chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:
        raise RuntimeError("Telegram credentials missing; signal was NOT delivered")
    r=S.post(f"https://api.telegram.org/bot{token}/sendMessage",json={
        "chat_id":chat,"text":text,"parse_mode":"HTML","disable_web_page_preview":True},timeout=15)
    r.raise_for_status()
    if not r.json().get("ok"):raise RuntimeError("Telegram rejected message")

def load_state():
    try:
        data=json.loads(STATE_PATH.read_text(encoding="utf-8"));return data if isinstance(data,dict) else {}
    except Exception:return {}
def save_state(state):
    tmp=STATE_PATH.with_suffix(".tmp");tmp.write_text(json.dumps(state,indent=2),encoding="utf-8");tmp.replace(STATE_PATH)

def run():
    symbol=os.getenv("BTC_SYMBOL","").strip().upper() or get_btc_symbol()
    candles=fetch_candles(symbol)

    # Stage 1: calculate SQZMOM and compare exactly the latest three closed bars.
    _hist, sc = sqzmom(candles)
    last_three = tuple(sc[-3:])
    if any(x is None for x in last_three):
        raise RuntimeError(f"SQZMOM colors are not ready for the latest three closed bars: {last_three}")
    direction = detect_signal(last_three)
    LOG.info("SQZMOM 15m last three closed colors=%s; detected=%s", last_three, direction)
    if direction is None:
        LOG.info("No BTC signal")
        return 0

    # Stage 2: deliver the SQZMOM signal immediately. PMO and all report data
    # are deliberately calculated only after this message has been delivered.
    state=load_state()
    key=f"{symbol}:{candles[-1].time}:{direction}"
    if state.get(STATE_KEY)==key:
        LOG.info("Signal already sent for this closed BTC candle")
        return 0
    send_telegram(signal_line(direction))

    # Stage 3: persist delivery. A persistence failure is logged; it must not
    # prevent the already-delivered signal or optional report from proceeding.
    state[STATE_KEY]=key
    try:
        save_state(state)
    except Exception:
        LOG.exception("Signal delivered, but could not save signal state; duplicate delivery may occur")

    # Stage 4: build optional report independently. No report/indicator failure
    # can revoke, delay, or change the SQZMOM signal above.
    lines=[f"SQZMOM 15m: {dots(last_three)}"]
    try:
        pc=pmo_colors(candles)
        lines.append(f"Pure Momentum 15m: {dots(pc[-3:])}")
    except Exception as e:
        LOG.warning("Pure Momentum report unavailable: %s", e)
    try:
        ch24=ticker_changes(symbol)
        lines.append(f"BTC 24h change: {fmt(ch24)}")
    except Exception as e:
        LOG.warning("24h ticker report unavailable: %s",e)
    try:
        lines.append(f"BTC 1h change: {fmt(change_1h(candles))}")
    except Exception as e:
        LOG.warning("1h change report unavailable: %s",e)
    try:
        lines.append("TradingView Technical Ratings:")
        lines.extend(tradingview_ratings())
    except Exception as e:
        LOG.warning("TradingView ratings unavailable: %s",e)
    try:
        movers = top_aligned_contracts(direction, symbol, 30)
        lines.append("")
        lines.append(f"TOP {len(movers)} KRAKEN FUTURES | 24H | {direction} DIRECTION:")
        if movers:
            for rank, (contract, change) in enumerate(movers, 1):
                lines.append(f"{rank:02d}. {contract}: {fmt(change)}")
        else:
            lines.append("No tradable contracts currently match this direction.")
    except Exception as e:
        LOG.warning("Top aligned Futures list unavailable: %s", e)
    try:
        send_telegram("\n".join(lines))
    except Exception:
        LOG.exception("Supplementary report delivery failed; SQZMOM signal was already sent")
    return 0

if __name__=="__main__":
    if "--self-test" in sys.argv:
        # Every approved pattern is checked independently, and near-misses fail.
        assert detect_signal(("LIGHT_RED","DARK_RED","DARK_RED")) == "BUY"
        assert detect_signal(("DARK_GREEN","LIGHT_GREEN","LIGHT_GREEN")) == "BUY"
        assert detect_signal(("LIGHT_GREEN","DARK_GREEN","DARK_GREEN")) == "SELL"
        assert detect_signal(("DARK_RED","LIGHT_RED","LIGHT_RED")) == "SELL"
        assert detect_signal(("DARK_RED","LIGHT_RED","DARK_RED")) is None
        assert detect_signal(("LIGHT_RED","LIGHT_RED","DARK_RED")) is None
        assert detect_signal(("DARK_GREEN","DARK_GREEN","LIGHT_GREEN")) is None
        assert detect_signal(("LIGHT_GREEN","LIGHT_GREEN","DARK_GREEN")) is None
        assert "BUY SIGNAL" in signal_line("BUY")
        assert "SELL SIGNAL" in signal_line("SELL")
        sample_instruments = [
            {"symbol":"PF_ETHUSD", "tradeable":True},
            {"symbol":"PF_SOLUSD", "tradeable":True},
            {"symbol":"PF_XBTUSD", "tradeable":True},
            {"symbol":"PF_DOTUSD", "tradeable":False},
        ]
        sample_tickers = [
            {"symbol":"PF_ETHUSD", "change24h":8.5},
            {"symbol":"PF_SOLUSD", "change24h":-4.2},
            {"symbol":"PF_XBTUSD", "change24h":3.0},
            {"symbol":"PF_DOTUSD", "change24h":12.0},
        ]
        assert rank_aligned_contracts(sample_instruments, sample_tickers, "BUY", "PF_XBTUSD") == [("PF_ETHUSD", 8.5)]
        assert rank_aligned_contracts(sample_instruments, sample_tickers, "SELL", "PF_XBTUSD") == [("PF_SOLUSD", -4.2)]
        assert len(pmo_colors([Candle(i*INTERVAL,100+i,101+i,99+i,100.5+i) for i in range(160)]))==160
        print("Scanner 7.2 self-tests: OK")
    else:
        try:sys.exit(run())
        except Exception:LOG.exception("Scanner 7.2 failed");sys.exit(1)
