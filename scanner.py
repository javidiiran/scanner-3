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
# Four approved signal cases. The newest CLOSED candle is the anchor;
# its matching confirmation color may appear in either of the two prior
# CLOSED candles (not necessarily the immediately preceding candle).
BUY_LAST_DARK_RED_CONFIRM_LIGHT_RED = ("DARK_RED", "LIGHT_RED")
BUY_LAST_LIGHT_GREEN_CONFIRM_DARK_GREEN = ("LIGHT_GREEN", "DARK_GREEN")
SELL_LAST_DARK_GREEN_CONFIRM_LIGHT_GREEN = ("DARK_GREEN", "LIGHT_GREEN")
SELL_LAST_LIGHT_RED_CONFIRM_DARK_RED = ("LIGHT_RED", "DARK_RED")
# SQZMOM has exactly the four colors emitted by LazyBear's bcolor formula.
SQZMOM_COLORS = {
    "LIGHT_GREEN": "🟢",  # Pine: lime  (val > 0 and val > nz(val[1]))
    "DARK_GREEN": "🟩",   # Pine: green (val > 0 and val <= nz(val[1]))
    "LIGHT_RED": "🔴",    # Pine: red   (val <= 0 and val < nz(val[1]))
    "DARK_RED": "🟥",     # Pine: maroon(val <= 0 and val >= nz(val[1]))
}
PMO_COLORS = {"GREEN": "🟢", "RED": "🔴"}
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
    # SQZMOM needs 39 bars to warm up. PMO and all supplementary reports are
    # optional, so they must not impose a larger minimum on signal detection.
    if len(rows) < 39: raise RuntimeError(f"Insufficient closed 15m candles for SQZMOM: {len(rows)}")
    expected = (now // INTERVAL) * INTERVAL - INTERVAL
    if rows[-1].time != expected:
        raise RuntimeError(
            f"Latest closed 15m candle is missing/delayed: expected={expected}, received={rows[-1].time}"
        )
    # Never substitute an open candle or bridge a missing historical candle.
    if len(rows) < 3 or any(rows[i].time - rows[i-1].time != INTERVAL for i in range(len(rows)-2, len(rows))):
        raise RuntimeError("Latest three CLOSED 15m candles are not consecutive")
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

def lazybear_bcolor(val, previous_val):
    """Return only LazyBear SQZMOM's exact four histogram colors.

    This is a direct translation of:
      iff(val > 0, iff(val > nz(val[1]), lime, green),
                    iff(val < nz(val[1]), red, maroon))
    """
    previous = 0.0 if previous_val is None else previous_val  # Pine nz(val[1])
    if val > 0:
        return "LIGHT_GREEN" if val > previous else "DARK_GREEN"
    return "LIGHT_RED" if val < previous else "DARK_RED"

def sqzmom(c):
    # LazyBear SQZMOM histogram source: linreg(close - avg(avg(highest,
    # lowest), sma(close, KC_LENGTH)), KC_LENGTH, 0).
    hi=extreme([x.high for x in c],KC_LENGTH,max)
    lo=extreme([x.low for x in c],KC_LENGTH,min)
    av=sma([x.close for x in c],KC_LENGTH)
    src=[None]*len(c)
    for i in range(len(c)):
        if hi[i] is not None and lo[i] is not None and av[i] is not None:
            src[i]=c[i].close-(((hi[i]+lo[i])/2+av[i])/2)
    hist=linreg(src,KC_LENGTH)
    colors=[None]*len(c)
    for i,val in enumerate(hist):
        if val is None:
            continue
        # Pine's [1] means the immediately preceding candle, not the last
        # non-NA value. nz() replaces that NA with zero.
        previous_val=hist[i-1] if i > 0 else None
        colors[i]=lazybear_bcolor(val,previous_val)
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
def dots(colors): return " ".join(SQZMOM_COLORS.get(x,"⚪") for x in colors)
def pmo_dots(colors): return " ".join(PMO_COLORS.get(x,"⚪") for x in colors)
def detect_signal(last_three_colors):
    """Anchor on the latest CLOSED bar; either of the two prior bars may confirm.

    BUY: last DARK_RED + prior LIGHT_RED, or last LIGHT_GREEN + prior DARK_GREEN.
    SELL: last DARK_GREEN + prior LIGHT_GREEN, or last LIGHT_RED + prior DARK_RED.
    """
    bars = tuple(last_three_colors)
    if len(bars) != 3 or any(x is None for x in bars):
        return None
    prior_two = bars[:2]
    last = bars[2]
    if last == "DARK_RED" and "LIGHT_RED" in prior_two:
        return "BUY"
    if last == "LIGHT_GREEN" and "DARK_GREEN" in prior_two:
        return "BUY"
    if last == "DARK_GREEN" and "LIGHT_GREEN" in prior_two:
        return "SELL"
    if last == "LIGHT_RED" and "DARK_RED" in prior_two:
        return "SELL"
    return None

def signal_line(direction):
    # Signal direction comes exclusively from the SQZMOM pattern, never PMO.
    if direction == "BUY":
        return "<b><u>🟢 BITCOIN BUY SIGNAL</u></b>"
    if direction == "SELL":
        return "<b><u>🔴 BITCOIN SELL SIGNAL</u></b>"
    raise ValueError(f"Unsupported signal direction: {direction}")

def ticker_changes(symbol):
    rows=get_json(TICKERS).get("tickers",[])
    row=next((x for x in rows if str(x.get("symbol","")).upper()==symbol),None)
    if not row:return None
    try:
        if row.get("change24h") is not None:return float(row["change24h"])
        return (float(row["last"])/float(row["open24h"])-1)*100
    except (TypeError,ValueError,ZeroDivisionError):return None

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

def ticker_change_value(row):
    try:
        if row.get("change24h") is not None:
            return float(row["change24h"])
        if row.get("last") is not None and row.get("open24h") is not None:
            op=float(row["open24h"])
            return (float(row["last"])/op-1)*100 if op else None
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return None

def scan_top30_futures(btc_symbol, btc_direction):
    """Scan 30 largest absolute 24h movers among tradeable Kraken Futures."""
    instruments=get_json(f"{KRAKEN}/derivatives/api/v3/instruments").get("instruments",[])
    tradable={str(x.get("symbol", "")).upper() for x in instruments
              if x.get("tradeable") is not False and x.get("suspended") is not True
              and str(x.get("symbol", "")).upper().startswith(("PF_", "PI_"))}
    tickers=get_json(TICKERS).get("tickers",[])
    candidates=[]
    for row in tickers:
        sym=str(row.get("symbol", "")).upper()
        if sym not in tradable or sym==btc_symbol:
            continue
        ch=ticker_change_value(row)
        if ch is not None and math.isfinite(ch):
            candidates.append((sym,ch))
    candidates.sort(key=lambda z: abs(z[1]), reverse=True)
    selected=candidates[:30]
    out=[f"TOP 30 KRAKEN FUTURES | BTC direction: {btc_direction}"]
    if not selected:
        return out+["No eligible futures tickers returned."]
    for idx,(sym,ch24) in enumerate(selected,1):
        try:
            cc=fetch_candles(sym)
            _h, colors=sqzmom(cc)
            last3=tuple(colors[-3:])
            sig=detect_signal(last3)
            # Include every selected contract; explicitly mark those without
            # a matching signal instead of silently dropping them.
            oneh=change_1h(cc)
            sig_text=sig if sig else "NO SIGNAL"
            align="ALIGNED" if sig==btc_direction else ("OPPOSITE" if sig else "—")
            out.append(f"{idx}. {sym} | {sig_text} ({align}) | 24h {fmt(ch24)} | 1h {fmt(oneh)} | SQZ {dots(last3)}")
        except Exception as e:
            LOG.warning("Top30 scan failed for %s: %s",sym,e)
            out.append(f"{idx}. {sym} | DATA UNAVAILABLE | 24h {fmt(ch24)}")
    return out

def run():
    symbol=os.getenv("BTC_SYMBOL","").strip().upper() or get_btc_symbol()
    candles=fetch_candles(symbol)

    # Stage 1: calculate SQZMOM on the latest three CLOSED bars. The newest
    # closed bar is the signal anchor; either of the two preceding bars may confirm.
    _hist, sc = sqzmom(candles)
    last_three = tuple(sc[-3:])
    if any(x is None for x in last_three):
        raise RuntimeError(f"SQZMOM colors are not ready for the latest three closed bars: {last_three}")
    direction = detect_signal(last_three)
    LOG.info("SQZMOM 15m closed colors oldest-to-newest=%s; anchor=%s; detected=%s",
             last_three, last_three[-1], direction)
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
        lines.append(f"Pure Momentum 15m: {pmo_dots(pc[-3:])}")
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
        lines.extend(scan_top30_futures(symbol, direction))
    except Exception as e:
        LOG.exception("Top 30 Futures scan unavailable; BTC signal remains delivered: %s",e)
        lines.append(f"TOP 30 KRAKEN FUTURES: scan unavailable ({e})")
    try:
        send_telegram("\n".join(lines))
    except Exception:
        LOG.exception("Supplementary report delivery failed; SQZMOM signal was already sent")
    return 0

if __name__=="__main__":
    if "--self-test" in sys.argv:
        # Four approved cases: last closed bar anchors; either prior bar confirms.
        assert detect_signal(("LIGHT_RED","DARK_RED","DARK_RED")) == "BUY"
        assert detect_signal(("DARK_RED","LIGHT_RED","DARK_RED")) == "BUY"
        assert detect_signal(("DARK_GREEN","LIGHT_GREEN","LIGHT_GREEN")) == "BUY"
        assert detect_signal(("LIGHT_GREEN","DARK_GREEN","LIGHT_GREEN")) == "BUY"
        assert detect_signal(("LIGHT_GREEN","DARK_GREEN","DARK_GREEN")) == "SELL"
        assert detect_signal(("DARK_GREEN","LIGHT_GREEN","DARK_GREEN")) == "SELL"
        assert detect_signal(("DARK_RED","LIGHT_RED","LIGHT_RED")) == "SELL"
        assert detect_signal(("LIGHT_RED","DARK_RED","LIGHT_RED")) == "SELL"
        assert detect_signal(("DARK_RED","DARK_RED","DARK_RED")) is None
        assert detect_signal(("LIGHT_GREEN","LIGHT_GREEN","LIGHT_GREEN")) is None
        assert detect_signal(("DARK_GREEN","DARK_GREEN","DARK_GREEN")) is None
        assert detect_signal(("LIGHT_RED","LIGHT_RED","LIGHT_RED")) is None
        # Exact LazyBear bcolor branches, including nz(previous)=0 and equality.
        assert lazybear_bcolor(2.0, 1.0) == "LIGHT_GREEN"  # lime
        assert lazybear_bcolor(1.0, 2.0) == "DARK_GREEN"   # green
        assert lazybear_bcolor(-2.0, -1.0) == "LIGHT_RED"  # red
        assert lazybear_bcolor(-1.0, -2.0) == "DARK_RED"   # maroon
        assert lazybear_bcolor(1.0, None) == "LIGHT_GREEN"  # nz(na) = 0
        assert lazybear_bcolor(-1.0, None) == "LIGHT_RED"
        assert lazybear_bcolor(0.0, 0.0) == "DARK_RED"  # val==0 enters outer else
        assert set(SQZMOM_COLORS) == {"LIGHT_GREEN", "DARK_GREEN", "LIGHT_RED", "DARK_RED"}
        assert "BUY SIGNAL" in signal_line("BUY")
        assert "SELL SIGNAL" in signal_line("SELL")
        assert len(pmo_colors([Candle(i*INTERVAL,100+i,101+i,99+i,100.5+i) for i in range(160)]))==160
        print("Scanner 7.2 self-tests: OK")
    else:
        try:sys.exit(run())
        except Exception:LOG.exception("Scanner 7.2 failed");sys.exit(1)
