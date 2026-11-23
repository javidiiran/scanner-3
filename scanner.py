#!/usr/bin/env python3
"""Scanner 10 - Kraken Futures 5m SQZMOM + LuxAlgo SMC Order Block confirmation.

Based on Scanner 7.3. Uses closed 5-minute candles only.
SQZMOM scans six closed candles using the four Scanner 7.3 main-color /
companion-color rules. Conflicting BUY and SELL patterns reject the window.
Confirmation uses only the latest formed and closed Internal Order Block. At least
one of the latest six closed candles AFTER that OB was created must touch that
exact OB by body
or wick, and the latest candle must close outside the same OB in signal direction.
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

VERSION = "Scanner 10.7"
KRAKEN = "https://futures.kraken.com"
CHARTS = f"{KRAKEN}/api/charts/v1"
INSTRUMENTS = f"{KRAKEN}/derivatives/api/v3/instruments"
TICKERS = f"{KRAKEN}/derivatives/api/v3/tickers"
TF = "5m"
INTERVAL = 300_000
BTC_CONTEXT_TF = "15m"
BTC_CONTEXT_INTERVAL = 900_000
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
# Swing OB is deliberately excluded: its pivot confirmation is slower.
SMC_SWING_ENABLED = False
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_FILTER = "ATR"
SMC_OB_MITIGATION = "HIGHLOW"
SMC_OB_DISPLAY_COUNT = 5

# Same-direction cooldown: six complete closed candles after a reported signal.
COOLDOWN_BARS = 6
TOP_MOVERS_COUNT = 10

# Late-entry exhaustion filter (closed 5m candles only).
EXHAUSTION_RSI_LENGTH = 14
EXHAUSTION_EMA_LENGTH = 20
EXHAUSTION_ATR_LENGTH = 14
EXHAUSTION_ATR_DISTANCE = 1.5
EXHAUSTION_PIVOT_LEFT = 3
EXHAUSTION_PIVOT_RIGHT = 3
EXHAUSTION_DIVERGENCE_LOOKBACK = 30
EXHAUSTION_RECENT_PIVOT_BARS = 6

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
    top:float; bottom:float; bias:int; source_index:int; created_index:int; active:bool=True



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


def fetch_candles(symbol, timeframe=TF, interval=INTERVAL):
    d=get_json(f"{CHARTS}/trade/{symbol}/{timeframe}",{"count":CANDLE_LIMIT})
    now=int(time.time()*1000); by={}
    for x in d.get("candles",[]):
        try:
            t=int(float(x["time"])); t=t*1000 if t<100_000_000_000 else t
            c=Candle(t,float(x["open"]),float(x["high"]),float(x["low"]),float(x["close"]),float(x.get("volume",0) or 0))
            vals=(c.open,c.high,c.low,c.close,c.volume)
            if c.time+interval<=now and all(math.isfinite(v) for v in vals) and c.high>=max(c.open,c.close,c.low) and c.low<=min(c.open,c.close,c.high): by[t]=c
        except (KeyError,TypeError,ValueError): continue
    rows=[by[t] for t in sorted(by)]
    if len(rows)<max(220,SMC_OB_ATR_LENGTH+2): raise RuntimeError(f"{symbol}: insufficient closed 5m candles ({len(rows)})")
    expected=(now//interval)*interval-interval
    if expected-rows[-1].time>interval: raise RuntimeError(f"{symbol}: delayed {timeframe} candles")
    # Missing intervals invalidate indicator and structure state; don't report on partial history.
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


def ema(values, length):
    out = [None] * len(values)
    if len(values) < length:
        return out
    seed = sum(values[:length]) / length
    out[length - 1] = seed
    alpha = 2.0 / (length + 1.0)
    for i in range(length, len(values)):
        seed = values[i] * alpha + seed * (1.0 - alpha)
        out[i] = seed
    return out


def rsi(values, length=EXHAUSTION_RSI_LENGTH):
    # Wilder RSI: the first average is seeded from `length` real price changes.
    # There is no synthetic zero-change observation at index 0.
    out = [None] * len(values)
    if len(values) <= length:
        return out
    gains = []
    losses = []
    for i in range(1, len(values)):
        delta = values[i] - values[i - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:length]) / length
    avg_loss = sum(losses[:length]) / length

    def to_rsi(g, loss):
        if loss == 0:
            return 100.0 if g > 0 else 50.0
        if g == 0:
            return 0.0
        return 100.0 - (100.0 / (1.0 + g / loss))

    out[length] = to_rsi(avg_gain, avg_loss)
    for i in range(length + 1, len(values)):
        change_index = i - 1
        avg_gain = (avg_gain * (length - 1) + gains[change_index]) / length
        avg_loss = (avg_loss * (length - 1) + losses[change_index]) / length
        out[i] = to_rsi(avg_gain, avg_loss)
    return out


def confirmed_pivots(values, left, right, start, end):
    pivots = []
    for i in range(max(start, left), min(end, len(values) - right)):
        value = values[i]
        if value is None:
            continue
        window = values[i-left:i+right+1]
        if any(x is None for x in window):
            continue
        # Strict on at least one side to avoid flat plateaus producing duplicates.
        if value == max(window) and any(value > x for x in window if x is not None):
            pivots.append(i)
    return pivots


def has_bearish_rsi_divergence(c, rsi_values):
    end = len(c) - EXHAUSTION_PIVOT_RIGHT
    start = max(0, len(c) - EXHAUSTION_DIVERGENCE_LOOKBACK)
    pivots = confirmed_pivots([x.high for x in c], EXHAUSTION_PIVOT_LEFT,
                              EXHAUSTION_PIVOT_RIGHT, start, end)
    if len(pivots) < 2 or pivots[-1] < len(c) - EXHAUSTION_RECENT_PIVOT_BARS - 1:
        return False
    a, b = pivots[-2], pivots[-1]
    return (c[b].high > c[a].high and rsi_values[a] is not None
            and rsi_values[b] is not None and rsi_values[b] < rsi_values[a])


def has_bullish_rsi_divergence(c, rsi_values):
    end = len(c) - EXHAUSTION_PIVOT_RIGHT
    start = max(0, len(c) - EXHAUSTION_DIVERGENCE_LOOKBACK)
    lows = [-x.low for x in c]
    pivots = confirmed_pivots(lows, EXHAUSTION_PIVOT_LEFT,
                              EXHAUSTION_PIVOT_RIGHT, start, end)
    if len(pivots) < 2 or pivots[-1] < len(c) - EXHAUSTION_RECENT_PIVOT_BARS - 1:
        return False
    a, b = pivots[-2], pivots[-1]
    return (c[b].low < c[a].low and rsi_values[a] is not None
            and rsi_values[b] is not None and rsi_values[b] > rsi_values[a])


def late_entry_exhaustion_blocks(direction, candles):
    """Block only when directional RSI divergence AND EMA20 overextension coexist."""
    if len(candles) < max(EXHAUSTION_RSI_LENGTH, EXHAUSTION_EMA_LENGTH,
                         EXHAUSTION_ATR_LENGTH) + EXHAUSTION_PIVOT_LEFT + EXHAUSTION_PIVOT_RIGHT + 2:
        return False
    closes = [x.close for x in candles]
    ema_values = ema(closes, EXHAUSTION_EMA_LENGTH)
    atr_values = rma(true_ranges(candles), EXHAUSTION_ATR_LENGTH)
    rsi_values = rsi(closes, EXHAUSTION_RSI_LENGTH)
    last = len(candles) - 1
    if ema_values[last] is None or atr_values[last] is None or atr_values[last] <= 0:
        return False
    signed_distance = closes[last] - ema_values[last]
    extension = EXHAUSTION_ATR_DISTANCE * atr_values[last]
    if direction == "BUY":
        # Only block an overextended move above EMA20 with bearish divergence.
        return signed_distance >= extension and has_bearish_rsi_divergence(candles, rsi_values)
    if direction == "SELL":
        # Only block an overextended move below EMA20 with bullish divergence.
        return signed_distance <= -extension and has_bullish_rsi_divergence(candles, rsi_values)
    return False


def update_active_order_blocks(active_zones, candle, candle_index):
    """Apply HIGHLOW mitigation only after an OB's creation candle has closed."""
    kept = []
    for ob in active_zones:
        if candle_index <= ob.created_index:
            kept.append(ob)
            continue
        mitigated = (candle.low < ob.bottom) if ob.bias == 1 else (candle.high > ob.top)
        if mitigated:
            ob.active = False
        else:
            kept.append(ob)
    return kept[:100]


def build_order_blocks(c):
    """Build the chronological Internal OB history from closed 5m candles.

    Only Internal OBs are eligible for Scanner 10 confirmation. We retain the
    latest created OB even if it is later mitigated, so the scanner cannot
    silently fall back to an older box when the newest one is no longer active.
    """
    n = len(c)
    atr = rma(true_ranges(c), SMC_OB_ATR_LENGTH)

    # LuxAlgo volatility parsing. Normalize each parsed pair when creating an
    # OB because high-volatility candles intentionally swap parsedHigh/Low.
    parsed_high = []
    parsed_low = []
    for i, candle in enumerate(c):
        high_volatility = atr[i] is not None and (candle.high - candle.low) >= 2.0 * atr[i]
        parsed_high.append(candle.low if high_volatility else candle.high)
        parsed_low.append(candle.high if high_volatility else candle.low)

    highs = [x.high for x in c]
    lows = [x.low for x in c]
    created_blocks = []

    if not SMC_INTERNAL_ENABLED:
        return []

    length = SMC_INTERNAL_LENGTH
    leg = 0  # LuxAlgo BEARISH_LEG initial state
    ph = None
    pl = None
    ph_crossed = True
    pl_crossed = True
    active_zones = []

    for i in range(n):
        center = i - length
        if center >= 0:
            # ta.highest(length)/ta.lowest(length) cover current bar and the
            # preceding length-1 bars; the candidate [length] is excluded.
            window_start = i - length + 1
            new_leg_high = highs[center] > max(highs[window_start:i + 1])
            new_leg_low = lows[center] < min(lows[window_start:i + 1])
            next_leg = 0 if new_leg_high else 1 if new_leg_low else leg
            if next_leg != leg:
                leg = next_leg
                if leg == 0:
                    ph = (center, highs[center])
                    ph_crossed = False
                else:
                    pl = (center, lows[center])
                    pl_crossed = False

        candle = c[i]
        prev_close = c[i - 1].close if i else candle.close

        if ph and not ph_crossed and candle.close > ph[1] and prev_close <= ph[1]:
            ph_crossed = True
            pivot_index = ph[0]
            if pivot_index < i:
                j = min(range(pivot_index, i), key=lambda k: parsed_low[k])
                top = max(parsed_high[j], parsed_low[j])
                bottom = min(parsed_high[j], parsed_low[j])
                ob = OrderBlock(top, bottom, 1, j, i, True)
                active_zones.insert(0, ob)
                created_blocks.append(ob)

        if pl and not pl_crossed and candle.close < pl[1] and prev_close >= pl[1]:
            pl_crossed = True
            pivot_index = pl[0]
            if pivot_index < i:
                j = max(range(pivot_index, i), key=lambda k: parsed_high[k])
                top = max(parsed_high[j], parsed_low[j])
                bottom = min(parsed_high[j], parsed_low[j])
                ob = OrderBlock(top, bottom, -1, j, i, True)
                active_zones.insert(0, ob)
                created_blocks.append(ob)

        # LuxAlgo HIGHLOW mitigation. Keep history but mark mitigated OBs
        # inactive, so a later signal cannot fall back to an older OB.
        active_zones = update_active_order_blocks(active_zones, candle, i)

    # The latest-created box is always retained, including its active status.
    return [("internal", ob) for ob in created_blocks[-100:]]


def latest_internal_order_block(blocks):
    """Return only the newest-created Internal OB; never fall back to older OBs."""
    internal = [zone for family, zone in blocks if family == "internal"]
    if not internal:
        return None
    newest_index = max(zone.created_index for zone in internal)
    newest = [zone for zone in internal if zone.created_index == newest_index]
    if len({zone.bias for zone in newest}) != 1:
        return None
    return newest[0]


def is_valid_active_ob(ob):
    """True only for a well-formed, currently active Internal OB."""
    return bool(
        ob is not None
        and ob.active
        and ob.bias in (1, -1)
        and math.isfinite(ob.top)
        and math.isfinite(ob.bottom)
        and ob.top > ob.bottom
        and ob.created_index >= 0
    )


def ob_touched_by_six_candles(ob, candles):
    """Require exact overlap with this OB in the latest six closed bars.

    Only bars strictly after the OB's creation/confirmation close are eligible;
    earlier candles and contacts with any other OB/FVG are ignored.
    """
    start = max(0, len(candles) - 6, ob.created_index + 1)
    for candle in candles[start:]:
        if candle.high >= ob.bottom and candle.low <= ob.top:
            return True
    return False


def smc_confirm(direction, blocks, candles):
    """Confirm against the newest Internal OB only, including its active state."""
    ob = latest_internal_order_block(blocks)
    if not is_valid_active_ob(ob) or not candles:
        return False
    wanted = 1 if direction == "BUY" else -1
    if ob.bias != wanted or not ob_touched_by_six_candles(ob, candles):
        return False
    last_close = candles[-1].close
    if direction == "BUY":
        return last_close > ob.top
    return last_close < ob.bottom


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



def same_direction_cooldown_passes(last_signal_time, current_candle_time):
    """Allow a same-direction repeat only from bar T+7 onward."""
    if last_signal_time is None:
        return True
    try:
        bars_since = (int(current_candle_time) - int(last_signal_time)) // INTERVAL
    except (TypeError, ValueError):
        return True
    return bars_since > COOLDOWN_BARS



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


def is_btc_usd_contract(symbol):
    """Identify BTC/USD Futures contracts, which are not altcoins."""
    normalized = str(symbol).upper()
    return "_XBTUSD" in normalized


def top_mover_universe(symbols, changes, count=TOP_MOVERS_COUNT):
    """Rank tradable altcoin Futures contracts by valid 24h percentage change.

    BTC/USD contracts are excluded: the top-10 filter applies to altcoins only.
    Contracts with missing/invalid 24h change are excluded individually; they
    never invalidate the remaining market ranking.
    """
    candidates = [symbol for symbol in symbols if not is_btc_usd_contract(symbol)]
    valid = [(symbol, changes.get(symbol)) for symbol in candidates
             if changes.get(symbol) is not None and math.isfinite(changes.get(symbol))]
    missing = sorted(set(candidates) - {symbol for symbol, _ in valid})
    ranked = sorted(valid, key=lambda item: item[1])
    sell_symbols = {symbol for symbol, _ in ranked[:count]}
    buy_symbols = {symbol for symbol, _ in ranked[-count:]}
    return buy_symbols, sell_symbols, missing


def filter_top_mover_signals(results, buy_symbols, sell_symbols):
    selected = []
    excluded = []
    for item in results:
        allowed = buy_symbols if item.get("direction") == "BUY" else sell_symbols
        if item.get("symbol") in allowed:
            selected.append(item)
        else:
            excluded.append(item.get("symbol", "UNKNOWN"))
    return selected, sorted(set(excluded))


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

    # Telegram message limit is 4096 characters. Keep a safety margin and
    # split exceptionally long lines as well as normal line boundaries.
    safe_lines = []
    for original_line in text.splitlines():
        line = original_line
        if not line:
            safe_lines.append("")
            continue
        while len(line) > 3900:
            safe_lines.append(line[:3900])
            line = line[3900:]
        safe_lines.append(line)

    chunks=[]; current=""
    for line in safe_lines:
        candidate=(current+"\n"+line) if current else line
        if len(candidate)>3900 and current:
            chunks.append(current); current=line
        else:
            current=candidate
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
    is_btc = (symbol.upper() == "PF_XBTUSD")

    # BTC context is collected on every scan. Other symbols only rebuild SMC
    # structures after a non-conflicting SQZMOM direction is found.
    if is_btc or direction:
        blocks = build_order_blocks(c)
        latest_ob = latest_internal_order_block(blocks)
    else:
        blocks = []
        latest_ob = None

    btc_context = None
    if is_btc:
        # BTC 15m context is independent from the BTC 5m signal engine and
        # from every other contract. A context failure must not discard BTC's
        # already-computed 5m result or abort the market scan.
        try:
            btc15 = fetch_candles(symbol, BTC_CONTEXT_TF, BTC_CONTEXT_INTERVAL)
            _, btc15_colors = sqzmom(btc15)
            btc15_blocks = build_order_blocks(btc15)
            btc15_ob = latest_internal_order_block(btc15_blocks)
            btc_ob_valid = is_valid_active_ob(btc15_ob)
            btc_context = {
                "ob_bias": btc15_ob.bias if btc_ob_valid else None,
                "ob_valid": btc_ob_valid,
                "ob_color_bias": btc15_ob.bias if btc15_ob is not None else None,
                "ob_active": bool(btc15_ob and btc15_ob.active),
                "ob_created_time": btc15[btc15_ob.created_index].time if btc15_ob is not None else None,
                "ob_top": btc15_ob.top if btc15_ob is not None else None,
                "ob_bottom": btc15_ob.bottom if btc15_ob is not None else None,
                "sqzmom_color": btc15_colors[-1],
                "candle_time": btc15[-1].time,
            }
        except Exception as exc:
            LOG.error("BTC 15m context unavailable; 5m scan remains independent: %s", exc)
            btc_context = {"ob_bias": None, "ob_valid": False,
                           "ob_color_bias": None, "ob_active": False,
                           "sqzmom_color": None, "context_error": str(exc)}

    signal = None
    if direction and smc_confirm(direction, blocks, c):
        if late_entry_exhaustion_blocks(direction, c):
            LOG.info("%s %s blocked by late-entry exhaustion filter", symbol, direction)
            return {"signal": None, "btc_context": btc_context}
        signal = {
            "symbol": symbol,
            "direction": direction,
            "matches": matches,
            "change1h": change_1h(c),
            "ob_bias": latest_ob.bias if latest_ob is not None and latest_ob.active else None,
            "candle_time": c[-1].time,
        }
    return {"signal": signal, "btc_context": btc_context}


def bias_label(value):
    if value==1:return "🟢 BULLISH"
    if value==-1:return "🔴 BEARISH"
    return "⚪ N/A"


def filter_report_signals(results, btc_context):
    """Filter only the final report by the latest BTC Internal OB color.

    This deliberately does not participate in SQZMOM/SMC signal generation,
    confirmation, or collection. Signals opposite to BTC's latest Internal OB
    remain generated; they are simply omitted from this report.
    """
    context = btc_context or {}
    btc_bias = context.get("ob_bias")
    # Require explicit validity as well as a recognized direction. A missing,
    # mitigated, malformed, or ambiguous latest BTC OB suppresses the report.
    if context.get("ob_valid") is not True or btc_bias not in (1, -1):
        return []
    wanted_direction = "BUY" if btc_bias == 1 else "SELL"
    return [item for item in results if item.get("direction") == wanted_direction]


def make_report(results,changes,btc_context=None,scan_failures=None,missing_changes=None,top10_excluded=None):
    buys=[x for x in results if x["direction"]=="BUY"]
    sells=[x for x in results if x["direction"]=="SELL"]
    buys.sort(key=lambda x:(changes.get(x["symbol"]) is None, -(changes.get(x["symbol"]) or 0)))
    sells.sort(key=lambda x:(changes.get(x["symbol"]) is None, changes.get(x["symbol"]) or 0))
    groups=[("BUY",buys),("SELL",sells)]
    if len(sells)>len(buys): groups.reverse()

    context = btc_context or {}
    color=context.get("sqzmom_color")
    color_text=f"{COLORS.get(color, '⚪')} {color}" if color else "⚪ N/A"
    ob_bias = context.get("ob_color_bias")
    ob_state = "ACTIVE" if context.get("ob_active") else ("MITIGATED/INACTIVE" if ob_bias in (1, -1) else "N/A")
    ob_time = context.get("ob_created_time")
    ob_time_text = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ob_time / 1000)) if ob_time else "N/A"
    ob_zone = (f"{context['ob_bottom']:.8g}–{context['ob_top']:.8g}"
               if context.get("ob_top") is not None and context.get("ob_bottom") is not None else "N/A")
    lines=[f"{VERSION} | Kraken Futures | 5m signals",
           f"BTC 15m STATUS | Latest formed/closed Internal OB: {bias_label(ob_bias)} ({ob_state}) | Created: {ob_time_text} | Zone: {ob_zone} | Latest SQZMOM bar: {color_text}",
           f"Top movers filter: BUY top {TOP_MOVERS_COUNT} 24h gainers | SELL top {TOP_MOVERS_COUNT} 24h losers",
           f"Confirmed & eligible signals: {len(results)} | BUY: {len(buys)} | SELL: {len(sells)}"]
    scan_failures = scan_failures or []
    missing_changes = missing_changes or []
    top10_excluded = top10_excluded or []
    if scan_failures:
        lines.append(f"Skipped contracts (candle/indicator errors): {len(scan_failures)}")
        lines.append("Skipped: " + ", ".join(sorted(set(scan_failures))))
    if missing_changes:
        lines.append(f"Excluded contracts (missing/invalid 24h change): {len(missing_changes)}")
        lines.append("Missing 24h: " + ", ".join(missing_changes))
    if top10_excluded:
        lines.append(f"Signals excluded by top-10 direction filter: {len(top10_excluded)}")
        lines.append("Outside top-10: " + ", ".join(top10_excluded))
    for direction,items in groups:
        if not items:continue
        lines.append("")
        lines.append(f"{'🟢' if direction=='BUY' else '🔴'} {direction} ({len(items)})")
        for x in items:
            lines.append(f"{x['symbol']} | 24h {fmt(changes.get(x['symbol']))} | 1h {fmt(x['change1h'])} | Latest OB: {bias_label(x['ob_bias'])}")
    return "\n".join(lines)


def run():
    symbols = get_instruments()
    if not symbols:
        raise RuntimeError("Kraken returned no tradable Futures symbols")
    LOG.info("Scanning %d Futures symbols on closed 5m candles", len(symbols))
    results, failures = [], []
    btc_context = None
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(evaluate_symbol, symbol): symbol for symbol in symbols}
        for future in as_completed(futs):
            symbol = futs[future]
            try:
                item = future.result()
                if item.get("btc_context") is not None:
                    btc_context = item["btc_context"]
                if item.get("signal") is not None:
                    results.append(item["signal"])
            except Exception as exc:
                failures.append((symbol, str(exc)))
                LOG.warning("%s skipped: %s", symbol, exc)

    # A bad contract is isolated. Never suppress the whole market merely
    # because the failure percentage crossed an arbitrary threshold.
    failed_symbols = sorted(symbol for symbol, _ in failures)
    LOG.info("Scan completed: %d/%d contracts successful; %d skipped",
             len(symbols) - len(failures), len(symbols), len(failures))

    # BTC 15m context is required only for the final direction filter. Its
    # absence is reported explicitly and does not stop collection of altcoins.
    if btc_context is None:
        LOG.error("BTC contract/context was not returned by the scan")
    elif btc_context.get("ob_valid") is not True:
        LOG.warning("BTC 15m latest Internal OB is unavailable/invalid; final report direction filter cannot be applied")

    changes = ticker_map()
    buy_symbols, sell_symbols, missing_changes = top_mover_universe(symbols, changes)
    LOG.info("24h ranking: BUY candidates=%d, SELL candidates=%d, contracts missing 24h change=%d",
             len(buy_symbols), len(sell_symbols), len(missing_changes))

    state = load_state()
    fresh = []
    for item in results:
        key = f"{item['symbol']}:{item['direction']}"
        last_time = state.get(key)
        if last_time is None or same_direction_cooldown_passes(last_time, item["candle_time"]):
            fresh.append(item)
    if not fresh:
        LOG.info("No fresh confirmed signals")
        return 0

    mover_signals, outside_top10 = filter_top_mover_signals(fresh, buy_symbols, sell_symbols)
    LOG.info("Top-10 filter excluded %d signaled contracts outside the relevant 24h ranking: %s",
             len(outside_top10), ", ".join(outside_top10) if outside_top10 else "none")
    if not mover_signals:
        LOG.info("No fresh signals belong to the top-10 24h movers in their signal direction")
        return 0

    report_signals = filter_report_signals(mover_signals, btc_context)
    if not report_signals:
        LOG.info("No top-10 signals match the latest valid BTC 15m Internal OB direction; report suppressed")
        return 0

    report = make_report(report_signals, changes, btc_context,
                         scan_failures=failed_symbols,
                         missing_changes=missing_changes,
                         top10_excluded=outside_top10)
    if not telegram(report):
        LOG.error("Report was not confirmed delivered; leaving duplicate-prevention state unchanged")
        return 0

    for item in report_signals:
        state[f"{item['symbol']}:{item['direction']}"] = item["candle_time"]
    try:
        save_state(state)
    except Exception:
        LOG.exception("Could not save duplicate-prevention state")
    return 0


def self_test():
    # Top-10 rankings use all valid contracts; one missing change excludes only itself.
    universe = [f"PF_TEST{i:02d}" for i in range(15)]
    changes_test = {symbol: float(i - 7) for i, symbol in enumerate(universe)}
    changes_test.pop("PF_TEST04")
    buy_top, sell_top, missing = top_mover_universe(universe, changes_test)
    assert "PF_TEST04" in missing
    assert "PF_TEST14" in buy_top and "PF_TEST00" in sell_top
    assert "PF_TEST04" not in buy_top and "PF_TEST04" not in sell_top
    btc_buy, btc_sell, btc_missing = top_mover_universe(
        ["PF_XBTUSD", "PI_XBTUSD", "PF_ALT1", "PF_ALT2"],
        {"PF_XBTUSD": 99.0, "PI_XBTUSD": -99.0, "PF_ALT1": 2.0, "PF_ALT2": -2.0},
        count=1)
    assert btc_buy == {"PF_ALT1"} and btc_sell == {"PF_ALT2"}
    assert not btc_missing
    assert is_btc_usd_contract("PF_XBTUSD") and is_btc_usd_contract("PI_XBTUSD")
    assert not is_btc_usd_contract("PF_ETHXBT")
    chosen, excluded = filter_top_mover_signals(
        [{"symbol":"PF_TEST14", "direction":"BUY"},
         {"symbol":"PF_TEST00", "direction":"SELL"},
         {"symbol":"PF_TEST01", "direction":"BUY"}], buy_top, sell_top)
    assert len(chosen) == 2 and excluded == ["PF_TEST01"]
    assert TOP_MOVERS_COUNT == 10
    # Each of the four Scanner 7.3 rules is found at candidate positions 3-6.
    assert scan_six_candle_sqzmom(["LIGHT_RED", "DARK_RED", "DARK_RED", "DARK_GREEN", "DARK_GREEN", "DARK_GREEN"])[0] == "BUY"
    assert scan_six_candle_sqzmom(["DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN", "DARK_RED", "DARK_RED", "DARK_RED"])[0] == "BUY"
    assert scan_six_candle_sqzmom(["LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN", "DARK_RED", "DARK_RED", "DARK_RED"])[0] == "SELL"
    assert scan_six_candle_sqzmom(["DARK_RED", "LIGHT_RED", "LIGHT_RED", "DARK_GREEN", "DARK_GREEN", "DARK_GREEN"])[0] == "SELL"

    # Contradictory BUY and SELL matches anywhere in the six bars reject all.
    mixed = ["LIGHT_RED", "DARK_RED", "DARK_RED", "LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"]
    assert scan_six_candle_sqzmom(mixed)[0] is None
    assert scan_six_candle_sqzmom(["DARK_GREEN"] * 6)[0] is None

    # Only the newest Internal OB is eligible; Swing boxes are ignored.
    old_internal = OrderBlock(2.0, 1.0, 1, 0, 1, True)
    newest_internal = OrderBlock(4.0, 3.0, 1, 0, 4, True)
    newer_swing = OrderBlock(8.0, 7.0, -1, 0, 5, True)
    blocks = [("internal", old_internal), ("internal", newest_internal),
              ("swing", newer_swing)]
    assert latest_internal_order_block(blocks) is newest_internal

    # Wick-only touch is valid, but only after the selected OB has formed.
    touched = [Candle(i * INTERVAL, 3.5, 4.4, 2.9, 4.2) for i in range(10)]
    assert smc_confirm("BUY", [("internal", OrderBlock(4.0, 3.0, 1, 0, 3, True))], touched)
    untouched = [Candle(i * INTERVAL, 5.0, 5.2, 4.8, 5.1) for i in range(10)]
    assert not smc_confirm("BUY", [("internal", OrderBlock(4.0, 3.0, 1, 0, 3, True))], untouched)

    # Touch 15 candles ago is invalid, even when the latest candle closes beyond the OB.
    old_touch = [Candle(i * INTERVAL, 5.0, 5.2, 4.8, 5.1) for i in range(20)]
    old_touch[2] = Candle(2 * INTERVAL, 3.5, 4.2, 2.9, 3.8)
    assert not smc_confirm("BUY", [("internal", OrderBlock(4.0, 3.0, 1, 0, 0, True))], old_touch)

    # The OB creation/confirmation candle itself cannot count as its touch.
    creation_bar_only = [Candle(i * INTERVAL, 5.0, 5.2, 4.8, 5.1) for i in range(10)]
    creation_bar_only[9] = Candle(9 * INTERVAL, 3.5, 4.2, 2.9, 3.8)
    assert not ob_touched_by_six_candles(OrderBlock(4.0, 3.0, 1, 0, 9, True), creation_bar_only)
    assert not smc_confirm("BUY", [("internal", OrderBlock(4.0, 3.0, 1, 0, 9, True))], creation_bar_only)

    # A contact before the OB's creation close cannot qualify.
    before_creation = [Candle(i * INTERVAL, 3.5, 4.2, 2.9, 3.8) for i in range(10)]
    assert not smc_confirm("BUY", [("internal", OrderBlock(4.0, 3.0, 1, 0, 9, True))], before_creation)

    # An older touched OB cannot validate the newest untouched OB.
    latest_not_touched = [("internal", OrderBlock(2.0, 1.0, 1, 0, 1, True)),
                          ("internal", OrderBlock(4.0, 3.0, 1, 0, 4, True))]
    old_box_touch_only = [Candle(i * INTERVAL, 5.0, 5.2, 4.8, 5.1) for i in range(10)]
    old_box_touch_only[6] = Candle(6 * INTERVAL, 1.5, 2.1, 0.9, 1.8)
    old_box_touch_only[-1] = Candle(9 * INTERVAL, 4.1, 4.4, 4.05, 4.2)
    assert not smc_confirm("BUY", latest_not_touched, old_box_touch_only)

    # If the newest OB is mitigated, do not fall back to an older active OB.
    newest_inactive = [("internal", OrderBlock(2.0, 1.0, 1, 0, 1, True)),
                       ("internal", OrderBlock(4.0, 3.0, 1, 0, 4, False))]
    assert not smc_confirm("BUY", newest_inactive, touched)
    assert not is_valid_active_ob(newest_inactive[-1][1])
    assert is_valid_active_ob(newest_internal)

    # Reversed parsed bounds are normalized when an OB is created.
    parsed_a, parsed_b = 1.0, 2.0
    normalized = OrderBlock(max(parsed_a, parsed_b), min(parsed_a, parsed_b), 1, 0, 1)
    assert normalized.top == 2.0 and normalized.bottom == 1.0
    assert SMC_INTERNAL_ENABLED and not SMC_SWING_ENABLED

    sample = [Candle(i * INTERVAL, 100 + i * .1, 101 + i * .1,
                     99 + i * .1, 100.5 + i * .1) for i in range(500)]
    _, cols = sqzmom(sample)
    assert len(cols) == 500 and cols[-1] is not None
    # BTC 15m OB color filters only the final report list, not generated signals.
    report_candidates = [{"symbol":"PF_A", "direction":"BUY"},
                         {"symbol":"PF_B", "direction":"SELL"}]
    assert filter_report_signals(report_candidates, {"ob_bias":1, "ob_valid":True}) == [report_candidates[0]]
    assert filter_report_signals(report_candidates, {"ob_bias":-1, "ob_valid":True}) == [report_candidates[1]]
    assert filter_report_signals(report_candidates, {"ob_bias":1, "ob_valid":False}) == []
    assert filter_report_signals(report_candidates, {"ob_bias":None, "ob_valid":False}) == []
    assert filter_report_signals(report_candidates, {"ob_bias":1}) == []

    # Exhaustion filter uses closed-candle RSI/EMA/ATR and requires divergence plus extension.
    assert EXHAUSTION_RSI_LENGTH == 14 and EXHAUSTION_EMA_LENGTH == 20
    assert EXHAUSTION_ATR_DISTANCE == 1.5
    assert all(v is None for v in ema([1.0, 2.0], 20))
    rising = [float(i) for i in range(40)]
    rising_rsi = rsi(rising, 14)
    assert rising_rsi[13] is None and rising_rsi[14] == 100.0
    assert rising_rsi[-1] == 100.0
    # Confirmed bearish/bullish RSI divergence must be direction-specific.
    div_candles = [Candle(i * INTERVAL, 10.0, 10.5, 9.5, 10.0) for i in range(40)]
    div_candles[27] = Candle(27 * INTERVAL, 10.0, 11.0, 9.5, 10.0)
    div_candles[34] = Candle(34 * INTERVAL, 10.0, 12.0, 9.5, 10.0)
    bearish_rsi = [50.0] * 40
    bearish_rsi[27], bearish_rsi[34] = 70.0, 60.0
    assert has_bearish_rsi_divergence(div_candles, bearish_rsi)
    bullish_candles = [Candle(i * INTERVAL, 10.0, 10.5, 9.5, 10.0) for i in range(40)]
    bullish_candles[27] = Candle(27 * INTERVAL, 10.0, 10.5, 9.0, 10.0)
    bullish_candles[34] = Candle(34 * INTERVAL, 10.0, 10.5, 8.0, 10.0)
    bullish_rsi = [50.0] * 40
    bullish_rsi[27], bullish_rsi[34] = 30.0, 40.0
    assert has_bullish_rsi_divergence(bullish_candles, bullish_rsi)
    # No divergence/extension in a steady trend: do not block a valid signal.
    steady = [Candle(i * INTERVAL, 100+i*.1, 100.2+i*.1,
                     99.8+i*.1, 100.1+i*.1) for i in range(100)]
    assert not late_entry_exhaustion_blocks("BUY", steady)

    # Telegram chunk construction never exceeds the 3900-character safety cap,
    # including a single oversized line.
    oversized = "X" * 8500
    safe_lines = []
    line = oversized
    while len(line) > 3900:
        safe_lines.append(line[:3900]); line = line[3900:]
    safe_lines.append(line)
    chunks=[]; current=""
    for part in safe_lines:
        candidate=(current+"\n"+part) if current else part
        if len(candidate)>3900 and current:
            chunks.append(current); current=part
        else:
            current=candidate
    if current: chunks.append(current)
    assert "".join(chunks) == oversized
    assert all(len(chunk) <= 3900 for chunk in chunks)

    assert COOLDOWN_BARS == 6
    t0 = 100 * INTERVAL
    assert not same_direction_cooldown_passes(t0, t0)
    assert not same_direction_cooldown_passes(t0, t0 + 6 * INTERVAL)
    assert same_direction_cooldown_passes(t0, t0 + 7 * INTERVAL)
    # A newly-created OB is not mitigated by its own confirmation candle.
    creation_only = [OrderBlock(4.0, 3.0, 1, 0, 5, True)]
    creation_candle = Candle(5 * INTERVAL, 3.5, 4.2, 2.9, 4.1)
    assert update_active_order_blocks(creation_only, creation_candle, 5) == creation_only
    assert creation_only[0].active
    # A later candle that breaches the bullish OB invalidates it.
    later_breach = Candle(6 * INTERVAL, 2.8, 3.2, 2.7, 3.0)
    assert update_active_order_blocks(creation_only, later_breach, 6) == []
    assert not creation_only[0].active

    blocks = build_order_blocks(sample)
    assert isinstance(blocks, list)
    assert all(family == "internal" for family, _ in blocks)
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
