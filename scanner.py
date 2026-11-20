#!/usr/bin/env python3
"""Scanner 7.3 - Kraken Futures 5m SQZMOM + LuxAlgo SMC confirmation.

Independent implementation. Uses closed 5-minute candles only.
Signal engine: the four explicitly confirmed Scanner 7.2 SQZMOM color patterns.
SMC: LuxAlgo Smart Money Concepts defaults/formulas for Internal & Swing OBs
and FVGs, with both OB classes and FVG enabled, five OBs per class.
"""
from __future__ import annotations
import json, logging, math, os, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import requests

VERSION = "Scanner 7.3"
KRAKEN = "https://futures.kraken.com"
CHARTS = f"{KRAKEN}/api/charts/v1"
INSTRUMENTS = f"{KRAKEN}/derivatives/api/v3/instruments"
TICKERS = f"{KRAKEN}/derivatives/api/v3/tickers"
TF = "5m"
INTERVAL = 300_000
CANDLE_LIMIT = 500
MAX_CANDLE_AGE_MS = INTERVAL
WORKERS = max(2, min(24, int(os.getenv("SCAN_WORKERS", "12"))))
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner73_sqzmom5m_luxalgo_smc_v1"

# LazyBear SQZMOM source inputs
BB_LENGTH, BB_MULT = 20, 2.0
KC_LENGTH, KC_MULT = 20, 1.5
USE_TRUE_RANGE = True

# Corrected and locked 7.2 three-closed-candle patterns (oldest -> newest).
BUY_PATTERNS = {
    ("LIGHT_RED", "DARK_RED", "DARK_RED"),
    ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN"),
}
SELL_PATTERNS = {
    ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"),
    ("DARK_RED", "LIGHT_RED", "LIGHT_RED"),
}
COLORS = {"LIGHT_GREEN":"🟢", "DARK_GREEN":"🟩", "LIGHT_RED":"🔴", "DARK_RED":"🟥"}

# LuxAlgo SMC source defaults / user-approved overrides.
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_FILTER = "ATR"
SMC_OB_MITIGATION = "HIGHLOW"
SMC_OB_DISPLAY_COUNT = 5       # five most recent per class, not per direction
SMC_FVG_ENABLED = True
SMC_FVG_AUTO_THRESHOLD = True
SMC_FVG_TIMEFRAME = "chart"   # empty Pine input = chart timeframe (5m)
SMC_FVG_EXTEND = 1

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("scanner73")
S = requests.Session()
S.headers.update({"User-Agent":"Scanner73/1.0", "Accept":"application/json"})

@dataclass(frozen=True)
class Candle:
    time:int; open:float; high:float; low:float; close:float; volume:float=0.0

@dataclass
class OrderBlock:
    top:float; bottom:float; bias:int; source_index:int; created_index:int

@dataclass
class Gap:
    top:float; bottom:float; bias:int; created_index:int


def get_json(url, params=None, attempts=4):
    err=None
    for i in range(attempts):
        try:
            r=S.get(url,params=params,timeout=20)
            if r.status_code in (429,500,502,503,504): raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status(); d=r.json()
            if not isinstance(d,dict) or d.get("result")=="error": raise RuntimeError(f"Bad API payload: {d}")
            return d
        except Exception as e:
            err=e
            if i+1<attempts: time.sleep(.6*(i+1))
    raise RuntimeError(f"GET failed {url}: {err}")


def get_instruments():
    data=get_json(INSTRUMENTS)
    out=[]
    for x in data.get("instruments",[]):
        sym=str(x.get("symbol","")).upper()
        if not sym or x.get("tradeable") is False or x.get("suspended") is True: continue
        # The endpoint lists Kraken Futures contracts (perpetual and dated).
        # Keep every tradeable, non-suspended contract; do not restrict to PF_/PI_.
        out.append(sym)
    return sorted(set(out))


def fetch_candles(symbol):
    d=get_json(f"{CHARTS}/trade/{symbol}/{TF}",{"count":CANDLE_LIMIT})
    now=int(time.time()*1000); by={}
    for x in d.get("candles",[]):
        try:
            t=int(float(x["time"])); t=t*1000 if t<100_000_000_000 else t
            c=Candle(t,float(x["open"]),float(x["high"]),float(x["low"]),float(x["close"]),float(x.get("volume",0) or 0))
            vals=(c.open,c.high,c.low,c.close,c.volume)
            if c.time+INTERVAL<=now and all(math.isfinite(v) for v in vals) and c.high>=max(c.open,c.close,c.low) and c.low<=min(c.open,c.close,c.high): by[t]=c
        except (KeyError,TypeError,ValueError): continue
    rows=[by[t] for t in sorted(by)]
    if len(rows)<max(220,SMC_OB_ATR_LENGTH+2): raise RuntimeError(f"{symbol}: insufficient closed 5m candles ({len(rows)})")
    expected=(now//INTERVAL)*INTERVAL-INTERVAL
    if expected-rows[-1].time>INTERVAL: raise RuntimeError(f"{symbol}: delayed 5m candles")
    # Missing intervals invalidate indicator and structure state; don't report on partial history.
    for a,b in zip(rows,rows[1:]):
        if b.time-a.time != INTERVAL: raise RuntimeError(f"{symbol}: candle gap in 5m history")
    return rows


def sma(v,n):
    out=[None]*len(v)
    for i in range(n-1,len(v)):
        w=v[i-n+1:i+1]
        if all(x is not None for x in w): out[i]=sum(w)/n
    return out


def rolling_extreme(v,n,fn):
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
    # LazyBear histogram: KC basis and linear regression of source displacement.
    hi=rolling_extreme([x.high for x in c],KC_LENGTH,max)
    lo=rolling_extreme([x.low for x in c],KC_LENGTH,min)
    av=sma([x.close for x in c],KC_LENGTH)
    src=[None]*len(c)
    for i in range(len(c)):
        if hi[i] is not None and lo[i] is not None and av[i] is not None:
            src[i]=c[i].close-(((hi[i]+lo[i])/2+av[i])/2)
    hist=linreg(src,KC_LENGTH); colors=[None]*len(c)
    for i,v in enumerate(hist):
        if v is None: continue
        prev=hist[i-1] if i and hist[i-1] is not None else 0.0
        colors[i] = ("LIGHT_GREEN" if v>prev else "DARK_GREEN") if v>0 else ("LIGHT_RED" if v<prev else "DARK_RED")
    return hist,colors


def true_ranges(c):
    out=[]
    for i,x in enumerate(c):
        out.append(x.high-x.low if i==0 else max(x.high-x.low,abs(x.high-c[i-1].close),abs(x.low-c[i-1].close)))
    return out


def rma(values,n):
    out=[None]*len(values)
    if len(values)<n:return out
    cur=sum(values[:n])/n;out[n-1]=cur
    for i in range(n,len(values)):
        cur=(cur*(n-1)+values[i])/n;out[i]=cur
    return out


def is_high_volatility_bar(high, low, atr_value):
    """LuxAlgo ATR filter: Pine `na` ATR must not fall back to current TR."""
    return atr_value is not None and (high-low) >= 2*atr_value


def fvg_auto_threshold(abs_deltas, bar_index):
    """LuxAlgo threshold: cumulative absolute delta / zero-based bar_index * 2."""
    if bar_index <= 0:
        return math.inf
    return (sum(abs_deltas[:bar_index+1]) / bar_index) * 2


def pivot_at(values, center, length, high_side):
    """Confirmed ta.pivothigh/ta.pivotlow equivalent; ties follow strict Pine pivot semantics."""
    if center-length<0 or center+length>=len(values): return False
    v=values[center]
    left=values[center-length:center]
    right=values[center+1:center+length+1]
    if high_side: return all(v>x for x in left) and all(v>=x for x in right)
    return all(v<x for x in left) and all(v<=x for x in right)


def build_smc(c):
    """Rebuild currently active LuxAlgo-style OB/FVG zones from closed 5m OHLC."""
    n=len(c); tr=true_ranges(c); atr=rma(tr,SMC_OB_ATR_LENGTH)
    # LuxAlgo volatility parsing: high-volatility candle swaps parsed high/low.
    parsed_high=[]; parsed_low=[]
    for i,x in enumerate(c):
        # Pine ta.atr(200) is na during warm-up. With the ATR filter selected,
        # LuxAlgo does not substitute the current candle's True Range.
        hv=is_high_volatility_bar(x.high,x.low,atr[i])
        parsed_high.append(x.low if hv else x.high)
        parsed_low.append(x.high if hv else x.low)

    blocks=[]
    # Track internal and swing structures independently, mirroring the two
    # getCurrentStructure() calls and the two OB storage arrays in LuxAlgo.
    for length,enabled,kind in ((SMC_INTERNAL_LENGTH,SMC_INTERNAL_ENABLED,"internal"),(SMC_SWING_LENGTH,SMC_SWING_ENABLED,"swing")):
        if not enabled: continue
        ph=None; pl=None; ph_crossed=True; pl_crossed=True
        zones=[]
        for i in range(n):
            center=i-length
            if center>=length:
                if pivot_at([x.high for x in c],center,length,True): ph=(center,c[center].high); ph_crossed=False
                if pivot_at([x.low for x in c],center,length,False): pl=(center,c[center].low); pl_crossed=False
            x=c[i]
            # LuxAlgo bullish structure break: close crosses above un-crossed pivot high.
            if ph and not ph_crossed and x.close>ph[1] and c[i-1].close<=ph[1]:
                ph_crossed=True; start=ph[0]
                # bullish OB = candle with minimum parsed low from pivot to break bar
                j=min(range(start,i),key=lambda k:parsed_low[k]) if i>start else start
                zones.insert(0,OrderBlock(c[j].high,c[j].low,1,j,i))
            if pl and not pl_crossed and x.close<pl[1] and c[i-1].close>=pl[1]:
                pl_crossed=True; start=pl[0]
                # bearish OB = candle with maximum parsed high from pivot to break bar
                j=max(range(start,i),key=lambda k:parsed_high[k]) if i>start else start
                zones.insert(0,OrderBlock(c[j].high,c[j].low,-1,j,i))
            # Pine deletes mitigated zones using HIGHLOW sources.
            kept=[]
            for z in zones:
                mitigated=(x.low<z.bottom) if z.bias==1 else (x.high>z.top)
                if not mitigated: kept.append(z)
            zones=kept[:100]
        # Only the latest five from each LuxAlgo OB class are drawn/considered.
        blocks.extend((kind,z) for z in zones[:SMC_OB_DISPLAY_COUNT])

    gaps=[]
    # LuxAlgo FVG logic. Pine's empty timeframe input means chart timeframe.
    abs_deltas=[]
    for i,x in enumerate(c):
        if i>=1:
            prev=c[i-1]
            # Preserve source's literal barDeltaPercent expression (not *100).
            bd=(prev.close-prev.open)/(prev.open*100) if prev.open else 0.0
        else: bd=0.0
        abs_deltas.append(abs(bd))
        # Pine uses `ta.cum(...) / bar_index * 2`; bar_index is zero-based,
        # so the divisor is i (not i+1). The scan's fetched history defines
        # the local start of this reconstructed chart series.
        threshold=fvg_auto_threshold(abs_deltas,i) if SMC_FVG_AUTO_THRESHOLD else 0.0
        if i<2: continue
        last=c[i-1]; last2=c[i-2]
        if x.low>last2.high and last.close>last2.high and bd>threshold:
            gaps.insert(0,Gap(x.low,last2.high,1,i))
        if x.high<last2.low and last.close<last2.low and -bd>threshold:
            gaps.insert(0,Gap(last2.low,x.high,-1,i))
        kept=[]
        for g in gaps:
            mitigated=(x.low<g.bottom) if g.bias==1 else (x.high>g.top)
            if not mitigated: kept.append(g)
        gaps=kept
    return blocks,gaps


def smc_confirm(direction,blocks,gaps):
    # Every active/drawn OB and every active FVG must agree. No zones = no proof.
    biases=[z.bias for _,z in blocks]+[g.bias for g in gaps]
    if not biases: return False
    wanted=1 if direction=="BUY" else -1
    return all(b==wanted for b in biases)


def ticker_map():
    rows=get_json(TICKERS).get("tickers",[]); out={}
    for r in rows:
        sym=str(r.get("symbol","")).upper()
        try:
            if r.get("change24h") is not None: ch=float(r["change24h"])
            elif r.get("last") is not None and r.get("open24h") is not None: ch=(float(r["last"])/float(r["open24h"])-1)*100
            else: ch=None
        except (TypeError,ValueError,ZeroDivisionError): ch=None
        if sym: out[sym]=ch
    return out


def change_1h(c):
    if len(c)<13:return None
    w=c[-13:]
    if any(w[i].time-w[i-1].time!=INTERVAL for i in range(1,13)):return None
    return (w[-1].close/w[0].close-1)*100 if w[0].close else None


def fmt(v): return "N/A" if v is None else f"{v:+.2f}%"


def load_state():
    try:
        d=json.loads(STATE_PATH.read_text(encoding="utf-8"));return d if isinstance(d,dict) else {}
    except Exception:return {}


def save_state(d):
    tmp=STATE_PATH.with_suffix(".tmp");tmp.write_text(json.dumps(d,indent=2),encoding="utf-8");tmp.replace(STATE_PATH)


def telegram(text):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip(); chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:
        LOG.warning("Telegram secrets missing; report follows\n%s",text);return
    # Telegram message limit is 4096 characters. Split only at line boundaries.
    chunks=[]; current=""
    for line in text.splitlines():
        candidate=(current+"\n"+line) if current else line
        if len(candidate)>3900 and current:
            chunks.append(current); current=line
        else: current=candidate
    if current: chunks.append(current)
    for chunk in chunks:
        r=S.post(f"https://api.telegram.org/bot{token}/sendMessage",json={"chat_id":chat,"text":chunk,"disable_web_page_preview":True},timeout=20)
        r.raise_for_status()
        if not r.json().get("ok"):raise RuntimeError("Telegram rejected message")


def evaluate_symbol(symbol):
    c=fetch_candles(symbol)
    _,colors=sqzmom(c)
    pattern=tuple(colors[-3:])
    direction="BUY" if pattern in BUY_PATTERNS else "SELL" if pattern in SELL_PATTERNS else None
    if not direction:return None
    blocks,gaps=build_smc(c)
    if not smc_confirm(direction,blocks,gaps):return None
    return {"symbol":symbol,"direction":direction,"pattern":pattern,"change1h":change_1h(c),
            "blocks":len(blocks),"internal":sum(1 for k,_ in blocks if k=="internal"),
            "swing":sum(1 for k,_ in blocks if k=="swing"),"gaps":len(gaps),"candle_time":c[-1].time}


def make_report(results,changes):
    buys=[x for x in results if x["direction"]=="BUY"]
    sells=[x for x in results if x["direction"]=="SELL"]
    buys.sort(key=lambda x:(changes.get(x["symbol"]) is None, -(changes.get(x["symbol"]) or 0)))
    sells.sort(key=lambda x:(changes.get(x["symbol"]) is None, changes.get(x["symbol"]) or 0))
    groups=[("BUY",buys),("SELL",sells)]
    if len(sells)>len(buys): groups.reverse()
    lines=[f"{VERSION} | Kraken Futures | 5m",f"Confirmed signals: {len(results)} | BUY: {len(buys)} | SELL: {len(sells)}"]
    for direction,items in groups:
        if not items:continue
        lines.append("")
        lines.append(f"{'🟢' if direction=='BUY' else '🔴'} {direction} ({len(items)})")
        for x in items:
            lines.append(f"{x['symbol']} | 24h {fmt(changes.get(x['symbol']))} | 1h {fmt(x['change1h'])} | OB I/S {x['internal']}/{x['swing']} | FVG {x['gaps']}")
    return "\n".join(lines)


def run():
    symbols=get_instruments()
    if not symbols: raise RuntimeError("Kraken returned no tradable Futures symbols")
    LOG.info("Scanning %d Futures symbols on closed 5m candles",len(symbols))
    results=[]; failures=[]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs={pool.submit(evaluate_symbol,s):s for s in symbols}
        for f in as_completed(futs):
            sym=futs[f]
            try:
                x=f.result()
                if x:results.append(x)
            except Exception as e:
                failures.append((sym,str(e)));LOG.warning("%s skipped: %s",sym,e)
    # Avoid misleading partial-market totals if a material part of the universe failed.
    if len(failures)>max(3,int(len(symbols)*0.10)):
        raise RuntimeError(f"Market scan incomplete: {len(failures)}/{len(symbols)} symbols failed; suppressing report")
    if not results:
        LOG.info("No confirmed 5m signals")
        return 0
    changes=ticker_map()
    state=load_state(); newest=max(x["candle_time"] for x in results)
    fresh=[x for x in results if state.get(f"{x['symbol']}:{x['direction']}")!=x["candle_time"]]
    if not fresh:
        LOG.info("All confirmed signals already reported for their closed candle")
        return 0
    report=make_report(fresh,changes)
    telegram(report)
    for x in fresh: state[f"{x['symbol']}:{x['direction']}"]=x["candle_time"]
    try:save_state(state)
    except Exception:LOG.exception("Could not save duplicate-prevention state")
    if failures:LOG.warning("Partial scan: %d symbols skipped",len(failures))
    return 0


def self_test():
    assert not is_high_volatility_bar(110,90,None)  # ATR warm-up stays false
    assert is_high_volatility_bar(110,90,10)
    assert not is_high_volatility_bar(110,90,10.01)
    assert math.isinf(fvg_auto_threshold([0.1],0))
    assert abs(fvg_auto_threshold([0.1,0.2,0.3],2)-0.6)<1e-12
    assert ("LIGHT_RED","DARK_RED","DARK_RED") in BUY_PATTERNS
    assert ("DARK_GREEN","LIGHT_GREEN","LIGHT_GREEN") in BUY_PATTERNS
    assert ("LIGHT_GREEN","DARK_GREEN","DARK_GREEN") in SELL_PATTERNS
    assert ("DARK_RED","LIGHT_RED","LIGHT_RED") in SELL_PATTERNS
    assert smc_confirm("BUY",[("internal",OrderBlock(2,1,1,0,0))],[])
    assert not smc_confirm("BUY",[("internal",OrderBlock(2,1,1,0,0))], [Gap(3,2,-1,0)])
    assert not smc_confirm("SELL",[],[])
    sample=[Candle(i*INTERVAL,100+i*.1,101+i*.1,99+i*.1,100.5+i*.1) for i in range(500)]
    _,cols=sqzmom(sample); assert len(cols)==500 and cols[-1] is not None
    blocks,gaps=build_smc(sample); assert isinstance(blocks,list) and isinstance(gaps,list)
    assert change_1h(sample) is not None
    print("Scanner 7.3 self-tests: OK")

if __name__=="__main__":
    if "--self-test" in sys.argv:self_test()
    else:
        try:sys.exit(run())
        except Exception:LOG.exception("Scanner 7.3 failed");sys.exit(1)
