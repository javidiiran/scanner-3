"""Scanner 3 — shared signal engine with Futures baskets and Spot+Futures discovery.

Engine 1 scans independent daily-mover and ADX+ER baskets in both directions.
Engine 2 hunts daily-aligned multi-day trend starts after a fresh 1h wave/rest.
Both engines use a weighted, closed-candle entry score: 15m trend context (45)
and 5m timing/trigger (55), with a 70/100 minimum. Technical Rating is a
small supporting bonus, never a mandatory gate. Engine 2 then uses 1m for
final timing. BTC and XAUT remain permanently monitored. Report numbering
uses Asia/Tehran.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
import tempfile
import fcntl
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Kraken Futures endpoints and scanner settings
# ---------------------------------------------------------------------------
BASE_URL = "https://futures.kraken.com"
CHARTS_URL = f"{BASE_URL}/api/charts/v1"
INSTRUMENTS_URL = f"{BASE_URL}/derivatives/api/v3/instruments"
TICKERS_URL = f"{BASE_URL}/derivatives/api/v3/tickers"
SQZ_TIMEFRAME = "5m"
TF_15M = "15m"
SQZ_INTERVAL_MS = 5 * 60 * 1000
INTERVAL_15M_MS = 15 * 60 * 1000
MACD_TIMEFRAME = "1h"
MACD_INTERVAL_MS = 60 * 60 * 1000
XAUT_SYMBOL = "PF_XAUTUSD"
IMPULSE_LENGTH = 34
IMPULSE_SIGNAL_LENGTH = 9
CANDLE_LIMIT = 500
WORKERS = max(2, min(20, int(os.getenv("SCAN_WORKERS", "10"))))
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
# New key isolates this version from earlier FVG-based Scanner 7 state.
STATE_KEY = "scanner3_independent_dual_engine_v1"

# LazyBear SQZMOM source inputs. Histogram val uses KC length 20; the other
# inputs are retained here to document the exact source defaults.
BB_LENGTH = 20
BB_MULT = 2.0
KC_LENGTH = 20
KC_MULT = 1.5
USE_TRUE_RANGE = True


# ADX confirmation: standard Wilder DMI/ADX must exceed 20 on both 5m and 15m.
ADX_LENGTH = 14
ADX_MINIMUM = 20.0  # Signals require ADX strictly greater than 20.
DAILY_STRENGTH_LENGTH = 14
DAILY_INTERVAL_MS = 24 * 60 * 60 * 1000
SIGNAL_COOLDOWN_MS = 60 * 60 * 1000  # Per-symbol, shared BUY/SELL cooldown.

from zoneinfo import ZoneInfo

REPORT_TIMEZONE = ZoneInfo("Asia/Tehran")
PENDING_15M_MS = 30 * 60 * 1000
PENDING_RSI_MS = 60 * 60 * 1000
PENDING_FINAL_IMPULSE_MS = 60 * 60 * 1000
PENDING_TECHNICAL_RATINGS_MS = 30 * 60 * 1000
INTERVAL_1M_MS = 60 * 1000
INTERVAL_1H_MS = 60 * 60 * 1000

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S UTC",
)
LOG = logging.getLogger("scanner3")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Scanner7.97-BTC-Impulse-MACD-Gates/1.0", "Accept": "application/json"})


@dataclass(frozen=True)
class Candle:
    time: int  # open timestamp in milliseconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def request_json(url: str, params: dict | None = None, attempts: int = 4) -> dict:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = SESSION.get(url, params=params, timeout=25)
            if response.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {response.status_code}")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("Kraken returned a non-object JSON payload")
            if payload.get("result") == "error":
                raise RuntimeError(str(payload))
            return payload
        except Exception as exc:  # retry transient API/network failures
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.0 + attempt * 1.5)
    raise RuntimeError(f"Request failed: {url}: {last_error}")


def get_instruments() -> list[dict]:
    payload = request_json(INSTRUMENTS_URL)
    instruments = payload.get("instruments", [])
    accepted_types = {"futures_inverse", "futures_vanilla", "flexible_futures"}
    result: list[dict] = []
    for item in instruments:
        symbol = str(item.get("symbol", "")).upper()
        kind = str(item.get("type", "")).lower()
        if not symbol or kind not in accepted_types:
            continue
        if item.get("tradeable") is False or item.get("suspended") is True:
            continue
        result.append(item)
    if not result:
        raise RuntimeError("Kraken returned no tradable Futures instruments")
    return result


def get_tickers() -> dict[str, dict]:
    payload = request_json(TICKERS_URL)
    return {
        str(row.get("symbol", "")).upper(): row
        for row in payload.get("tickers", [])
        if row.get("symbol")
    }


def pick_btc_symbol(instruments: list[dict]) -> str:
    symbols = {str(row.get("symbol", "")).upper() for row in instruments}
    for candidate in ("PF_XBTUSD", "PI_XBTUSD", "FI_XBTUSD", "FF_XBTUSD", "PF_BTCUSD", "PI_BTCUSD"):
        if candidate in symbols:
            return candidate
    candidates = sorted(s for s in symbols if "XBT" in s or "BTC" in s)
    if not candidates:
        raise RuntimeError("Could not identify a BTC futures contract on Kraken")
    return candidates[0]


def _timestamp_ms(value: Any) -> int:
    stamp = int(float(value))
    # Kraken chart timestamps are normally milliseconds; tolerate seconds.
    return stamp * 1000 if stamp < 100_000_000_000 else stamp


SPOT_BASE_URL = "https://api.kraken.com/0"
SPOT_ASSET_PAIRS_URL = f"{SPOT_BASE_URL}/public/AssetPairs"
SPOT_TICKER_URL = f"{SPOT_BASE_URL}/public/Ticker"
SPOT_OHLC_URL = f"{SPOT_BASE_URL}/public/OHLC"
SPOT_INTERVALS = {"1m":1,"5m":5,"15m":15,"30m":30,"1h":60,"4h":240,"1d":1440}

def get_spot_instruments() -> list[dict]:
    """Return tradable USD/USDT/USDC spot pairs, namespaced to avoid Futures collisions."""
    payload = request_json(SPOT_ASSET_PAIRS_URL)
    result = payload.get("result", {})
    rows = []
    for key, item in result.items():
        wsname = str(item.get("wsname") or "")
        altname = str(item.get("altname") or key)
        quote = str(item.get("quote") or "").upper()
        if not wsname or not altname or ".d" in altname.lower():
            continue
        if not (quote.endswith("USD") or quote.endswith("USDT") or quote.endswith("USDC")):
            continue
        if item.get("status") not in (None, "online"):
            continue
        rows.append({"symbol":f"SPOT:{altname}","pair":wsname,"altname":altname,
                     "asset_pair_key":key,"base":item.get("base"),"quote":quote,
                     "status":item.get("status","online")})
    return rows

def get_spot_tickers(instruments: list[dict]) -> dict[str, dict]:
    """Fetch spot ticker snapshots and normalize their 24h change for shared ranking."""
    payload = request_json(SPOT_TICKER_URL)
    raw = payload.get("result", {})
    out = {}
    for item in instruments:
        key = str(item.get("asset_pair_key") or "")
        row = raw.get(key)
        if not row:
            alt = str(item.get("altname") or "")
            row = next((v for k,v in raw.items() if k == alt), None)
        if not row:
            continue
        last = None
        try:
            last = float(row.get("c",[0])[0])
            # Kraken's ticker "o" is the UTC-day open, not a rolling 24h open.
            # The exact rolling 24h change is calculated from closed 1h candles.
        except (TypeError,ValueError,IndexError):
            pass
        try:
            volume_24h = float(row.get("v",[0,0])[1] or 0)
        except (TypeError,ValueError,IndexError):
            volume_24h = 0.0
        out[item["symbol"]] = {"change24h":None,"last":last,
                               "volume24h":volume_24h,"market":"spot",
                               "pair":item.get("pair")}
    return out

def fetch_candles(symbol: str, timeframe: str, interval_ms: int) -> list[Candle]:
    if str(symbol).upper().startswith("SPOT:"):
        pair = str(symbol).split(":",1)[1]
        interval = SPOT_INTERVALS.get(timeframe)
        if interval is None:
            raise ValueError(f"Unsupported Kraken Spot timeframe: {timeframe}")
        payload = request_json(SPOT_OHLC_URL, params={"pair":pair,"interval":interval})
        result = payload.get("result", {})
        rows = next((v for k,v in result.items() if k != "last" and isinstance(v,list)), [])
        unique = {}
        now_ms = int(time.time()*1000)
        for row in rows:
            try:
                candle = Candle(time=int(float(row[0]))*1000,open=float(row[1]),
                    high=float(row[2]),low=float(row[3]),close=float(row[4]),volume=float(row[6]))
                if candle.high < max(candle.open,candle.close,candle.low) or candle.low > min(candle.open,candle.close,candle.high):
                    continue
                if candle.time+interval_ms <= now_ms:
                    unique[candle.time]=candle
            except (TypeError,ValueError,IndexError,OverflowError):
                continue
        return [unique[k] for k in sorted(unique)]
    url = f"{CHARTS_URL}/trade/{symbol}/{timeframe}"
    payload = request_json(url, params={"count": CANDLE_LIMIT})
    now_ms = int(time.time() * 1000)
    unique: dict[int, Candle] = {}
    for row in payload.get("candles", []):
        try:
            candle = Candle(
                time=_timestamp_ms(row["time"]),
                open=float(row["open"]), high=float(row["high"]),
                low=float(row["low"]), close=float(row["close"]),
                volume=float(row.get("volume", 0) or 0),
            )
            if not all(math.isfinite(v) for v in (candle.open, candle.high, candle.low, candle.close)):
                continue
            if candle.high < max(candle.open, candle.close, candle.low):
                continue
            if candle.low > min(candle.open, candle.close, candle.high):
                continue
            if candle.time + interval_ms <= now_ms:
                unique[candle.time] = candle
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return [unique[key] for key in sorted(unique)]


def candle_is_stale(candle: Candle, interval_ms: int, now_ms: int | None = None) -> bool:
    """Allow at most one full bar of lag; reject future or older candles."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    expected_latest_open = (now_ms // interval_ms) * interval_ms - interval_ms
    lag_ms = expected_latest_open - candle.time
    return lag_ms < 0 or lag_ms > interval_ms


# ---------------------------------------------------------------------------
# SQZMOM_LB: exact LazyBear histogram `val` and bcolor semantics
# ---------------------------------------------------------------------------
def sma(values: list[float | None], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(length - 1, len(values)):
        window = values[i - length + 1:i + 1]
        if all(value is not None for value in window):
            out[i] = sum(float(value) for value in window) / length
    return out


def rolling_extreme(values: list[float], length: int, highest: bool) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    fn = max if highest else min
    for i in range(length - 1, len(values)):
        out[i] = fn(values[i - length + 1:i + 1])
    return out


def linreg_endpoint(values: list[float | None], length: int) -> list[float | None]:
    """Equivalent to Pine linreg(source, length, 0)."""
    out: list[float | None] = [None] * len(values)
    x_mean = (length - 1) / 2.0
    denominator = sum((x - x_mean) ** 2 for x in range(length))
    for i in range(length - 1, len(values)):
        window = values[i - length + 1:i + 1]
        if any(value is None for value in window):
            continue
        y_mean = sum(float(value) for value in window) / length
        slope = sum((x - x_mean) * (float(window[x]) - y_mean) for x in range(length)) / denominator
        out[i] = y_mean + slope * (length - 1 - x_mean)
    return out


def sqzmom_histogram(candles: list[Candle]) -> list[float | None]:
    """LazyBear: linreg(close - avg(avg(highest, lowest), sma(close)), 20, 0)."""
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    closes: list[float | None] = [c.close for c in candles]
    highest = rolling_extreme(highs, KC_LENGTH, True)
    lowest = rolling_extreme(lows, KC_LENGTH, False)
    close_average = sma(closes, KC_LENGTH)
    source: list[float | None] = [None] * len(candles)
    for i in range(len(candles)):
        if highest[i] is None or lowest[i] is None or close_average[i] is None:
            continue
        mid_hl = (float(highest[i]) + float(lowest[i])) / 2.0
        source[i] = closes[i] - ((mid_hl + float(close_average[i])) / 2.0)
    return linreg_endpoint(source, KC_LENGTH)


def histogram_color(value: float, previous: float) -> str:
    # Pine: val>0 ? (val>nz(val[1]) ? lime : green)
    #                 : (val<nz(val[1]) ? red : maroon)
    if value > 0.0:
        return "LIGHT_GREEN" if value > previous else "DARK_GREEN"
    return "LIGHT_RED" if value < previous else "DARK_RED"


def histogram_colors(histogram: list[float | None]) -> list[str | None]:
    colors: list[str | None] = [None] * len(histogram)
    for i, value in enumerate(histogram):
        if value is None:
            continue
        previous = histogram[i - 1] if i > 0 else None
        colors[i] = histogram_color(float(value), 0.0 if previous is None else float(previous))
    return colors


def sqzmom_direction_from_colors(last_three: list[str | None]) -> str | None:
    """Scanner 7.3 rule: latest closed color + either of prior two colors."""
    if len(last_three) != 3 or any(color is None for color in last_three):
        return None
    previous_two = last_three[:2]
    latest = last_three[2]
    if latest == "DARK_GREEN" and "LIGHT_GREEN" in previous_two:
        return "SELL"
    if latest == "LIGHT_RED" and "DARK_RED" in previous_two:
        return "SELL"
    if latest == "DARK_RED" and "LIGHT_RED" in previous_two:
        return "BUY"
    if latest == "LIGHT_GREEN" and "DARK_GREEN" in previous_two:
        return "BUY"
    return None


def adx_values(candles: list[Candle], length: int = ADX_LENGTH) -> list[float | None]:
    """Calculate standard Wilder ADX from the supplied candle timeframe."""
    n = len(candles)
    result: list[float | None] = [None] * n
    if n < (2 * length):
        return result

    plus_dm: list[float] = [0.0] * n
    minus_dm: list[float] = [0.0] * n
    true_range: list[float] = [0.0] * n
    for i in range(1, n):
        up_move = candles[i].high - candles[i - 1].high
        down_move = candles[i - 1].low - candles[i].low
        plus_dm[i] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm[i] = down_move if down_move > up_move and down_move > 0 else 0.0
        true_range[i] = max(
            candles[i].high - candles[i].low,
            abs(candles[i].high - candles[i - 1].close),
            abs(candles[i].low - candles[i - 1].close),
        )

    smoothed_tr: list[float | None] = [None] * n
    smoothed_plus: list[float | None] = [None] * n
    smoothed_minus: list[float | None] = [None] * n
    first = length
    smoothed_tr[first] = sum(true_range[1:first + 1])
    smoothed_plus[first] = sum(plus_dm[1:first + 1])
    smoothed_minus[first] = sum(minus_dm[1:first + 1])
    for i in range(first + 1, n):
        smoothed_tr[i] = float(smoothed_tr[i - 1]) - float(smoothed_tr[i - 1]) / length + true_range[i]
        smoothed_plus[i] = float(smoothed_plus[i - 1]) - float(smoothed_plus[i - 1]) / length + plus_dm[i]
        smoothed_minus[i] = float(smoothed_minus[i - 1]) - float(smoothed_minus[i - 1]) / length + minus_dm[i]

    dx: list[float | None] = [None] * n
    for i in range(first, n):
        tr = smoothed_tr[i]
        if tr is None or tr == 0:
            continue
        pdi = 100.0 * float(smoothed_plus[i]) / tr
        mdi = 100.0 * float(smoothed_minus[i]) / tr
        denominator = pdi + mdi
        if denominator:
            dx[i] = 100.0 * abs(pdi - mdi) / denominator

    seed_index = 2 * length - 1
    if seed_index >= n or any(v is None for v in dx[first:seed_index + 1]):
        return result
    result[seed_index] = sum(float(v) for v in dx[first:seed_index + 1]) / length
    for i in range(seed_index + 1, n):
        if dx[i] is not None and result[i - 1] is not None:
            result[i] = ((float(result[i - 1]) * (length - 1)) + float(dx[i])) / length
    return result


def detect_sqzmom_signal(candles: list[Candle]) -> tuple[str | None, list[str] | None, str | None]:
    histogram = sqzmom_histogram(candles)
    colors = histogram_colors(histogram)
    latest_color = colors[-1] if colors else None
    last_three = colors[-3:]
    if len(last_three) != 3 or any(color is None for color in last_three):
        return None, None, latest_color
    pattern = [str(color) for color in last_three]
    return sqzmom_direction_from_colors(last_three), pattern, latest_color



def ema(values: list[float], length: int) -> list[float | None]:
    """Recursive EMA seeded with the first source value."""
    out: list[float | None] = [None] * len(values)
    if not values:
        return out
    alpha = 2.0 / (length + 1.0)
    previous = values[0]
    out[0] = previous
    for i in range(1, len(values)):
        previous = alpha * values[i] + (1.0 - alpha) * previous
        out[i] = previous
    return out


# ---------------------------------------------------------------------------
# Trend-exhaustion filter (15m, closed candles only)
# ---------------------------------------------------------------------------
EXHAUSTION_RSI_LENGTH = 14
EXHAUSTION_EMA_LENGTH = 20
EXHAUSTION_ATR_LENGTH = 14
EXHAUSTION_LOOKBACK = 30
EXHAUSTION_PIVOT_LEFT = 3
EXHAUSTION_PIVOT_RIGHT = 3
EXHAUSTION_MAX_PIVOT_AGE = 6
EXHAUSTION_ATR_DISTANCE = 1.5


def rsi_values(closes: list[float], length: int = EXHAUSTION_RSI_LENGTH) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= length:
        return out
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    avg_gain = sum(gains[:length]) / length
    avg_loss = sum(losses[:length]) / length
    out[length] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(length + 1, len(closes)):
        avg_gain = ((avg_gain * (length - 1)) + gains[i - 1]) / length
        avg_loss = ((avg_loss * (length - 1)) + losses[i - 1]) / length
        out[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return out


def atr_values(candles: list[Candle], length: int = EXHAUSTION_ATR_LENGTH) -> list[float | None]:
    out: list[float | None] = [None] * len(candles)
    if len(candles) < length:
        return out
    true_ranges = []
    for i, candle in enumerate(candles):
        previous_close = candles[i - 1].close if i else candle.close
        true_ranges.append(max(candle.high - candle.low,
                               abs(candle.high - previous_close),
                               abs(candle.low - previous_close)))
    current = sum(true_ranges[:length]) / length
    out[length - 1] = current
    for i in range(length, len(candles)):
        current = ((current * (length - 1)) + true_ranges[i]) / length
        out[i] = current
    return out


def _confirmed_pivots(values: list[float], left: int, right: int,
                      start: int, end: int, highest: bool) -> list[int]:
    pivots: list[int] = []
    for i in range(max(start, left), min(end, len(values) - right - 1) + 1):
        window = values[i-left:i+right+1]
        center = values[i]
        if highest:
            valid = center == max(window) and any(center > v for j, v in enumerate(window) if j != left)
        else:
            valid = center == min(window) and any(center < v for j, v in enumerate(window) if j != left)
        if valid:
            pivots.append(i)
    return pivots


def exhaustion_blocks_signal(candles: list[Candle], direction: str) -> bool:
    """True only when overextension and opposing confirmed RSI divergence coincide."""
    if direction not in ("BUY", "SELL") or len(candles) < 60:
        return False
    closes = [c.close for c in candles]
    ema_series = ema(closes, EXHAUSTION_EMA_LENGTH)
    atr_series = atr_values(candles)
    rsi_series = rsi_values(closes)
    last_ema, last_atr = ema_series[-1], atr_series[-1]
    if last_ema is None or last_atr is None or last_atr <= 0:
        return False
    distance = closes[-1] - float(last_ema)
    overextended = (distance >= EXHAUSTION_ATR_DISTANCE * float(last_atr)
                    if direction == "BUY" else
                    distance <= -EXHAUSTION_ATR_DISTANCE * float(last_atr))
    if not overextended:
        return False

    end = len(candles) - EXHAUSTION_PIVOT_RIGHT - 1
    start = max(EXHAUSTION_PIVOT_LEFT, len(candles) - EXHAUSTION_LOOKBACK)
    price_values = [c.high for c in candles] if direction == "BUY" else [c.low for c in candles]
    pivots = _confirmed_pivots(price_values, EXHAUSTION_PIVOT_LEFT,
                               EXHAUSTION_PIVOT_RIGHT, start, end,
                               highest=(direction == "BUY"))
    # The newest pivot must be recent and RSI must have a value at both pivots.
    pivots = [i for i in pivots if rsi_series[i] is not None]
    if len(pivots) < 2 or (len(candles) - 1 - pivots[-1]) > EXHAUSTION_MAX_PIVOT_AGE:
        return False
    older, newer = pivots[-2], pivots[-1]
    if direction == "BUY":
        return (price_values[newer] > price_values[older]
                and float(rsi_series[newer]) < float(rsi_series[older]))
    return (price_values[newer] < price_values[older]
            and float(rsi_series[newer]) > float(rsi_series[older]))


def smma(values: list[float], length: int) -> list[float | None]:
    """TradingView/Pine RMA-style SMMA, seeded with the first SMA window."""
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    seed = sum(values[:length]) / length
    out[length - 1] = seed
    previous = seed
    for i in range(length, len(values)):
        previous = (previous * (length - 1) + values[i]) / length
        out[i] = previous
    return out


def zlema(values: list[float], length: int) -> list[float | None]:
    """LazyBear's published ZLEMA: EMA(src) + (EMA(src) - EMA(EMA(src)))."""
    if not values or length < 1:
        return [None] * len(values)
    ema1 = ema(values, length)
    ema2 = ema([float(value) for value in ema1], length)
    return [float(first) + (float(first) - float(second))
            for first, second in zip(ema1, ema2)]


def impulse_macd_series(candles: list[Candle]) -> tuple[list[float | None], list[float | None]]:
    """LazyBear Impulse MACD (MD) and SMA signal using the actual ZLEMA formula.

    Source: hlc3; hi/lo: SMMA(34); mi: LazyBear ZLEMA(hlc3, 34),
    defined as EMA(src) + (EMA(src) - EMA(EMA(src))).
    MD = mi-hi when mi>hi, mi-lo when mi<lo, otherwise zero;
    Signal = SMA(MD, 9).
    """
    if not candles:
        return [], []
    source = [(c.high + c.low + c.close) / 3.0 for c in candles]
    hi = smma([c.high for c in candles], IMPULSE_LENGTH)
    lo = smma([c.low for c in candles], IMPULSE_LENGTH)
    mi = zlema(source, IMPULSE_LENGTH)

    # Preserve Pine/LazyBear warm-up na values. A bar before SMMA(34)
    # exists is NOT an MD=0 neutral bar; it is unavailable data.
    md: list[float | None] = []
    for i, value in enumerate(mi):
        if value is None or hi[i] is None or lo[i] is None:
            md.append(None)
        elif value > float(hi[i]):
            md.append(value - float(hi[i]))
        elif value < float(lo[i]):
            md.append(value - float(lo[i]))
        else:
            # This is a genuine LazyBear neutral bar: ZLEMA is inside SMMA bands.
            md.append(0.0)
    # Pine ta.sma(md, 9) remains na until nine consecutive valid MD values exist.
    signal_line = sma(md, IMPULSE_SIGNAL_LENGTH)
    return md, signal_line


def impulse_macd_valid_positions(
    md: list[float | None], signal: list[float | None]
) -> list[tuple[int, str]]:
    """Return indexed valid MD/Signal positions, skipping unavailable and exact neutral bars.

    MD == 0 is the only MD-zero neutral zone produced by LazyBear's formula.
    Exact MD == Signal bars are also ignored. No epsilon/tolerance is applied.
    """
    valid: list[tuple[int, str]] = []
    for index, (md_value, signal_value) in enumerate(zip(md, signal)):
        if md_value is None or signal_value is None:
            continue
        try:
            md_number = float(md_value)
            signal_number = float(signal_value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(md_number) or not math.isfinite(signal_number):
            continue
        if md_number == 0.0 or md_number == signal_number:
            continue
        valid.append((index, "BUY" if md_number > signal_number else "SELL"))
    return valid


def _impulse_1m_histogram_color_confirmation_time(
    candles: list[Candle], md: list[float | None], signal: list[float | None],
    direction: str, start_ms: int, end_ms: int,
) -> int | None:
    """Return first closed 1m bar with direction-confirming Impulse histogram color."""
    if direction not in ("BUY", "SELL") or len(candles) != len(md) or len(md) != len(signal):
        return None
    previous_histogram = None
    for i, candle in enumerate(candles):
        if md[i] is None or signal[i] is None:
            continue
        histogram = float(md[i]) - float(signal[i])
        close_time = int(candle.time) + INTERVAL_1M_MS
        if previous_histogram is not None and int(candle.time) > start_ms and close_time <= end_ms:
            rising = histogram > previous_histogram
            falling = histogram < previous_histogram
            if direction == "BUY" and rising and (histogram < 0.0 or histogram > 0.0):
                return close_time
            if direction == "SELL" and falling and (histogram > 0.0 or histogram < 0.0):
                return close_time
        previous_histogram = histogram
    return None


def _impulse_1m_reversal_confirmation_time(
    candles: list[Candle],
    md: list[float | None],
    signal_line: list[float | None],
    direction: str,
    since_ms: int,
    now_ms: int,
) -> int | None:
    """Return the close time of the first aligned 1m bar after an opposite bar,
    considering only fully closed 1m bars that opened after the pending wait began.
    """
    if direction not in ("BUY", "SELL"):
        return None
    first_open_after_start = (
        (int(since_ms) + INTERVAL_1M_MS - 1) // INTERVAL_1M_MS
    ) * INTERVAL_1M_MS
    opposite_seen = False
    for index, bar_direction in impulse_macd_valid_positions(md, signal_line):
        if index >= len(candles):
            continue
        candle = candles[index]
        if candle.time < first_open_after_start:
            continue
        close_time = candle.time + INTERVAL_1M_MS
        if close_time > int(now_ms):
            continue
        if bar_direction != direction:
            opposite_seen = True
        elif opposite_seen:
            return close_time
    return None


def _impulse_1m_macd_slope_confirmation_time(
    candles: list[Candle],
    md: list[float | None],
    direction: str,
    since_ms: int,
    now_ms: int,
) -> int | None:
    """Confirm from the slope of the Impulse MACD line on a CLOSED 1m bar.

    BUY requires MD to rise versus the preceding closed bar; SELL requires it
    to fall. This comparison is independent of whether MD is above or below
    zero, so a rising negative MD confirms BUY and a falling positive MD
    confirms SELL. Only a post-candidate closed bar is eligible.
    """
    if direction not in ("BUY", "SELL") or len(candles) < 2:
        return None
    limit = min(len(candles), len(md))
    if limit < 2:
        return None
    try:
        previous_value = float(md[limit - 2])
        current_value = float(md[limit - 1])
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(previous_value) or not math.isfinite(current_value):
        return None
    slope = current_value - previous_value
    candle = candles[limit - 1]
    close_time = int(candle.time) + INTERVAL_1M_MS
    first_open = ((int(since_ms) + INTERVAL_1M_MS - 1) // INTERVAL_1M_MS) * INTERVAL_1M_MS
    if int(candle.time) < first_open or close_time > int(now_ms):
        return None
    confirmed = slope > 0.0 if direction == "BUY" else slope < 0.0
    return close_time if confirmed else None


def impulse_macd_neutral_positions(
    md: list[float | None], signal: list[float | None]
) -> dict[str, list[int]]:
    """Return exact neutral bar indices for chart highlighting (no epsilon)."""
    zero_positions: list[int] = []
    equal_positions: list[int] = []
    for index, (md_value, signal_value) in enumerate(zip(md, signal)):
        if md_value is None or signal_value is None:
            continue
        try:
            md_number = float(md_value)
            signal_number = float(signal_value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(md_number) or not math.isfinite(signal_number):
            continue
        if md_number == 0.0:
            zero_positions.append(index)
        if md_number == signal_number:
            equal_positions.append(index)
    return {"md_zero": zero_positions, "md_equals_signal": equal_positions}


def _draw_impulse_neutral_zones(ax: Any, md: list[float],
                                signal: list[float | None]) -> None:
    """Visibly shade exact MD=0 and MD=Signal neutral runs on every Impulse chart."""
    neutral = impulse_macd_neutral_positions(md, signal)
    for key, color, label in (
        ("md_zero", "#78909C", "MD = 0 | neutral"),
        ("md_equals_signal", "#FFB74D", "MD = Signal | neutral"),
    ):
        positions = neutral[key]
        if not positions:
            continue
        runs: list[tuple[int, int]] = []
        start = previous = positions[0]
        for position in positions[1:]:
            if position == previous + 1:
                previous = position
                continue
            runs.append((start, previous))
            start = previous = position
        runs.append((start, previous))
        for run_index, (first, last) in enumerate(runs):
            ax.axvspan(first - 0.5, last + 0.5, color=color, alpha=0.20,
                       zorder=0, label=label if run_index == 0 else None)
        if key == "md_zero":
            ax.scatter(positions, [0.0] * len(positions), marker="s", s=34,
                       facecolors="none", edgecolors=color, linewidths=1.2,
                       zorder=4)
        else:
            ax.scatter(positions, [float(md[i]) for i in positions], marker="x",
                       s=38, color=color, linewidths=1.4, zorder=4)


def impulse_macd_transition_markers(
    md: list[float | None], signal: list[float | None]
) -> list[tuple[int, str]]:
    """Return every direction-change marker between consecutive valid bars."""
    valid = impulse_macd_valid_positions(md, signal)
    return [
        (valid[i][0], valid[i][1])
        for i in range(1, len(valid))
        if valid[i - 1][1] != valid[i][1]
    ]


def impulse_direction_from_values(md: list[float | None], signal: list[float | None],
                                  reference_price: float) -> str | None:
    """Return the latest valid MD/Signal position; no crossover is required.

    The reference_price argument is retained for call compatibility. MD==0
    and MD==Signal bars are skipped; the latest remaining position determines
    BUY (MD>Signal) or SELL (MD<Signal), even if prior bars had the same side.
    """
    valid = impulse_macd_valid_positions(md, signal)
    return valid[-1][1] if valid else None


def impulse_macd_direction(candles: list[Candle]) -> str | None:
    """Latest closed-candle LazyBear Impulse MACD line-position direction."""
    if len(candles) < IMPULSE_LENGTH + IMPULSE_SIGNAL_LENGTH + 2:
        return None
    md, signal_line = impulse_macd_series(candles)
    return impulse_direction_from_values(md, signal_line, candles[-1].close)


def symbol_macd_confirmation_direction(macd_1h_direction: str | None) -> str | None:
    """Only the symbol's latest closed 1h Impulse MACD line position confirms its signal direction."""
    return macd_1h_direction if macd_1h_direction in ("BUY", "SELL") else None


# ---------------------------------------------------------------------------
# Price-change data and report formatting
# ---------------------------------------------------------------------------
def ticker_change_24h(ticker: dict | None) -> float | None:
    if not ticker:
        return None
    try:
        value = ticker.get("change24h")
        if value is not None:
            return float(value)
        last = ticker.get("last")
        open24 = ticker.get("open24h")
        if last is not None and open24 not in (None, 0, "0"):
            return (float(last) / float(open24) - 1.0) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return None


def change_1h(candles: list[Candle]) -> float | None:
    """Last closed 15m close versus the close exactly four candles earlier."""
    if len(candles) < 5:
        return None
    last_five = candles[-5:]
    if any(last_five[i].time - last_five[i - 1].time != INTERVAL_15M_MS for i in range(1, 5)):
        return None
    reference, latest = last_five[0].close, last_five[-1].close
    if reference == 0:
        return None
    return (latest / reference - 1.0) * 100.0


def fmt_pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value:+.2f}%"


def sort_signals(items: list[dict[str, Any]], priority_direction: str) -> list[dict[str, Any]]:
    """Aligned direction first; BUY strongest gain and SELL largest drop first."""
    def rank(item: dict[str, Any]) -> tuple[int, int, int, float]:
        direction = item["direction"]
        value = item.get("change24h")
        aligned_rank = 0 if priority_direction in ("BUY", "SELL") and direction == priority_direction else 1
        direction_rank = 0 if direction == "BUY" else 1
        missing_rank = 1 if value is None else 0
        if value is None:
            movement_rank = 0.0
        elif direction == "BUY":
            movement_rank = -float(value)  # greatest positive change first
        else:
            movement_rank = float(value)   # most negative change first
        return aligned_rank, direction_rank, missing_rank, movement_rank
    return sorted(items, key=rank)



def analyze_hourly_market_phase(candles: list[Candle]) -> dict[str, Any]:
    """Report-only 1H regime/phase and MACD-location context; never gates signals."""
    unavailable = {
        "regime": "نامشخص", "phase": "نامشخص",
        "trend_score": None, "range_score": None,
        "macd_event": "بدون داده کافی", "detail": "داده کافی نیست",
    }
    # fetch_candles() already removes the still-forming candle.
    if len(candles) < 80:
        return unavailable

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    adx = adx_values(candles, 14)
    rsi = rsi_values(closes, 14)
    md, sig = impulse_macd_series(candles)
    if any(v is None for v in (adx[-1], adx[-4], rsi[-1], md[-1], sig[-1])):
        return unavailable

    lookback = 20
    travel = abs(closes[-1] - closes[-1-lookback])
    path = sum(abs(closes[i] - closes[i-1])
               for i in range(len(closes)-lookback, len(closes)))
    efficiency = travel / path if path > 0 else 0.0

    widths = []
    for end_idx in range(len(closes)-50, len(closes)+1):
        window = closes[end_idx-20:end_idx]
        if len(window) == 20:
            mean = sum(window) / 20.0
            variance = sum((x-mean)**2 for x in window) / 20.0
            widths.append(4.0 * math.sqrt(variance) / mean if mean else 0.0)
    baseline = sorted(widths[:-1])[len(widths[:-1])//2] if len(widths) > 2 else None
    compressed = bool(widths and baseline is not None and widths[-1] <= baseline * 1.10)

    adx_now, adx_prior = float(adx[-1]), float(adx[-4])
    range_score = ((35 if adx_now < 20 else 0)
                   + (35 if efficiency < 0.25 else 0)
                   + (30 if compressed else 0))
    hi, lo = max(highs[-48:]), min(lows[-48:])
    location = (closes[-1]-lo)/(hi-lo) if hi > lo else 0.5
    near_high, near_low = location >= 0.80, location <= 0.20

    histogram = [
        float(a)-float(b) if a is not None and b is not None else None
        for a, b in zip(md, sig)
    ]
    cross_age = None
    cross_direction = None
    for age in range(9):
        idx = len(histogram)-1-age
        if idx <= 0 or histogram[idx] is None or histogram[idx-1] is None:
            continue
        previous, current = float(histogram[idx-1]), float(histogram[idx])
        if previous <= 0 < current:
            cross_age, cross_direction = age, "bullish"
            break
        if previous >= 0 > current:
            cross_age, cross_direction = age, "bearish"
            break

    macd_event = "بدون تقاطع تازه"
    warning = ""
    if cross_age is not None and cross_age <= 3:
        if cross_direction == "bearish" and near_high:
            macd_event = "تقاطع نزولی نزدیک سقف"
            warning = "هشدار برگشت/تضعیف صعود؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_low:
            macd_event = "تقاطع صعودی نزدیک کف"
            warning = "هشدار برگشت/تضعیف نزول؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_high:
            macd_event = "تقاطع صعودی نزدیک سقف"
            warning = "شتاب صعودی/احتمال شکست؛ نه الزاماً برگشت"
        elif cross_direction == "bearish" and near_low:
            macd_event = "تقاطع نزولی نزدیک کف"
            warning = "شتاب نزولی/احتمال شکست کف؛ نه الزاماً برگشت"

    if range_score >= 65:
        return {
            "regime": "رنج", "phase": "بازار خنثی",
            "trend_score": 100-range_score, "range_score": range_score,
            "macd_event": macd_event,
            "detail": "ADX %.1f | ER %.2f | فشردگی نوسان %s | جایگاه %.0f%%" %
                      (adx_now, efficiency, "بله" if compressed else "خیر", location*100)
                      + ((" | " + warning) if warning else ""),
        }

    e20, e50 = ema(closes, 20), ema(closes, 50)
    bull = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] > e50[-1] and e20[-1] > e20[-4])
    bear = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] < e50[-1] and e20[-1] < e20[-4])
    hist_tail = [float(x) for x in histogram[-4:] if x is not None]
    if len(hist_tail) < 4:
        return unavailable
    hist_rising = hist_tail[-1] > hist_tail[-2] > hist_tail[-3]
    hist_falling = hist_tail[-1] < hist_tail[-2] < hist_tail[-3]
    macd_bull = float(md[-1]) > float(sig[-1])
    macd_bear = float(md[-1]) < float(sig[-1])
    direction = "صعودی" if bull and macd_bull else "نزولی" if bear and macd_bear else None
    weakening = (hist_falling if direction == "صعودی" else
                 hist_rising if direction == "نزولی" else False)
    rsi_now = float(rsi[-1])

    trend_score = min(100, (30 if adx_now >= 25 else 15 if adx_now >= 20 else 0)
                      + (25 if efficiency >= 0.45 else 12 if efficiency >= 0.30 else 0)
                      + (25 if direction else 0)
                      + (20 if ((hist_rising if direction == "صعودی" else hist_falling)
                                and direction) else 0))
    if direction is None:
        phase = "گذار / نامشخص"
    elif cross_age is not None and cross_age <= 4 and adx_now < 25:
        phase = "ابتدای روند"
    elif adx_now >= 22 and not weakening and efficiency >= 0.30:
        phase = "میانه روند"
    elif weakening and (adx_now < adx_prior
                        or (direction == "صعودی" and (rsi_now >= 68 or near_high))
                        or (direction == "نزولی" and (rsi_now <= 32 or near_low))):
        phase = "انتهای روند / احتمال فرسودگی"
    else:
        phase = "روند در حال شکل‌گیری"

    return {
        "regime": "روند " + direction if direction else "گذار / بدون جهت معتبر",
        "phase": phase, "trend_score": trend_score, "range_score": range_score,
        "macd_event": macd_event,
        "detail": "ADX %.1f | ER %.2f | RSI %.1f | جایگاه محدوده %.0f%%" %
                  (adx_now, efficiency, rsi_now, location*100)
                  + ((" | " + warning) if warning else ""),
    }

def build_report(report_number: int, btc_symbol: str, btc_data: dict[str, Any],
                 signals: list[dict[str, Any]], btc_rsi: float | None,
                 btc_ratings: dict[str, str] | None = None,
                 weekly_basket: list[str] | None = None,
                 strength_basket: list[str] | None = None,
                 weekly_changes: dict[str, float | None] | None = None,
                 daily_strength_metrics: dict[str, dict[str, float]] | None = None,
                 daily_mover_basket: list[str] | None = None,
                 daily_mover_changes: dict[str, float | None] | None = None,
                  xaut_symbol: str = XAUT_SYMBOL,
                  xaut_data: dict[str, Any] | None = None,
                  include_signal_technical_details: bool = True,
                 basket_hourly_phases: dict[str, dict[str, Any]] | None = None,
                 discovery_basket: list[str] | None = None,
                 discovery_metrics: dict[str, dict[str, Any]] | None = None,
                 discovery_changes: dict[str, float | None] | None = None) -> str:
    """Build the Scanner 3 report using the inherited 7.97 Telegram presentation."""
    digits = str(report_number).translate(str.maketrans("0123456789", "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"))
    lines = [f"🔷 𝗥𝗘𝗣𝗢𝗥𝗧 #{digits} | Scanner 3 | Kraken Spot + Futures",
             "Two routes, one shared signal core: general baskets + large-move Spot/Futures discovery"]
    basket_hourly_phases = basket_hourly_phases or {}
    def market_info(symbol: str, phase_override: dict[str, Any] | None = None) -> str:
        phase = phase_override if isinstance(phase_override, dict) else basket_hourly_phases.get(str(symbol).upper(), {})
        if not isinstance(phase, dict):
            phase = {}
        return (
            f" | بازار {phase.get('regime', 'نامشخص')} / {phase.get('phase', 'نامشخص')}"
            f" | Trend {fmt_num(phase.get('trend_score'))}/100"
            f" | Range {fmt_num(phase.get('range_score'))}/100"
        )
    btc_direction = btc_data.get("macd_30m_direction") or "N/A"
    btc_has_final_signal = any(item.get("symbol") == btc_symbol for item in signals)
    btc_status = "FINAL SIGNAL" if btc_has_final_signal else "NO CONFIRMED SIGNAL"
    lines.extend(["", "━━ BTC STATUS ━━",
                  f"BTC: {btc_symbol} | {btc_status} | SQZMOM 15m latest histogram color: {btc_data.get('sqz15_color','N/A')}{market_info(btc_symbol)}",
                  f"BTC Impulse MACD 1h (status only): {btc_data.get('macd_1h_direction','N/A')}",
                  f"BTC Impulse MACD 30m (report-only): {btc_direction}",
                  f"BTC ADX 15m: {fmt_num(btc_data.get('adx_15m'))} | ER 15m: {fmt_num(btc_data.get('er_15m'))}",
                  f"RSI 1h: {btc_rsi:.2f}" if btc_rsi is not None else "RSI 1h: N/A"])
    rating_icons = {"BUY": "🟢", "SELL": "🔴", "NEUTRAL": "⚪", "N/A": "⚪"}
    lines.append("BTC Technical Ratings — " + " | ".join(
        f"{tf} {rating_icons.get(str((btc_ratings or {}).get(tf) or 'N/A').upper(), '⚪')}"
        for tf in ("5m", "15m", "30m", "1h", "4h", "1d")))
    if btc_rsi is not None and btc_rsi > 70:
        lines.append("🔴 𝗡𝗢 𝗕𝗨𝗬 — BTC RSI 1h is above 70 (informational warning)")
    elif btc_rsi is not None and btc_rsi < 30:
        lines.append("🔴 𝗡𝗢 𝗦𝗘𝗟𝗟 — BTC RSI 1h is below 30 (informational warning)")
    lines.append("BTC Impulse MACD (1d/4h/1h/30m/5m): " + "/".join(
        str(btc_data.get(f"macd_{tf}_direction", "N/A")) for tf in ("1d", "4h", "1h", "30m", "5m")))
    xaut_data = xaut_data or {}
    xaut_signal = any(str(item.get("symbol","")).upper() == xaut_symbol.upper() for item in signals)
    lines.extend(["", "━━ XAUT / GOLD STATUS ━━",
                  f"XAUT: {xaut_symbol} | {'FINAL SIGNAL' if xaut_signal else 'MONITORED — NO CONFIRMED SIGNAL'}{market_info(xaut_symbol)}",
                  f"Impulse MACD 1h: {xaut_data.get('macd_1h_direction','N/A')} | RSI 1h: {fmt_num(xaut_data.get('rsi_1h'))}",
                  f"SQZMOM 15m color: {xaut_data.get('sqz15_color','N/A')}"])
    lines.extend(["", "━━ FINAL SIGNALS ━━"])
    if not signals:
        lines.append("No final BUY/SELL signals in this scan.")
    for item in signals:
        icon = "🟢" if item["direction"] == "BUY" else "🔴"
        entry = item.get("entry_checks") or {}
        e15 = entry.get("15m") or {}
        e5 = entry.get("5m") or {}
        lines.append(f"{icon} {item['symbol']} | {item['direction']} | موتور: {item.get('signal_engine_type', 'نامشخص')} "
                     f"| سبد: {item.get('signal_basket_type', 'نامشخص')} | امتیاز ورود: {fmt_num(item.get('entry_score', item.get('score')))}/100"
                     f"{market_info(item['symbol'], item.get('report_hourly_phase'))} | "
                     f"Daily ADX+ER: {fmt_num(item.get('daily_score'))} | "
                     f"24h: {fmt_pct(item.get('change24h'))} | 1h: {fmt_pct(item.get('change1h'))}")
        if entry:
            lines.append("   Entry 15m (max 45): %s/45 | EMA %s | Impulse MACD %s | ADX/DI %s | TR %s (+%s)" % (
                fmt_num(e15.get("score")), e15.get("ema20_points", 0), e15.get("macd_points", 0),
                e15.get("adx_dmi_points", 0), e15.get("rating", "N/A"), e15.get("rating_points", 0)))
            lines.append("   Entry 5m (max 55): %s/55 | Impulse MACD %s | RSI %s (%s) | Volume/structure %s | Candle %s | EMA distance %s ATR" % (
                fmt_num(e5.get("score")), e5.get("macd_points", 0), fmt_num(e5.get("rsi")),
                e5.get("rsi_points", 0), e5.get("participation_points", 0), e5.get("candle_points", 0),
                fmt_num(e5.get("extension_atr"))))
        if include_signal_technical_details:
            rating_values = item.get("report_technical_ratings", {})
            macd_values = item.get("report_impulse_macd", {})
            timeframe_order = ("5m", "15m", "30m", "1h", "4h", "1d")
            indicator_icons = {
                "BUY": "🟢", "STRONG_BUY": "🟢",
                "SELL": "🔴", "STRONG_SELL": "🔴",
                "NEUTRAL": "⚪", "N/A": "⚪", "NONE": "⚪",
            }
            lines.append("   Technical Ratings (5m→1d): " + " | ".join(
                f"{tf}: {indicator_icons.get(str(rating_values.get(tf, 'N/A')).upper(), '⚪')}"
                for tf in timeframe_order))
            lines.append("   Impulse MACD (5m→1d): " + " | ".join(
                f"{tf}: {indicator_icons.get(str(macd_values.get(tf, 'N/A')).upper(), '⚪')}"
                for tf in timeframe_order))
            phase = item.get("report_hourly_phase", {})
            if phase:
                lines.append("   وضعیت حرکتی همین ارز (1H): جهت %s | مرحله: %s" % (phase.get("regime", "نامشخص"), phase.get("phase", "نامشخص")))
                lines.append("   Trend %s/100 | Range %s/100 | MACD: %s" % (phase.get("trend_score", "N/A"), phase.get("range_score", "N/A"), phase.get("macd_event", "نامشخص")))
    weekly_basket = [str(x).upper() for x in (weekly_basket or [])]
    strength_basket = [str(x).upper() for x in (strength_basket or [])]
    weekly_changes = weekly_changes or {}
    daily_strength_metrics = daily_strength_metrics or {}
    daily_mover_basket = [str(x).upper() for x in (daily_mover_basket or [])]
    daily_mover_changes = daily_mover_changes or {}
    positive = sorted(
        ((symbol, weekly_changes.get(symbol)) for symbol in weekly_basket
         if weekly_changes.get(symbol) is not None and float(weekly_changes[symbol]) > 0),
        key=lambda item: float(item[1]), reverse=True,
     )[:21]
    negative = sorted(
        ((symbol, weekly_changes.get(symbol)) for symbol in weekly_basket
         if weekly_changes.get(symbol) is not None and float(weekly_changes[symbol]) < 0),
        key=lambda item: float(item[1]),
    )[:10]
    bold_symbol_table = str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵",
    )
    def basket_row(symbol: str, weekly_value: float | None) -> str:
        values = daily_strength_metrics.get(symbol, {})
        if not isinstance(values, dict):
            values = {}
        circle = "🟢" if weekly_value is not None and float(weekly_value) > 0 else (
            "🔴" if weekly_value is not None and float(weekly_value) < 0 else "⚪"
        )
        prominent_symbol = symbol.translate(bold_symbol_table)
        return (
            f"{circle} {prominent_symbol} | "
            f"24h {fmt_pct(weekly_value)} | "
            f"24h {fmt_pct(values.get('change24h'))} | "
            f"1h {fmt_pct(values.get('change1h'))} | "
            f"ADX 1d {fmt_num(values.get('adx_1d'))} | "
            f"ER 1d {fmt_num(values.get('er_1d'))} | "
            f"Score {fmt_num(values.get('daily_score'))}"
            f"{market_info(symbol)}"
        )
    fmt_weekly_list = lambda rows: "\n".join(
        basket_row(symbol, value) for symbol, value in rows
    ) or "N/A"
    def daily_mover_row(symbol: str) -> str:
        value = daily_mover_changes.get(symbol)
        metrics = daily_strength_metrics.get(symbol, {})
        if not isinstance(metrics, dict):
            metrics = {}
        circle = "🟢" if value is not None and float(value) > 0 else (
            "🔴" if value is not None and float(value) < 0 else "⚪"
        )
        return (
            f"{circle} {symbol.translate(bold_symbol_table)} | 24h {fmt_pct(value)} | "
            f"1h {fmt_pct(metrics.get('change1h'))} | "
            f"ADX 1d {fmt_num(metrics.get('adx_1d'))} | "
            f"ER 1d {fmt_num(metrics.get('er_1d'))} | "
            f"Score {fmt_num(metrics.get('daily_score'))}"
            f"{market_info(symbol)}"
        )
    strength_lines = []
    for symbol in strength_basket[:20]:
        weekly_value = weekly_changes.get(symbol)
        strength_lines.append(basket_row(symbol, weekly_value))
    basket_lines = [
        "", "━━ DAILY BASKETS ━━",
        "DAILY +21 — LARGEST GAINERS",
        fmt_weekly_list(positive),
        "",
        "DAILY -21 — LARGEST LOSERS",
        fmt_weekly_list(negative),
        "",
        "DAILY ADX+ER — TOP 20 (SAME GENERAL SIGNAL CORE)",
        "\n".join(strength_lines) if strength_lines else "N/A",
        "",
        "BTC status charts first; XAUT monitored permanently; each signal has its own 1h Impulse MACD chart.",
    ]
    if daily_mover_basket:
        basket_lines.extend([
            "", "24H +10 — TOP DAILY GAINERS",
            "\n".join(daily_mover_row(symbol) for symbol in daily_mover_basket[:10]) or "N/A",
            "", "24H -10 — TOP DAILY LOSERS",
            "\n".join(daily_mover_row(symbol) for symbol in daily_mover_basket[10:20]) or "N/A",
        ])
    if discovery_basket:
        discovery_rows=[]
        for symbol in discovery_basket[:30]:
            values=discovery_metrics.get(symbol,{})
            if not isinstance(values,dict): values={}
            direction=values.get("daily_impulse_direction","N/A")
            score=values.get("daily_impulse_score")
            discovery=values.get("daily_impulse",{})
            if not isinstance(discovery,dict): discovery={}
            market="Spot" if symbol.startswith("SPOT:") else "Futures"
            discovery_rows.append(
                f"{'🟢' if direction=='BUY' else '🔴' if direction=='SELL' else '⚪'} {symbol} [{market}]"
                f" | 24h {fmt_pct(discovery_changes.get(symbol))}"
                f" | کشف {fmt_num(score)}/100 ({direction})"
                f" | حجم 4h {fmt_num(discovery.get('volume_ratio_4h'))}x"
                f" | ADX/ER 4h {fmt_num(discovery.get('adx_4h'))}/{fmt_num(discovery.get('er_4h'))}"
                f"{market_info(symbol)}"
            )
        basket_lines.extend(["", "LARGE-MOVE DISCOVERY — SPOT + FUTURES (TOP 30)",
                             "\n".join(discovery_rows) or "N/A"])
    # Keep the report title first, then show all basket lists in the requested
    # order, followed by the complete existing BTC/XAUT status and signal report.
    return "\n".join([*lines[:2], *basket_lines, *lines[2:]])


def fmt_num(value: Any) -> str:
    try:
        return f"{float(value):.2f}" if value is not None else "N/A"
    except (TypeError, ValueError):
        return "N/A"


def _format_price(value: Any) -> str:
    try:
        number = float(value)
        return f"{number:.10g}" if math.isfinite(number) and number > 0 else "N/A"
    except (TypeError, ValueError, OverflowError):
        return "N/A"


def _signal_history_key(item: dict[str, Any]) -> tuple[str, str, int]:
    return (str(item.get("symbol", "")).upper(), str(item.get("direction", "")).upper(),
            int(item.get("signal_time_ms", item.get("confirmed_at", 0)) or 0))


def _append_confirmed_signals_to_daily_history(
    scanner_state: dict[str, Any], signals: list[dict[str, Any]], today_tehran: str
) -> int:
    """Persist each newly confirmed signal exactly once, independently of Telegram delivery."""
    history = scanner_state.get("daily_signal_history")
    if not isinstance(history, list):
        history = []
    else:
        history = list(history)
    known = {_signal_history_key(item) for item in history if isinstance(item, dict)}
    for item in signals:
        try:
            stamp = int(item.get("confirmed_at", 0) or 0)
            if 0 < stamp < 100_000_000_000:
                stamp *= 1000
            symbol = str(item.get("symbol", "")).strip().upper()
            direction = str(item.get("direction", "")).strip().upper()
            if not symbol or direction not in ("BUY", "SELL") or stamp <= 0:
                LOG.error("Confirmed signal missing valid history fields: %s", item)
                continue
            signal_day = datetime.fromtimestamp(
                stamp / 1000, tz=timezone.utc
            ).astimezone(REPORT_TIMEZONE).date().isoformat()
            if signal_day != today_tehran:
                LOG.warning(
                    "Confirmed signal history date mismatch; not silently relabeling it: %s %s timestamp=%s date=%s today=%s",
                    symbol, direction, stamp, signal_day, today_tehran,
                )
                continue
            record = {
                "symbol": symbol,
                "direction": direction,
                "signal_time_ms": stamp,
                "signal_price": item.get("signal_price"),
                "report_technical_ratings": item.get("report_technical_ratings", {}),
                "report_impulse_macd": item.get("report_impulse_macd", {}),
                "report_hourly_phase": item.get("report_hourly_phase", {}),
            }
            key = _signal_history_key(record)
            if key not in known:
                history.append(record)
                known.add(key)
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            LOG.exception("Could not add confirmed signal to daily history: %s", exc)
    history.sort(key=lambda row: _signal_history_key(row)[2] if isinstance(row, dict) else 0)
    scanner_state["daily_signal_history_date_tehran"] = today_tehran
    scanner_state["daily_signal_history"] = history
    previous_count = (
        int(scanner_state.get("daily_signal_count", 0) or 0)
        if scanner_state.get("daily_signal_count_tehran_date") == today_tehran else 0
    )
    scanner_state["daily_signal_count_tehran_date"] = today_tehran
    scanner_state["daily_signal_count"] = max(previous_count, len(history))
    return len(history)


def _daily_signal_history_text(history: list[dict[str, Any]], current_prices: dict[str, float | None]) -> str:
    """Render every stored signal for today in strict chronological order."""
    valid: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        try:
            stamp = int(item.get("signal_time_ms", item.get("confirmed_at", 0)) or 0)
            if stamp > 0:
                valid.append(item)
        except (TypeError, ValueError, OverflowError):
            continue
    valid.sort(key=lambda row: int(row.get("signal_time_ms", row.get("confirmed_at", 0)) or 0))
    if not valid:
        return ("📈 سیگنال‌های امروز: هنوز سیگنالی در تاریخچه ثبت نشده است.\n"
                "سیگنال‌های قبل از فعال‌شدن ثبت تاریخچه، از state فعلی قابل بازیابی نیستند.")
    lines = [f"📈 همه سیگنال‌های امروز — به ترتیب زمان صدور (تهران) | تعداد: {len(valid)}"]
    for index, item in enumerate(valid, 1):
        try:
            stamp = int(item.get("signal_time_ms", item.get("confirmed_at", 0)) or 0)
            local = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).astimezone(REPORT_TIMEZONE)
            clock = local.strftime("%H:%M:%S")
        except (TypeError, ValueError, OverflowError, OSError):
            clock = "--:--:--"
        symbol = str(item.get("symbol", "N/A")).upper()
        direction = str(item.get("direction", "N/A")).upper()
        signal_price = item.get("signal_price")
        current_price = current_prices.get(symbol)
        issued = _format_price(signal_price)
        current = _format_price(current_price)
        direction_icon = "🟢" if direction == "BUY" else "🔴" if direction == "SELL" else "⚪"
        adverse_move = False
        try:
            issued_value = float(signal_price)
            current_value = float(current_price)
            if direction == "BUY":
                adverse_move = current_value < issued_value
            elif direction == "SELL":
                adverse_move = current_value > issued_value
        except (TypeError, ValueError, OverflowError):
            pass
        signal_marker = direction_icon + ("❌" if adverse_move else "")
        lines.append(f"{index}. {clock} | {symbol} | {signal_marker} | قیمت صدور: {issued} | قیمت فعلی: {current}")
        rating_values = item.get("report_technical_ratings", {})
        macd_values = item.get("report_impulse_macd", {})
        timeframe_order = ("5m", "15m", "30m", "1h", "4h", "1d")
        indicator_icons = {
            "BUY": "🟢", "STRONG_BUY": "🟢",
            "SELL": "🔴", "STRONG_SELL": "🔴",
            "NEUTRAL": "⚪", "N/A": "⚪", "NONE": "⚪",
        }
        if isinstance(rating_values, dict) or isinstance(macd_values, dict):
            lines.append("   Technical Ratings: " + " | ".join(
                f"{tf}: {indicator_icons.get(str((rating_values or {}).get(tf, 'N/A')).upper(), '⚪')}"
                for tf in timeframe_order))
            lines.append("   Impulse MACD: " + " | ".join(
                f"{tf}: {indicator_icons.get(str((macd_values or {}).get(tf, 'N/A')).upper(), '⚪')}"
                for tf in timeframe_order))
        phase = item.get("report_hourly_phase")
        if isinstance(phase, dict):
            lines.append("   وضعیت حرکتی همین ارز (1H): جهت %s | مرحله: %s" % (
                phase.get("regime", "نامشخص"), phase.get("phase", "نامشخص")))
            lines.append("   Trend %s/100 | Range %s/100 | MACD: %s" % (
                phase.get("trend_score", "N/A"), phase.get("range_score", "N/A"),
                phase.get("macd_event", "نامشخص")))
    return "\n".join(lines)


def _fetch_latest_closed_1m_price(symbol: str) -> tuple[str, float | None]:
    try:
        candles = fetch_candles(symbol, "1m", INTERVAL_1M_MS)
        if not candles or candle_is_stale(candles[-1], INTERVAL_1M_MS):
            return symbol, None
        return symbol, float(candles[-1].close)
    except Exception as exc:
        LOG.warning("Current 1m price unavailable for manual report %s: %s", symbol, exc)
        return symbol, None

def stale_data_report(stale_symbols: list[str]) -> str:
    shown = ", ".join(stale_symbols[:20])
    if len(stale_symbols) > 20:
        shown += f", and {len(stale_symbols) - 20} more"
    return (
        "Scanner 7.97 | DATA DELAY - SIGNALS WITHHELD\n"
        "No BUY or SELL signals are being reported because the latest closed "
        "5-minute SQZMOM/ADX, 15-minute ADX/exhaustion, or 30-minute Impulse MACD candle data is more than one full candle "
        "behind the latest expected closed candle.\n"
        f"Delayed symbols: {shown}\n"
        "Scanning will resume when candle data is current."
    )


# ---------------------------------------------------------------------------
# State and Telegram
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"schema_version":797, STATE_KEY:{
            "last_stale_fingerprint":None, "signal_cooldowns_until":{},
            "pending_sqzmom15":{}, "pending_rsi_fatigue":{},
            "pending_final_impulse5":{}, "pending_final_impulse1m":{}, "last_initial_sqzmom5_candle":{},
            "daily_signal_history_date_tehran":None, "daily_signal_history":[],
            "last_cycle_filter_rejections":{}, "last_cycle_filter_rejections_at_ms":None,
            "report_date_tehran":None, "report_counter_tehran":0, "basket_hour_utc":None, "daily_mover_basket_hour_utc":None,
            "daily_basket":[], "daily_basket_complete":False,
            "daily_trend_basket":[], "daily_trend_basket_complete":False,
            "daily_mover_basket":[], "daily_mover_basket_complete":False,
            "daily_mover_changes":{},
            "daily_strength_metrics":{}, "permanently_excluded_symbols":[],
            "initial_status_report_sent":False, "initial_status_report_visible_sent":False,
            "daily_signal_count_tehran_date":None, "daily_signal_count":0}}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read state file {STATE_PATH}: {exc}") from exc
    if not isinstance(state, dict):
        raise RuntimeError("state.json must contain a JSON object")
    data = state.setdefault(STATE_KEY,{})
    defaults = {"last_stale_fingerprint":None,"signal_cooldowns_until":{},
        "pending_sqzmom15":{},"pending_rsi_fatigue":{},"pending_final_impulse5":{},"pending_final_impulse1m":{},"last_initial_sqzmom5_candle":{},
        "daily_signal_history_date_tehran":None,"daily_signal_history":[],
        "last_cycle_filter_rejections":{},"last_cycle_filter_rejections_at_ms":None,
        "report_date_tehran":None,"report_counter_tehran":0,
        "basket_hour_utc":None,"daily_basket":[],"daily_basket_complete":False,
        "daily_trend_basket":[],"daily_trend_basket_complete":False,
        "daily_mover_basket":[],"daily_mover_basket_complete":False,
        "daily_mover_basket_hour_utc":None,
        "daily_mover_changes":{},
        "daily_strength_metrics":{},"permanently_excluded_symbols":[],
        "initial_status_report_sent":False,"initial_status_report_visible_sent":False,
        "daily_signal_count_tehran_date":None,"daily_signal_count":0}
    for key,value in defaults.items():
        data.setdefault(key,value)
    for key in ("signal_cooldowns_until","pending_sqzmom15","pending_rsi_fatigue","pending_final_impulse5","pending_final_impulse1m","last_initial_sqzmom5_candle"):
        if not isinstance(data.get(key),dict):
            data[key]={}
    if not isinstance(data.get("daily_signal_history"), list):
        data["daily_signal_history"] = []
    if not isinstance(data.get("last_cycle_filter_rejections"), dict):
        data["last_cycle_filter_rejections"] = {}
    if not isinstance(data.get("daily_basket"),list):
        data["daily_basket"]=[]
    if not isinstance(data.get("daily_basket_complete"),bool):
        data["daily_basket_complete"]=False
    if not isinstance(data.get("daily_trend_basket"),list):
        data["daily_trend_basket"]=[]
    if not isinstance(data.get("daily_trend_basket_complete"),bool):
        data["daily_trend_basket_complete"]=False
    if not isinstance(data.get("daily_mover_basket"),list):
        data["daily_mover_basket"]=[]
    if not isinstance(data.get("daily_mover_basket_complete"),bool):
        data["daily_mover_basket_complete"]=False
    if not isinstance(data.get("daily_mover_changes"),dict):
        data["daily_mover_changes"]={}
    if not isinstance(data.get("daily_strength_metrics"),dict):
        data["daily_strength_metrics"]={}
    if not isinstance(data.get("permanently_excluded_symbols"),list):
        data["permanently_excluded_symbols"]=[]
    data["permanently_excluded_symbols"] = sorted({str(x).upper() for x in data["permanently_excluded_symbols"] if isinstance(x,str) and x.strip()})
    state["schema_version"] = 3
    return state

def save_state(state: dict) -> None:
    # Share a process lock with the Telegram callback handler so a removal cannot
    # be lost when the scanner child saves its in-memory state.
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_PATH.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            try:
                latest = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                latest_data = latest.get(STATE_KEY, {}) if isinstance(latest, dict) else {}
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                latest_data = {}
            current_data = state.setdefault(STATE_KEY, {})
            old_basket = {str(x).upper() for x in current_data.get("daily_basket", [])}
            old_trend_basket = {str(x).upper() for x in current_data.get("daily_trend_basket", [])}
            old_mover_basket = {str(x).upper() for x in current_data.get("daily_mover_basket", [])}
            excluded = {str(x).upper() for x in current_data.get("permanently_excluded_symbols", [])}
            excluded.update(str(x).upper() for x in latest_data.get("permanently_excluded_symbols", []))
            current_data["permanently_excluded_symbols"] = sorted(excluded)
            current_data["daily_basket"] = [x for x in current_data.get("daily_basket", []) if str(x).upper() not in excluded]
            current_data["daily_trend_basket"] = [x for x in current_data.get("daily_trend_basket", []) if str(x).upper() not in excluded]
            current_data["daily_mover_basket"] = [x for x in current_data.get("daily_mover_basket", []) if str(x).upper() not in excluded]
            mover_changes = current_data.get("daily_mover_changes")
            if isinstance(mover_changes, dict):
                for symbol in excluded:
                    mover_changes.pop(symbol, None)
            if old_basket.intersection(excluded):
                current_data["daily_basket_complete"] = False
            if old_trend_basket.intersection(excluded):
                current_data["daily_trend_basket_complete"] = False
            if old_mover_basket.intersection(excluded):
                current_data["daily_mover_basket_complete"] = False
            for key in ("pending_sqzmom15", "pending_rsi_fatigue", "pending_final_impulse5", "pending_final_impulse1m", "last_initial_sqzmom5_candle", "signal_cooldowns_until"):
                if isinstance(current_data.get(key), dict):
                    for symbol in excluded:
                        current_data[key].pop(symbol, None)
            tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(STATE_PATH)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def send_telegram(message: str, basket_symbols: list[str] | None = None) -> bool:
    """Return True only when Telegram confirms delivery of every message chunk."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        LOG.warning("Telegram secrets are not configured; no delivery confirmed")
        LOG.info("REPORT NOT SENT\n%s", message)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks: list[str] = []
    current = ""
    for line in message.splitlines():
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 3900 and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)

    # Telegram inline keyboards can only appear below their own message.
    # Send a compact controls message immediately BEFORE the report text so
    # every action is visible above the report rather than below it.
    keyboard = []
    delete_buttons = []
    for raw_symbol in dict.fromkeys(str(x).upper() for x in (basket_symbols or [])):
        callback_data = f"scanner3_remove:{raw_symbol}"
        if raw_symbol and len(callback_data.encode("utf-8")) <= 64:
            delete_buttons.append({"text": f"✖ حذف {raw_symbol}", "callback_data": callback_data})
    for index in range(0, len(delete_buttons), 2):
        keyboard.append(delete_buttons[index:index + 2])
    keyboard.append([
        {"text": "▶ START SCAN", "callback_data": "scanner3_start"},
        {"text": "■ STOP SCAN", "callback_data": "scanner3_stop"},
    ])
    keyboard.append([
        {"text": "📋 MANUAL REPORT", "callback_data": "scanner3_manual_report"},
    ])
    keyboard.append([
        {"text": "🧰 FILTER REPORT", "callback_data": "scanner3_filter_report"},
    ])
    reply_markup = {"inline_keyboard": keyboard}
    try:
        controls_payload = {
            "chat_id": chat_id,
            "text": "🎛 کنترل‌های اسکنر ۳ | دکمه‌های گزارش زیر",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        }
        controls_response = SESSION.post(url, json=controls_payload, timeout=25)
        controls_response.raise_for_status()
        controls_result = controls_response.json()
        if not controls_result.get("ok"):
            raise RuntimeError(f"Telegram rejected controls message: {controls_result}")

        for chunk in chunks:
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            # Telegram renders text_url entities in link blue without changing
            # the report's plain-text formatting. Apply only to Scanner 3
            # final-signal symbol names, not basket rows or other scanners.
            if "Scanner 3" in chunk and "━━ FINAL SIGNALS ━━" in chunk:
                entities = []
                for match in re.finditer(r"(?m)^[🟢🔴] ([A-Z0-9_]+) \| (?:BUY|SELL) \|", chunk):
                    symbol = match.group(1)
                    prefix = chunk[:match.start(1)]
                    offset = len(prefix.encode("utf-16-le")) // 2
                    length = len(symbol.encode("utf-16-le")) // 2
                    entities.append({
                        "type": "text_link",
                        "offset": offset,
                        "length": length,
                        "url": f"https://futures.kraken.com/trade/{symbol}",
                    })
                if entities:
                    payload["entities"] = entities
            response = SESSION.post(url, json=payload, timeout=25)
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError(f"Telegram rejected message: {result}")
    except Exception as exc:
        LOG.error("Telegram delivery was not confirmed: %s", exc)
        return False
    return True


def _draw_candles(ax, candles: list[Candle], start_index: int = 0) -> None:
    """Draw simple OHLC candles without requiring mplfinance."""
    from matplotlib.patches import Rectangle

    for index, candle in enumerate(candles, start=start_index):
        rising = candle.close >= candle.open
        color = "#26A69A" if rising else "#EF5350"
        ax.vlines(index, candle.low, candle.high, color=color, linewidth=1.0, zorder=2)
        body_low = min(candle.open, candle.close)
        body_height = abs(candle.close - candle.open)
        if body_height == 0:
            body_height = max(abs(candle.close) * 0.00005, 1e-8)
        ax.add_patch(Rectangle((index - 0.32, body_low), 0.64, body_height,
                               facecolor=color, edgecolor=color, linewidth=0.8, zorder=3))


def _format_chart_time_axis(ax, candles: list[Candle]) -> None:
    count = len(candles)
    if not count:
        return
    tick_count = min(8, count)
    positions = sorted(set(round(i * (count - 1) / max(tick_count - 1, 1))
                           for i in range(tick_count)))
    labels = [datetime.fromtimestamp(candles[pos].time / 1000, tz=timezone.utc).strftime("%m-%d %H:%M")
              for pos in positions]
    ax.set_xticks(positions)
    ax.set_xticklabels(labels, rotation=20, ha="right", fontsize=8)
    ax.set_xlim(-1, count)



# ---------------------------------------------------------------------------
# Scanner 10.3 LuxAlgo SMC Order Block calculation (chart rendering only).
# These functions are intentionally isolated from every signal/pending filter.
# ---------------------------------------------------------------------------
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_FILTER = "ATR"
SMC_OB_MITIGATION = "HIGHLOW"
SMC_OB_DISPLAY_COUNT = 5
SMC_COLORS = {
    ("internal", 1): "#3179F5", ("internal", -1): "#F77C80",
    ("swing", 1): "#1848CC", ("swing", -1): "#B22833",
}

@dataclass
class _SMCOrderBlock:
    # Keep LuxAlgo's raw parsedHighs/parsedLows ordering, including its
    # deliberate high-volatility swap, exactly as Scanner 10.3 does.
    bar_high: float
    bar_low: float
    bias: int
    source_index: int
    created_index: int


def _smc_true_ranges(candles: list[Candle]) -> list[float]:
    out = []
    for i, candle in enumerate(candles):
        out.append(candle.high-candle.low if i == 0 else max(
            candle.high-candle.low,
            abs(candle.high-candles[i-1].close),
            abs(candle.low-candles[i-1].close)))
    return out


def _smc_rma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    current = sum(values[:length]) / length
    out[length-1] = current
    for i in range(length, len(values)):
        current = (current*(length-1)+values[i])/length
        out[i] = current
    return out


def _smc_pine_leg_values(candles: list[Candle], length: int) -> list[int]:
    n=len(candles); legs=[0]*n; state=0
    highs=[x.high for x in candles]; lows=[x.low for x in candles]
    for i in range(n):
        if i >= length:
            pivot_i=i-length
            recent_high=max(highs[i-length+1:i+1])
            recent_low=min(lows[i-length+1:i+1])
            new_leg_high=highs[pivot_i]>recent_high
            new_leg_low=lows[pivot_i]<recent_low
            if new_leg_high: state=0
            elif new_leg_low: state=1
        legs[i]=state
    return legs


def _smc_pine_pivot_levels(candles: list[Candle], length: int):
    legs=_smc_pine_leg_values(candles,length)
    highs=[x.high for x in candles]; lows=[x.low for x in candles]
    out_high=[None]*len(candles); out_low=[None]*len(candles)
    pivot_high=None; pivot_low=None; previous_leg=legs[0] if legs else 0
    for i in range(1,len(candles)):
        if legs[i] != previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1: pivot_low=lows[candidate]
                else: pivot_high=highs[candidate]
        previous_leg=legs[i]
        out_high[i]=pivot_high; out_low[i]=pivot_low
    if out_high:
        out_high[0]=None; out_low[0]=None
    return out_high,out_low


def _smc_build_order_blocks(candles: list[Candle], length=SMC_INTERNAL_LENGTH, kind="internal"):
    """Port Scanner 10.3 LuxAlgo structure gating, OB extraction and mitigation."""
    n=len(candles)
    if n < max(SMC_OB_ATR_LENGTH,length)+2:
        return []
    atr=_smc_rma(_smc_true_ranges(candles),SMC_OB_ATR_LENGTH)
    parsed_high=[]; parsed_low=[]
    for i,bar in enumerate(candles):
        high_volatility=atr[i] is not None and (bar.high-bar.low)>=2.0*atr[i]
        parsed_high.append(bar.low if high_volatility else bar.high)
        parsed_low.append(bar.high if high_volatility else bar.low)
    legs=_smc_pine_leg_values(candles,length)
    if kind == "internal":
        swing_high_levels,swing_low_levels=_smc_pine_pivot_levels(candles,SMC_SWING_LENGTH)
    else:
        swing_high_levels=swing_low_levels=None
    pivot_high=None; pivot_low=None
    pivot_high_index=-1; pivot_low_index=-1
    pivot_high_crossed=False; pivot_low_crossed=False
    active=[]; previous_leg=legs[0]
    for i in range(1,n):
        if legs[i] != previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1:
                    pivot_low=candles[candidate].low
                    pivot_low_index=candidate
                    pivot_low_crossed=False
                else:
                    pivot_high=candles[candidate].high
                    pivot_high_index=candidate
                    pivot_high_crossed=False
        previous_leg=legs[i]
        high_extra=(kind != "internal" or
                    (pivot_high is not None and swing_high_levels[i] is not None
                     and pivot_high != swing_high_levels[i]))
        low_extra=(kind != "internal" or
                   (pivot_low is not None and swing_low_levels[i] is not None
                    and pivot_low != swing_low_levels[i]))
        if (high_extra and pivot_high is not None and not pivot_high_crossed
                and candles[i-1].close<=pivot_high and candles[i].close>pivot_high):
            pivot_high_crossed=True
            if i>pivot_high_index:
                idx=min(range(max(0,pivot_high_index),i),key=lambda k:parsed_low[k])
                active.insert(0,_SMCOrderBlock(parsed_high[idx],parsed_low[idx],1,idx,i))
                if len(active)>100: active.pop()
        if (low_extra and pivot_low is not None and not pivot_low_crossed
                and candles[i-1].close>=pivot_low and candles[i].close<pivot_low):
            pivot_low_crossed=True
            if i>pivot_low_index:
                idx=max(range(max(0,pivot_low_index),i),key=lambda k:parsed_high[k])
                active.insert(0,_SMCOrderBlock(parsed_high[idx],parsed_low[idx],-1,idx,i))
                if len(active)>100: active.pop()
        survivors=[]
        for ob in active:
            invalid=(ob.bias==-1 and candles[i].high>ob.bar_high) or (ob.bias==1 and candles[i].low<ob.bar_low)
            if not invalid: survivors.append(ob)
        active=survivors
    return [(kind,ob) for ob in active[:SMC_OB_DISPLAY_COUNT]]


def _smc_build_all_boxes(candles: list[Candle]):
    boxes=[]
    if SMC_INTERNAL_ENABLED:
        boxes.extend(_smc_build_order_blocks(candles,SMC_INTERNAL_LENGTH,"internal"))
    if SMC_SWING_ENABLED:
        boxes.extend(_smc_build_order_blocks(candles,SMC_SWING_LENGTH,"swing"))
    return boxes


def _smc_price_bounds(ob: _SMCOrderBlock):
    return min(ob.bar_high,ob.bar_low),max(ob.bar_high,ob.bar_low)


def _smc_visible_boxes(boxes, candles: list[Candle], visible_bars=50):
    if not candles: return []
    view=candles[-visible_bars:]
    lows=[bar.low for bar in view]; highs=[bar.high for bar in view]
    span=max(max(highs)-min(lows),max(highs)*0.001)
    y_min=min(lows)-span*0.08; y_max=max(highs)+span*0.08
    visible=[]
    for kind,ob in boxes:
        lo,hi=_smc_price_bounds(ob)
        if math.isfinite(lo) and math.isfinite(hi) and hi>y_min and lo<y_max:
            visible.append((kind,ob))
    return visible


def _draw_smc_boxes_10_3(ax, candles_all: list[Candle], visible_start: int, visible_bars=50):
    """Draw exact active Internal/Swing OB boxes from Scanner 10.3 on the price axis."""
    from matplotlib.patches import Rectangle
    boxes=_smc_build_all_boxes(candles_all)
    visible=_smc_visible_boxes(boxes,candles_all,visible_bars)
    for kind,ob in visible:
        lo,hi=_smc_price_bounds(ob)
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi<=lo:
            continue
        left=max(0,min(visible_bars-1,ob.source_index-visible_start))
        color=SMC_COLORS.get((kind,ob.bias),"#9CA3AF")
        ax.add_patch(Rectangle((left-0.42,lo),visible_bars-0.16-(left-0.42),hi-lo,
                               facecolor=color,edgecolor=color,alpha=0.28,linewidth=1.15,zorder=1))
        label=f"{kind.upper()} {'BULLISH' if ob.bias==1 else 'BEARISH'}"
        ax.text(visible_bars-0.8,(lo+hi)/2,label,color=color,fontsize=7,ha="right",va="center",
                bbox={"facecolor":"#111827","edgecolor":"none","alpha":0.72,"pad":1.2},zorder=5)
    return len(visible)


def create_btc_chart_images(btc_symbol: str, output_dir: str) -> tuple[str, str]:
    """Create BTC 30m+Impulse MACD and 1h+RSI charts from the latest 50 closed candles."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    candles_30m_all = fetch_candles(btc_symbol, "30m", 30 * 60 * 1000)
    candles_1h_all = fetch_candles(btc_symbol, "1h", 60 * 60 * 1000)
    warmup_needed = max(IMPULSE_LENGTH + IMPULSE_SIGNAL_LENGTH + 20, EXHAUSTION_RSI_LENGTH + 20)
    if len(candles_30m_all) < warmup_needed or len(candles_1h_all) < warmup_needed:
        raise RuntimeError(
            f"Insufficient closed BTC chart history (30m={len(candles_30m_all)}, 1h={len(candles_1h_all)})"
        )

    # Calculate indicators on the full fetched history, then display the last 50 bars.
    visible_30m = candles_30m_all[-50:]
    visible_1h = candles_1h_all[-50:]
    macd_all, macd_signal_all = impulse_macd_series(candles_30m_all)
    macd_values = macd_all[-50:]
    macd_signal_values = macd_signal_all[-50:]
    if len(macd_values) != 50 or len(macd_signal_values) != 50 or any(v is None for v in macd_values) or any(v is None for v in macd_signal_values):
        raise RuntimeError("Could not calculate 50 complete BTC Impulse MACD points")

    rsi_all = rsi_values([c.close for c in candles_1h_all], EXHAUSTION_RSI_LENGTH)
    valid_rsi = [float(value) for value in rsi_all if value is not None]
    rsi_ema_valid = ema(valid_rsi, 9)
    rsi_signal_all: list[float | None] = [None] * (len(rsi_all) - len(valid_rsi)) + rsi_ema_valid
    rsi_values_visible = rsi_all[-50:]
    rsi_signal_visible = rsi_signal_all[-50:]
    if len(rsi_values_visible) != 50 or any(v is None for v in rsi_values_visible) or any(v is None for v in rsi_signal_visible):
        raise RuntimeError("Could not calculate 50 complete BTC RSI and RSI-signal points")

    plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": 0.22})

    # Chart 1: 50 closed 30m BTC candles with Impulse MACD and its signal line.
    fig, (price_ax, macd_ax) = plt.subplots(
        2, 1, figsize=(13, 8), sharex=True,
        gridspec_kw={"height_ratios": [3, 1.25]}, constrained_layout=True
    )
    _draw_candles(price_ax, visible_30m)
    btc_box_count = _draw_smc_boxes_10_3(price_ax, candles_30m_all, len(candles_30m_all)-50, 50)
    price_ax.set_title(f"{btc_symbol} | 30-minute | Last 50 closed candles | LuxAlgo Internal + Swing OBs ({btc_box_count})", fontsize=13, weight="bold")
    price_ax.set_ylabel("Price (USD)")
    price_ax.grid(True, alpha=0.2)
    x30 = list(range(50))
    macd_ax.plot(x30, macd_values, color="#2962FF", linewidth=1.5, label="MD", zorder=2)
    macd_ax.plot(x30, macd_signal_values, color="#FF6D00", linewidth=1.5, label="Signal", zorder=2)
    _draw_impulse_neutral_zones(macd_ax, macd_values, macd_signal_values)
    btc_offset = len(candles_30m_all) - 50
    btc_markers = [
        (index - btc_offset, direction)
        for index, direction in impulse_macd_transition_markers(macd_all, macd_signal_all)
        if btc_offset <= index < btc_offset + 50
    ]
    for marker_direction, marker, marker_color in (
        ("BUY", "^", "#00C853"), ("SELL", "v", "#D50000")
    ):
        selected = [(index, macd_values[index]) for index, direction in btc_markers
                    if direction == marker_direction]
        if selected:
            macd_ax.scatter(
                [item[0] for item in selected], [item[1] for item in selected],
                marker=marker, color=marker_color, s=75, zorder=5,
                label=f"{marker_direction} direction change",
            )
    macd_ax.axhline(0, color="#888888", linewidth=0.8, alpha=0.8)
    macd_ax.set_ylabel("Impulse MD")
    macd_ax.legend(loc="upper left", ncol=2, frameon=False)
    _format_chart_time_axis(macd_ax, visible_30m)
    path_30m = str(Path(output_dir) / "btc_30m_macd.png")
    fig.savefig(path_30m, dpi=120, bbox_inches="tight")
    plt.close(fig)

    # Chart 2: 50 closed 1h BTC candles with RSI(14) and its EMA(9) signal line.
    fig, (price_ax, rsi_ax) = plt.subplots(
        2, 1, figsize=(13, 8), sharex=True,
        gridspec_kw={"height_ratios": [3, 1.25]}, constrained_layout=True
    )
    _draw_candles(price_ax, visible_1h)
    price_ax.set_title(f"{btc_symbol} | 1-hour | Last 50 closed candles", fontsize=13, weight="bold")
    price_ax.set_ylabel("Price (USD)")
    price_ax.grid(True, alpha=0.2)
    x1h = list(range(50))
    rsi_ax.plot(x1h, [float(v) for v in rsi_values_visible], color="#7E57C2", linewidth=1.6, label="RSI (14)")
    rsi_ax.plot(x1h, [float(v) for v in rsi_signal_visible], color="#FBC02D", linewidth=1.5, label="RSI Signal (EMA 9)")
    rsi_ax.axhline(70, color="#EF5350", linestyle="--", linewidth=0.8, alpha=0.8)
    rsi_ax.axhline(50, color="#888888", linestyle=":", linewidth=0.8, alpha=0.8)
    rsi_ax.axhline(30, color="#26A69A", linestyle="--", linewidth=0.8, alpha=0.8)
    rsi_ax.set_ylim(0, 100)
    rsi_ax.set_ylabel("RSI")
    rsi_ax.legend(loc="upper left", ncol=2, frameon=False)
    _format_chart_time_axis(rsi_ax, visible_1h)
    path_1h = str(Path(output_dir) / "btc_1h_rsi.png")
    fig.savefig(path_1h, dpi=120, bbox_inches="tight")
    plt.close(fig)
    return path_30m, path_1h


def create_symbol_1h_chart(symbol: str, output_dir: str, filename: str) -> str:
    """Create the required 50-closed-candle 1h price + Impulse MACD chart."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    candles_all = fetch_candles(symbol, MACD_TIMEFRAME, MACD_INTERVAL_MS)
    warmup = IMPULSE_LENGTH + IMPULSE_SIGNAL_LENGTH + 20
    if len(candles_all) < max(50, warmup):
        raise RuntimeError(f"Insufficient 1h history for {symbol}: {len(candles_all)} candles")
    md_all, sig_all = impulse_macd_series(candles_all)
    candles = candles_all[-50:]
    md = md_all[-50:]
    sig = sig_all[-50:]
    if len(candles) != 50 or any(v is None for v in md) or any(v is None for v in sig):
        raise RuntimeError(f"Could not calculate 50 complete Impulse MACD points for {symbol}")
    plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": 0.22})
    fig, (price_ax, macd_ax) = plt.subplots(2, 1, figsize=(13, 8), sharex=True,
        gridspec_kw={"height_ratios": [3, 1.25]}, constrained_layout=True)
    _draw_candles(price_ax, candles)
    box_count = _draw_smc_boxes_10_3(price_ax, candles_all, len(candles_all)-50, 50)
    price_ax.set_title(f"{symbol} | 1-hour | Last 50 closed candles | LuxAlgo Internal + Swing OBs ({box_count})", fontsize=13, weight="bold")
    price_ax.set_ylabel("Price")
    price_ax.grid(True, alpha=0.2)
    x = list(range(50))
    macd_ax.plot(x, md, color="#2962FF", linewidth=1.5, label="MD", zorder=2)
    macd_ax.plot(x, [float(v) for v in sig], color="#FF6D00", linewidth=1.5, label="Signal", zorder=2)
    _draw_impulse_neutral_zones(macd_ax, md, sig)
    chart_offset = len(candles_all) - 50
    chart_markers = [
        (index - chart_offset, direction)
        for index, direction in impulse_macd_transition_markers(md_all, sig_all)
        if chart_offset <= index < chart_offset + 50
    ]
    for marker_direction, marker, marker_color in (
        ("BUY", "^", "#00C853"), ("SELL", "v", "#D50000")
    ):
        selected = [(index, md[index]) for index, direction in chart_markers
                    if direction == marker_direction]
        if selected:
            macd_ax.scatter(
                [item[0] for item in selected], [item[1] for item in selected],
                marker=marker, color=marker_color, s=75, zorder=5,
                label=f"{marker_direction} direction change",
            )
    macd_ax.axhline(0, color="#888888", linewidth=0.8, alpha=0.8)
    macd_ax.set_ylabel("Impulse MD")
    macd_ax.legend(loc="upper left", ncol=2, frameon=False)
    _format_chart_time_axis(macd_ax, candles)
    path = str(Path(output_dir) / filename)
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)
    return path


def send_telegram_report_with_images(message: str, image_items: list[tuple[str, str]],
                                    basket_symbols: list[str] | None = None) -> bool:
    """Send chart photos first and the complete searchable text report last."""
    valid_images: list[tuple[str, str]] = []
    for path, caption in image_items:
        fp = Path(path)
        try:
            if not fp.is_file() or fp.stat().st_size < 1000:
                raise RuntimeError("missing or undersized PNG")
            with fp.open("rb") as handle:
                if handle.read(8) != b"\x89PNG\r\n\x1a\n":
                    raise RuntimeError("invalid PNG signature")
            valid_images.append((path, caption))
        except Exception as exc:
            # A broken chart for one symbol must never suppress the text report
            # or the charts belonging to other independent symbols.
            LOG.warning("Chart skipped for %s only; text report continues: %s", path, exc)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        LOG.warning("Telegram secrets are not configured; no delivery confirmed")
        return False

    photo_url = f"https://api.telegram.org/bot{token}/sendPhoto"
    for path, caption in valid_images:
        delivered = False
        for attempt in range(2):
            try:
                with open(path, "rb") as handle:
                    response = SESSION.post(photo_url, data={"chat_id": chat_id, "caption": caption[:1000]},
                        files={"photo": (Path(path).name, handle, "image/png")}, timeout=90)
                response.raise_for_status()
                if not response.json().get("ok"):
                    raise RuntimeError("Telegram sendPhoto returned ok=false")
                delivered = True
                break
            except Exception as exc:
                LOG.warning("Photo send failed (%s, attempt %d): %s", path, attempt + 1, exc)
                if attempt == 0:
                    time.sleep(2)
        if not delivered:
            LOG.warning("Photo delivery failed for %s; text report will still be sent last.", path)

    # Send the complete report AFTER the photos so it is the latest visible
    # Telegram message, including BTC status, all three baskets and inline controls.
    text_delivered = send_telegram(message, basket_symbols=basket_symbols)
    if not text_delivered:
        LOG.error("Chart photos may have been delivered, but the final text report was not confirmed.")
        return False
    LOG.info("Telegram text report delivered after %d chart photo(s).", len(valid_images))
    return True

def _active_signal_cooldowns(cooldowns: dict[str, Any], now_ms: int) -> dict[str, int]:
    """Return only unexpired per-symbol cooldowns, normalizing persisted values."""
    active: dict[str, int] = {}
    for symbol, until in cooldowns.items():
        try:
            expiry = int(until)
        except (TypeError, ValueError, OverflowError):
            continue
        if expiry > now_ms:
            active[str(symbol).upper()] = expiry
    return active


def _filter_signals_by_cooldown(
    items: list[dict[str, Any]], cooldowns: dict[str, int]
) -> list[dict[str, Any]]:
    """BUY and SELL share the same cooldown key for each symbol."""
    return [item for item in items if str(item.get("symbol", "")).upper() not in cooldowns]



# ---------------------------------------------------------------------------
# Native Technical Ratings — calculated only from closed Kraken Futures candles.
# Formula/conditions are ported from TradingView TechnicalRating v3 (2024-11-29),
# © TradingView, MPL-2.0: https://www.mozilla.org/en-US/MPL/2.0/ .
# No TradingView API, ticker resolution, or symbol search is used.
# ---------------------------------------------------------------------------

def _wma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    denom = length * (length + 1) / 2
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        out[i] = sum(v * (j + 1) for j, v in enumerate(window)) / denom
    return out


def _rolling_mean_deviation(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        mean = sum(window) / length
        out[i] = sum(abs(v - mean) for v in window) / length
    return out


def _rolling_midpoint(candles: list[Candle], length: int) -> list[float | None]:
    highs = rolling_extreme([c.high for c in candles], length, True)
    lows = rolling_extreme([c.low for c in candles], length, False)
    return [((float(h) + float(l)) / 2.0) if h is not None and l is not None else None
            for h, l in zip(highs, lows)]


def _stoch_series(candles: list[Candle], length: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(candles)
    for i in range(length - 1, len(candles)):
        highest = max(c.high for c in candles[i-length+1:i+1])
        lowest = min(c.low for c in candles[i-length+1:i+1])
        span = highest - lowest
        out[i] = None if span == 0 else 100.0 * (candles[i].close - lowest) / span
    return out


def _stoch_rsi_series(closes: list[float], rsi_length: int = 14,
                      stoch_length: int = 14) -> list[float | None]:
    rsis = rsi_values(closes, rsi_length)
    out: list[float | None] = [None] * len(closes)
    for i in range(len(closes)):
        if i < stoch_length - 1:
            continue
        window = rsis[i-stoch_length+1:i+1]
        if any(v is None for v in window):
            continue
        low, high = min(float(v) for v in window), max(float(v) for v in window)
        out[i] = None if high == low else 100.0 * (float(rsis[i]) - low) / (high - low)
    return out


def _dmi_series(candles: list[Candle], length: int = 14) -> tuple[list[float | None], list[float | None]]:
    n = len(candles)
    plus = [0.0] * n
    minus = [0.0] * n
    tr = [0.0] * n
    for i in range(1, n):
        up = candles[i].high - candles[i-1].high
        down = candles[i-1].low - candles[i].low
        plus[i] = up if up > down and up > 0 else 0.0
        minus[i] = down if down > up and down > 0 else 0.0
        tr[i] = max(candles[i].high-candles[i].low,
                    abs(candles[i].high-candles[i-1].close),
                    abs(candles[i].low-candles[i-1].close))
    psm: list[float | None] = [None] * n
    msm: list[float | None] = [None] * n
    tsm: list[float | None] = [None] * n
    if n > length:
        psm[length] = sum(plus[1:length+1])
        msm[length] = sum(minus[1:length+1])
        tsm[length] = sum(tr[1:length+1])
        for i in range(length+1, n):
            psm[i] = float(psm[i-1]) - float(psm[i-1])/length + plus[i]
            msm[i] = float(msm[i-1]) - float(msm[i-1])/length + minus[i]
            tsm[i] = float(tsm[i-1]) - float(tsm[i-1])/length + tr[i]
    pdi: list[float | None] = [None] * n
    mdi: list[float | None] = [None] * n
    for i in range(n):
        if tsm[i] is not None and float(tsm[i]) > 0:
            pdi[i] = 100.0 * float(psm[i]) / float(tsm[i])
            mdi[i] = 100.0 * float(msm[i]) / float(tsm[i])
    return pdi, mdi


def _rating_status(score: float | None) -> str:
    if score is None or not math.isfinite(score):
        return "N/A"
    return "BUY" if score > 0.1 else "SELL" if score < -0.1 else "NEUTRAL"


def _technical_rating_adx_value(adx_now: float, adx_previous: float,
                                 plus_di: float, minus_di: float) -> float:
    """TradingView Technical Ratings ADX(14,14): buy on rising ADX, sell on falling ADX."""
    if adx_now > 20.0 and adx_now > adx_previous and plus_di > minus_di:
        return 1.0
    if adx_now > 20.0 and adx_now < adx_previous and plus_di < minus_di:
        return -1.0
    return 0.0


def calculate_technical_rating(candles: list[Candle]) -> str:
    """Return TradingView-style Overall Technical Rating from closed OHLCV bars."""
    if len(candles) < 260:
        return "N/A"
    close = [c.close for c in candles]
    high = [c.high for c in candles]
    low = [c.low for c in candles]
    volume = [max(0.0, c.volume) for c in candles]
    price = close[-1]
    ma_ratings: list[float] = []
    other_ratings: list[float] = []

    def add_rating(target: list[float], value: float | None) -> None:
        if value is not None and math.isfinite(float(value)):
            target.append(float(value))

    # 15 Moving Average ratings: SMA/EMA 10,20,30,50,100,200 + HMA9 + VWMA20 + Ichimoku.
    for length in (10, 20, 30, 50, 100, 200):
        series = sma(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    for length in (10, 20, 30, 50, 100, 200):
        series = ema(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    wma_half = _wma(close, 4)
    wma_full = _wma(close, 9)
    hma_source = [2.0*float(a)-float(b) if a is not None and b is not None else 0.0
                  for a,b in zip(wma_half,wma_full)]
    hma = _wma(hma_source, 3)
    add_rating(ma_ratings, math.copysign(1.0, price-float(hma[-1])) if hma[-1] is not None and price != float(hma[-1]) else 0.0 if hma[-1] is not None else None)
    vwma: list[float | None] = [None] * len(close)
    for i in range(19, len(close)):
        vol_sum = sum(volume[i-19:i+1])
        if vol_sum > 0:
            vwma[i] = sum(close[j]*volume[j] for j in range(i-19,i+1))/vol_sum
    add_rating(ma_ratings, math.copysign(1.0, price-float(vwma[-1])) if vwma[-1] is not None and price != float(vwma[-1]) else 0.0 if vwma[-1] is not None else None)

    conversion = _rolling_midpoint(candles, 9)
    base = _rolling_midpoint(candles, 26)
    span_b = _rolling_midpoint(candles, 52)
    span_a: list[float | None] = [None] * len(close)
    for i in range(len(close)):
        if conversion[i] is not None and base[i] is not None:
            span_a[i] = (float(conversion[i])+float(base[i]))/2.0
    cloud_index = len(close)-1-26
    if cloud_index >= 0 and all(x[cloud_index] is not None for x in (span_a,span_b)) and all(x[-1] is not None for x in (conversion,base)):
        lead1, lead2 = float(span_a[cloud_index]), float(span_b[cloud_index])
        con, bas = float(conversion[-1]), float(base[-1])
        bull = lead1 > lead2 and bas > lead1 and con > bas and price > con
        bear = lead1 < lead2 and bas < lead1 and con < bas and price < con
        add_rating(ma_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    # 11 oscillator ratings, using TradingView TechnicalRating v3 conditions.
    rsi = rsi_values(close, 14)
    if len(rsi) > 1 and rsi[-1] is not None and rsi[-2] is not None:
        add_rating(other_ratings, 1.0 if rsi[-1] < 30 and rsi[-2] < rsi[-1] else -1.0 if rsi[-1] > 70 and rsi[-2] > rsi[-1] else 0.0)

    raw_stoch = _stoch_series(candles,14)
    k_stoch = sma(raw_stoch,3)
    d_stoch = sma([float(v) if v is not None else None for v in k_stoch],3)
    if k_stoch[-1] is not None and d_stoch[-1] is not None:
        add_rating(other_ratings, 1.0 if k_stoch[-1] < 20 and d_stoch[-1] < 20 and k_stoch[-1] > d_stoch[-1] else -1.0 if k_stoch[-1] > 80 and d_stoch[-1] > 80 and k_stoch[-1] < d_stoch[-1] else 0.0)

    typical = [(h+l+c)/3.0 for h,l,c in zip(high,low,close)]
    cci_sma = sma(typical,20)
    cci_dev = _rolling_mean_deviation(typical,20)
    cci = [((typical[i]-float(cci_sma[i]))/(0.015*float(cci_dev[i])))
           if cci_sma[i] is not None and cci_dev[i] is not None and cci_dev[i] > 0 else None
           for i in range(len(close))]
    if cci[-1] is not None and cci[-2] is not None:
        add_rating(other_ratings, 1.0 if cci[-1] < -100 and cci[-1] > cci[-2] else -1.0 if cci[-1] > 100 and cci[-1] < cci[-2] else 0.0)

    adx = adx_values(candles,14)
    pdi, mdi = _dmi_series(candles,14)
    if adx[-1] is not None and adx[-2] is not None and pdi[-1] is not None and mdi[-1] is not None:
        add_rating(other_ratings, _technical_rating_adx_value(
            float(adx[-1]), float(adx[-2]), float(pdi[-1]), float(mdi[-1])
        ))

    hl2 = [(h+l)/2.0 for h,l in zip(high,low)]
    ao_fast, ao_slow = sma(hl2,5), sma(hl2,34)
    ao = [float(a)-float(b) if a is not None and b is not None else None for a,b in zip(ao_fast,ao_slow)]
    if len(ao)>=3 and all(v is not None for v in ao[-3:]):
        a0,a1,a2 = float(ao[-1]),float(ao[-2]),float(ao[-3])
        bull = (a1 <= 0 < a0) or (a0 > 0 and a1 > 0 and a0 > a1 and a2 > a1)
        bear = (a1 >= 0 > a0) or (a0 < 0 and a1 < 0 and a0 < a1 and a2 < a1)
        add_rating(other_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    if len(close)>10:
        momentum_now, momentum_prev = close[-1]-close[-11], close[-2]-close[-12]
        add_rating(other_ratings, 1.0 if momentum_now > momentum_prev else -1.0 if momentum_now < momentum_prev else 0.0)

    macd_line = [float(a)-float(b) for a,b in zip(ema(close,12),ema(close,26))]
    macd_signal = ema(macd_line,9)
    if macd_signal[-1] is not None:
        add_rating(other_ratings, 1.0 if macd_line[-1] > macd_signal[-1] else -1.0 if macd_line[-1] < macd_signal[-1] else 0.0)

    stoch_rsi_raw = _stoch_rsi_series(close,14,14)
    k_srsi = sma(stoch_rsi_raw,3)
    d_srsi = sma([float(v) if v is not None else None for v in k_srsi],3)
    ema50 = ema(close,50)
    if k_srsi[-1] is not None and d_srsi[-1] is not None and ema50[-1] is not None:
        down_trend, up_trend = price < float(ema50[-1]), price > float(ema50[-1])
        add_rating(other_ratings, 1.0 if down_trend and k_srsi[-1] < 20 and d_srsi[-1] < 20 and k_srsi[-1] > d_srsi[-1] else -1.0 if up_trend and k_srsi[-1] > 80 and d_srsi[-1] > 80 and k_srsi[-1] < d_srsi[-1] else 0.0)

    wr: list[float | None] = [None] * len(close)
    for i in range(13,len(close)):
        hh=max(high[i-13:i+1]); ll=min(low[i-13:i+1])
        wr[i] = None if hh == ll else -100.0*(hh-close[i])/(hh-ll)
    if wr[-1] is not None and wr[-2] is not None:
        add_rating(other_ratings, 1.0 if wr[-1] < -80 and wr[-1] > wr[-2] else -1.0 if wr[-1] > -20 and wr[-1] < wr[-2] else 0.0)

    ema13 = ema(close,13)
    if ema13[-1] is not None and ema13[-2] is not None and ema50[-1] is not None:
        bull_power, bear_power = high[-1]-float(ema13[-1]), low[-1]-float(ema13[-1])
        bull_prev, bear_prev = high[-2]-float(ema13[-2]), low[-2]-float(ema13[-2])
        up_trend, down_trend = price > float(ema50[-1]), price < float(ema50[-1])
        add_rating(other_ratings, 1.0 if up_trend and bear_power < 0 and bear_power > bear_prev else -1.0 if down_trend and bull_power > 0 and bull_power < bull_prev else 0.0)

    bp: list[float] = []
    tr: list[float] = []
    for i,candle in enumerate(candles):
        prev_close = candles[i-1].close if i else candle.close
        bp.append(candle.close-min(candle.low,prev_close))
        tr.append(max(candle.high,candles[i-1].close if i else candle.close)-min(candle.low,candles[i-1].close if i else candle.close))
    uo = None
    if len(close)>=28:
        def ratio(length: int) -> float | None:
            den=sum(tr[-length:])
            return None if den == 0 else sum(bp[-length:])/den
        r7, r14, r28 = ratio(7), ratio(14), ratio(28)
        if r7 is not None and r14 is not None and r28 is not None:
            uo = 100.0*(4.0*r7+2.0*r14+r28)/7.0
    if uo is not None:
        add_rating(other_ratings, 1.0 if uo > 70 else -1.0 if uo < 30 else 0.0)

    ma_score = sum(ma_ratings)/len(ma_ratings) if ma_ratings else None
    other_score = sum(other_ratings)/len(other_ratings) if other_ratings else None
    if ma_score is None and other_score is None:
        return "N/A"
    total_score = ((ma_score or 0.0)+(other_score or 0.0))/2.0 if ma_score is not None and other_score is not None else (ma_score if ma_score is not None else other_score)
    return _rating_status(total_score)


def fetch_technical_ratings(symbols: list[str], bundles: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Calculate Overall Technical Ratings locally from each symbol's closed Kraken candles."""
    result: dict[str, dict[str, str]] = {}
    timeframe_keys = {"5m":"c5", "15m":"c15", "30m":"c30"}
    for raw_symbol in dict.fromkeys(str(s).upper() for s in symbols):
        bundle = bundles.get(raw_symbol, {})
        ratings: dict[str, str] = {}
        for timeframe, key in timeframe_keys.items():
            candles = bundle.get(key, [])
            try:
                ratings[timeframe] = calculate_technical_rating(candles) if len(candles) >= 260 else "N/A"
            except Exception as exc:
                ratings[timeframe] = "N/A"
                LOG.warning("Technical Ratings failed for %s %s; only this symbol/timeframe is skipped: %s",
                            raw_symbol, timeframe, exc)
        result[raw_symbol] = ratings
        if any(value == "N/A" for value in ratings.values()):
            LOG.warning("Native Technical Ratings incomplete for %s: %s", raw_symbol,
                        "/".join(ratings.get(tf,"N/A") for tf in ("5m","15m","30m")))
    return result


def fetch_signal_reporting_indicators(symbol: str, bundle: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Fetch/calculate report-only Technical Ratings and LazyBear Impulse MACD from 5m to 1d."""
    timeframe_specs = (
        ("5m", "c5", SQZ_INTERVAL_MS),
        ("15m", "c15", INTERVAL_15M_MS),
        ("30m", "c30", 30 * 60 * 1000),
        ("1h", "c1h", INTERVAL_1H_MS),
        ("4h", "c4h", 4 * 60 * 60 * 1000),
        ("1d", "c1d", DAILY_INTERVAL_MS),
    )
    ratings: dict[str, str] = {}
    macd: dict[str, str] = {}
    for timeframe, bundle_key, interval_ms in timeframe_specs:
        try:
            candles = bundle.get(bundle_key)
            if candles is None:
                candles = fetch_candles(symbol, timeframe, interval_ms)
                bundle[bundle_key] = candles
            if not candles or candle_is_stale(candles[-1], interval_ms):
                ratings[timeframe] = "N/A"
                macd[timeframe] = "N/A"
                continue
            try:
                ratings[timeframe] = calculate_technical_rating(candles) if len(candles) >= 260 else "N/A"
            except Exception as exc:
                ratings[timeframe] = "N/A"
                LOG.warning("Signal report Technical Ratings unavailable for %s %s: %s", symbol, timeframe, exc)
            try:
                macd[timeframe] = impulse_macd_direction(candles) or "N/A"
            except Exception as exc:
                macd[timeframe] = "N/A"
                LOG.warning("Signal report Impulse MACD unavailable for %s %s: %s", symbol, timeframe, exc)
        except Exception as exc:
            ratings[timeframe] = "N/A"
            macd[timeframe] = "N/A"
            LOG.warning("Signal report indicators unavailable for %s %s: %s", symbol, timeframe, exc)
    return ratings, macd


def fetch_btc_reporting_technical_ratings(
    btc_symbol: str,
    btc_bundle: dict[str, Any],
    existing_ratings: dict[str, str],
) -> dict[str, str]:
    """Add BTC-only 1h/4h/1d All Technical Ratings for display; never used as a signal gate."""
    ratings = dict(existing_ratings)
    timeframe_specs = (
        ("1h", btc_bundle.get("c1h"), INTERVAL_1H_MS),
        ("4h", None, 4 * 60 * 60 * 1000),
        ("1d", None, 24 * 60 * 60 * 1000),
    )
    for timeframe, candles, interval_ms in timeframe_specs:
        try:
            if candles is None:
                candles = fetch_candles(btc_symbol, timeframe, interval_ms)
                btc_bundle[f"c{timeframe}"] = candles
            if len(candles) < 260:
                ratings[timeframe] = "N/A"
                LOG.warning("BTC %s Technical Ratings unavailable: only %d closed candles",
                            timeframe, len(candles))
                continue
            if candle_is_stale(candles[-1], interval_ms):
                ratings[timeframe] = "N/A"
                LOG.warning("BTC %s Technical Ratings unavailable: latest closed candle is stale",
                            timeframe)
                continue
            ratings[timeframe] = calculate_technical_rating(candles)
        except Exception as exc:
            ratings[timeframe] = "N/A"
            LOG.warning("BTC %s Technical Ratings report value unavailable: %s", timeframe, exc)
    return ratings


def _ratings_conflict(direction: str, ratings: dict[str, str]) -> list[str]:
    """Strict alignment gate: 5m/15m/30m ratings must equal the signal direction."""
    expected = str(direction).upper()
    return [tf for tf in ("5m", "15m", "30m")
            if str(ratings.get(tf, "N/A")).upper() != expected]


def _btc_ratings_consensus(ratings: dict[str, str]) -> str | None:
    """Return BUY/SELL only when BTC All ratings agree on 15m, 30m and 1h."""
    values = [str(ratings.get(tf, "N/A")).upper() for tf in ("15m", "30m", "1h")]
    if values[0] in ("BUY", "SELL") and values.count(values[0]) == 3:
        return values[0]
    return None


def fetch_symbol_bundle(symbol: str) -> tuple[str, dict[str, Any]]:
    """Fetch closed candles once per symbol for all independent 7.97 stages."""
    try:
        c5 = fetch_candles(symbol, "5m", SQZ_INTERVAL_MS)
        c15 = fetch_candles(symbol, "15m", INTERVAL_15M_MS)
        c30 = fetch_candles(symbol, "30m", 30 * 60 * 1000)
        c1h = fetch_candles(symbol, "1h", INTERVAL_1H_MS)
        if min(len(c5), len(c15), len(c30), len(c1h)) < 60:
            return symbol, {"reason": "insufficient_history"}
        for candles, interval, tf in ((c5,SQZ_INTERVAL_MS,"5m"),(c15,INTERVAL_15M_MS,"15m"),
                                      (c30,30*60*1000,"30m"),(c1h,INTERVAL_1H_MS,"1h")):
            if candle_is_stale(candles[-1], interval):
                return symbol, {"reason":"stale_candles", "timeframe":tf}
        h1 = rsi_values([c.close for c in c1h], 14)
        rsi1h = float(h1[-1]) if h1 and h1[-1] is not None else None
        colors15 = histogram_colors(sqzmom_histogram(c15))
        impulse1h = impulse_macd_direction(c1h)
        return symbol, {"reason":"ok", "c5":c5, "c15":c15, "c30":c30, "c1h":c1h,
                        "rsi_1h":rsi1h, "sqz5":detect_sqzmom_signal(c5),
                        "sqz15_color": colors15[-1] if colors15 else None,
                        "macd_1h_direction": impulse1h,
                        "macd_15m_direction":impulse_macd_direction(c15) or "N/A",
                        "macd_5m_direction":impulse_macd_direction(c5) or "N/A"}
    except Exception as exc:
        LOG.warning("Market %s skipped: %s", symbol, exc)
        return symbol, {"reason":"fetch_or_analysis_error", "error":str(exc)}


def _sqzmom_15m_confirms(color: str | None, direction: str) -> bool:
    if direction == "BUY":
        return color in ("LIGHT_GREEN", "DARK_RED")
    if direction == "SELL":
        return color in ("DARK_GREEN", "LIGHT_RED")
    return False


def _has_live_pending_direction(pending15: dict[str, Any], pending_rsi: dict[str, Any],
                                symbol: str, direction: str, now_ms: int) -> bool:
    """Prevent repeated same-direction 5m events from resetting a live wait timer."""
    for basket in (pending15, pending_rsi):
        entry = basket.get(symbol)
        if not isinstance(entry, dict) or entry.get("direction") != direction:
            continue
        try:
            if int(entry.get("expires_at", 0) or 0) > now_ms:
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def _downstream_filters(bundle: dict[str, Any], direction: str) -> tuple[bool, dict[str, Any]]:
    """Re-run every post-5m filter; the initial 5m SQZMOM is deliberately excluded."""
    c5, c15, c1h = bundle["c5"], bundle["c15"], bundle["c1h"]
    a5s, a15s = adx_values(c5), adx_values(c15)
    a5 = a5s[-1] if a5s else None
    a15 = a15s[-1] if a15s else None
    impulse = impulse_macd_direction(c1h)
    adx_ok = a5 is not None and a15 is not None and a5 > ADX_MINIMUM and a15 > ADX_MINIMUM
    macd_ok = impulse == direction
    exhaustion = exhaustion_blocks_signal(c15, direction)
    ok = adx_ok and macd_ok and not exhaustion
    return ok, {"adx_5m":round(a5,4) if a5 is not None else None,
                "adx_blocked":not adx_ok, "impulse_1h_blocked":not macd_ok,
                "adx_15m":round(a15,4) if a15 is not None else None,
                "macd_1h_direction":impulse or "N/A",
                "macd_15m_direction":impulse_macd_direction(c15) or "N/A",
                "exhaustion_blocked":exhaustion}



def _rsi_is_fatigued(rsi: float | None, direction: str) -> bool:
    return rsi is not None and ((direction == "BUY" and rsi > 70) or
                                (direction == "SELL" and rsi < 30))


def _next_report_number(scanner_state: dict[str, Any]) -> tuple[str, int]:
    today = datetime.now(REPORT_TIMEZONE).date().isoformat()
    if scanner_state.get("report_date_tehran") == today:
        return today, int(scanner_state.get("report_counter_tehran", 0)) + 1
    return today, 1


def _ordered_signals(items: list[dict[str, Any]], btc_direction: str | None = None) -> list[dict[str, Any]]:
    """Sort by each signal's own direction and movement; BTC is not a dependency."""
    return sort_signals(items, "N/A")


def _weekly_change_pct(candles: list[Candle], current_price: Any) -> float | None:
    """Current price versus the close seven daily candles before the latest close."""
    if len(candles) < 8:
        return None
    recent = candles[-8:]
    if any(recent[i].time - recent[i - 1].time != 24 * 60 * 60 * 1000
           for i in range(1, len(recent))):
        return None
    try:
        price = float(current_price)
        reference = float(recent[0].close)
        if not math.isfinite(price) or not math.isfinite(reference) or price <= 0 or reference <= 0:
            return None
        return (price / reference - 1.0) * 100.0
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


def _fetch_weekly_change(symbol: str, ticker: dict) -> tuple[str, float | None]:
    try:
        daily = fetch_candles(symbol, "1d", DAILY_INTERVAL_MS)
        return symbol, _weekly_change_pct(daily, ticker.get("last") or ticker.get("markPrice"))
    except Exception as exc:
        LOG.warning("Weekly change unavailable for %s: %s", symbol, exc)
        return symbol, None


def _timeframe_efficiency_ratio(candles: list[Candle], length: int = DAILY_STRENGTH_LENGTH) -> float | None:
    """Kaufman ER on the latest length closed price changes of any timeframe."""
    if len(candles) < length + 1:
        return None
    recent = candles[-(length + 1):]
    path = sum(abs(recent[i].close - recent[i - 1].close) for i in range(1, len(recent)))
    if not math.isfinite(path) or path <= 0:
        return 0.0 if path == 0 else None
    net = abs(recent[-1].close - recent[0].close)
    return max(0.0, min(1.0, net / path))


def _daily_efficiency_ratio(candles: list[Candle], length: int = DAILY_STRENGTH_LENGTH) -> float | None:
    """Kaufman ER on the latest length contiguous closed daily price changes."""
    if len(candles) < length + 1:
        return None
    recent = candles[-(length + 1):]
    if any(recent[i].time - recent[i - 1].time != DAILY_INTERVAL_MS for i in range(1, len(recent))):
        return None
    return _timeframe_efficiency_ratio(recent, length)


def _daily_strength_score(adx_1d: float, er_1d: float) -> float:
    """Equal-weight score: ADX (0-100) and Kaufman ER (0-1), both on 0-100 scale."""
    adx_score = max(0.0, min(100.0, float(adx_1d)))
    er_score = max(0.0, min(1.0, float(er_1d))) * 100.0
    return (adx_score + er_score) / 2.0


def _fetch_weekly_and_daily_strength(symbol: str, ticker: dict) -> tuple[str, float | None, dict[str, float] | None]:
    """Fetch one daily history per contract for both weekly and daily-strength rankings."""
    try:
        daily = fetch_candles(symbol, "1d", DAILY_INTERVAL_MS)
        weekly = _weekly_change_pct(daily, ticker.get("last") or ticker.get("markPrice"))
        adx_series = adx_values(daily, DAILY_STRENGTH_LENGTH)
        adx_1d = adx_series[-1] if adx_series else None
        er_1d = _daily_efficiency_ratio(daily, DAILY_STRENGTH_LENGTH)
        recent_adx = daily[-(2 * DAILY_STRENGTH_LENGTH):]
        history_ok = (
            len(recent_adx) == 2 * DAILY_STRENGTH_LENGTH
            and all(recent_adx[i].time - recent_adx[i - 1].time == DAILY_INTERVAL_MS
                    for i in range(1, len(recent_adx)))
            and not candle_is_stale(daily[-1], DAILY_INTERVAL_MS)
        )
        metrics = None
        if history_ok and adx_1d is not None and er_1d is not None:
            metrics = {
                "adx_1d": float(adx_1d),
                "er_1d": float(er_1d),
                "daily_score": _daily_strength_score(float(adx_1d), float(er_1d)),
            }
        return symbol, weekly, metrics
    except Exception as exc:
        LOG.warning("Daily ranking data unavailable for %s: %s", symbol, exc)
        return symbol, None, None


def build_weekly_mover_basket(instruments: list[dict], tickers: dict[str, dict],
                              btc_symbol: str, excluded_symbols: set[str] | None = None,
                              xaut_symbol: str = XAUT_SYMBOL) -> list[str]:
    """Choose up to ten strongest positive and ten strongest negative 7-day movers.

    One representative tradable contract is used per underlying currency pair;
    BTC and XAUT are reserved as permanent independent scan symbols.
    """
    excluded_symbols = {str(x).upper() for x in (excluded_symbols or set())}
    excluded_pairs: set[str] = set()
    for instrument in instruments:
        excluded_symbol = str(instrument.get("symbol", "")).upper()
        if excluded_symbol not in excluded_symbols:
            continue
        excluded_ticker = tickers.get(excluded_symbol, {})
        excluded_pair = str(excluded_ticker.get("pair") or instrument.get("pair") or "").upper()
        excluded_base = excluded_pair.split(":", 1)[0].split("/", 1)[0]
        if excluded_base:
            excluded_pairs.add(excluded_base)
    preferred: dict[str, tuple[tuple, str]] = {}
    prefix_rank = {"PF": 0, "PI": 1, "FF": 2, "FI": 3}
    for instrument in instruments:
        symbol = str(instrument.get("symbol", "")).upper()
        ticker = tickers.get(symbol)
        if not symbol or not ticker or symbol in {btc_symbol, xaut_symbol}:
            continue
        pair = str(ticker.get("pair") or instrument.get("pair") or "").upper()
        base = pair.split(":", 1)[0].split("/", 1)[0]
        if not pair or base in ("XBT", "BTC", "XAUT") or base in excluded_pairs:
            continue
        tag_rank = 0 if str(ticker.get("tag", "")).lower() == "perpetual" else 1
        prefix = symbol.split("_", 1)[0]
        try:
            maturity = int(instrument.get("maturityTime") or ticker.get("maturityTime") or 0)
        except (TypeError, ValueError, OverflowError):
            maturity = 0
        rank = (tag_rank, prefix_rank.get(prefix, 9), maturity if maturity > 0 else 0, symbol)
        current = preferred.get(pair)
        if current is None or rank < current[0]:
            preferred[pair] = (rank, symbol)

    candidates = sorted(value[1] for value in preferred.values()
                        if value[1] not in excluded_symbols)
    if not candidates:
        raise RuntimeError("No eligible non-BTC Kraken Futures contracts for weekly basket")

    changes: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(_fetch_weekly_change, symbol, tickers[symbol]): symbol
            for symbol in candidates
        }
        for future in as_completed(futures):
            symbol, change = future.result()
            if change is not None:
                changes[symbol] = change

    positive = sorted(((s, v) for s, v in changes.items() if v > 0),
                      key=lambda item: item[1], reverse=True)[:10]
    negative = sorted(((s, v) for s, v in changes.items() if v < 0),
                      key=lambda item: item[1])[:10]
    # Before twenty eligible movers are available, return the partial basket rather
    # than stopping the cycle. The caller scans these members and retries selection
    # on the next cycle until ten gainers and ten losers are available.
    selected = [symbol for symbol, _ in positive] + [symbol for symbol, _ in negative]
    LOG.info("Weekly mover basket: gainers=%s losers=%s",
             ",".join(f"{s}({v:+.2f}%)" for s, v in positive) or "none",
             ",".join(f"{s}({v:+.2f}%)" for s, v in negative) or "none")
    return selected


def build_daily_mover_basket(
    instruments: list[dict], tickers: dict[str, dict], btc_symbol: str,
    excluded_symbols: set[str] | None = None, xaut_symbol: str = XAUT_SYMBOL,
) -> tuple[list[str], dict[str, float]]:
    """Select the five largest positive and five largest negative 24h movers."""
    excluded_symbols = {str(x).upper() for x in (excluded_symbols or set())}
    excluded_pairs: set[str] = set()
    for instrument in instruments:
        symbol = str(instrument.get("symbol", "")).upper()
        if symbol not in excluded_symbols:
            continue
        ticker = tickers.get(symbol, {})
        pair = str(ticker.get("pair") or instrument.get("pair") or "").upper()
        base = pair.split(":", 1)[0].split("/", 1)[0]
        if base:
            excluded_pairs.add(base)
    preferred: dict[str, tuple[tuple, str]] = {}
    prefix_rank = {"PF": 0, "PI": 1, "FF": 2, "FI": 3}
    for instrument in instruments:
        symbol = str(instrument.get("symbol", "")).upper()
        ticker = tickers.get(symbol)
        if not symbol or not ticker or symbol in {btc_symbol, xaut_symbol}:
            continue
        pair = str(ticker.get("pair") or instrument.get("pair") or "").upper()
        base = pair.split(":", 1)[0].split("/", 1)[0]
        if not pair or base in ("XBT", "BTC", "XAUT") or base in excluded_pairs:
            continue
        tag_rank = 0 if str(ticker.get("tag", "")).lower() == "perpetual" else 1
        prefix = symbol.split("_", 1)[0]
        try:
            maturity = int(instrument.get("maturityTime") or ticker.get("maturityTime") or 0)
        except (TypeError, ValueError, OverflowError):
            maturity = 0
        rank = (tag_rank, prefix_rank.get(prefix, 9), maturity if maturity > 0 else 0, symbol)
        current = preferred.get(pair)
        if current is None or rank < current[0]:
            preferred[pair] = (rank, symbol)
    changes = {
        symbol: change
        for symbol in (value[1] for value in preferred.values())
        if symbol not in excluded_symbols
        and (change := ticker_change_24h(tickers.get(symbol))) is not None
    }
    positive = sorted(((s, v) for s, v in changes.items() if v > 0),
                      key=lambda item: (-item[1], item[0]))[:5]
    negative = sorted(((s, v) for s, v in changes.items() if v < 0),
                      key=lambda item: (item[1], item[0]))[:5]
    selected = [symbol for symbol, _ in positive] + [symbol for symbol, _ in negative]
    LOG.info("Independent 24h mover basket: gainers=%s losers=%s",
             ",".join(f"{s}({v:+.2f}%)" for s, v in positive) or "none",
             ",".join(f"{s}({v:+.2f}%)" for s, v in negative) or "none")
    return selected, changes


def _get_or_build_hourly_mover_basket(
    scanner_state: dict[str, Any], utc_hour_slot: str, build_basket,
) -> tuple[list[str], dict[str, float], bool]:
    """Lock the independent 24h top-mover basket per UTC hour; retry incomplete lists."""
    excluded = {str(x).upper() for x in scanner_state.get("permanently_excluded_symbols", [])}
    previous_basket = [str(x).upper() for x in scanner_state.get("daily_mover_basket", [])
                       if isinstance(x, str) and str(x).upper() not in excluded]
    previous_changes = scanner_state.get("daily_mover_changes", {})
    if (scanner_state.get("daily_mover_basket_hour_utc") == utc_hour_slot
            and scanner_state.get("daily_mover_basket_complete") is True
            and len(previous_basket) == 10):
        return previous_basket, previous_changes if isinstance(previous_changes, dict) else {}, True
    try:
        built, built_changes = build_basket()
        # Rank once per UTC hour. Incomplete selections retry next scan cycle;
        # complete selections remain locked until the next UTC hour.
        basket = [str(x).upper() for x in built
                  if str(x).strip() and str(x).upper() not in excluded][:10]
        complete = len(basket) == 10
        scanner_state["daily_mover_basket"] = basket
        scanner_state["daily_mover_basket_complete"] = complete
        scanner_state["daily_mover_basket_hour_utc"] = utc_hour_slot
        scanner_state["daily_mover_changes"] = {
            str(k).upper(): float(v) for k, v in (built_changes or {}).items() if v is not None
        }
        if not complete:
            LOG.warning("24h mover basket incomplete (%d/10) for UTC hour %s; available symbols remain active and selection retries next cycle",
                        len(basket), utc_hour_slot)
        else:
            LOG.info("24h mover basket locked for UTC hour %s: %s", utc_hour_slot, ",".join(basket))
        return basket, scanner_state["daily_mover_changes"], complete
    except Exception as exc:
        # A transient ticker/instrument failure must not empty a working basket.
        scanner_state["daily_mover_basket"] = previous_basket
        scanner_state["daily_mover_basket_complete"] = len(previous_basket) == 10
        LOG.warning("24h mover basket refresh failed; retaining previous members and retrying next cycle: %s", exc)
        return previous_basket, previous_changes if isinstance(previous_changes, dict) else {}, len(previous_basket) == 10


def _select_strength_basket(
    weekly_basket: list[str], strength_metrics: dict[str, dict[str, float]], limit: int = 10,
) -> list[str]:
    """Select the top ADX+ER scores independently; overlap with weekly lists is allowed."""
    ranked = (
        (str(symbol).upper(), float(values["daily_score"]))
        for symbol, values in strength_metrics.items()
        if isinstance(values, dict) and values.get("daily_score") is not None
        and math.isfinite(float(values["daily_score"]))
    )
    return [symbol for symbol, _ in sorted(ranked, key=lambda item: (-item[1], item[0]))[:limit]]


def build_weekly_and_strength_baskets(
    instruments: list[dict], tickers: dict[str, dict], btc_symbol: str,
    excluded_symbols: set[str] | None = None, xaut_symbol: str = XAUT_SYMBOL,
) -> tuple[list[str], list[str], dict[str, dict[str, float]]]:
    """Build two independent daily lists from one closed-daily-candle fetch per contract."""
    excluded_symbols = {str(x).upper() for x in (excluded_symbols or set())}
    excluded_pairs: set[str] = set()
    for instrument in instruments:
        excluded_symbol = str(instrument.get("symbol", "")).upper()
        if excluded_symbol not in excluded_symbols:
            continue
        excluded_ticker = tickers.get(excluded_symbol, {})
        excluded_pair = str(excluded_ticker.get("pair") or instrument.get("pair") or "").upper()
        excluded_base = excluded_pair.split(":", 1)[0].split("/", 1)[0]
        if excluded_base:
            excluded_pairs.add(excluded_base)

    preferred: dict[str, tuple[tuple, str]] = {}
    prefix_rank = {"PF": 0, "PI": 1, "FF": 2, "FI": 3}
    for instrument in instruments:
        symbol = str(instrument.get("symbol", "")).upper()
        ticker = tickers.get(symbol)
        if not symbol or not ticker or symbol in {btc_symbol, xaut_symbol}:
            continue
        pair = str(ticker.get("pair") or instrument.get("pair") or "").upper()
        base = pair.split(":", 1)[0].split("/", 1)[0]
        if not pair or base in ("XBT", "BTC", "XAUT") or base in excluded_pairs:
            continue
        tag_rank = 0 if str(ticker.get("tag", "")).lower() == "perpetual" else 1
        prefix = symbol.split("_", 1)[0]
        try:
            maturity = int(instrument.get("maturityTime") or ticker.get("maturityTime") or 0)
        except (TypeError, ValueError, OverflowError):
            maturity = 0
        rank = (tag_rank, prefix_rank.get(prefix, 9), maturity if maturity > 0 else 0, symbol)
        current = preferred.get(pair)
        if current is None or rank < current[0]:
            preferred[pair] = (rank, symbol)

    candidates = sorted(value[1] for value in preferred.values()
                        if value[1] not in excluded_symbols)
    if not candidates:
        raise RuntimeError("No eligible non-BTC Kraken Futures contracts for independent daily baskets")

    weekly_changes: dict[str, float] = {}
    strength_metrics: dict[str, dict[str, float]] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(_fetch_weekly_and_daily_strength, symbol, tickers[symbol]): symbol
            for symbol in candidates
        }
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                returned_symbol, weekly_change, metrics = future.result()
                if weekly_change is not None:
                    weekly_changes[returned_symbol] = weekly_change
                if metrics is not None:
                    strength_metrics[returned_symbol] = metrics
            except Exception as exc:
                LOG.warning("Daily basket candidate skipped independently: %s (%s)", symbol, exc)

    positive = sorted(((s, v) for s, v in weekly_changes.items() if v > 0),
                      key=lambda item: item[1], reverse=True)[:10]
    negative = sorted(((s, v) for s, v in weekly_changes.items() if v < 0),
                      key=lambda item: item[1])[:10]
    weekly_basket = [symbol for symbol, _ in positive] + [symbol for symbol, _ in negative]
    strength_basket = _select_strength_basket(weekly_basket, strength_metrics, limit=10)
    LOG.info(
        "Independent baskets: weekly gainers=%s losers=%s | daily ADX+ER top ten=%s",
        ",".join(f"{s}({v:+.2f}%)" for s, v in positive) or "none",
        ",".join(f"{s}({v:+.2f}%)" for s, v in negative) or "none",
        ",".join(f"{s}(ADX={strength_metrics[s]['adx_1d']:.2f},ER={strength_metrics[s]['er_1d']:.3f},Score={strength_metrics[s]['daily_score']:.2f})"
                 for s in strength_basket) or "none",
    )
    return weekly_basket, strength_basket, strength_metrics


def _get_or_build_hourly_baskets(
    scanner_state: dict[str, Any], utc_hour_slot: str, build_baskets,
) -> tuple[list[str], list[str], bool, bool]:
    """Build weekly and ADX+ER baskets once per UTC hour; retry incomplete lists each cycle."""
    if scanner_state.get("basket_hour_utc") != utc_hour_slot:
        scanner_state["basket_hour_utc"] = utc_hour_slot
        scanner_state["daily_basket"] = []
        scanner_state["daily_basket_complete"] = False
        scanner_state["daily_trend_basket"] = []
        scanner_state["daily_trend_basket_complete"] = False
        scanner_state["daily_mover_basket"] = []
        scanner_state["daily_mover_basket_complete"] = False
        scanner_state["daily_mover_basket_hour_utc"] = None
        scanner_state["daily_mover_changes"] = {}
        scanner_state["daily_strength_metrics"] = {}
        LOG.info("UTC hourly basket slot changed to %s; all independent baskets reset", utc_hour_slot)

    # One-time migration: rebuild only the ADX+ER list under the independent
    # selection rule; keep the already-locked weekly gainers/losers unchanged.
    if scanner_state.get("daily_trend_basket_selection_version") != 3:
        scanner_state["daily_trend_basket"] = []
        scanner_state["daily_trend_basket_complete"] = False
        scanner_state["daily_trend_basket_selection_version"] = 3

    excluded = {str(x).upper() for x in scanner_state.get("permanently_excluded_symbols", [])}
    weekly = [str(x).upper() for x in scanner_state.get("daily_basket", [])
              if isinstance(x, str) and str(x).upper() not in excluded
              and str(x).upper() not in {XAUT_SYMBOL, "PF_XBTUSD", "PF_BTCUSD"}]
    trend = [str(x).upper() for x in scanner_state.get("daily_trend_basket", [])
             if isinstance(x, str) and str(x).upper() not in excluded
             and str(x).upper() not in {XAUT_SYMBOL, "PF_XBTUSD", "PF_BTCUSD"}]
    weekly_complete = scanner_state.get("daily_basket_complete") is True and len(weekly) == 20 and len(set(weekly)) == 20
    trend_complete = scanner_state.get("daily_trend_basket_complete") is True and len(trend) == 10 and len(set(trend)) == 10

    if weekly_complete and trend_complete:
        return weekly, trend, True, True

    try:
        built_weekly, built_trend, metrics = build_baskets()
        if not weekly_complete:
            weekly = list(dict.fromkeys(str(x).upper() for x in built_weekly
                                        if str(x).strip() and str(x).upper() not in excluded))[:20]
            weekly_complete = len(weekly) == 20
            scanner_state["daily_basket"] = weekly
            scanner_state["daily_basket_complete"] = weekly_complete
        # The ADX+ER list is independent: weekly membership never removes or
        # replaces a selected strength symbol. Only permanent user exclusions apply.
        if not trend_complete:
            trend = list(dict.fromkeys(str(x).upper() for x in built_trend
                                       if str(x).strip() and str(x).upper() not in excluded))[:10]
            trend_complete = len(trend) == 10
            scanner_state["daily_trend_basket"] = trend
            scanner_state["daily_trend_basket_complete"] = trend_complete
        if isinstance(metrics, dict):
            scanner_state["daily_strength_metrics"] = metrics
        LOG.info(
            "Independent UTC-hour baskets: weekly=%d/20 (%s), ADX+ER=%d/10 (%s); union=%d",
            len(weekly), "locked" if weekly_complete else "retrying",
            len(trend), "locked" if trend_complete else "retrying",
            len(set(weekly) | set(trend)),
        )
    except Exception as exc:
        LOG.warning("Independent basket refresh failed; retaining available members and retrying incomplete filter(s): %s", exc)
        scanner_state["daily_basket"] = weekly
        scanner_state["daily_trend_basket"] = trend
    return weekly, trend, weekly_complete, trend_complete


def _log_cycle_symbol_failures(failed: dict[str, str]) -> None:
    """A failed member is skipped only in this cycle and retried in the next cycle."""
    for symbol, reason in failed.items():
        LOG.warning("Symbol skipped for this scan cycle only; it remains in today's basket and "
                    "will be retried next cycle: %s (%s)", symbol, reason)


def _should_send_report(final_signals: list[dict[str, Any]], initial_status_report_sent: bool,
                        manual_report: bool = False) -> bool:
    """Send every real signal report, the initial status, or an explicitly requested manual report."""
    return bool(final_signals) or not initial_status_report_sent or manual_report


def run(manual_report: bool = False) -> int:
    """Scanner 3 uses its own dual-engine pipeline; 7.97 code is retained only as shared infrastructure."""
    from scanner3_engine import run_scanner3
    return run_scanner3(manual_report=manual_report)


# ---------------------------------------------------------------------------
# Small self-tests: run with `python scanner.py --self-test`.
# ---------------------------------------------------------------------------
def _self_test() -> None:
    assert _sqzmom_15m_confirms("LIGHT_GREEN", "BUY")
    assert _sqzmom_15m_confirms("DARK_RED", "BUY")
    assert not _sqzmom_15m_confirms("DARK_GREEN", "BUY")
    assert _sqzmom_15m_confirms("DARK_GREEN", "SELL")
    assert _sqzmom_15m_confirms("LIGHT_RED", "SELL")
    assert not _sqzmom_15m_confirms("LIGHT_GREEN", "SELL")
    # Impulse confirmation is position-based; zero/equality bars are skipped, no crossover required.
    assert impulse_direction_from_values([2.0, 2.2, -2.4], [1.0, 1.1, -1.2], 100.0) == "SELL"
    assert impulse_direction_from_values([-2.0, -2.2, 2.4], [-1.0, -1.1, 1.2], 100.0) == "BUY"
    assert impulse_direction_from_values([2.0, 2.2, 2.4], [1.0, 1.1, 1.2], 100.0) == "BUY"
    assert impulse_direction_from_values([1.0, 0.0, 2.0, 3.0], [0.5, 0.1, 2.0, 4.0], 100.0) == "SELL"
    assert impulse_direction_from_values([1.0, 0.0, 2.0], [0.5, 0.1, 1.0], 100.0) == "BUY"
    assert impulse_direction_from_values([1.0, 1.1, 1.2], [1.0, 1.1, 1.2], 100.0) is None
    assert impulse_direction_from_values([1.0, 1.1, 1.2], [0.0, 0.4, 0.0], 100.0) == "BUY"
    assert impulse_macd_transition_markers(
        [1.0, 0.0, 2.0, -2.0, -3.0, 4.0],
        [0.5, 0.1, 2.0, -1.0, -2.0, 3.0],
    ) == [(3, "SELL"), (5, "BUY")]
    # LazyBear ZLEMA is EMA(src) + (EMA(src) - EMA(EMA(src))).
    zsource = [1.0, 2.0, 3.0, 4.0, 5.0]
    e1 = ema(zsource, 4)
    e2 = ema([float(value) for value in e1], 4)
    assert zlema(zsource, 4) == [2.0 * float(a) - float(b) for a, b in zip(e1, e2)]
    synthetic = [Candle(i * 1_800_000, 100+i, 102+i, 99+i, 101+i) for i in range(120)]
    range_test = [Candle(i * INTERVAL_1H_MS, 100+math.sin(i*0.8), 101+math.sin(i*0.8), 99+math.sin(i*0.8), 100+math.sin(i*0.8), 100) for i in range(120)]
    range_phase = analyze_hourly_market_phase(range_test)
    assert range_phase["regime"] == "رنج" and range_phase["range_score"] >= 65
    md_series, signal_series = impulse_macd_series(synthetic)
    assert len(md_series) == len(synthetic) and len(signal_series) == len(synthetic)
    # LazyBear SMMA(34) warm-up is unavailable, not falsely painted as MD=0.
    assert all(value is None for value in md_series[:IMPULSE_LENGTH-1])
    assert md_series[IMPULSE_LENGTH-1] is not None
    # SMA(MD, 9) becomes valid only after nine real MD values (bars 34..42).
    assert all(value is None for value in signal_series[:IMPULSE_LENGTH+IMPULSE_SIGNAL_LENGTH-2])
    assert signal_series[IMPULSE_LENGTH+IMPULSE_SIGNAL_LENGTH-2] is not None
    assert signal_series[-1] is not None and math.isfinite(float(signal_series[-1]))
    assert _rsi_is_fatigued(70.01, "BUY")
    assert not _rsi_is_fatigued(70.0, "BUY")
    assert _rsi_is_fatigued(29.99, "SELL")
    assert not _rsi_is_fatigued(30.0, "SELL")
    assert _ratings_conflict("BUY", {"5m":"SELL", "15m":"BUY", "30m":"BUY", "1h":"BUY"}) == ["5m"]
    assert _ratings_conflict("BUY", {"5m":"BUY", "15m":"BUY", "30m":"BUY", "1h":"SELL", "4h":"N/A", "1d":"NEUTRAL"}) == []
    assert _ratings_conflict("BUY", {"5m":"SELL", "15m":"NEUTRAL", "30m":"BUY", "1h":"BUY"}) == ["5m", "15m"]
    assert _ratings_conflict("SELL", {"5m":"BUY", "15m":"SELL", "30m":"SELL", "1h":"BUY"}) == ["5m"]
    assert _ratings_conflict("BUY", {"5m":"SELL", "15m":"BUY", "30m":"BUY", "1h":"N/A"}) == ["5m"]
    assert _btc_ratings_consensus({"5m":"SELL","15m":"BUY","30m":"BUY","1h":"BUY"}) == "BUY"
    assert _btc_ratings_consensus({"5m":"BUY","15m":"SELL","30m":"SELL","1h":"SELL"}) == "SELL"
    assert _btc_ratings_consensus({"5m":"SELL","15m":"BUY","30m":"SELL","1h":"BUY"}) is None
    assert _btc_ratings_consensus({"5m":"BUY","15m":"BUY","30m":"BUY","1h":"NEUTRAL"}) is None
    assert _btc_ratings_consensus({"5m":"N/A","15m":"N/A","30m":"N/A","1h":"N/A"}) is None
    test_rating_candles = [Candle(i*300000,100+i*0.1,102+i*0.1,99+i*0.1,101+i*0.1,10) for i in range(320)]
    assert calculate_technical_rating(test_rating_candles) in ("BUY","SELL","NEUTRAL")
    assert _rating_status(0.5) == "BUY" and _rating_status(0.1) == "NEUTRAL"
    assert _rating_status(-0.5) == "SELL" and _rating_status(-0.1) == "NEUTRAL"
    assert _technical_rating_adx_value(25, 24, 30, 20) == 1.0
    assert _technical_rating_adx_value(24, 25, 20, 30) == -1.0
    assert _technical_rating_adx_value(25, 24, 20, 30) == 0.0
    assert _should_send_report([], False) is True
    assert _should_send_report([], True) is False
    assert _should_send_report([], True, manual_report=True) is True
    assert _should_send_report([{"symbol":"ETH","direction":"BUY"}], True, manual_report=True) is True
    assert _should_send_report([{"symbol":"ETH","direction":"BUY"}], True) is True
    er_test = [Candle(i * DAILY_INTERVAL_MS, 1.0, 1.0, 1.0, float(i + 1)) for i in range(15)]
    assert abs(_daily_efficiency_ratio(er_test, 14) - 1.0) < 1e-12
    assert _daily_strength_score(40.0, 0.8) == 60.0
    assert _daily_strength_score(20.0, 0.2) == 20.0
    independent_state = {}
    weekly_test_basket = [f"PF_WEEK{i}USD" for i in range(20)]
    trend_test_basket = [weekly_test_basket[0], *[f"PF_TREND{i}USD" for i in range(9)]]
    weekly_result, trend_result, weekly_locked, trend_locked = _get_or_build_hourly_baskets(
        independent_state, "2026-12-07T06:00Z",
        lambda: (weekly_test_basket, trend_test_basket, {}),
    )
    assert weekly_locked and trend_locked
    assert len(weekly_result) == 20 and len(trend_result) == 10
    assert weekly_result[0] in trend_result
    assert len(set(weekly_result) | set(trend_result)) == 29
    overlap_metrics = {
        weekly_test_basket[0]: {"daily_score": 100.0},
        **{f"PF_NEXT{i}USD": {"daily_score": 90.0-i} for i in range(10)},
    }
    selected_strength = _select_strength_basket(weekly_test_basket, overlap_metrics)
    assert selected_strength == [weekly_test_basket[0], *[f"PF_NEXT{i}USD" for i in range(9)]]
    assert set(selected_strength).intersection(set(weekly_test_basket)) == {weekly_test_basket[0]}
    frozen_weekly, frozen_trend, _, _ = _get_or_build_hourly_baskets(
        independent_state, "2026-12-07T06:00Z",
        lambda: (_ for _ in ()).throw(AssertionError("baskets rebuilt within the same UTC hour")),
    )
    assert frozen_weekly == weekly_test_basket and frozen_trend == trend_test_basket
    next_hour_weekly, next_hour_trend, _, _ = _get_or_build_hourly_baskets(
        independent_state, "2026-12-07T07:00Z",
        lambda: (list(reversed(weekly_test_basket)), list(reversed(trend_test_basket)), {}),
    )
    assert next_hour_weekly == list(reversed(weekly_test_basket))
    assert next_hour_trend == list(reversed(trend_test_basket))
    test_now = 1_000_000
    active = _active_signal_cooldowns({"BTC":test_now+SIGNAL_COOLDOWN_MS,"OLD":test_now},test_now)
    assert list(active) == ["BTC"]
    assert _filter_signals_by_cooldown([{"symbol":"BTC"},{"symbol":"ETH"}],active) == [{"symbol":"ETH"}]
    ordered_test = _ordered_signals([
        {"symbol":"A","direction":"BUY","change24h":1.0},
        {"symbol":"B","direction":"SELL","change24h":-2.0},
    ], "SELL")
    ordered_test_opposite_btc = _ordered_signals([
        {"symbol":"A","direction":"BUY","change24h":1.0},
        {"symbol":"B","direction":"SELL","change24h":-2.0},
    ], "BUY")
    assert ordered_test == ordered_test_opposite_btc
    assert ordered_test[0]["direction"] == "BUY"
    # 15m confirmation and RSI baskets have separate state namespaces and expiries.
    st = {"pending_sqzmom15":{"ETH":{"expires_at":test_now+PENDING_15M_MS}},
          "pending_rsi_fatigue":{"BTC":{"expires_at":test_now+PENDING_RSI_MS}}}
    assert st["pending_sqzmom15"]["ETH"]["expires_at"]-test_now == 30*60*1000
    assert st["pending_rsi_fatigue"]["BTC"]["expires_at"]-test_now == 60*60*1000
    st["pending_final_impulse5"] = {"ETH":{"direction":"BUY", "created_at":test_now,
        "expires_at":test_now+PENDING_FINAL_IMPULSE_MS, "ready":False}}
    assert st["pending_final_impulse5"]["ETH"]["expires_at"]-test_now == 60*60*1000
    assert PENDING_TECHNICAL_RATINGS_MS == 30*60*1000
    st["pending_technical_ratings"] = {"ETH":{"direction":"BUY","created_at":test_now,
        "expires_at":test_now+PENDING_TECHNICAL_RATINGS_MS}}
    assert st["pending_technical_ratings"]["ETH"]["expires_at"]-test_now == 30*60*1000
    assert impulse_direction_from_values([2.0,2.1,2.2],[1.0,1.1,1.2],100.0) == "BUY"
    assert impulse_direction_from_values([-2.0,-2.1,-2.2],[-1.0,-1.1,-1.2],100.0) == "SELL"
    assert impulse_macd_neutral_positions([0.0,2.0,3.0,0.0],[1.0,2.0,3.0,0.0]) == {
        "md_zero":[0,3], "md_equals_signal":[1,2,3]}
    assert impulse_direction_from_values([2.0,0.0,-2.0],[1.0,0.0,-1.0],100.0) == "SELL"
    assert impulse_macd_transition_markers([2.0,0.0,-2.0],[1.0,0.0,-1.0]) == [(2,"SELL")]
    test_candles = [Candle(i*INTERVAL_1M_MS, 1, 1, 1, 1) for i in range(6)]
    test_md = [2.0, 2.0, -2.0, 2.0, 2.0, 2.0]
    test_signal = [1.0, 1.0, -1.0, 1.0, 1.0, 1.0]
    # Final 1m gate colors ImpulseHisto = MD - Signal, not MD itself.
    color_candles = [Candle(i * INTERVAL_1M_MS, 1, 1, 1, 1) for i in range(4)]
    zero_signal = [0.0, 0.0, 0.0, 0.0]
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [-3.0, -2.0, -1.0, -0.5], zero_signal, "BUY",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) == 4 * INTERVAL_1M_MS  # DARK_RED: rising below zero
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [-2.0, -1.0, 1.0, 2.0], zero_signal, "BUY",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) == 4 * INTERVAL_1M_MS  # LIGHT_GREEN: rising above zero
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [3.0, 2.0, 1.0, 0.5], zero_signal, "SELL",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) == 4 * INTERVAL_1M_MS  # DARK_GREEN: falling above zero
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [2.0, 1.0, -1.0, -2.0], zero_signal, "SELL",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) == 4 * INTERVAL_1M_MS  # LIGHT_RED: falling below zero
    # The signal line changes the actual ImpulseHisto color; never color MD alone.
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [3.0, 3.0, 3.0, 3.0], [1.0, 1.0, 1.0, 4.0], "SELL",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) == 4 * INTERVAL_1M_MS  # ImpulseHisto: +2,+2,+2,-1 => LIGHT_RED
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [-3.0, -2.0, -1.0, -2.0], zero_signal, "BUY",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) is None  # LIGHT_RED is not a BUY color
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [3.0, 2.0, 1.0, 2.0], zero_signal, "SELL",
        2 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) is None  # LIGHT_GREEN is not a SELL color
    assert _impulse_1m_histogram_color_confirmation_time(
        color_candles, [-3.0, -2.0, -1.0, -0.5], zero_signal, "BUY",
        4 * INTERVAL_1M_MS, 4 * INTERVAL_1M_MS,
    ) is None  # pre-candidate bar is not eligible
    # Pre-entry bars are ignored; aligned-first requires opposite then aligned.
    assert _impulse_1m_reversal_confirmation_time(
        test_candles, test_md, test_signal, "BUY",
        INTERVAL_1M_MS, 6*INTERVAL_1M_MS,
    ) == 4*INTERVAL_1M_MS
    # Opposite-first confirms on the first subsequent aligned closed bar.
    assert _impulse_1m_reversal_confirmation_time(
        test_candles, test_md, test_signal, "BUY",
        2*INTERVAL_1M_MS, 6*INTERVAL_1M_MS,
    ) == 4*INTERVAL_1M_MS
    # Without an opposite -> aligned sequence, there is no confirmation.
    assert _impulse_1m_reversal_confirmation_time(
        test_candles, test_md[:2], test_signal[:2], "BUY",
        0, 2*INTERVAL_1M_MS,
    ) is None
    # A same-direction live pending entry must retain its original expiry.
    assert _has_live_pending_direction(
        {"ETH":{"direction":"BUY","expires_at":test_now+PENDING_15M_MS}},
        {}, "ETH", "BUY", test_now)
    assert not _has_live_pending_direction(
        {"ETH":{"direction":"BUY","expires_at":test_now+PENDING_15M_MS}},
        {}, "ETH", "SELL", test_now)
    assert not _has_live_pending_direction(
        {"ETH":{"direction":"BUY","expires_at":test_now}},
        {}, "ETH", "BUY", test_now)
    today, number = _next_report_number({"report_date_tehran":"2000-01-01","report_counter_tehran":99})
    assert number == 1 and len(today) == 10

    # Incomplete hourly baskets keep available symbols active and retry next cycle.
    selected_test_basket = [f"PF_TEST{i}USD" for i in range(10)]
    retry_state = {}
    incomplete, _, _, _ = _get_or_build_hourly_baskets(
        retry_state, "2026-12-06T08:00Z",
        lambda: (selected_test_basket[:9], trend_test_basket[:9], {}),
    )
    assert len(incomplete) == 9
    assert retry_state["daily_basket_complete"] is False
    complete, _, _, _ = _get_or_build_hourly_baskets(
        retry_state, "2026-12-06T08:00Z",
        lambda: (selected_test_basket, trend_test_basket, {}),
    )
    assert complete == selected_test_basket
    assert retry_state["basket_hour_utc"] == "2026-12-06T08:00Z"

    # Independent 24h mover basket: five largest gainers followed by five largest losers.
    mover_instruments = []
    mover_tickers = {}
    for i, change in enumerate((1, 2, 3, 4, 5, 6, -1, -2, -3, -4, -5, -6)):
        symbol = f"PF_MOVE{i}USD"
        pair = f"MOVE{i}/USD"
        mover_instruments.append({"symbol": symbol, "pair": pair})
        mover_tickers[symbol] = {"pair": pair, "tag": "perpetual", "change24h": change}
    mover_basket, mover_changes = build_daily_mover_basket(
        mover_instruments, mover_tickers, "PF_XBTUSD"
    )
    assert mover_basket == [
        "PF_MOVE5USD", "PF_MOVE4USD", "PF_MOVE3USD", "PF_MOVE2USD", "PF_MOVE1USD",
        "PF_MOVE11USD", "PF_MOVE10USD", "PF_MOVE9USD", "PF_MOVE8USD", "PF_MOVE7USD",
    ]
    assert len(mover_basket) == 10 and mover_changes["PF_MOVE5USD"] == 6.0

    # Overlap with the other baskets is intentionally preserved as separate membership.
    mover_state = {"daily_mover_basket": [], "daily_mover_basket_complete": False}
    selected_movers, _, mover_ready = _get_or_build_hourly_mover_basket(
        mover_state, "2026-12-07T06:00Z",
        lambda: ([weekly_test_basket[0], *mover_basket[1:]], mover_changes),
    )
    assert mover_ready and selected_movers[0] == weekly_test_basket[0]
    assert weekly_test_basket[0] in selected_movers

    # A complete 24h mover basket stays fixed for the hour and refreshes next UTC hour.
    refreshed_basket = ["PF_NEXT_GAIN1", "PF_NEXT_GAIN2", "PF_NEXT_GAIN3",
                        "PF_NEXT_GAIN4", "PF_NEXT_GAIN5", "PF_NEXT_LOSS1",
                        "PF_NEXT_LOSS2", "PF_NEXT_LOSS3", "PF_NEXT_LOSS4",
                        "PF_NEXT_LOSS5"]
    refreshed, _, refreshed_ready = _get_or_build_hourly_mover_basket(
        mover_state, "2026-12-07T06:00Z",
        lambda: (_ for _ in ()).throw(AssertionError("mover basket rebuilt within same UTC hour"))
    )
    assert refreshed_ready and refreshed == selected_movers
    refreshed, _, refreshed_ready = _get_or_build_hourly_mover_basket(
        mover_state, "2026-12-07T07:00Z", lambda: (refreshed_basket, {})
    )
    assert refreshed_ready and refreshed == refreshed_basket
    assert mover_state["daily_mover_basket"] == refreshed_basket

    report = build_report(12,"PF_XBTUSD",{"macd_30m_direction":"BUY","rsi_1h":75,
        "macd_1d_direction":"BUY","macd_4h_direction":"BUY","macd_1h_direction":"BUY",
        "macd_5m_direction":"BUY", "sqz15_color":"DARK_RED"},[],75,
        {"5m":"BUY","15m":"BUY","30m":"BUY","1h":"BUY","4h":"BUY","1d":"BUY"},
        daily_mover_basket=mover_basket,
        daily_mover_changes=mover_changes)
    assert "Scanner 3" in report and "𝗡𝗢 𝗕𝗨𝗬" in report and "No final BUY/SELL signals" in report
    assert "30m/15m/5m" not in report and "Impulse MACD (1d/4h/1h/30m/5m)" in report
    assert "BTC Technical Ratings — 5m 🟢 | 15m 🟢 | 30m 🟢 | 1h 🟢 | 4h 🟢 | 1d 🟢" in report
    assert "Weekly +5 (largest gainers):" not in report
    assert "24h +6.00%" in report and "24h -6.00%" in report
    assert "24H +10 — TOP DAILY GAINERS" in report
    assert "24H -10 — TOP DAILY LOSERS" in report
    hourly_test_report = build_report(
        13, "PF_XBTUSD", {"macd_30m_direction":"N/A"}, [], None,
        weekly_basket=["PF_TEST1USD"], strength_basket=["PF_TEST1USD"],
        daily_mover_basket=["PF_TEST2USD"],
    )
    assert "HOURLY ADX+ER" not in hourly_test_report
    assert "ADX 1h" not in hourly_test_report and "ER 1h" not in hourly_test_report
    assert "HOURLY TREND & STRENGTH — ALL SCANNED SYMBOLS" not in hourly_test_report
    assert "DAILY ADX+ER — TOP 20 (SAME GENERAL SIGNAL CORE)" in hourly_test_report
    assert report.index("DAILY ADX+ER — TOP 20 (SAME GENERAL SIGNAL CORE)") < report.index("24H +10 — TOP DAILY GAINERS")
    assert report.index("24H +10 — TOP DAILY GAINERS") < report.index("24H -10 — TOP DAILY LOSERS")
    no_empty_lists_report = build_report(
        14, "PF_XBTUSD", {"macd_30m_direction":"N/A"}, [], None,
        weekly_basket=["PF_TEST1USD"], weekly_changes={"PF_TEST1USD":4.2},
        basket_hourly_phases={"PF_TEST1USD":{"regime":"روند صعودی","phase":"ابتدای روند",
            "trend_score":72,"range_score":18}},
    )
    assert "𝗣𝗙_𝗧𝗘𝗦𝗧𝟭𝗨𝗦𝗗" in no_empty_lists_report
    assert "بازار روند صعودی / ابتدای روند | Trend 72.00/100 | Range 18.00/100" in no_empty_lists_report
    assert "24H +10 — TOP DAILY GAINERS" not in no_empty_lists_report
    assert "24H -10 — TOP DAILY LOSERS" not in no_empty_lists_report
    history_test = [{"symbol":"PF_TESTUSD", "direction":"BUY",
                     "signal_time_ms":int(datetime(2026,12,9,8,15,tzinfo=timezone.utc).timestamp()*1000),
                     "signal_price":0.00012345}]
    history_text = _daily_signal_history_text(history_test, {"PF_TESTUSD":0.00023456})
    assert "قیمت صدور: 0.00012345" in history_text
    assert "قیمت فعلی: 0.00023456" in history_text
    assert "PF_TESTUSD" in history_text and "11:45:00" in history_text
    assert "🟢❌" not in history_text  # BUY moved in the favorable direction
    adverse_buy_text = _daily_signal_history_text(
        [{"symbol":"PF_BUYUSD","direction":"BUY","signal_time_ms":1796804100000,"signal_price":100.0}],
        {"PF_BUYUSD":99.0},
    )
    adverse_sell_text = _daily_signal_history_text(
        [{"symbol":"PF_SELLUSD","direction":"SELL","signal_time_ms":1796804100000,"signal_price":100.0}],
        {"PF_SELLUSD":101.0},
    )
    assert "🟢❌" in adverse_buy_text
    assert "🔴❌" in adverse_sell_text
    report_signal_test = {"symbol":"PF_TESTUSD", "direction":"BUY",
        "report_technical_ratings":{"5m":"BUY","15m":"BUY","30m":"BUY","1h":"SELL","4h":"NEUTRAL","1d":"N/A"},
        "report_impulse_macd":{"5m":"BUY","15m":"SELL","30m":"BUY","1h":"BUY","4h":"SELL","1d":"N/A"},
        "report_hourly_phase":{"regime":"روند صعودی","phase":"ابتدای روند","trend_score":72,"range_score":20,"macd_event":"تقاطع نزولی نزدیک سقف","detail":"هشدار برگشت/تضعیف صعود"}}
    report_text = build_report(1, "PF_XBTUSD", {"reason":"unavailable"}, [report_signal_test], None,
                               include_signal_technical_details=True)
    assert "Technical Ratings (5m→1d)" in report_text and "1d: ⚪" in report_text
    assert "Impulse MACD (5m→1d)" in report_text and "4h: 🔴" in report_text
    assert "وضعیت حرکتی همین ارز (1H): جهت روند صعودی | مرحله: ابتدای روند" in report_text
    assert "PF_TESTUSD | BUY" in report_text and "بازار روند صعودی / ابتدای روند" in report_text
    assert "تقاطع نزولی نزدیک سقف" in report_text
    manual_style_text = build_report(1, "PF_XBTUSD", {"reason":"unavailable"}, [report_signal_test], None,
                                     include_signal_technical_details=False)
    assert "Technical Ratings (5m→1d)" not in manual_style_text
    assert "Impulse MACD (5m→1d)" not in manual_style_text
    assert _format_price(0.000000123456) == "1.23456e-07"
    # Scanner 3 weighted entry formula must not require 260 bars merely
    # because the optional Technical Rating has a longer native warm-up.
    import scanner3_engine as scanner3
    entry_candles = []
    for i in range(90):
        close = 100.0 + i * 0.01 + math.sin(i * 0.35) * 0.015
        entry_candles.append(Candle(i * 900000, close - 0.01, close + 0.08,
                                    close - 0.08, close, 100.0))
    entry_result, entry_reason = scanner3._entry_confirmation(entry_candles, "BUY", "15m")
    # Every signal must match a directional 1h market and be a fresh start or
    # a confirmed new leg after a pause/pullback.
    assert scanner3._hourly_phase_blocks_signal(
        {"regime":"رنج","phase":"بازار خنثی"},"BUY","trend_start",1)
    assert scanner3._hourly_phase_blocks_signal(
        {"regime":"روند نزولی","phase":"ابتدای روند"},"BUY","trend_start",1)
    assert scanner3._hourly_phase_blocks_signal(
        {"regime":"روند صعودی","phase":"انتهای روند / احتمال فرسودگی"},"BUY","trend_start",1)
    assert scanner3._hourly_phase_blocks_signal(
        {"regime":"روند صعودی","phase":"ابتدای روند"},"BUY","trend_start",5)
    assert not scanner3._hourly_phase_blocks_signal(
        {"regime":"روند صعودی","phase":"ابتدای روند"},"BUY","trend_start",2)
    assert not scanner3._hourly_phase_blocks_signal(
        {"regime":"روند صعودی","phase":"میانه روند"},"BUY","trend_start",2)
    assert not scanner3._hourly_phase_blocks_signal(
        {"regime":"روند صعودی","phase":"میانه روند"},"BUY","mid_trend_continuation")
    assert scanner3._hourly_phase_blocks_signal(
        {"regime":"روند نزولی","phase":"میانه روند"},"BUY","mid_trend_continuation")
    def make_hourly_test_candles(closes):
        result=[]
        for i,close in enumerate(closes):
            open_price=closes[i-1] if i else close
            result.append(Candle(i*3600000,open_price,max(open_price,close)+1,
                                 min(open_price,close)-1,close,100.0))
        return result
    assert scanner3._hourly_pullback_rest_confirmed(
        make_hourly_test_candles([100,102,104,103,101,102,103,104]),"BUY")
    assert scanner3._hourly_pullback_rest_confirmed(
        make_hourly_test_candles([108,106,104,105,107,106,105,104]),"SELL")
    assert not scanner3._hourly_pullback_rest_confirmed(
        make_hourly_test_candles([100,101,102,103,104,105,106,107]),"BUY")
    assert entry_reason is None and entry_result["rating"] == "N/A"
    assert 0 <= entry_result["score"] <= 45
    print("Scanner 3 self-tests: OK")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        _self_test()
    else:
        try:
            sys.exit(run(manual_report="--manual-report" in sys.argv))
        except Exception:
            LOG.exception("Scanner 7.97 failed")
            sys.exit(1)