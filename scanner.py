#!/usr/bin/env python3
"""Scanner 10 - Kraken Futures 5m SQZMOM + LuxAlgo SMC Order Block confirmation.

Based on Scanner 7.3. Uses closed 5-minute candles only.
SQZMOM scans six closed candles using the four Scanner 7.3 main-color /
companion-color rules. Conflicting BUY and SELL patterns reject the window.
Confirmation requires contact by body or wick with the latest valid active
closed Internal or Swing Order Block. The latest selected OB must be touched
by one of the latest six closed candles, and the latest candle must close
outside that same OB in the signal direction. ADX(14) must be strictly > 20.
Per-symbol, per-direction cooldown blocks the next six closed candles.
FVG is not used.
"""
from __future__ import annotations
import json, logging, math, os, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import requests
from requests.adapters import HTTPAdapter

VERSION = "Scanner 10"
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
STATE_KEY = "scanner10_sqzmom6x5m_luxalgo_ob_v1"

# LazyBear SQZMOM source inputs
BB_LENGTH, BB_MULT = 20, 2.0
KC_LENGTH, KC_MULT = 20, 1.5
USE_TRUE_RANGE = True

# Corrected and locked Scanner 7.3 SQZMOM color patterns (oldest -> newest).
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
SMC_OB_DISPLAY_COUNT = 5

# Wilder ADX confirmation; strict threshold on the latest closed 5m candle.
ADX_LENGTH = 14
ADX_MIN = 20.0

# Same-direction cooldown: six complete closed candles after a reported signal.
COOLDOWN_BARS = 6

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
    top:float; bottom:float; bias:int; source_index:int; created_index:int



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


def adx_values(c, n=ADX_LENGTH):
    """Return Wilder ADX values using closed OHLC candles only."""
    size = len(c)
    if size < 2 * n:
        return [None] * size
    tr = true_ranges(c)
    plus_dm = [0.0] * size
    minus_dm = [0.0] * size
    for i in range(1, size):
        up = c[i].high - c[i-1].high
        down = c[i-1].low - c[i].low
        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0

    sm_tr = rma(tr, n)
    sm_plus = rma(plus_dm, n)
    sm_minus = rma(minus_dm, n)
    dx = [None] * size
    for i in range(size):
        if sm_tr[i] is None or sm_tr[i] == 0:
            continue
        pdi = 100.0 * sm_plus[i] / sm_tr[i]
        mdi = 100.0 * sm_minus[i] / sm_tr[i]
        denom = pdi + mdi
        if denom:
            dx[i] = 100.0 * abs(pdi - mdi) / denom
        else:
            dx[i] = 0.0
    # RMA seeds from the first n valid DX values, matching Wilder smoothing.
    out = [None] * size
    valid = [(i, v) for i, v in enumerate(dx) if v is not None]
    if len(valid) < n:
        return out
    seed_items = valid[:n]
    seed_index = seed_items[-1][0]
    current = sum(v for _, v in seed_items) / n
    out[seed_index] = current
    for i, value in valid[n:]:
        current = (current * (n - 1) + value) / n
        out[i] = current
    return out


def build_order_blocks(c):
    """Rebuild active LuxAlgo-style Internal and Swing OBs from closed 5m OHLC.

    LuxAlgo's leg(size) confirms a candidate pivot at [size] only when it is
    strictly beyond the rolling high/low of the current size-bar window.
    This avoids the symmetric ta.pivot* approximation used in the earlier file.
    """
    n=len(c)
    tr=true_ranges(c)
    atr=rma(tr,SMC_OB_ATR_LENGTH)

    # LuxAlgo volatility parsing. During ATR warm-up, no high-volatility
    # classification is possible; never substitute the current True Range.
    parsed_high=[]
    parsed_low=[]
    for i,x in enumerate(c):
        high_volatility=(atr[i] is not None and (x.high-x.low)>=2.0*atr[i])
        parsed_high.append(x.low if high_volatility else x.high)
        parsed_low.append(x.high if high_volatility else x.low)

    highs=[x.high for x in c]
    lows=[x.low for x in c]
    blocks=[]

    for length,enabled,kind in ((SMC_INTERNAL_LENGTH,SMC_INTERNAL_ENABLED,"internal"),
                                (SMC_SWING_LENGTH,SMC_SWING_ENABLED,"swing")):
        if not enabled:
            continue
        leg=0  # LuxAlgo BEARISH_LEG initial state
        ph=None
        pl=None
        ph_crossed=True
        pl_crossed=True
        zones=[]

        for i in range(n):
            center=i-length
            if center>=0:
                # ta.highest(length)/ta.lowest(length) cover current bar and
                # the preceding length-1 bars; the candidate [length] is excluded.
                window_start=i-length+1
                new_leg_high=highs[center]>max(highs[window_start:i+1])
                new_leg_low=lows[center]<min(lows[window_start:i+1])
                next_leg=0 if new_leg_high else 1 if new_leg_low else leg
                if next_leg!=leg:
                    leg=next_leg
                    if leg==0:  # startOfBearishLeg: confirmed pivot high
                        ph=(center,highs[center])
                        ph_crossed=False
                    else:       # startOfBullishLeg: confirmed pivot low
                        pl=(center,lows[center])
                        pl_crossed=False

            x=c[i]
            prev_close=c[i-1].close if i else x.close
            if ph and not ph_crossed and x.close>ph[1] and prev_close<=ph[1]:
                ph_crossed=True
                pivot_index=ph[0]
                candidates=range(pivot_index,i)
                if pivot_index<i:
                    j=min(candidates,key=lambda k:parsed_low[k])
                    zones.insert(0,OrderBlock(parsed_high[j],parsed_low[j],1,j,i))

            if pl and not pl_crossed and x.close<pl[1] and prev_close>=pl[1]:
                pl_crossed=True
                pivot_index=pl[0]
                candidates=range(pivot_index,i)
                if pivot_index<i:
                    j=max(candidates,key=lambda k:parsed_high[k])
                    zones.insert(0,OrderBlock(parsed_high[j],parsed_low[j],-1,j,i))

            # LuxAlgo HIGHLOW mitigation: wick crosses the far OB boundary.
            kept=[]
            for z in zones:
                mitigated=(x.low<z.bottom) if z.bias==1 else (x.high>z.top)
                if not mitigated:
                    kept.append(z)
            zones=kept[:100]

        blocks.extend((kind,z) for z in zones[:SMC_OB_DISPLAY_COUNT])

    return blocks


def latest_combined_order_block(blocks):
    """Newest active OB across Internal and Swing, treated as one sequence.

    If the newest Internal and Swing boxes were created on the same candle
    but disagree in direction, the result is ambiguous and returns None.
    """
    if not blocks:
        return None
    newest_index = max(zone.created_index for _, zone in blocks)
    newest = [zone for _, zone in blocks if zone.created_index == newest_index]
    if len({zone.bias for zone in newest}) != 1:
        return None
    return newest[0]


def scan_six_candle_sqzmom(colors):
    """Scan the latest six closed bars using Scanner 7.3 color rules.

    Bars 3-6 (1-based) are candidate main-color bars. For each candidate,
    either of the two immediately preceding bars may provide its companion
    color. Any BUY and SELL found together invalidate the whole six-bar set.
    """
    window = list(colors[-6:])
    if len(window) != 6:
        return None, []

    buy_matches = []
    sell_matches = []
    for main_idx in range(2, 6):
        main = window[main_idx]
        previous_two = window[main_idx - 2:main_idx]
        if main == "DARK_RED" and "LIGHT_RED" in previous_two:
            buy_matches.append((main_idx, main, tuple(previous_two)))
        elif main == "LIGHT_GREEN" and "DARK_GREEN" in previous_two:
            buy_matches.append((main_idx, main, tuple(previous_two)))
        elif main == "DARK_GREEN" and "LIGHT_GREEN" in previous_two:
            sell_matches.append((main_idx, main, tuple(previous_two)))
        elif main == "LIGHT_RED" and "DARK_RED" in previous_two:
            sell_matches.append((main_idx, main, tuple(previous_two)))

    if buy_matches and sell_matches:
        return None, buy_matches + sell_matches
    if buy_matches:
        return "BUY", buy_matches
    if sell_matches:
        return "SELL", sell_matches
    return None, []


def ob_touched_by_six_candles(ob, candles):
    """True when any of the six closed candles' body or wick touches the OB.

    A candle's complete low-high interval represents both body and wick.
    Ignore candles that predate creation of the selected OB.
    """
    start = max(0, len(candles) - 6, ob.created_index)
    for candle in candles[start:]:
        if candle.high >= ob.bottom and candle.low <= ob.top:
            return True
    return False


def adx_passes(value):
    return value is not None and math.isfinite(value) and value > ADX_MIN


def same_direction_cooldown_passes(last_signal_time, current_candle_time):
    """Allow a same-direction repeat only from bar T+7 onward."""
    if last_signal_time is None:
        return True
    try:
        bars_since = (int(current_candle_time) - int(last_signal_time)) // INTERVAL
    except (TypeError, ValueError):
        return True
    return bars_since > COOLDOWN_BARS


def smc_confirm(direction, blocks, candles):
    """Confirm touch and directional close against the exact same latest OB."""
    ob = latest_combined_order_block(blocks)
    if ob is None or not candles:
        return False
    wanted = 1 if direction == "BUY" else -1
    if ob.bias != wanted or not ob_touched_by_six_candles(ob, candles):
        return False
    last_close = candles[-1].close
    if direction == "BUY":
        return last_close > ob.top
    return last_close < ob.bottom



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


def evaluate_symbol(symbol):
    c = fetch_candles(symbol)
    _, colors = sqzmom(c)
    direction, matches = scan_six_candle_sqzmom(colors)
    adx_series = adx_values(c, ADX_LENGTH)
    latest_adx = adx_series[-1] if adx_series else None
    is_btc = (symbol.upper() == "PF_XBTUSD")

    # BTC context is collected on every scan. Other symbols only rebuild SMC
    # structures after a non-conflicting SQZMOM direction is found.
    if is_btc or direction:
        blocks = build_order_blocks(c)
        latest_ob = latest_combined_order_block(blocks)
    else:
        blocks = []
        latest_ob = None

    btc_context = None
    if is_btc:
        btc_context = {
            "ob_bias": latest_ob.bias if latest_ob is not None else None,
            "sqzmom_color": colors[-1],
            "candle_time": c[-1].time,
        }

    signal = None
    if (direction and adx_passes(latest_adx)
            and smc_confirm(direction, blocks, c)):
        signal = {
            "symbol": symbol,
            "direction": direction,
            "matches": matches,
            "change1h": change_1h(c),
            "ob_bias": latest_ob.bias if latest_ob is not None else None,
            "adx": latest_adx,
            "candle_time": c[-1].time,
        }
    return {"signal": signal, "btc_context": btc_context}


def bias_label(value):
    if value==1:return "🟢 BULLISH"
    if value==-1:return "🔴 BEARISH"
    return "⚪ N/A"


def make_report(results,changes,btc_context=None):
    buys=[x for x in results if x["direction"]=="BUY"]
    sells=[x for x in results if x["direction"]=="SELL"]
    buys.sort(key=lambda x:(changes.get(x["symbol"]) is None, -(changes.get(x["symbol"]) or 0)))
    sells.sort(key=lambda x:(changes.get(x["symbol"]) is None, changes.get(x["symbol"]) or 0))
    groups=[("BUY",buys),("SELL",sells)]
    if len(sells)>len(buys): groups.reverse()

    color=(btc_context or {}).get("sqzmom_color")
    color_text=f"{COLORS.get(color, '⚪')} {color}" if color else "⚪ N/A"
    lines=[f"{VERSION} | Kraken Futures | 5m",
           f"BTC 5m STATUS | Latest valid combined OB: {bias_label((btc_context or {}).get('ob_bias'))} | Latest SQZMOM bar: {color_text}",
           f"Confirmed signals: {len(results)} | BUY: {len(buys)} | SELL: {len(sells)}"]
    for direction,items in groups:
        if not items:continue
        lines.append("")
        lines.append(f"{'🟢' if direction=='BUY' else '🔴'} {direction} ({len(items)})")
        for x in items:
            lines.append(f"{x['symbol']} | 24h {fmt(changes.get(x['symbol']))} | 1h {fmt(x['change1h'])} | ADX(14): {x['adx']:.2f} | Latest OB: {bias_label(x['ob_bias'])}")
    return "\n".join(lines)


def run():
    symbols=get_instruments()
    if not symbols: raise RuntimeError("Kraken returned no tradable Futures symbols")
    LOG.info("Scanning %d Futures symbols on closed 5m candles",len(symbols))
    results=[]; failures=[]; btc_context=None
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs={pool.submit(evaluate_symbol,s):s for s in symbols}
        for f in as_completed(futs):
            sym=futs[f]
            try:
                item=f.result()
                if item.get("btc_context") is not None:
                    btc_context=item["btc_context"]
                if item.get("signal") is not None:
                    results.append(item["signal"])
            except Exception as e:
                failures.append((sym,str(e)));LOG.warning("%s skipped: %s",sym,e)
    # Avoid misleading partial-market totals if a material part of the universe failed.
    if len(failures)>max(3,int(len(symbols)*0.10)):
        raise RuntimeError(f"Market scan incomplete: {len(failures)}/{len(symbols)} symbols failed; suppressing report")
    if not results:
        LOG.info("No confirmed 5m signals")
        return 0
    changes=ticker_map()
    state=load_state()
    fresh=[]
    for x in results:
        # The same state timestamp enforces both duplicate prevention and the
        # independent per-symbol/per-direction six-closed-candle cooldown.
        key=f"{x['symbol']}:{x['direction']}"
        last_time=state.get(key)
        if last_time is None:
            fresh.append(x)
            continue
        if same_direction_cooldown_passes(last_time, x["candle_time"]):
            fresh.append(x)
    if not fresh:
        LOG.info("All confirmed signals already reported for their closed candle")
        return 0
    report=make_report(fresh,changes,btc_context)
    if not telegram(report):
        LOG.error("Report was not confirmed delivered; leaving duplicate-prevention state unchanged")
        return 0
    for x in fresh: state[f"{x['symbol']}:{x['direction']}"]=x["candle_time"]
    try:save_state(state)
    except Exception:LOG.exception("Could not save duplicate-prevention state")
    if failures:LOG.warning("Partial scan: %d symbols skipped",len(failures))
    return 0


def self_test():
    # Each of the four Scanner 7.3 rules is found at candidate positions 3-6.
    assert scan_six_candle_sqzmom(["LIGHT_RED", "DARK_RED", "DARK_RED", "DARK_GREEN", "DARK_GREEN", "DARK_GREEN"])[0] == "BUY"
    assert scan_six_candle_sqzmom(["DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN", "DARK_RED", "DARK_RED", "DARK_RED"])[0] == "BUY"
    assert scan_six_candle_sqzmom(["LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN", "DARK_RED", "DARK_RED", "DARK_RED"])[0] == "SELL"
    assert scan_six_candle_sqzmom(["DARK_RED", "LIGHT_RED", "LIGHT_RED", "DARK_GREEN", "DARK_GREEN", "DARK_GREEN"])[0] == "SELL"

    # Contradictory BUY and SELL matches anywhere in the six bars reject all.
    mixed = ["LIGHT_RED", "DARK_RED", "DARK_RED", "LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"]
    assert scan_six_candle_sqzmom(mixed)[0] is None
    assert scan_six_candle_sqzmom(["DARK_GREEN"] * 6)[0] is None

    # Newest active OB is selected across Internal + Swing.
    blocks = [
        ("internal", OrderBlock(2, 1, 1, 0, 4)),
        ("swing", OrderBlock(2, 1, -1, 0, 5)),
    ]
    newest = latest_combined_order_block(blocks)
    assert newest.bias == -1
    # Wick-only contact is valid; a non-touch is rejected.
    touched = [Candle(i * INTERVAL, 1.5, 2.4, 0.9, 0.9) for i in range(6)]
    untouched = [Candle(i * INTERVAL, 3.0, 3.2, 2.8, 3.1) for i in range(6)]
    assert smc_confirm("SELL", blocks, touched)
    assert not smc_confirm("BUY", blocks, touched)
    assert not smc_confirm("SELL", blocks, untouched)
    # Contact alone is insufficient: latest close must be beyond the same OB.
    not_exited = touched[:-1] + [Candle(5 * INTERVAL, 1.5, 2.4, 0.9, 1.1)]
    assert not smc_confirm("SELL", blocks, not_exited)
    buy_ob = [("internal", OrderBlock(2.0, 1.0, 1, 0, 4))]
    buy_touch_and_exit = [Candle(i * INTERVAL, 1.5, 2.4, 0.9, 2.2) for i in range(6)]
    buy_touch_without_exit = buy_touch_and_exit[:-1] + [Candle(5 * INTERVAL, 1.5, 2.4, 0.9, 1.9)]
    assert smc_confirm("BUY", buy_ob, buy_touch_and_exit)
    assert not smc_confirm("BUY", buy_ob, buy_touch_without_exit)
    assert latest_combined_order_block([
        ("internal", OrderBlock(2, 1, 1, 0, 13)),
        ("swing", OrderBlock(2, 1, -1, 0, 13)),
    ]) is None

    sample = [Candle(i * INTERVAL, 100 + i * .1, 101 + i * .1,
                     99 + i * .1, 100.5 + i * .1) for i in range(500)]
    _, cols = sqzmom(sample)
    assert len(cols) == 500 and cols[-1] is not None
    adx = adx_values(sample)
    assert len(adx) == 500 and adx[-1] is not None
    assert ADX_LENGTH == 14 and ADX_MIN == 20.0 and COOLDOWN_BARS == 6
    assert not adx_passes(20.0) and adx_passes(20.0001) and not adx_passes(None)
    t0 = 100 * INTERVAL
    assert not same_direction_cooldown_passes(t0, t0)
    assert not same_direction_cooldown_passes(t0, t0 + 6 * INTERVAL)
    assert same_direction_cooldown_passes(t0, t0 + 7 * INTERVAL)
    blocks = build_order_blocks(sample)
    assert isinstance(blocks, list)
    assert change_1h(sample) is not None

    # ATR warm-up must not classify a candle as high-volatility using raw TR fallback.
    short = [Candle(i * INTERVAL, 100, 110, 90, 100) for i in range(20)]
    tr = true_ranges(short)
    atr = rma(tr, SMC_OB_ATR_LENGTH)
    assert all(v is None for v in atr)
    print("Scanner 10 self-tests: OK")

if __name__=="__main__":
    if "--self-test" in sys.argv:self_test()
    else:
        try:sys.exit(run())
        except Exception:LOG.exception("Scanner 10 failed");sys.exit(1)
