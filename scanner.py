#!/usr/bin/env python3
"""Scanner 10.2 - Kraken Futures 15m SQZMOM + LuxAlgo OB/Swing OB/FVG + 4h HTF Bias.

LuxAlgo SMC attribution: Smart Money Concepts [LuxAlgo], Pine Script v5,
source previously supplied by the user under CC BY-NC-SA 4.0. This is an
independent Python port of the relevant Internal Structure / OB logic; it is
not the original TradingView drawing/UI code and is not endorsed by LuxAlgo.

Uses only closed 15-minute candles for SMC and SQZMOM. Rebuilds active
Internal OB, Swing OB, and FVG boxes from the supplied LuxAlgo source logic,
checks six closed bars for post-creation box contact plus last-close breakout,
then applies the user-defined SQZMOM color confirmation. The 4-hour EMA50 HTF
bias is informational only and never gates signals;
its value is included in reports, preserving Scanner 1 FVG Sniper
request.security lookahead_off behavior on the latest realtime 15m bar.
"""
from __future__ import annotations
import json, logging, math, os, sys, time, tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import requests
from requests.adapters import HTTPAdapter

VERSION = "Scanner 10.2"
KRAKEN = "https://futures.kraken.com"
CHARTS = f"{KRAKEN}/api/charts/v1"
INSTRUMENTS = f"{KRAKEN}/derivatives/api/v3/instruments"
TICKERS = f"{KRAKEN}/derivatives/api/v3/tickers"
TF = "15m"
INTERVAL = 900_000
FINAL_TF = "5m"
FINAL_INTERVAL = 300_000
FINAL_PENDING_MS = 30 * 60 * 1000
FINAL_COOLDOWN_MS = 60 * 60 * 1000
HTF_TF = "4h"
HTF_INTERVAL = 14_400_000
CANDLE_LIMIT = 5000  # Kraken Futures chart endpoint maximum; longer warm-up improves Pine parity.
FINAL_CANDLE_LIMIT = 500  # 5m confirmation only needs a short warm-up.
HTF_CANDLE_LIMIT = 1000
HTF_EMA_LEN = 50
EXHAUSTION_TF = "1h"
EXHAUSTION_INTERVAL = 3_600_000
EXHAUSTION_CANDLE_LIMIT = 300
EXHAUSTION_15M_BLOCK = 60
EXHAUSTION_1H_BLOCK = 75
BTC_OB_RETRY_ATTEMPTS = 3
BTC_OB_RETRY_DELAY_SECONDS = 2
MAX_CANDLE_AGE_MS = INTERVAL
WORKERS = max(2, min(24, int(os.getenv("SCAN_WORKERS", "12"))))
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner10_smc_sqzmom15m_htf4h_ema50_v2"

# LazyBear SQZMOM source inputs
BB_LENGTH, BB_MULT = 20, 2.0
KC_LENGTH, KC_MULT = 20, 1.5
USE_TRUE_RANGE = True

# LuxAlgo SMC source defaults / user-approved overrides.
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True  # Scanner 10.2 explicitly includes Swing OB boxes.
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_FILTER = "ATR"
SMC_OB_MITIGATION = "HIGHLOW"
# LuxAlgo's source defaults: the last five active boxes are displayed for each
# OB family. FVGs are independent and may remain active up to TradingView's
# drawing-object ceiling.
SMC_OB_DISPLAY_COUNT = 5
# Each logical FVG is drawn as two Pine boxes; OB families consume up to 10.
# Respect indicator max_boxes_count=500 across all visible SMC boxes.
SMC_MAX_ACTIVE_FVGS = (500 - 2 * SMC_OB_DISPLAY_COUNT) // 2
SMC_FVG_ENABLED = True  # User enables this disabled-by-default LuxAlgo layer.
SMC_FVG_AUTO_THRESHOLD = True

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("scanner10")
S = requests.Session()
# The scanner fetches many contracts concurrently. The requests default pool
# size (10) is too small for the worker count and causes pool-discard warnings.
_ADAPTER = HTTPAdapter(pool_connections=max(20, WORKERS * 2),
                        pool_maxsize=max(20, WORKERS * 2),
                        max_retries=0, pool_block=True)
S.mount("https://", _ADAPTER)
S.mount("http://", _ADAPTER)
S.headers.update({"User-Agent":"Scanner10/1.0", "Accept":"application/json"})

@dataclass(frozen=True)
class Candle:
    time:int; open:float; high:float; low:float; close:float; volume:float=0.0

@dataclass
class OrderBlock:
    # Keep LuxAlgo's raw parsedHighs/parsedLows exactly as stored. On a high-
    # volatility candle Pine deliberately swaps these two values; do not
    # normalize them before applying the source's mitigation comparisons.
    bar_high:float; bar_low:float; bias:int; source_index:int; created_index:int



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


def fetch_candles(symbol, timeframe=TF, interval=INTERVAL, count=CANDLE_LIMIT):
    """Fetch only fully closed Kraken Futures candles for the requested timeframe."""
    d=get_json(f"{CHARTS}/trade/{symbol}/{timeframe}", {"count":count})
    now=int(time.time()*1000); by={}
    for x in d.get("candles",[]):
        try:
            t=int(float(x["time"])); t=t*1000 if t<100_000_000_000 else t
            c=Candle(t,float(x["open"]),float(x["high"]),float(x["low"]),float(x["close"]),float(x.get("volume",0) or 0))
            vals=(c.open,c.high,c.low,c.close,c.volume)
            if c.time+interval<=now and all(math.isfinite(v) for v in vals) and c.high>=max(c.open,c.close,c.low) and c.low<=min(c.open,c.close,c.high): by[t]=c
        except (KeyError,TypeError,ValueError): continue
    rows=[by[t] for t in sorted(by)]
    minimum=max(220,SMC_OB_ATR_LENGTH+2) if timeframe==TF else HTF_EMA_LEN+5
    if len(rows)<minimum: raise RuntimeError(f"{symbol}: insufficient closed {timeframe} candles ({len(rows)})")
    expected=(now//interval)*interval-interval
    if expected-rows[-1].time>interval: raise RuntimeError(f"{symbol}: delayed {timeframe} candles")
    for a,b in zip(rows,rows[1:]):
        if b.time-a.time != interval: raise RuntimeError(f"{symbol}: candle gap in {timeframe} history")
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


def population_stdev(values, n):
    """Pine ta.stdev(source, length) default biased=true (population deviation)."""
    out=[None]*len(values)
    for i in range(n-1,len(values)):
        w=values[i-n+1:i+1]
        if any(x is None for x in w):
            continue
        mean=sum(w)/n
        out[i]=math.sqrt(sum((x-mean)**2 for x in w)/n)
    return out


def sqzmom(c):
    """Exact LazyBear SQZMOM_LB source calculations on the supplied bars.

    The original Pine source literally uses `multKC` in the BB deviation
    expression (`dev = multKC * stdev(...)`), leaving its `mult` input unused.
    That source quirk is deliberately preserved rather than corrected.
    Returns histogram values and the exact four-color histogram classification.
    """
    close=[x.close for x in c]
    high=[x.high for x in c]
    low=[x.low for x in c]

    # BB calculations are included as in the source even though only the
    # histogram color is used by Scanner 10.2's signal rules.
    bb_basis=sma(close,BB_LENGTH)
    bb_sd=population_stdev(close,BB_LENGTH)
    bb_dev=[None if x is None else KC_MULT*x for x in bb_sd]
    upper_bb=[None if bb_basis[i] is None or bb_dev[i] is None else bb_basis[i]+bb_dev[i] for i in range(len(c))]
    lower_bb=[None if bb_basis[i] is None or bb_dev[i] is None else bb_basis[i]-bb_dev[i] for i in range(len(c))]

    # KC: source uses `tr` when useTrueRange is enabled.
    ranges=true_ranges(c)
    if not USE_TRUE_RANGE:
        ranges=[x.high-x.low for x in c]
    kc_basis=sma(close,KC_LENGTH)
    range_ma=sma(ranges,KC_LENGTH)
    upper_kc=[None if kc_basis[i] is None or range_ma[i] is None else kc_basis[i]+range_ma[i]*KC_MULT for i in range(len(c))]
    lower_kc=[None if kc_basis[i] is None or range_ma[i] is None else kc_basis[i]-range_ma[i]*KC_MULT for i in range(len(c))]

    # Squeeze state from the original Pine predicates (not a substitute signal).
    squeeze_state=[None]*len(c)
    for i in range(len(c)):
        if None in (upper_bb[i],lower_bb[i],upper_kc[i],lower_kc[i]):
            continue
        sqz_on=lower_bb[i]>lower_kc[i] and upper_bb[i]<upper_kc[i]
        sqz_off=lower_bb[i]<lower_kc[i] and upper_bb[i]>upper_kc[i]
        squeeze_state[i]="SQZ_ON" if sqz_on else ("SQZ_OFF" if sqz_off else "NO_SQZ")

    # val = linreg(close - avg(avg(highest(high,20),lowest(low,20)),sma(close,20)),20,0)
    highest_high=rolling_extreme(high,KC_LENGTH,max)
    lowest_low=rolling_extreme(low,KC_LENGTH,min)
    close_sma=sma(close,KC_LENGTH)
    source=[None]*len(c)
    for i in range(len(c)):
        if highest_high[i] is not None and lowest_low[i] is not None and close_sma[i] is not None:
            range_mid=(highest_high[i]+lowest_low[i])/2.0
            source[i]=close[i]-(range_mid+close_sma[i])/2.0
    hist=linreg(source,KC_LENGTH)

    colors=[None]*len(c)
    for i,value in enumerate(hist):
        if value is None:
            continue
        previous=hist[i-1] if i>0 and hist[i-1] is not None else 0.0  # nz(val[1])
        if value>0:
            colors[i]="LIGHT_GREEN" if value>previous else "DARK_GREEN"
        else:
            colors[i]="LIGHT_RED" if value<previous else "DARK_RED"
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


def pine_leg_values(c, length):
    """Port LuxAlgo's leg(size) pivot-state calculation on closed candles."""
    n=len(c); legs=[0]*n; state=0
    highs=[x.high for x in c]; lows=[x.low for x in c]
    for i in range(n):
        if i>=length:
            pivot_i=i-length
            recent_high=max(highs[i-length+1:i+1])
            recent_low=min(lows[i-length+1:i+1])
            new_leg_high=highs[pivot_i]>recent_high
            new_leg_low=lows[pivot_i]<recent_low
            if new_leg_high:
                state=0
            elif new_leg_low:
                state=1
        legs[i]=state
    return legs


def pine_pivot_levels(c, length):
    """Return the current LuxAlgo pivot-high/low values on every chart bar."""
    legs=pine_leg_values(c,length)
    highs=[x.high for x in c]; lows=[x.low for x in c]
    out_high=[None]*len(c); out_low=[None]*len(c)
    pivot_high=None; pivot_low=None; previous_leg=legs[0] if legs else 0
    for i in range(1,len(c)):
        if legs[i]!=previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1:
                    pivot_low=lows[candidate]
                else:
                    pivot_high=highs[candidate]
        previous_leg=legs[i]
        out_high[i]=pivot_high
        out_low[i]=pivot_low
    if out_high:
        out_high[0]=None; out_low[0]=None
    return out_high,out_low


def build_order_blocks(c, length=SMC_INTERNAL_LENGTH, kind="internal"):
    """Port LuxAlgo structure gating, OB extraction, 100-item storage,
    mitigation, and the newest-five display selection.

    Internal structure has an additional mandatory LuxAlgo confluence gate:
    its current pivot must differ from the current swing pivot. This is
    independent of the optional candle-confluence input (false by default).
    """
    n=len(c)
    if n<max(SMC_OB_ATR_LENGTH,length)+2:
        return []
    atr=rma(true_ranges(c),SMC_OB_ATR_LENGTH)
    parsed_high=[]; parsed_low=[]
    for i,bar in enumerate(c):
        high_volatility=atr[i] is not None and (bar.high-bar.low)>=2.0*atr[i]
        # LuxAlgo intentionally swaps these parsed values on high-volatility bars.
        parsed_high.append(bar.low if high_volatility else bar.high)
        parsed_low.append(bar.high if high_volatility else bar.low)

    legs=pine_leg_values(c,length)
    if kind == "internal":
        swing_high_levels,swing_low_levels=pine_pivot_levels(c,SMC_SWING_LENGTH)
    else:
        swing_high_levels=swing_low_levels=None
    pivot_high=None; pivot_low=None
    pivot_high_index=-1; pivot_low_index=-1
    pivot_high_crossed=False; pivot_low_crossed=False
    active=[]; previous_leg=legs[0]
    for i in range(1,n):
        if legs[i]!=previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1:  # BULLISH_LEG: new pivot low
                    pivot_low=c[candidate].low
                    pivot_low_index=candidate
                    pivot_low_crossed=False
                else:           # BEARISH_LEG: new pivot high
                    pivot_high=c[candidate].high
                    pivot_high_index=candidate
                    pivot_high_crossed=False
        previous_leg=legs[i]

        # LuxAlgo displayStructure(true) requires internal pivot != swing pivot.
        # Pine comparisons against na do not pass a conditional, so both levels
        # must be initialized before an internal OB can be stored.
        high_extra=(kind != "internal" or
                    (pivot_high is not None and swing_high_levels[i] is not None
                     and pivot_high != swing_high_levels[i]))
        low_extra=(kind != "internal" or
                   (pivot_low is not None and swing_low_levels[i] is not None
                    and pivot_low != swing_low_levels[i]))

        # displayStructure() uses close crossover/crossunder and stores the
        # extremal parsed candle from pivot.barIndex up to (excluding) bar_index.
        if (high_extra and pivot_high is not None and not pivot_high_crossed
                and c[i-1].close<=pivot_high and c[i].close>pivot_high):
            pivot_high_crossed=True
            if i>pivot_high_index:
                idx=min(range(max(0,pivot_high_index),i),key=lambda k:parsed_low[k])
                active.insert(0,OrderBlock(parsed_high[idx],parsed_low[idx],1,idx,i))
                if len(active)>100:
                    active.pop()

        if (low_extra and pivot_low is not None and not pivot_low_crossed
                and c[i-1].close>=pivot_low and c[i].close<pivot_low):
            pivot_low_crossed=True
            if i>pivot_low_index:
                idx=max(range(max(0,pivot_low_index),i),key=lambda k:parsed_high[k])
                active.insert(0,OrderBlock(parsed_high[idx],parsed_low[idx],-1,idx,i))
                if len(active)>100:
                    active.pop()

        # LuxAlgo HIGHLOW mitigation is strict: bearish high > parsed barHigh;
        # bullish low < parsed barLow. Raw parsed field order is preserved.
        survivors=[]
        for ob in active:
            invalid=(ob.bias==-1 and c[i].high>ob.bar_high) or (ob.bias==1 and c[i].low<ob.bar_low)
            if not invalid:
                survivors.append(ob)
        active=survivors

    return [(kind,ob) for ob in active[:SMC_OB_DISPLAY_COUNT]]


def build_fvg_boxes(c):
    """Port LuxAlgo's same-timeframe FVG conditions and strict mitigation.

    With the user's 15m chart timeframe and blank FVG timeframe input,
    timeframe.change() is true on each 15m bar. request.security(...,
    lookahead_on) supplies previous-bar OHLC plus current and two-bars-back
    values exactly as referenced by the supplied Pine source.
    """
    if not SMC_FVG_ENABLED or len(c)<3:
        return []
    boxes=[]
    cumulative_abs_delta=0.0
    # Suffix extrema make Pine's later-bar mitigation checks O(n), not O(n^2).
    suffix_min_low=[float("inf")]*len(c)
    suffix_max_high=[float("-inf")]*len(c)
    for j in range(len(c)-1,-1,-1):
        suffix_min_low[j]=min(c[j].low,suffix_min_low[j+1] if j+1<len(c) else float("inf"))
        suffix_max_high[j]=max(c[j].high,suffix_max_high[j+1] if j+1<len(c) else float("-inf"))
    for i in range(1,len(c)):
        previous=c[i-1]
        delta=((previous.close-previous.open)/(previous.open*100.0)) if previous.open else 0.0
        cumulative_abs_delta+=abs(delta)
        if i<2:
            continue
        # Pine: ta.cum(abs(newTimeframe ? barDeltaPercent : 0))/bar_index*2
        threshold=(cumulative_abs_delta/i*2.0) if SMC_FVG_AUTO_THRESHOLD else 0.0
        two_back=c[i-2]

        bullish=(c[i].low>two_back.high and previous.close>two_back.high and delta>threshold)
        bearish=(c[i].high<two_back.low and previous.close<two_back.low and -delta>threshold)

        if bullish:
            top=c[i].low
            bottom=two_back.high
            # deleteFairValueGaps(): bullish gap is removed only on low < bottom.
            mitigated=(suffix_min_low[i+1]<bottom) if i+1<len(c) else False
            if not mitigated:
                boxes.append(("fvg",OrderBlock(top,bottom,1,i-2,i)))

        if bearish:
            # Preserve LuxAlgo's UDT field order exactly: top=currentHigh,
            # bottom=last2Low. Although these numeric values are inverted,
            # deleteFairValueGaps() compares later high strictly to this `top`.
            top=c[i].high
            bottom=two_back.low
            mitigated=(suffix_max_high[i+1]>top) if i+1<len(c) else False
            if not mitigated:
                boxes.append(("fvg",OrderBlock(top,bottom,-1,i-2,i)))

    # LuxAlgo draws each logical FVG as two box objects. TradingView's
    # max_boxes_count=500 is shared with the OB drawings (up to five Internal
    # and five Swing OBs), so only the newest FVGs fitting the remaining
    # drawing-object budget can be visible.
    return boxes[-SMC_MAX_ACTIVE_FVGS:][::-1]


def build_all_smc_boxes(c):
    boxes=[]
    if SMC_INTERNAL_ENABLED:
        boxes.extend(build_order_blocks(c,SMC_INTERNAL_LENGTH,"internal"))
    if SMC_SWING_ENABLED:
        boxes.extend(build_order_blocks(c,SMC_SWING_LENGTH,"swing"))
    if SMC_FVG_ENABLED:
        boxes.extend(build_fvg_boxes(c))
    return boxes


def scan_six_candle_sqzmom(colors, direction=None):
    """Search six closed main bars; companion bars may immediately precede the window."""
    if len(colors)<8 or direction not in ("BUY", "SELL"):
        return None, []
    first_main=len(colors)-6
    matches=[]
    for main_idx in range(first_main, len(colors)):
        main=colors[main_idx]
        previous_two=colors[main_idx-2:main_idx]
        if direction=="BUY":
            valid=(main=="LIGHT_GREEN" and "DARK_GREEN" in previous_two) or (main=="DARK_RED" and "LIGHT_RED" in previous_two)
        else:
            valid=(main=="LIGHT_RED" and "DARK_RED" in previous_two) or (main=="DARK_GREEN" and "LIGHT_GREEN" in previous_two)
        if not valid:
            continue
        # Additional user-defined main-bar/latest-closed-bar color agreement.
        # If the main bar is itself the latest closed bar, this extra check is skipped.
        latest_idx=len(colors)-1
        if main_idx!=latest_idx:
            latest=colors[latest_idx]
            if main=="LIGHT_GREEN" and latest!="LIGHT_GREEN":
                continue
            if main=="LIGHT_RED" and latest!="LIGHT_RED":
                continue
            if main=="DARK_GREEN" and latest=="LIGHT_GREEN":
                continue
            if main=="DARK_RED" and latest=="LIGHT_RED":
                continue
        matches.append((main_idx,main,tuple(previous_two)))
    return (direction,matches) if matches else (None, [])


def final_sqzmom_confirmation(colors, direction, candles=None, after_time=None):
    """Final 5m confirmation, limited to main bars after the 15m signal closes."""
    match,details=scan_six_candle_sqzmom(colors,direction)
    if not match or candles is None or after_time is None:
        return match,details
    eligible=[item for item in details if item[0]<len(candles) and candles[item[0]].time>=after_time]
    return (direction,eligible) if eligible else (None,[])


def register_pending_signal(pending, signal, cooldowns, now_ms):
    """Refresh an unconfirmed pending timer; preserve already-confirmed retries."""
    symbol=signal["symbol"]
    if int(cooldowns.get(symbol,0) or 0)>now_ms:
        return False
    old=pending.get(symbol)
    if isinstance(old,dict) and old.get("confirmed_at"):
        # A failed Telegram delivery must not lose a completed 5m confirmation.
        return False
    pending[symbol]={
        "direction":signal["direction"],
        "candle_time":int(signal["candle_time"]),
        "started_at":now_ms,
        "expires_at":now_ms+FINAL_PENDING_MS,
        "signal":signal,
        "confirmed_at":None,
    }
    return True


def ob_price_bounds(ob):
    """Geometric price interval of an OB, independent of Pine's raw field order."""
    return min(ob.bar_high,ob.bar_low), max(ob.bar_high,ob.bar_low)


def nearest_valid_order_block(blocks, price):
    """Return the nearest active box; ties go to the most recently created."""
    if not blocks: return None
    def rank(item):
        lo,hi=ob_price_bounds(item[1])
        distance=0.0 if lo<=price<=hi else min(abs(price-lo),abs(price-hi))
        return (distance,-item[1].created_index)
    return min(blocks,key=rank)


def touched_boxes_by_six_candles(boxes,candles):
    """Return six-bar contacts strictly after each box's creation candle."""
    start=max(0,len(candles)-6)
    found=[]
    for kind,ob in boxes:
        lo,hi=ob_price_bounds(ob)
        hits=[(idx,c) for idx,c in enumerate(candles[start:],start)
              if idx>ob.created_index and c.high>=lo and c.low<=hi]
        if hits:
            found.append((kind,ob,hits))
    return found


def update_btc_nearest_ob_context(context, candles, boxes):
    """Store nearest OB/Swing OB/FVG plus any opposing-color six-bar contacts."""
    if not context or not candles: return False
    price=candles[-1].close
    nearest=nearest_valid_order_block(boxes,price)
    touched=touched_boxes_by_six_candles(boxes,candles)
    context["opposing_box_touches"]=[]
    context["last_six_candles"]=[]
    biases={ob.bias for _,ob,_ in touched}
    if len(biases)>1:
        context["last_six_candles"]=[{"index":len(candles)-6+j,"time":bar.time,
            "open":bar.open,"high":bar.high,"low":bar.low,"close":bar.close}
            for j,bar in enumerate(candles[-6:])]
        context["opposing_box_touches"]=[
            {"type":kind,"bias":ob.bias,"low":ob_price_bounds(ob)[0],"high":ob_price_bounds(ob)[1],
             "candles":[{"index":idx,"time":bar.time,"high":bar.high,"low":bar.low,"close":bar.close} for idx,bar in hits]}
            for kind,ob,hits in touched]
    if nearest is None:
        context.update({"nearest_ob_type":None,"nearest_ob_bias":None,"nearest_ob_low":None,
                        "nearest_ob_high":None,"nearest_ob_distance":None})
        return False
    kind,ob=nearest; lo,hi=ob_price_bounds(ob)
    distance=0.0 if lo<=price<=hi else min(abs(price-lo),abs(price-hi))
    context.update({"nearest_ob_type":kind,"nearest_ob_bias":ob.bias,"nearest_ob_low":lo,
                    "nearest_ob_high":hi,"nearest_ob_distance":distance})
    return True


def retry_btc_nearest_ob(context):
    """Retry BTC's 15m all-box lookup up to three times for reporting only."""
    if not context or context.get("nearest_ob_bias") is not None:
        return bool(context and context.get("nearest_ob_bias") is not None)
    symbol=context.get("symbol")
    if not symbol: return False
    for attempt in range(1,BTC_OB_RETRY_ATTEMPTS+1):
        if attempt>1: time.sleep(BTC_OB_RETRY_DELAY_SECONDS)
        try:
            candles=fetch_candles(symbol); boxes=build_all_smc_boxes(candles)
            if update_btc_nearest_ob_context(context,candles,boxes):
                LOG.info("BTC nearest 15m box found on retry %d/%d",attempt,BTC_OB_RETRY_ATTEMPTS)
                return True
            LOG.info("BTC nearest 15m box not found on retry %d/%d",attempt,BTC_OB_RETRY_ATTEMPTS)
        except Exception as e:
            LOG.warning("BTC nearest 15m box retry %d/%d failed: %s",attempt,BTC_OB_RETRY_ATTEMPTS,e)
    return False


def ob_touched_by_six_candles(ob,candles):
    start=max(0,len(candles)-6)
    lo,hi=ob_price_bounds(ob)
    return any(idx>ob.created_index and c.high>=lo and c.low<=hi
               for idx,c in enumerate(candles[start:],start))


def smc_direction_and_ob(blocks,candles):
    """Reject opposing touched box colors; otherwise use nearest touched box.

    The selected box must be touched in the six-bar window and the latest
    closed candle must finish above a bullish box or below a bearish box.
    """
    if len(candles)<6: return None,None,{1:[],-1:[]}
    touched_list=touched_boxes_by_six_candles(blocks,candles)
    touched={1:[], -1:[]}
    for kind,ob,hits in touched_list: touched[ob.bias].append((kind,ob))
    if touched[1] and touched[-1]: return None,None,touched
    direction=1 if touched[1] else (-1 if touched[-1] else 0)
    if not direction: return None,None,touched
    price=candles[-1].close
    candidates=[]
    for kind,ob in touched[direction]:
        lo,hi=ob_price_bounds(ob)
        if (direction==1 and price>hi) or (direction==-1 and price<lo):
            distance=0.0 if lo<=price<=hi else min(abs(price-lo),abs(price-hi))
            candidates.append((distance,kind,ob))
    if not candidates: return None,None,touched
    _,_,chosen=min(candidates,key=lambda x:(x[0],-x[2].created_index))
    return ("BUY" if direction==1 else "SELL"),chosen,touched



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
    if len(c)<5:return None
    w=c[-5:]
    if any(w[i].time-w[i-1].time!=INTERVAL for i in range(1,5)):return None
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
        LOG.warning("Telegram secrets missing; report follows\n%s",text)
        return False

    # Telegram message limit is 4096 characters. Split only at line boundaries.
    chunks=[]; current=""
    for line in text.splitlines():
        candidate=(current+"\n"+line) if current else line
        if len(candidate)>3900 and current:
            chunks.append(current); current=line
        else: current=candidate
    if current: chunks.append(current)

    url=f"https://api.telegram.org/bot{token}/sendMessage"
    for chunk_no, chunk in enumerate(chunks, 1):
        delivered=False
        for attempt in range(1, 4):
            try:
                # Separate connect/read timeouts: Telegram can take longer to
                # answer while the scan itself remains bounded.
                r=S.post(url, json={"chat_id":chat,"text":chunk,
                                    "parse_mode":"HTML",
                                    "disable_web_page_preview":True},
                         timeout=(10, 45))
                if r.status_code == 429:
                    try: wait=float(r.json().get("parameters",{}).get("retry_after", 2))
                    except (TypeError, ValueError): wait=2
                    LOG.warning("Telegram rate limited chunk %d; retrying in %.1fs", chunk_no, wait)
                    if attempt < 3:
                        time.sleep(min(max(wait, 1), 30))
                        continue
                r.raise_for_status()
                payload=r.json()
                if not payload.get("ok"):
                    raise RuntimeError(f"Telegram rejected chunk {chunk_no}: {payload}")
                delivered=True
                break
            except (requests.Timeout, requests.ConnectionError) as e:
                LOG.warning("Telegram network timeout/error for chunk %d (attempt %d/3): %s",
                            chunk_no, attempt, e)
                if attempt < 3:
                    time.sleep(attempt * 3)
            except Exception:
                LOG.exception("Telegram send failed for chunk %d (attempt %d/3)", chunk_no, attempt)
                if attempt < 3:
                    time.sleep(attempt * 2)
        if not delivered:
            # Do not mark signals as sent in state.json. The next scheduled
            # scan can retry the same closed-candle signals.
            LOG.error("Telegram delivery failed for chunk %d/%d; signal state was not advanced",
                      chunk_no, len(chunks))
            return False
    return True



# LuxAlgo SMC default palette (standard theme) and LazyBear SQZMOM colors.
# These are visual-only; they do not participate in signal calculations.
SMC_COLORS = {
    ("internal", 1): "#3179F5", ("internal", -1): "#F77C80",
    ("swing", 1): "#1848CC", ("swing", -1): "#B22833",
    ("fvg", 1): "#00FF68", ("fvg", -1): "#FF0008",
}
SQZMOM_COLORS = {
    "LIGHT_GREEN": "#00FF00", "DARK_GREEN": "#008000",
    "LIGHT_RED": "#FF0000", "DARK_RED": "#800000",
}


def render_symbol_charts(symbol, candles, output_dir):
    """Render 20 closed 15m candles plus active SMC boxes and SQZMOM histogram."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    if len(candles) < 220:
        raise RuntimeError(f"{symbol}: insufficient candles for chart indicators")
    boxes = build_all_smc_boxes(candles)
    hist, colors = sqzmom(candles)
    start = len(candles) - 20
    view = candles[start:]
    xs = list(range(20))

    # 1) Price chart with active LuxAlgo OB / Swing OB / FVG boxes.
    fig, ax = plt.subplots(figsize=(13, 7), dpi=150)
    fig.patch.set_facecolor("#111827")
    ax.set_facecolor("#111827")
    for x, bar in zip(xs, view):
        up = bar.close >= bar.open
        candle_color = "#26A69A" if up else "#EF5350"
        ax.vlines(x, bar.low, bar.high, color=candle_color, linewidth=1.0, zorder=3)
        body_low = min(bar.open, bar.close)
        body_h = max(abs(bar.close - bar.open), max(abs(bar.close), 1.0) * 0.000015)
        ax.add_patch(Rectangle((x - 0.31, body_low), 0.62, body_h,
                               facecolor=candle_color, edgecolor=candle_color,
                               linewidth=0.7, zorder=4))

    # Draw only boxes still active at the latest closed bar; boxes created
    # before the visible 20-bar window are carried from the left chart edge.
    for kind, ob in boxes:
        lo, hi = ob_price_bounds(ob)
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
            continue
        left = max(0, ob.source_index - start)
        left = min(left, 19)
        color = SMC_COLORS.get((kind, ob.bias), "#9CA3AF")
        alpha = 0.30 if kind == "fvg" else 0.20
        ax.add_patch(Rectangle((left - 0.42, lo), 19.84 - (left - 0.42), hi - lo,
                               facecolor=color, edgecolor=color, alpha=alpha,
                               linewidth=0.9, linestyle="--" if kind == "fvg" else "-",
                               zorder=1))
    ax.set_xlim(-0.8, 19.8)
    lows = [b.low for b in view]; highs = [b.high for b in view]
    span = max(max(highs) - min(lows), max(highs) * 0.001)
    ax.set_ylim(min(lows) - span * 0.08, max(highs) + span * 0.08)
    ax.set_title(f"{symbol} | 15m | Last 20 CLOSED candles | LuxAlgo SMC", color="white", fontsize=13, pad=12)
    ax.set_ylabel("Price", color="#D1D5DB")
    ax.set_xticks(xs)
    ax.set_xticklabels([time.strftime("%m-%d %H:%M", time.gmtime(b.time / 1000)) for b in view],
                       rotation=55, ha="right", fontsize=7, color="#D1D5DB")
    ax.tick_params(axis="y", colors="#D1D5DB", labelsize=8)
    ax.grid(True, color="#374151", alpha=0.55, linewidth=0.5)
    for spine in ax.spines.values(): spine.set_color("#4B5563")
    fig.tight_layout()
    price_path = os.path.join(output_dir, f"{symbol.replace('/', '_')}_15m_smc.png")
    fig.savefig(price_path, facecolor=fig.get_facecolor(), bbox_inches="tight")
    plt.close(fig)

    # 2) SQZMOM histogram using the same closed candles and source color classes.
    fig, ax = plt.subplots(figsize=(13, 4.2), dpi=150)
    fig.patch.set_facecolor("#111827")
    ax.set_facecolor("#111827")
    values = hist[start:]
    bar_colors = [SQZMOM_COLORS.get(c, "#6B7280") for c in colors[start:]]
    ax.bar(xs, [0.0 if v is None else v for v in values], width=0.72,
           color=bar_colors, edgecolor=bar_colors, linewidth=0.4)
    ax.axhline(0, color="#D1D5DB", linewidth=0.8)
    ax.set_xlim(-0.8, 19.8)
    ax.set_title(f"{symbol} | SQZMOM_LB | 15m | Last 20 CLOSED candles", color="white", fontsize=13, pad=12)
    ax.set_ylabel("Momentum", color="#D1D5DB")
    ax.set_xticks(xs)
    ax.set_xticklabels([time.strftime("%m-%d %H:%M", time.gmtime(b.time / 1000)) for b in view],
                       rotation=55, ha="right", fontsize=7, color="#D1D5DB")
    ax.tick_params(axis="y", colors="#D1D5DB", labelsize=8)
    ax.grid(True, axis="y", color="#374151", alpha=0.55, linewidth=0.5)
    for spine in ax.spines.values(): spine.set_color("#4B5563")
    fig.tight_layout()
    sqz_path = os.path.join(output_dir, f"{symbol.replace('/', '_')}_15m_sqzmom.png")
    fig.savefig(sqz_path, facecolor=fig.get_facecolor(), bbox_inches="tight")
    plt.close(fig)
    return price_path, sqz_path


def telegram_photo(path, caption):
    token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat=os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        LOG.warning("Telegram secrets missing; cannot send chart %s", path)
        return False
    url=f"https://api.telegram.org/bot{token}/sendPhoto"
    for attempt in range(1, 4):
        try:
            with open(path, "rb") as photo:
                r=S.post(url, data={"chat_id":chat, "caption":caption[:1024]},
                         files={"photo":(os.path.basename(path), photo, "image/png")},
                         timeout=(15, 90))
            if r.status_code == 429:
                try: wait=float(r.json().get("parameters",{}).get("retry_after", 2))
                except (TypeError, ValueError): wait=2
                if attempt < 3:
                    time.sleep(min(max(wait, 1), 30)); continue
            r.raise_for_status()
            payload=r.json()
            if not payload.get("ok"):
                raise RuntimeError(f"Telegram rejected photo: {payload}")
            return True
        except Exception as e:
            LOG.warning("Telegram photo failed (%d/3) %s: %s", attempt, path, e)
            if attempt < 3: time.sleep(attempt * 2)
    return False


def telegram_report_with_charts(report, btc_symbol, signals, changes):
    """Deliver BTC pair, report text, then each signal's own chart pair in order."""
    token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat=os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        LOG.warning("Telegram secrets missing; report follows\n%s", report)
        return False
    with tempfile.TemporaryDirectory(prefix="scanner10_charts_") as tmp:
        chart_cache={}
        def pair_for(symbol):
            if symbol not in chart_cache:
                bars=fetch_candles(symbol, TF, INTERVAL, CANDLE_LIMIT)
                chart_cache[symbol]=render_symbol_charts(symbol, bars, tmp)
            return chart_cache[symbol]
        try:
            # BTC reference images always lead the report (when BTC is known).
            if btc_symbol:
                btc_pair=pair_for(btc_symbol)
                if not telegram_photo(btc_pair[0], f"BTC | {TF} chart | 20 closed candles | SMC boxes"):
                    return False
                if not telegram_photo(btc_pair[1], f"BTC | SQZMOM | {TF} | 20 closed candles"):
                    return False

            # Interleave each signal's text row with its own two images. This
            # preserves the same ordering as the report (BTC, BUYs, then SELLs).
            lines=report.splitlines()
            cursor=0
            for signal in signals:
                symbol=signal["symbol"]
                row_fragment=(f"{symbol} | 24h {fmt(changes.get(symbol))}"
                              f" | 1h {fmt(signal.get('change1h'))}"
                              f" | HTF 4h: {bias_label(signal.get('htf_bias'))}")
                row_index=next((i for i in range(cursor,len(lines))
                                if row_fragment in lines[i]),None)
                if row_index is None:
                    LOG.error("Could not locate %s signal row in report; refusing mismatched chart order",symbol)
                    return False
                text_part="\n".join(lines[cursor:row_index+1]).strip()
                if text_part and not telegram(text_part):
                    return False
                cursor=row_index+1

                pair=pair_for(symbol)
                direction=signal.get("direction", "SIGNAL")
                if not telegram_photo(pair[0], f"{symbol} | {direction} | {TF} price chart + active SMC boxes"):
                    return False
                if not telegram_photo(pair[1], f"{symbol} | {direction} | SQZMOM {TF} histogram"):
                    return False

            tail="\n".join(lines[cursor:]).strip()
            if signals:
                if tail and not telegram(tail):
                    return False
            elif not telegram(report):
                return False
            return True
        except Exception as e:
            LOG.exception("Chart/report delivery failed: %s", e)
            return False


def ema_series(values, length):
    """TradingView ta.ema semantics: first source value seeds the EMA."""
    out=[None]*len(values)
    if not values or length<=0: return out
    alpha=2.0/(length+1.0); current=values[0]; out[0]=current
    for i in range(1,len(values)):
        current=alpha*values[i]+(1.0-alpha)*current; out[i]=current
    return out


def htf_bias_for_last_15m(last_15m, htf_bars):
    """Mirror Scanner 1's 4h request.security(close > EMA50, lookahead_off).

    Historical bars expose the last fully closed HTF candle. For the latest
    realtime confirmed 15m bar inside an unfinished 4h candle, TradingView
    exposes the developing 4h close/EMA; reproduce that value.
    """
    if len(htf_bars)<HTF_EMA_LEN:
        return None
    emas=ema_series([b.close for b in htf_bars], HTF_EMA_LEN)
    close_time=last_15m.time+INTERVAL
    current_htf_start=(close_time//HTF_INTERVAL)*HTF_INTERVAL
    if close_time==current_htf_start:
        # The 15m bar closes exactly at a 4h boundary: use the just-closed 4h bar.
        last=htf_bars[-1]
        if last.time+HTF_INTERVAL!=close_time:
            return None
        return 1 if last.close>emas[-1] else -1
    # Last completed 4h candle must precede the currently developing 4h candle.
    prev=htf_bars[-1]
    if prev.time+HTF_INTERVAL!=current_htf_start or emas[-1] is None:
        return None
    alpha=2.0/(HTF_EMA_LEN+1.0)
    developing_ema=alpha*last_15m.close+(1.0-alpha)*emas[-1]
    return 1 if last_15m.close>developing_ema else -1



def rsi_last_closed(candles, period=14):
    """Wilder RSI calculated only from the supplied fully closed candles."""
    if len(candles)<period+1:
        return None
    changes=[candles[i].close-candles[i-1].close for i in range(1,len(candles))]
    gains=[max(x,0.0) for x in changes]
    losses=[max(-x,0.0) for x in changes]
    avg_gain=sum(gains[:period])/period
    avg_loss=sum(losses[:period])/period
    for i in range(period,len(changes)):
        avg_gain=((period-1)*avg_gain+gains[i])/period
        avg_loss=((period-1)*avg_loss+losses[i])/period
    if avg_loss==0:
        return 100.0 if avg_gain>0 else 50.0
    if avg_gain==0:
        return 0.0
    rs=avg_gain/avg_loss
    return 100.0-(100.0/(1.0+rs))


def exhaustion_score(candles, direction):
    """Directional trend-exhaustion score (0-100), using closed bars only.

    Components are deliberately separated to avoid counting the same signal twice:
    RSI level (40), price/rotation evidence (40), and SQZMOM histogram decay (20).
    """
    if direction not in ("BUY","SELL") or len(candles)<30:
        raise ValueError("Insufficient closed candles for exhaustion calculation")
    rsi=rsi_last_closed(candles,14)
    if rsi is None:
        raise ValueError("RSI unavailable for exhaustion calculation")

    # 40 points: directional RSI extreme. Intermediate levels are graded, not binary.
    if direction=="BUY":
        rsi_points=40 if rsi>=80 else 30 if rsi>=75 else 20 if rsi>=70 else 10 if rsi>=65 else 0
    else:
        rsi_points=40 if rsi<=20 else 30 if rsi<=25 else 20 if rsi<=30 else 10 if rsi<=35 else 0

    # 40 points: four independent price/rotation observations, 10 points each.
    recent=candles[-7:]
    closes=[x.close for x in recent]
    last=recent[-1]
    direction_sign=1 if direction=="BUY" else -1
    rotation_points=0

    # A sequence of countertrend closes (3 bars = 10; 2 bars = 5).
    counter=[(closes[i]-closes[i-1])*direction_sign<0 for i in range(len(closes)-3,len(closes))]
    if len(counter)==3 and all(counter):
        rotation_points+=10
    elif len(counter)>=2 and all(counter[-2:]):
        rotation_points+=5

    # Break of the preceding three-bar price structure in the countertrend direction.
    prior=candles[-4:-1]
    if direction=="BUY" and last.close<min(x.low for x in prior):
        rotation_points+=10
    elif direction=="SELL" and last.close>max(x.high for x in prior):
        rotation_points+=10

    # Rejection wick: upper wick for a weakening BUY, lower wick for a weakening SELL.
    candle_range=max(last.high-last.low,1e-12)
    upper_wick=last.high-max(last.open,last.close)
    lower_wick=min(last.open,last.close)-last.low
    close_pos=(last.close-last.low)/candle_range
    if direction=="BUY" and upper_wick/candle_range>=0.50 and close_pos<=0.40:
        rotation_points+=10
    elif direction=="SELL" and lower_wick/candle_range>=0.50 and close_pos>=0.60:
        rotation_points+=10

    # Loss of directional price momentum: compare the latest 3-bar move with the prior 3-bar move.
    if len(candles)>=7 and candles[-4].close and candles[-7].close:
        prior_move=direction_sign*(candles[-4].close/candles[-7].close-1.0)
        recent_move=direction_sign*(candles[-1].close/candles[-4].close-1.0)
        if prior_move>0 and recent_move<prior_move:
            rotation_points+=10

    # 20 points: decay or reversal in SQZMOM directional histogram magnitude.
    hist,_=sqzmom(candles)
    valid_hist=[x for x in hist[-4:] if x is not None]
    sqz_points=0
    if len(valid_hist)>=2:
        directional=[direction_sign*x for x in valid_hist]
        if directional[-1]<=0:
            sqz_points=20
        else:
            declining=0
            for i in range(len(directional)-1,0,-1):
                if directional[i]<directional[i-1]:
                    declining+=1
                else:
                    break
            sqz_points=20 if declining>=3 else 14 if declining==2 else 7 if declining==1 else 0

    total=min(100,rsi_points+rotation_points+sqz_points)
    return {
        "score":int(round(total)),
        "rsi":round(float(rsi),2),
        "rsi_points":rsi_points,
        "rotation_points":rotation_points,
        "sqzmom_points":sqz_points,
    }

def evaluate_symbol(symbol, btc_symbol=None):
    candles=fetch_candles(symbol)
    # HTF is informational only. An unavailable 4h feed must never prevent
    # the independent 15m SMC/SQZMOM signal engine from running.
    htf_bias=None
    try:
        htf_candles=fetch_candles(symbol, HTF_TF, HTF_INTERVAL, HTF_CANDLE_LIMIT)
        htf_bias=htf_bias_for_last_15m(candles[-1], htf_candles)
    except Exception as e:
        LOG.warning("%s 4h HTF display data unavailable: %s",symbol,e)
    blocks=build_all_smc_boxes(candles)  # Internal OB + Swing OB + FVG
    smc_direction, matched_ob, touched=smc_direction_and_ob(blocks, candles)
    hist15, colors=sqzmom(candles)
    sqz_direction, sqz_matches=scan_six_candle_sqzmom(colors, smc_direction)
    is_btc=(symbol==btc_symbol) if btc_symbol else symbol.upper()=="PF_XBTUSD"

    btc_context=None
    if is_btc:
        btc_context={
            "symbol":symbol,
            "nearest_ob_type":None,
            "nearest_ob_bias":None,
            "nearest_ob_low":None,
            "nearest_ob_high":None,
            "nearest_ob_distance":None,
            "opposing_box_touches":[],
            "change1h":change_1h(candles),
            "htf_bias":htf_bias,
            "has_signal":False,
            "candle_time":candles[-1].time,
        }
        update_btc_nearest_ob_context(btc_context, candles, blocks)

    signal=None
    # HTF bias is report-only. Exhaustion is a separate directional gate at 15m and 1h.
    if smc_direction and sqz_direction==smc_direction:
        exhaustion_15m=exhaustion_score(candles,smc_direction)
        score_15m=exhaustion_15m["score"]
        if score_15m>=EXHAUSTION_15M_BLOCK:
            LOG.info("%s %s suppressed: 15m exhaustion %d/100 (threshold %d)",
                     symbol,smc_direction,score_15m,EXHAUSTION_15M_BLOCK)
        else:
            try:
                candles_1h=fetch_candles(symbol,EXHAUSTION_TF,EXHAUSTION_INTERVAL,EXHAUSTION_CANDLE_LIMIT)
                exhaustion_1h=exhaustion_score(candles_1h,smc_direction)
            except Exception as e:
                # Fail closed: without fresh closed 1h data the higher-timeframe gate cannot be verified.
                LOG.warning("%s %s suppressed: 1h exhaustion data unavailable: %s",symbol,smc_direction,e)
                exhaustion_1h=None
            if exhaustion_1h is not None and exhaustion_1h["score"]>EXHAUSTION_1H_BLOCK:
                LOG.info("%s %s suppressed: 1h exhaustion %d/100 (threshold >%d)",
                         symbol,smc_direction,exhaustion_1h["score"],EXHAUSTION_1H_BLOCK)
            elif exhaustion_1h is not None:
                signal={
                    "symbol":symbol,
                    "direction":smc_direction,
                    "change1h":change_1h(candles),
                    "htf_bias":htf_bias,
                    "ob_bias":matched_ob.bias,
                    "ob_type":next((kind for kind,ob in blocks if ob is matched_ob),"unknown"),
                    "candle_time":candles[-1].time,
                    "sqzmom_matches":sqz_matches,
                    "exhaustion_15m":score_15m,
                    "exhaustion_1h":exhaustion_1h["score"],
                }
                if btc_context is not None:
                    btc_context["has_signal"]=True
    return {"signal":signal,"btc_context":btc_context}


def bias_label(value):
    if value==1:return "🟢 BULLISH"
    if value==-1:return "🔴 BEARISH"
    return "⚪ N/A"


def ob_color_label(value):
    if value==1:return "🟢 GREEN/BLUE (BULLISH)"
    if value==-1:return "🔴 RED (BEARISH)"
    return "⚪ NO ACTIVE VALID BOX"


def fmt_price(value):
    return "N/A" if value is None else f"{value:.8g}"


def make_report(results, changes, btc_context=None, scan_number=None):
    buys=[x for x in results if x["direction"]=="BUY"]
    sells=[x for x in results if x["direction"]=="SELL"]
    buys.sort(key=lambda x:(changes.get(x["symbol"]) is None, -(changes.get(x["symbol"]) or 0)))
    sells.sort(key=lambda x:(changes.get(x["symbol"]) is None, changes.get(x["symbol"]) or 0))
    btc_signal=bool((btc_context or {}).get("has_signal")) or any(x["symbol"]==(btc_context or {}).get("symbol") for x in results)
    lines=[]
    if scan_number is not None:
        lines.extend([f"🔵 <b>SCAN #{int(scan_number)}</b>","━━━━━━━━━━━━━━━━━━━━"])
    lines.append(f"{VERSION} | Kraken Futures | SMC 15m + SQZMOM 15m + HTF 4h EMA50 (DISPLAY ONLY) + Final SQZMOM 5m")
    if btc_context:
        ob_text=ob_color_label(btc_context.get("nearest_ob_bias"))
        if btc_context.get("nearest_ob_low") is not None:
            ob_text=(f"{btc_context.get('nearest_ob_type','box').upper()} | {ob_text}"
                     f" | Zone [{fmt_price(btc_context.get('nearest_ob_low'))}, {fmt_price(btc_context.get('nearest_ob_high'))}]"
                     f" | Distance {fmt_price(btc_context.get('nearest_ob_distance'))}")
        else: ob_text += " | Zone N/A"
        opposing=btc_context.get("opposing_box_touches") or []
        if btc_signal:
            lines.append(f"BTC NEAREST 15m BOX | {ob_text}")
        else:
            lines.append(f"BTC STATUS | Nearest valid 15m box: {ob_text}"
                         f" | 24h {fmt(changes.get(btc_context['symbol']))}"
                         f" | 1h {fmt(btc_context.get('change1h'))}"
                         f" | HTF 4h: {bias_label(btc_context.get('htf_bias'))}")
        if opposing:
            lines.append("BTC SIX-CANDLE OPPOSING BOX CONTACTS:")
            for item in opposing:
                label="BULLISH/BLUE" if item['bias']==1 else "BEARISH/RED"
                hit_ids=", ".join(str(x['index']) for x in item['candles'])
                lines.append(f"- {item['type'].upper()} {label} | Zone [{fmt_price(item['low'])}, {fmt_price(item['high'])}] | touched candle indexes: {hit_ids}")
            lines.append("BTC LATEST SIX CLOSED 15m CANDLES (OHLC):")
            for bar in btc_context.get("last_six_candles",[]):
                lines.append(f"- #{bar['index']} | O {fmt_price(bar['open'])} H {fmt_price(bar['high'])} L {fmt_price(bar['low'])} C {fmt_price(bar['close'])}")
    lines.append(f"Confirmed signals: {len(results)} | BUY: {len(buys)} | SELL: {len(sells)}")
    btc_rows=[x for x in results if btc_context and x["symbol"]==btc_context.get("symbol")]
    for x in btc_rows:
        lines.append("")
        lines.append(f"{'🟢' if x['direction']=='BUY' else '🔴'} BTC SIGNAL")
        lines.append(
            f"{'🟢' if x['direction']=='BUY' else '🔴'} {x['symbol']}"
            f" | 24h {fmt(changes.get(x['symbol']))}"
            f" | 1h {fmt(x['change1h'])}"
            f" | HTF 4h: {bias_label(x.get('htf_bias'))}"
            f" | 15m Exhaustion: {int(x.get('exhaustion_15m',0))}/100"
            f" | 1h Exhaustion: {int(x.get('exhaustion_1h',0))}/100"
        )
    remaining=[x for x in results if not (btc_context and x["symbol"]==btc_context.get("symbol"))]
    for direction in ("BUY", "SELL"):
        items=[x for x in remaining if x["direction"]==direction]
        items.sort(key=lambda x:(changes.get(x["symbol"]) is None,
                                 -(changes.get(x["symbol"]) or 0) if direction=="BUY" else (changes.get(x["symbol"]) or 0)))
        if not items: continue
        lines.append("")
        lines.append(f"{'🟢' if direction=='BUY' else '🔴'} {direction} ({len(items)})")
        for x in items:
            lines.append(
                f"{'🟢' if direction=='BUY' else '🔴'} {x['symbol']}"
                f" | 24h {fmt(changes.get(x['symbol']))}"
                f" | 1h {fmt(x['change1h'])}"
                f" | HTF 4h: {bias_label(x.get('htf_bias'))}"
                f" | 15m Exhaustion: {int(x.get('exhaustion_15m',0))}/100"
                f" | 1h Exhaustion: {int(x.get('exhaustion_1h',0))}/100"
            )
    if scan_number is not None:
        lines.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def find_btc_symbol(symbols):
    """Prefer Kraken's BTC perpetual contract, then its inverse BTC contract."""
    for candidate in ("PF_XBTUSD", "PI_XBTUSD"):
        if candidate in symbols:
            return candidate
    candidates=[x for x in symbols if "XBT" in x or "BTC" in x]
    return sorted(candidates)[0] if candidates else None


def run():
    symbols=get_instruments()
    if not symbols: raise RuntimeError("Kraken returned no tradable Futures symbols")
    btc_symbol=find_btc_symbol(symbols)
    LOG.info("Scanning %d Futures symbols on closed 15m candles; HTF 4h display-only; BTC=%s",len(symbols),btc_symbol)
    results=[]; failures=[]; btc_context=None
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs={pool.submit(evaluate_symbol,s,btc_symbol):s for s in symbols}
        for f in as_completed(futs):
            sym=futs[f]
            try:
                item=f.result()
                if item.get("btc_context") is not None: btc_context=item["btc_context"]
                if item.get("signal") is not None: results.append(item["signal"])
            except Exception as e:
                failures.append((sym,str(e))); LOG.warning("%s skipped: %s",sym,e)
    if len(failures)>max(3,int(len(symbols)*0.10)):
        raise RuntimeError(f"Market scan incomplete: {len(failures)}/{len(symbols)} symbols failed; suppressing report")

    # If BTC itself failed during the parallel scan, retain a minimal reporting
    # context so the dedicated post-report OB retries can still run.
    if btc_symbol and btc_context is None:
        btc_context={
            "symbol":btc_symbol,
            "nearest_ob_type":None,
            "nearest_ob_bias":None,
            "nearest_ob_low":None,
            "nearest_ob_high":None,
            "nearest_ob_distance":None,
            "opposing_box_touches":[],
            "change1h":None,
            "htf_bias":None,
            "has_signal":False,
            "candle_time":None,
        }

    changes=ticker_map()
    state=load_state()
    scanner_state=state.get(STATE_KEY,{})
    if not isinstance(scanner_state,dict): scanner_state={}
    pending=scanner_state.get("_pending_final_5m",{})
    cooldowns=scanner_state.get("_cooldowns_until",{})
    if not isinstance(pending,dict): pending={}
    if not isinstance(cooldowns,dict): cooldowns={}
    now_ms=int(time.time()*1000)

    # Existing one-hour cooldown is an output-stage filter only. The upstream
    # SMC / 15m SQZMOM / 4h calculations above still run unchanged.
    for sym, expiry in list(cooldowns.items()):
        try:
            if int(expiry)<=now_ms: cooldowns.pop(sym,None)
        except (TypeError,ValueError): cooldowns.pop(sym,None)

    # Every repeated qualifying initial signal resets the 30-minute window,
    # even when it is the same still-closed 15m signal candle.
    for signal in results:
        register_pending_signal(pending,signal,cooldowns,now_ms)

    # Expire windows before checking 5m data so stale pending items cannot
    # become confirmed retroactively.
    for sym,item in list(pending.items()):
        if not isinstance(item,dict):
            pending.pop(sym,None)
        elif not item.get("confirmed_at") and now_ms>=int(item.get("expires_at",0) or 0):
            LOG.info("%s %s pending signal expired without final 5m confirmation",sym,item.get("direction"))
            pending.pop(sym,None)

    # The matching main 5m candle must start after the initial 15m signal closes.
    check_symbols=[sym for sym,item in pending.items()
                   if isinstance(item,dict) and not item.get("confirmed_at")
                   and now_ms<int(item.get("expires_at",0) or 0)]
    confirmed=[]
    with ThreadPoolExecutor(max_workers=max(2,min(WORKERS,16))) as pool:
        futs={pool.submit(fetch_candles,sym,FINAL_TF,FINAL_INTERVAL,FINAL_CANDLE_LIMIT):sym
              for sym in check_symbols}
        for fut in as_completed(futs):
            sym=futs[fut]
            item=pending.get(sym)
            if not isinstance(item,dict):
                continue
            try:
                five_bars=fut.result()
                _,five_colors=sqzmom(five_bars)
                signal_close_time=int(item.get("candle_time",0) or 0)+INTERVAL
                match,match_details=final_sqzmom_confirmation(
                    five_colors,item.get("direction"),five_bars,signal_close_time)
                if match:
                    item["confirmed_at"]=int(time.time()*1000)
                    item["final_5m_matches"]=[
                        {"index":int(idx-(len(five_colors)-6)),"main":main,
                         "previous":list(previous)}
                        for idx,main,previous in match_details
                    ]
                    LOG.info("%s %s passed final 5m SQZMOM confirmation",sym,item["direction"])
            except Exception as e:
                LOG.warning("%s final 5m confirmation unavailable: %s",sym,e)

    for sym,item in pending.items():
        if isinstance(item,dict) and item.get("confirmed_at"):
            signal=item.get("signal")
            if isinstance(signal,dict):
                # Refresh ticker-derived 24h change at report time; retain the
                # original 15m-derived 1h change and upstream signal metadata.
                confirmed.append(signal)

    scanner_state["_pending_final_5m"]=pending
    scanner_state["_cooldowns_until"]=cooldowns
    state[STATE_KEY]=scanner_state
    # Persist pending windows before attempting Telegram so a restart cannot
    # erase an active 30-minute confirmation window.
    try: save_state(state)
    except Exception: LOG.exception("Could not save pending/cooldown state")

    # BTC context is a status report only when the initial BTC engine has no
    # qualifying signal. A pending BTC signal is intentionally not announced.
    status_only=bool(btc_context and not btc_context.get("has_signal"))
    if not confirmed and not status_only:
        LOG.info("No final 5m-confirmed signals and no BTC status report is due")
        if failures: LOG.warning("Partial scan: %d symbols skipped",len(failures))
        return 0

    # Filter any symbol that entered cooldown after pending state was created.
    fresh=[x for x in confirmed if int(cooldowns.get(x["symbol"],0) or 0)<=now_ms]
    if not fresh and not status_only:
        LOG.info("All confirmed signals are currently in cooldown")
        return 0
    # Prepare the signal report first. If BTC's nearest active 15m OB was not
    # available in the initial scan, retry its discovery up to three times
    # before sending. This lookup is reporting-only and cannot affect signals.
    tehran_day=datetime.now(ZoneInfo("Asia/Tehran")).date().isoformat()
    previous_day=scanner_state.get("_daily_report_date")
    previous_count=int(scanner_state.get("_daily_report_count",0) or 0) if previous_day==tehran_day else 0
    scan_number=previous_count+1
    report=make_report(fresh,changes,btc_context,scan_number)
    if btc_context and btc_context.get("nearest_ob_bias") is None:
        retry_btc_nearest_ob(btc_context)
        report=make_report(fresh,changes,btc_context,scan_number)
    report_btc_symbol=(btc_context or {}).get("symbol")
    btc_chart_rows=[x for x in fresh if report_btc_symbol and x["symbol"]==report_btc_symbol]
    other_chart_rows=[x for x in fresh if not (report_btc_symbol and x["symbol"]==report_btc_symbol)]
    chart_rows=list(btc_chart_rows)
    for direction in ("BUY", "SELL"):
        group=[x for x in other_chart_rows if x["direction"]==direction]
        group.sort(key=lambda x:(changes.get(x["symbol"]) is None,
                                 -(changes.get(x["symbol"]) or 0) if direction=="BUY" else (changes.get(x["symbol"]) or 0)))
        chart_rows.extend(group)
    if not telegram_report_with_charts(report, report_btc_symbol, chart_rows, changes):
        LOG.error("Report/chart delivery not confirmed; one-hour cooldown was not started")
        return 0

    # Advance the daily report number only after the complete report/chart delivery succeeds.
    scanner_state["_daily_report_date"]=tehran_day
    scanner_state["_daily_report_count"]=scan_number

    # Start the 60-minute per-symbol cooldown only after successful delivery.
    sent_at=int(time.time()*1000)
    for x in fresh:
        sym=x["symbol"]
        cooldowns[sym]=sent_at+FINAL_COOLDOWN_MS
        pending.pop(sym,None)
        scanner_state[f"{sym}:{x['direction']}"]=x["candle_time"]
    scanner_state["_pending_final_5m"]=pending
    scanner_state["_cooldowns_until"]=cooldowns
    state[STATE_KEY]=scanner_state
    try: save_state(state)
    except Exception: LOG.exception("Could not save post-delivery cooldown state")
    if failures: LOG.warning("Partial scan: %d symbols skipped",len(failures))
    return 0


def self_test():
    # User-defined SQZMOM patterns: BUY and SELL each have two alternatives.
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","LIGHT_RED","DARK_RED","DARK_RED","DARK_GREEN","DARK_GREEN","DARK_GREEN"],"BUY")[0]=="BUY"
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_GREEN","LIGHT_GREEN","LIGHT_GREEN"],"BUY")[0]=="BUY"
    assert scan_six_candle_sqzmom(["LIGHT_GREEN","DARK_RED","LIGHT_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_GREEN","DARK_GREEN","DARK_GREEN"],"SELL")[0]=="SELL"
    assert scan_six_candle_sqzmom(["DARK_RED","DARK_RED","DARK_GREEN","LIGHT_RED","DARK_RED","DARK_RED","DARK_RED","LIGHT_RED"],"SELL")[0]=="SELL"
    assert scan_six_candle_sqzmom(["DARK_GREEN"]*8,"BUY")[0] is None
    # Latest-closed-bar color filter: LIGHT_GREEN main requires latest LIGHT_GREEN.
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","DARK_RED","DARK_RED","DARK_RED","DARK_RED"],"BUY")[0] is None
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","DARK_RED","DARK_RED","DARK_RED","LIGHT_GREEN"],"BUY")[0]=="BUY"
    # DARK_GREEN main is rejected when latest is LIGHT_GREEN, even if the latest bar forms its own valid pattern.
    _,dark_green_filter_matches=scan_six_candle_sqzmom(["DARK_RED","DARK_RED","DARK_RED","DARK_RED","LIGHT_GREEN","DARK_GREEN","DARK_GREEN","LIGHT_GREEN"],"BUY")
    assert all(item[0]!=6 for item in dark_green_filter_matches)
    # The candidate may be the first of the six main bars; its companions can be just before the window.
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","LIGHT_RED","DARK_RED","DARK_RED","LIGHT_GREEN"],"BUY")[0]=="BUY"
    # An opposite-direction pattern elsewhere does not cancel the SMC-selected direction.
    assert scan_six_candle_sqzmom(["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","LIGHT_RED","DARK_RED","DARK_GREEN","LIGHT_GREEN"],"BUY")[0]=="BUY"

    # Final 5m filter searches six main bars and checks the two bars immediately
    # before each matching main bar; the main need not be the latest candle.
    assert final_sqzmom_confirmation(
        ["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","LIGHT_RED","DARK_RED","DARK_GREEN","LIGHT_GREEN"],
        "BUY")[0]=="BUY"
    assert final_sqzmom_confirmation(
        ["LIGHT_RED","LIGHT_RED","DARK_RED","LIGHT_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","DARK_RED"],
        "SELL")[0]=="SELL"
    assert final_sqzmom_confirmation(["DARK_GREEN"]*8,"BUY")[0] is None
    # A matching main color outside the latest six main bars cannot confirm.
    stale_only=["DARK_GREEN","DARK_GREEN","LIGHT_GREEN"]+["DARK_RED"]*7
    assert final_sqzmom_confirmation(stale_only,"BUY")[0] is None

    # Six-bar wick/body contact and last close beyond the same OB are both required.
    bars=[Candle(i*INTERVAL, 11,12,9,11) for i in range(5)] + [Candle(5*INTERVAL,12,13,10.5,12.5)]
    bull=OrderBlock(10,9,1,0,1)
    bear=OrderBlock(14,13,-1,0,1)
    direction,ob,touched=smc_direction_and_ob([("internal",bull)],bars)
    assert direction=="BUY" and ob is bull
    direction,ob,touched=smc_direction_and_ob([("internal",bull), ("internal",bear)],bars)
    assert direction is None  # opposing OB contact suppresses
    no_break=[Candle(i*INTERVAL, 9.5,10,8.5,9.5) for i in range(6)]
    direction,_,_=smc_direction_and_ob([("internal",bull)],no_break)
    assert direction is None
    sell_bars=[Candle(i*INTERVAL, 13.5,14.5,13,13.5) for i in range(5)] + [Candle(5*INTERVAL,12.5,13.5,11.5,12.5)]
    direction,ob,_=smc_direction_and_ob([("internal",bear)],sell_bars)
    assert direction=="SELL" and ob is bear
    assert smc_direction_and_ob([],bars)[0] is None
    # Cross-type opposing contacts (for example Internal OB + FVG) suppress the initial signal.
    opposing_fvg=OrderBlock(14,13,-1,0,1)
    wide_touch=[Candle(i*INTERVAL,12,14.5,9.5,12) for i in range(6)]
    direction,_,cross_touched=smc_direction_and_ob([("internal",bull),("fvg",opposing_fvg)],wide_touch)
    assert direction is None and cross_touched[1] and cross_touched[-1]
    # Any supported box type can independently produce the initial SMC direction.
    direction,chosen,_=smc_direction_and_ob([("fvg",bull)],bars)
    assert direction=="BUY" and chosen is bull

    # Nearest valid box and 1h change use the 15m chart timeframe.
    assert nearest_valid_order_block([("internal",bull)],12)==("internal",bull)
    sample=[Candle(i*INTERVAL,100+i,101+i,99+i,100.5+i) for i in range(300)]
    assert change_1h(sample) is not None
    _,cols=sqzmom(sample)
    assert len(cols)==len(sample) and cols[-1] is not None
    assert 0<=exhaustion_score(sample,"BUY")["score"]<=100
    assert 0<=exhaustion_score(sample,"SELL")["score"]<=100
    active_obs=build_order_blocks(sample)
    assert isinstance(active_obs,list)
    assert all(kind in ("internal","swing","fvg") and ob.bias in (1,-1) for kind,ob in active_obs)
    # LuxAlgo stores parsedHigh/parsedLow without normalizing high-volatility
    # candles; geometric checks may normalize, source mitigation must not.
    inverted_bull=OrderBlock(10,20,1,0,1)
    assert ob_price_bounds(inverted_bull)==(10,20)
    assert 15 < inverted_bull.bar_low  # exact bullish HIGHLOW source comparison

    # HTF EMA50 bias returns a direction when 50+ closed 4h candles are present.
    htf=[Candle(i*HTF_INTERVAL,100+i,101+i,99+i,100.5+i) for i in range(80)]
    last15=Candle(80*HTF_INTERVAL,180,181,179,180.5)
    assert htf_bias_for_last_15m(last15,htf) in (1,-1)

    # HTF is displayed on a signal even when it opposes the signal direction.
    report=make_report(
        [{"symbol":"PF_TESTUSD","direction":"BUY","change1h":1.0,"htf_bias":-1}],
        {"PF_TESTUSD":2.0},
        {"symbol":"PF_XBTUSD","nearest_ob_bias":1,"nearest_ob_low":99.0,
         "nearest_ob_high":101.0,"nearest_ob_distance":0.0,
         "change1h":0.5,"htf_bias":-1,"has_signal":False},
    )
    assert "HTF 4h: 🔴 BEARISH" in report
    assert "Zone [99, 101]" in report
    assert "Scanner 10.2" in report
    opposing_report=make_report([],{}, {
        "symbol":"PF_XBTUSD","nearest_ob_type":"fvg","nearest_ob_bias":1,
        "nearest_ob_low":99.0,"nearest_ob_high":101.0,"nearest_ob_distance":0.0,
        "change1h":0.0,"htf_bias":1,"has_signal":False,
        "opposing_box_touches":[{"type":"internal","bias":1,"low":99,"high":101,"candles":[{"index":295}]},
                                 {"type":"swing","bias":-1,"low":102,"high":104,"candles":[{"index":298}]}],
        "last_six_candles":[{"index":i,"open":1,"high":2,"low":0,"close":1} for i in range(294,300)]
    })
    assert "BTC SIX-CANDLE OPPOSING BOX CONTACTS" in opposing_report
    assert "BTC LATEST SIX CLOSED 15m CANDLES (OHLC)" in opposing_report
    assert "SWING BEARISH/RED" in opposing_report

    # A box cannot be touched on or before its own creation candle.
    created_box=OrderBlock(10,9,1,0,4)
    before_and_creation=[Candle(i*INTERVAL,9.5,10.0,8.5,9.5) for i in range(6)]
    before_and_creation[5]=Candle(5*INTERVAL,8.5,8.9,8.0,8.5)
    assert touched_boxes_by_six_candles([("internal",created_box)],before_and_creation)==[]
    after_creation=list(before_and_creation)
    after_creation[5]=Candle(5*INTERVAL,9.5,10.0,9.0,9.5)
    assert len(touched_boxes_by_six_candles([("internal",created_box)],after_creation))==1

    # LazyBear SQZMOM uses the literal source's KC multiplier in BB deviation.
    # Population standard deviation is the default ta.stdev behavior.
    sd=population_stdev([1.0,2.0,3.0],3)[-1]
    assert abs(sd-math.sqrt(2.0/3.0))<1e-12

    # LuxAlgo FVG bullish source conditions: gap + prior close + auto threshold.
    bull_fvg_bars=[
        Candle(0,10,10.2,9.8,10),
        Candle(1,10,10.5,9.9,10),
        Candle(2,10,12.0,10,12),
        Candle(3,11.0,11.5,11.0,11.2),
    ]
    bull_fvgs=build_fvg_boxes(bull_fvg_bars)
    assert len(bull_fvgs)==1 and bull_fvgs[0][1].bias==1
    # Exact touch of the lower edge does not mitigate: Pine uses strict low < bottom.
    bull_fvg_exact=[*bull_fvg_bars,Candle(4,11.0,11.2,10.5,10.8)]
    assert len(build_fvg_boxes(bull_fvg_exact))==1
    # A strict penetration below the lower edge invalidates it.
    bull_fvg_penetrated=[*bull_fvg_bars,Candle(4,10.8,11.0,10.49,10.7)]
    assert len(build_fvg_boxes(bull_fvg_penetrated))==0

    # LuxAlgo bearish FVG preserves top=current candle high and bottom=two-back low;
    # mitigation compares later high strictly against that raw `top` field.
    bear_fvg_bars=[
        Candle(0,10,10.2,9.8,10),
        Candle(1,10,10.5,9.5,10),
        Candle(2,10,10,8.0,8),
        Candle(3,9.0,9.0,8.5,8.8),
    ]
    bear_fvgs=build_fvg_boxes(bear_fvg_bars)
    assert len(bear_fvgs)==1 and bear_fvgs[0][1].bias==-1
    bear_fvg_exact=[*bear_fvg_bars,Candle(4,8.8,9.0,8.4,8.7)]
    assert len(build_fvg_boxes(bear_fvg_exact))==1
    bear_fvg_penetrated=[*bear_fvg_bars,Candle(4,8.8,9.01,8.4,8.7)]
    assert len(build_fvg_boxes(bear_fvg_penetrated))==0

    # Final 5m confirmation cannot be sourced from a bar before the 15m signal closed.
    five=[Candle(i*FINAL_INTERVAL,1,2,0,1) for i in range(8)]
    cols=["DARK_GREEN","DARK_GREEN","LIGHT_GREEN","DARK_RED","DARK_RED","DARK_RED","DARK_RED","LIGHT_GREEN"]
    assert final_sqzmom_confirmation(cols,"BUY",five,after_time=5*FINAL_INTERVAL)[0] is None
    assert final_sqzmom_confirmation(cols,"BUY",five,after_time=2*FINAL_INTERVAL)[0]=="BUY"

    # Repeated unconfirmed signals reset the 30m window; confirmed retries persist.
    pending_test={}
    sig={"symbol":"PF_TESTUSD","direction":"BUY","candle_time":123}
    assert register_pending_signal(pending_test,sig,{},1000)
    first_expiry=pending_test["PF_TESTUSD"]["expires_at"]
    assert register_pending_signal(pending_test,sig,{},2000)
    assert pending_test["PF_TESTUSD"]["started_at"]==2000
    assert pending_test["PF_TESTUSD"]["expires_at"]>first_expiry
    pending_test["PF_TESTUSD"]["confirmed_at"]=2500
    confirmed_expiry=pending_test["PF_TESTUSD"]["expires_at"]
    assert not register_pending_signal(pending_test,sig,{},3000)
    assert pending_test["PF_TESTUSD"]["confirmed_at"]==2500
    assert pending_test["PF_TESTUSD"]["expires_at"]==confirmed_expiry

    print("Scanner 10.2 self-tests passed")


if __name__=="__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        run()
