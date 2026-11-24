#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scanner 10 — independent Kraken Futures scanner.
5-minute closed candles only. SQZMOM + all active LuxAlgo SMC Internal Order Blocks.
Configuration is supplied through environment variables; see CONFIGURATION below.

LuxAlgo SMC source attribution:
© LuxAlgo — Smart Money Concepts [LuxAlgo], Pine Script v5.
Original source supplied by the user, licensed CC BY-NC-SA 4.0:
https://creativecommons.org/licenses/by-nc-sa/4.0/
This is a Python port of the relevant Internal Structure / Internal Order Block
logic, not a copy of the TradingView drawing/UI code.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ccxt
import numpy as np
import pandas as pd
import requests


# ------------------------------- CONFIGURATION -------------------------------

TIMEFRAME = "5m"
CANDLE_LIMIT = int(os.getenv("CANDLE_LIMIT", "650"))
SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "300"))
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# LazyBear SQZMOM defaults
BB_LENGTH = 20
BB_MULT = 2.0
KC_LENGTH = 20
KC_MULT = 1.5
KC_USE_TRUE_RANGE = True

# SQZMOM color patterns (oldest -> newest), from the Scanner 7 family rules.
BUY_PATTERNS = (
    ("LIGHT_RED", "DARK_RED", "DARK_RED"),
    ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN"),
)
SELL_PATTERNS = (
    ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"),
    ("DARK_RED", "LIGHT_RED", "LIGHT_RED"),
)

# LuxAlgo SMC relevant defaults
INTERNAL_PIVOT_LENGTH = 5
OB_ATR_LENGTH = 200
OB_FILTER = "ATR"             # LuxAlgo default; alternative is cumulative mean range
OB_MITIGATION = "HIGHLOW"     # LuxAlgo default
MAX_STORED_INTERNAL_OBS = 100
RSI_LENGTH = 14
EMA_LENGTH = 20
ATR_LENGTH = 14
EXHAUSTION_ATR_MULT = 1.5
DIVERGENCE_LOOKBACK = 30
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
PIVOT_RECENCY = 6
MAX_CANDLE_AGE_MS = 5 * 60 * 1000

# User-defined Scanner 10 confirmation rule
TOUCH_WINDOW = 6
REQUIRE_LAST_CLOSE_OUTSIDE_OB = True

# Kraken / Telegram
KRAKEN_API_KEY = os.getenv("KRAKEN_API_KEY", "")
KRAKEN_API_SECRET = os.getenv("KRAKEN_API_SECRET", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_TIMEOUT = int(os.getenv("TELEGRAM_TIMEOUT", "20"))
TELEGRAM_RETRIES = int(os.getenv("TELEGRAM_RETRIES", "3"))

# Market selection
QUOTE_CURRENCIES = tuple(
    x.strip().upper()
    for x in os.getenv("QUOTE_CURRENCIES", "USD,USDT").split(",")
    if x.strip()
)
EXCLUDED_SYMBOLS = {
    x.strip() for x in os.getenv("EXCLUDED_SYMBOLS", "").split(",") if x.strip()
}
# No top-N / top-10 market-cap or mover filter is applied.


logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("scanner10")


@dataclass
class OrderBlock:
    top: float
    bottom: float
    bias: int                 # +1 bullish, -1 bearish
    source_index: int
    source_time: int
    formed_index: int
    formed_time: int

    @property
    def direction(self) -> str:
        return "BUY" if self.bias == 1 else "SELL"


@dataclass
class Signal:
    symbol: str
    direction: str
    price: float
    change_24h: Optional[float]
    change_1h: Optional[float]
    ob_top: float
    ob_bottom: float
    ob_type: str
    signal_time: int


def load_state() -> dict:
    try:
        if STATE_FILE.exists():
            with STATE_FILE.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception as exc:
        log.warning("Could not read state file: %s", exc)
    return {"sent": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp.replace(STATE_FILE)


def make_exchange():
    # Public market data is sufficient; credentials are optional.
    config = {
        "enableRateLimit": True,
        "timeout": 30000,
        "options": {"defaultType": "future"},
    }
    if KRAKEN_API_KEY and KRAKEN_API_SECRET:
        config.update({"apiKey": KRAKEN_API_KEY, "secret": KRAKEN_API_SECRET})
    return ccxt.krakenfutures(config)


def eligible_symbols(exchange) -> List[str]:
    markets = exchange.load_markets()
    symbols = []
    for symbol, market in markets.items():
        if not market.get("active", True):
            continue
        if market.get("contract") is False:
            continue
        if market.get("spot"):
            continue
        if symbol in EXCLUDED_SYMBOLS:
            continue
        quote = (market.get("quote") or "").upper()
        settle = (market.get("settle") or "").upper()
        if QUOTE_CURRENCIES and quote not in QUOTE_CURRENCIES and settle not in QUOTE_CURRENCIES:
            continue
        symbols.append(symbol)
    return sorted(set(symbols))


def fetch_ohlcv(exchange, symbol: str) -> pd.DataFrame:
    rows = exchange.fetch_ohlcv(symbol, timeframe=TIMEFRAME, limit=CANDLE_LIMIT)
    if not rows or len(rows) < max(BB_LENGTH, KC_LENGTH, OB_ATR_LENGTH // 2):
        raise ValueError("Insufficient OHLCV history")
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)

    # Exclude the currently forming candle. All signal/SMC calculations use closed bars.
    now_ms = exchange.milliseconds()
    tf_ms = 5 * 60 * 1000
    if len(df) and int(df.iloc[-1]["timestamp"]) + tf_ms > now_ms:
        df = df.iloc[:-1].copy().reset_index(drop=True)
    if len(df) < max(BB_LENGTH, KC_LENGTH, OB_ATR_LENGTH + INTERNAL_PIVOT_LENGTH + 5):
        raise ValueError("Not enough closed candles after removing live candle")
    if df.empty:
        raise ValueError("No closed candles")
    last_close_time = int(df.iloc[-1]["timestamp"]) + tf_ms
    age_ms = now_ms - last_close_time
    if age_ms > MAX_CANDLE_AGE_MS:
        raise ValueError(f"data delayed: latest closed candle is {age_ms / 60000:.1f} minutes old")
    return df


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    parts = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return parts.max(axis=1)


def wilder_rma(series: pd.Series, length: int) -> pd.Series:
    """TradingView ta.rma: SMA seed followed by Wilder's recursive average."""
    values = series.to_numpy(dtype=float)
    out = np.full(len(values), np.nan)
    if len(values) < length:
        return pd.Series(out, index=series.index)
    seed = values[:length]
    if np.isfinite(seed).all():
        out[length - 1] = float(seed.mean())
    alpha = 1.0 / length
    for i in range(length, len(values)):
        if np.isfinite(values[i]) and np.isfinite(out[i - 1]):
            out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return pd.Series(out, index=series.index)


def rolling_linreg_endpoint(series: pd.Series, length: int) -> pd.Series:
    """TradingView ta.linreg(source, length, 0), evaluated at the last x in each window."""
    x = np.arange(length, dtype=float)
    x_mean = x.mean()
    denom = ((x - x_mean) ** 2).sum()
    values = series.to_numpy(dtype=float)
    out = np.full(len(values), np.nan)
    for end in range(length - 1, len(values)):
        y = values[end - length + 1 : end + 1]
        if not np.isfinite(y).all():
            continue
        y_mean = y.mean()
        slope = ((x - x_mean) * (y - y_mean)).sum() / denom if denom else 0.0
        intercept = y_mean - slope * x_mean
        out[end] = intercept + slope * (length - 1)
    return pd.Series(out, index=series.index)


def sqzmom_colors(df: pd.DataFrame) -> List[str]:
    """LazyBear Squeeze Momentum histogram color states."""
    high = df["high"]
    low = df["low"]
    close = df["close"]

    basis = close.rolling(BB_LENGTH).mean()
    dev = close.rolling(BB_LENGTH).std(ddof=0) * BB_MULT
    upper_bb = basis + dev
    lower_bb = basis - dev

    ma = close.rolling(KC_LENGTH).mean()
    tr = true_range(df) if KC_USE_TRUE_RANGE else (high - low)
    rangema = tr.rolling(KC_LENGTH).mean()
    upper_kc = ma + rangema * KC_MULT
    lower_kc = ma - rangema * KC_MULT

    # Squeeze state is calculated as in LazyBear; histogram uses the detrended
    # close relative to the midpoint of Donchian range and KC average.
    highest = high.rolling(KC_LENGTH).max()
    lowest = low.rolling(KC_LENGTH).min()
    mid = ((highest + lowest) / 2.0 + ma) / 2.0
    momentum = rolling_linreg_endpoint(close - mid, KC_LENGTH)

    colors: List[str] = [""] * len(df)
    vals = momentum.to_numpy(dtype=float)
    for i in range(1, len(df)):
        if not np.isfinite(vals[i]) or not np.isfinite(vals[i - 1]):
            continue
        if vals[i] > 0:
            colors[i] = "LIGHT_GREEN" if vals[i] > vals[i - 1] else "DARK_GREEN"
        elif vals[i] < 0:
            colors[i] = "LIGHT_RED" if vals[i] < vals[i - 1] else "DARK_RED"
    return colors


def find_sqzmom_signal(df: pd.DataFrame) -> Optional[str]:
    colors = sqzmom_colors(df)
    window = colors[-TOUCH_WINDOW:]
    if len(window) != TOUCH_WINDOW or any(not c for c in window):
        return None

    buy_found = False
    sell_found = False
    # The four patterns are searched at every possible 3-bar position in the
    # latest six closed candles.
    for i in range(TOUCH_WINDOW - 2):
        triple = tuple(window[i : i + 3])
        if triple in BUY_PATTERNS:
            buy_found = True
        if triple in SELL_PATTERNS:
            sell_found = True

    # Conflicting BUY and SELL patterns in the same six-candle window cancel.
    if buy_found and sell_found:
        return None
    if buy_found:
        return "BUY"
    if sell_found:
        return "SELL"
    return None


def pine_leg_values(df: pd.DataFrame, length: int) -> List[int]:
    """
    Port of LuxAlgo leg(size):
    high[size] > ta.highest(size) => bearish leg (0)
    low[size] < ta.lowest(size)   => bullish leg (1)
    """
    n = len(df)
    legs = [0] * n
    state = 0
    highs = df["high"].to_numpy(float)
    lows = df["low"].to_numpy(float)
    for i in range(n):
        if i >= length:
            pivot_i = i - length
            # ta.highest(length)/ta.lowest(length) use the current bar and
            # preceding length-1 bars, excluding the candidate pivot bar.
            recent_high = np.max(highs[i - length + 1 : i + 1])
            recent_low = np.min(lows[i - length + 1 : i + 1])
            new_leg_high = highs[pivot_i] > recent_high
            new_leg_low = lows[pivot_i] < recent_low
            if new_leg_high:
                state = 0
            elif new_leg_low:
                state = 1
        legs[i] = state
    return legs


def luxalgo_internal_order_blocks(df: pd.DataFrame) -> Tuple[List[OrderBlock], str]:
    """Port of LuxAlgo SMC v5 Internal Structure and all active Internal OBs.

    Internal pivot length=5; volatility parsing uses ATR(200), with the
    LuxAlgo high-volatility rule range >= 2 * ATR; OB source candles are chosen
    from parsedLow/parsedHigh between the pivot and structure-break candle.
    Default HIGHLOW mitigation is applied to every active box independently.
    """
    n = len(df)
    if n < OB_ATR_LENGTH + INTERNAL_PIVOT_LENGTH + 5:
        return [], "insufficient SMC history"

    high = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    close = df["close"].to_numpy(float)
    ts = df["timestamp"].to_numpy(np.int64)

    atr = wilder_rma(true_range(df), OB_ATR_LENGTH).to_numpy(float)
    parsed_high = high.copy()
    parsed_low = low.copy()
    for i in range(n):
        vol = atr[i]
        if np.isfinite(vol) and (high[i] - low[i]) >= 2.0 * vol:
            parsed_high[i] = low[i]
            parsed_low[i] = high[i]

    legs = pine_leg_values(df, INTERNAL_PIVOT_LENGTH)
    pivot_high = np.nan
    pivot_low = np.nan
    pivot_high_index = -1
    pivot_low_index = -1
    pivot_high_crossed = False
    pivot_low_crossed = False
    active: List[OrderBlock] = []
    previous_leg = legs[0]

    for i in range(1, n):
        if legs[i] != previous_leg:
            candidate = i - INTERNAL_PIVOT_LENGTH
            if candidate >= 0:
                if legs[i] == 1:
                    pivot_low = low[candidate]
                    pivot_low_index = candidate
                    pivot_low_crossed = False
                else:
                    pivot_high = high[candidate]
                    pivot_high_index = candidate
                    pivot_high_crossed = False
        previous_leg = legs[i]

        # Internal bullish structure break: close crosses above last internal pivot high.
        if (np.isfinite(pivot_high) and not pivot_high_crossed
                and close[i - 1] <= pivot_high and close[i] > pivot_high):
            pivot_high_crossed = True
            start, end = max(0, pivot_high_index), i
            if end > start:
                idx = start + int(np.argmin(parsed_low[start:end]))
                top = max(float(parsed_high[idx]), float(parsed_low[idx]))
                bottom = min(float(parsed_high[idx]), float(parsed_low[idx]))
                active.insert(0, OrderBlock(top, bottom, 1, idx, int(ts[idx]), i, int(ts[i])))

        # Internal bearish structure break: close crosses below last internal pivot low.
        if (np.isfinite(pivot_low) and not pivot_low_crossed
                and close[i - 1] >= pivot_low and close[i] < pivot_low):
            pivot_low_crossed = True
            start, end = max(0, pivot_low_index), i
            if end > start:
                idx = start + int(np.argmax(parsed_high[start:end]))
                top = max(float(parsed_high[idx]), float(parsed_low[idx]))
                bottom = min(float(parsed_high[idx]), float(parsed_low[idx]))
                active.insert(0, OrderBlock(top, bottom, -1, idx, int(ts[idx]), i, int(ts[i])))

        # LuxAlgo default HIGHLOW mitigation: bearish invalidated by high > top;
        # bullish invalidated by low < bottom. Each active OB is treated independently.
        survivors = []
        for ob in active:
            invalid = ((ob.bias == -1 and high[i] > ob.top)
                       or (ob.bias == 1 and low[i] < ob.bottom))
            if not invalid:
                survivors.append(ob)
        active = survivors[:MAX_STORED_INTERNAL_OBS]

    if not active:
        return [], "no active internal OB"
    # Newest active block first; mixed bullish and bearish blocks are allowed.
    active.sort(key=lambda ob: ob.formed_index, reverse=True)
    return active, "ok"


def rsi_wilder(close: pd.Series, length: int = RSI_LENGTH) -> pd.Series:
    delta = close.diff()
    gains = delta.clip(lower=0.0).to_numpy(dtype=float)
    losses = (-delta.clip(upper=0.0)).to_numpy(dtype=float)
    out_gain = np.full(len(gains), np.nan)
    out_loss = np.full(len(losses), np.nan)
    # TradingView-style Wilder seed: first complete set of length changes,
    # excluding the undefined first difference.
    if len(gains) > length and np.isfinite(gains[1:length+1]).all() and np.isfinite(losses[1:length+1]).all():
        out_gain[length] = float(np.mean(gains[1:length+1]))
        out_loss[length] = float(np.mean(losses[1:length+1]))
        for i in range(length + 1, len(gains)):
            out_gain[i] = (out_gain[i-1] * (length-1) + gains[i]) / length
            out_loss[i] = (out_loss[i-1] * (length-1) + losses[i]) / length
    avg_gain = pd.Series(out_gain, index=close.index)
    avg_loss = pd.Series(out_loss, index=close.index)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss != 0.0, 100.0)
    rsi = rsi.where(~((avg_gain == 0.0) & (avg_loss == 0.0)), 50.0)
    return rsi


def confirmed_pivots(values: np.ndarray, start: int, kind: str,
                     left: int = PIVOT_LEFT, right: int = PIVOT_RIGHT) -> List[int]:
    """Strict confirmed swing highs/lows; index is pivot candle, not confirmation candle."""
    found = []
    for i in range(max(left, start), len(values) - right):
        window = values[i-left:i+right+1]
        if not np.isfinite(window).all():
            continue
        extreme = np.max(window) if kind == "high" else np.min(window)
        if values[i] == extreme and np.count_nonzero(window == values[i]) == 1:
            found.append(i)
    return found


def has_opposing_rsi_divergence(df: pd.DataFrame, direction: str) -> bool:
    """Regular divergence confirmed by 3 bars on each side, within 30 bars.

    A fresh pivot must have become confirmed within the last six closed candles.
    For BUY, opposing bearish divergence is a higher price high/lower RSI high;
    for SELL, opposing bullish divergence is a lower price low/higher RSI low.
    """
    n = len(df)
    if n < DIVERGENCE_LOOKBACK + PIVOT_LEFT + PIVOT_RIGHT + 2:
        return False
    high = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    rsi = rsi_wilder(df["close"]).to_numpy(float)
    start = max(0, n - DIVERGENCE_LOOKBACK)
    recent_confirmed_from = n - 1 - PIVOT_RECENCY

    if direction == "BUY":
        # Opposing bearish divergence: price higher high, RSI lower high.
        highs = confirmed_pivots(high, start, "high")
        fresh = [i for i in highs if i + PIVOT_RIGHT >= recent_confirmed_from]
        if len(highs) < 2 or not fresh:
            return False
        a, b = highs[-2], highs[-1]
        return high[b] > high[a] and rsi[b] < rsi[a]
    else:
        # Opposing bullish divergence: price lower low, RSI higher low.
        lows = confirmed_pivots(low, start, "low")
        fresh = [i for i in lows if i + PIVOT_RIGHT >= recent_confirmed_from]
        if len(lows) < 2 or not fresh:
            return False
        a, b = lows[-2], lows[-1]
        return low[b] < low[a] and rsi[b] > rsi[a]


def exhaustion_blocks_signal(df: pd.DataFrame, direction: str) -> bool:
    """Block only when directional overextension and opposing RSI divergence coexist."""
    ema = df["close"].ewm(span=EMA_LENGTH, adjust=False, min_periods=EMA_LENGTH).mean().iloc[-1]
    atr = wilder_rma(true_range(df), ATR_LENGTH).iloc[-1]
    close = float(df.iloc[-1]["close"])
    if not np.isfinite(ema) or not np.isfinite(atr) or atr <= 0:
        return False
    extended = abs(close - float(ema)) >= EXHAUSTION_ATR_MULT * float(atr)
    return bool(extended and has_opposing_rsi_divergence(df, direction))


def candle_touches_ob(candle: pd.Series, ob: OrderBlock) -> bool:
    # Body intersection and full High-Low range are both tested explicitly.
    body_low = min(float(candle["open"]), float(candle["close"]))
    body_high = max(float(candle["open"]), float(candle["close"]))
    body_touch = body_low <= ob.top and body_high >= ob.bottom
    range_touch = float(candle["low"]) <= ob.top and float(candle["high"]) >= ob.bottom
    return body_touch or range_touch


def ob_confirms_signal(df: pd.DataFrame, obs: List[OrderBlock], direction: str) -> Optional[OrderBlock]:
    """Return the matching active OB touched in the last six bars and broken by last close."""
    if not obs:
        return None
    window = df.iloc[-TOUCH_WINDOW:]
    last_close = float(df.iloc[-1]["close"])
    candidates = []
    for ob in obs:
        if direction == "BUY" and ob.bias != 1:
            continue
        if direction == "SELL" and ob.bias != -1:
            continue
        touched = any(candle_touches_ob(row, ob) for _, row in window.iterrows())
        if not touched:
            continue
        broke_out = last_close > ob.top if direction == "BUY" else last_close < ob.bottom
        if broke_out:
            candidates.append(ob)
    return max(candidates, key=lambda x: x.formed_index) if candidates else None

def get_market_changes(exchange, symbol: str, df: pd.DataFrame) -> Tuple[Optional[float], Optional[float]]:
    change_24h = None
    change_1h = None
    try:
        ticker = exchange.fetch_ticker(symbol)
        pct = ticker.get("percentage")
        if pct is not None:
            change_24h = float(pct)
    except Exception as exc:
        log.debug("%s ticker 24h unavailable: %s", symbol, exc)

    try:
        # 1h change from 12 closed 5m candles.
        if len(df) >= 13:
            old = float(df.iloc[-13]["close"])
            new = float(df.iloc[-1]["close"])
            if old:
                change_1h = (new / old - 1.0) * 100.0
    except Exception:
        pass
    return change_24h, change_1h


def evaluate_symbol(exchange, symbol: str) -> Tuple[Optional[Signal], Optional[str], List[OrderBlock]]:
    df = fetch_ohlcv(exchange, symbol)
    direction = find_sqzmom_signal(df)
    active_obs, ob_status = luxalgo_internal_order_blocks(df)
    if direction is None:
        return None, None, active_obs
    if exhaustion_blocks_signal(df, direction):
        log.debug("%s %s blocked by exhaustion filter", symbol, direction)
        return None, None, active_obs
    confirming_ob = ob_confirms_signal(df, active_obs, direction)
    if confirming_ob is None:
        return None, None, active_obs

    change_24h, change_1h = get_market_changes(exchange, symbol, df)
    signal = Signal(
        symbol=symbol,
        direction=direction,
        price=float(df.iloc[-1]["close"]),
        change_24h=change_24h,
        change_1h=change_1h,
        ob_top=confirming_ob.top,
        ob_bottom=confirming_ob.bottom,
        ob_type="Internal Bullish OB" if confirming_ob.bias == 1 else "Internal Bearish OB",
        signal_time=int(df.iloc[-1]["timestamp"]),
    )
    return signal, None, active_obs


def fmt_pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:+.2f}%"


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram credentials are not configured; report will be logged only.")
        log.info("\n%s", text)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    for attempt in range(1, TELEGRAM_RETRIES + 1):
        try:
            chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [text]
            for chunk in chunks:
                response = requests.post(url, json={**payload, "text": chunk}, timeout=TELEGRAM_TIMEOUT)
                response.raise_for_status()
                body = response.json()
                if not body.get("ok"):
                    raise RuntimeError(str(body))
            return True
        except Exception as exc:
            log.warning("Telegram attempt %s/%s failed: %s", attempt, TELEGRAM_RETRIES, exc)
            if attempt < TELEGRAM_RETRIES:
                time.sleep(min(2 ** attempt, 10))
    return False


def format_report(
    signals: List[Signal],
    btc_ob: Optional[OrderBlock],
    unavailable: List[str],
) -> str:
    # BTC OB controls order only. If missing, BUY group is always first.
    if btc_ob is not None and btc_ob.bias == 1:
        first, second = "BUY", "SELL"
        btc_status = "🟢 Bullish Internal OB"
    elif btc_ob is not None and btc_ob.bias == -1:
        first, second = "SELL", "BUY"
        btc_status = "🔴 Bearish Internal OB"
    else:
        first, second = "BUY", "SELL"
        btc_status = "⚪ No active 5m Internal OB"

    def rank(s: Signal):
        value = s.change_24h
        if s.direction == "BUY":
            return (value is None, -(value if value is not None else 0.0))
        return (value is None, value if value is not None else 0.0)

    group1 = sorted([s for s in signals if s.direction == first], key=rank)
    group2 = sorted([s for s in signals if s.direction == second], key=rank)
    ordered = group1 + group2
    lines = ["📊 SCANNER 10 | Kraken Futures | 5m", f"₿ BTC latest 5m OB: {btc_status}"]
    if btc_ob is not None:
        lines.append(f"BTC OB range: {btc_ob.bottom:.8g} — {btc_ob.top:.8g}")
    lines.extend([f"Valid signals: {len(ordered)}", ""])
    for sig in ordered:
        emoji = "🟢" if sig.direction == "BUY" else "🔴"
        lines.append(
            f"{emoji} {sig.direction} | {sig.symbol}\n"
            f"24h: {fmt_pct(sig.change_24h)} | 1h: {fmt_pct(sig.change_1h)} | Price: {sig.price:.8g}\n"
            f"OB range: {sig.ob_bottom:.8g} — {sig.ob_top:.8g}"
        )
    if unavailable:
        lines.extend(["", "⚠️ Unavailable / delayed symbols:"])
        lines.extend(unavailable[:60])
    if not ordered:
        lines.append("No confirmed signals in this scan.")
    return "\n".join(lines)


def signal_key(signal: Signal) -> str:
    return f"{signal.symbol}|{signal.direction}|{signal.signal_time}"


def run_scan(exchange, state: dict) -> None:
    symbols = eligible_symbols(exchange)
    log.info("Scanning %s Kraken Futures contracts on closed 5m candles", len(symbols))

    signals: List[Signal] = []
    unavailable: List[str] = []
    btc_ob: Optional[OrderBlock] = None
    btc_obs: List[OrderBlock] = []

    # Evaluate BTC independently first, only to obtain its report-ordering OB.
    btc_candidates = []
    for candidate in symbols:
        market = exchange.market(candidate)
        base = (market.get("base") or "").upper()
        market_id = (market.get("id") or "").upper()
        if base in {"BTC", "XBT"} or "BTC" in candidate.upper() or "XBT" in market_id:
            btc_candidates.append(candidate)
    for btc_symbol in btc_candidates[:1]:
        try:
            btc_df = fetch_ohlcv(exchange, btc_symbol)
            btc_obs, btc_status = luxalgo_internal_order_blocks(btc_df)
            btc_ob = btc_obs[0] if btc_obs else None
            if btc_ob is None:
                log.info("BTC 5m OB unavailable: %s", btc_status)
            else:
                log.info("BTC latest active 5m OB: %s %.8g..%.8g", btc_ob.direction, btc_ob.bottom, btc_ob.top)
            btc_direction = find_sqzmom_signal(btc_df)
            if btc_direction and not exhaustion_blocks_signal(btc_df, btc_direction):
                confirming_btc_ob = ob_confirms_signal(btc_df, btc_obs, btc_direction)
            else:
                confirming_btc_ob = None
            if btc_direction and confirming_btc_ob:
                c24, c1 = get_market_changes(exchange, btc_symbol, btc_df)
                signals.append(
                    Signal(
                        btc_symbol, btc_direction, float(btc_df.iloc[-1]["close"]),
                        c24, c1, confirming_btc_ob.top, confirming_btc_ob.bottom,
                        "Internal Bullish OB" if confirming_btc_ob.bias == 1 else "Internal Bearish OB",
                        int(btc_df.iloc[-1]["timestamp"]),
                    )
                )
        except Exception as exc:
            unavailable.append(f"{btc_symbol}: {type(exc).__name__}: {exc}")
            log.exception("BTC evaluation failed for %s", btc_symbol)

    for symbol in symbols:
        if symbol in btc_candidates[:1]:
            continue
        try:
            signal, issue, _ = evaluate_symbol(exchange, symbol)
            if signal:
                signals.append(signal)
            if issue:
                unavailable.append(issue)
        except Exception as exc:
            # A single symbol failure must not suppress other valid market signals.
            msg = f"{symbol}: {type(exc).__name__}: {exc}"
            unavailable.append(msg)
            log.warning("Skipping %s due to isolated error: %s", symbol, exc)

    # Keep only signals not already delivered for the same closed candle/direction.
    sent = state.setdefault("sent", {})
    new_signals = []
    for sig in signals:
        key = signal_key(sig)
        if key not in sent:
            new_signals.append(sig)

    # Send a report when there are new signals or symbol-level failures to disclose.
    if new_signals or unavailable:
        report = format_report(new_signals, btc_ob, unavailable)
        if send_telegram(report):
            now = int(time.time())
            for sig in new_signals:
                sent[signal_key(sig)] = now
            # Bound state growth while retaining recent dedup history.
            if len(sent) > 5000:
                keep = sorted(sent.items(), key=lambda item: item[1])[-3000:]
                state["sent"] = dict(keep)
            save_state(state)
    else:
        log.info("No new signals; no Telegram message sent.")


def main() -> None:
    exchange = make_exchange()
    state = load_state()
    while True:
        started = time.time()
        try:
            run_scan(exchange, state)
        except Exception:
            # Only truly global failures reach here.
            log.exception("Global scan failure")
        elapsed = time.time() - started
        sleep_for = max(5, SCAN_INTERVAL_SECONDS - int(elapsed))
        log.info("Scan finished in %.1fs; sleeping %ss", elapsed, sleep_for)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
