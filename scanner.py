#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scanner 10 — independent Kraken Futures scanner.
5-minute closed candles only. SQZMOM + LuxAlgo SMC Internal Order Block.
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
    if len(df) < max(BB_LENGTH, KC_LENGTH, INTERNAL_PIVOT_LENGTH * 2 + 10):
        raise ValueError("Not enough closed candles after removing live candle")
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


def luxalgo_internal_order_blocks(df: pd.DataFrame) -> Tuple[Optional[OrderBlock], str]:
    """
    Relevant LuxAlgo SMC v5 Internal Structure + Internal OB port.

    Uses Internal pivot length=5, ATR(200) volatility parsing, close cross of
    pivot, OB source selection from parsed highs/lows between pivot and break,
    and default High/Low mitigation. Swing OBs and FVGs are intentionally not
    used by Scanner 10's agreed signal-confirmation rule.
    """
    n = len(df)
    if n < OB_ATR_LENGTH + INTERNAL_PIVOT_LENGTH + 5:
        return None, "insufficient SMC history"

    high = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    close = df["close"].to_numpy(float)
    ts = df["timestamp"].to_numpy(np.int64)

    tr = true_range(df)
    atr = tr.ewm(alpha=1.0 / OB_ATR_LENGTH, adjust=False, min_periods=OB_ATR_LENGTH).mean().to_numpy(float)
    # LuxAlgo default OB filter is ATR; its alternative is cumulative mean range.
    volatility = atr.copy()
    parsed_high = high.copy()
    parsed_low = low.copy()
    for i in range(n):
        vol = volatility[i]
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
    internal_trend = 0
    active: List[OrderBlock] = []

    previous_leg = legs[0]
    for i in range(1, n):
        # getCurrentStructure(5,false,true): update pivot when a new leg starts.
        if legs[i] != previous_leg:
            candidate = i - INTERNAL_PIVOT_LENGTH
            if candidate >= 0:
                if legs[i] == 1:  # startOfBullishLeg -> pivot low
                    pivot_low = low[candidate]
                    pivot_low_index = candidate
                    pivot_low_crossed = False
                else:             # startOfBearishLeg -> pivot high
                    pivot_high = high[candidate]
                    pivot_high_index = candidate
                    pivot_high_crossed = False
        previous_leg = legs[i]

        # Internal bullish structure break. Confluence filter is disabled by default.
        if (
            np.isfinite(pivot_high)
            and not pivot_high_crossed
            and close[i - 1] <= pivot_high
            and close[i] > pivot_high
        ):
            bias = 1
            internal_trend = 1
            pivot_high_crossed = True
            start = max(0, pivot_high_index)
            end = i  # Pine array.slice(pivotIndex, bar_index) excludes current bar
            if end > start:
                idx = start + int(np.argmin(parsed_low[start:end]))
                top = max(float(parsed_high[idx]), float(parsed_low[idx]))
                bottom = min(float(parsed_high[idx]), float(parsed_low[idx]))
                active.insert(0, OrderBlock(top, bottom, bias, idx, int(ts[idx]), i, int(ts[i])))
                del active[MAX_STORED_INTERNAL_OBS:]

        # Internal bearish structure break.
        if (
            np.isfinite(pivot_low)
            and not pivot_low_crossed
            and close[i - 1] >= pivot_low
            and close[i] < pivot_low
        ):
            bias = -1
            internal_trend = -1
            pivot_low_crossed = True
            start = max(0, pivot_low_index)
            end = i
            if end > start:
                idx = start + int(np.argmax(parsed_high[start:end]))
                top = max(float(parsed_high[idx]), float(parsed_low[idx]))
                bottom = min(float(parsed_high[idx]), float(parsed_low[idx]))
                active.insert(0, OrderBlock(top, bottom, bias, idx, int(ts[idx]), i, int(ts[i])))
                del active[MAX_STORED_INTERNAL_OBS:]

        # LuxAlgo default mitigation = HIGHLOW:
        # bearish OB invalidated when high > OB top; bullish when low < OB bottom.
        survivors = []
        for ob in active:
            invalid = (ob.bias == -1 and high[i] > ob.top) or (ob.bias == 1 and low[i] < ob.bottom)
            if not invalid:
                survivors.append(ob)
        active = survivors

    if not active:
        return None, "no active internal OB"
    # Latest valid/active Internal OB only; no fallback to older OB after it is invalidated.
    latest = max(active, key=lambda x: x.formed_index)
    return latest, "ok"


def ob_confirms_signal(df: pd.DataFrame, ob: OrderBlock, direction: str) -> bool:
    if direction == "BUY" and ob.bias != 1:
        return False
    if direction == "SELL" and ob.bias != -1:
        return False

    window = df.iloc[-TOUCH_WINDOW:]
    # User rule: a touch by body OR wick within the six-bar window is enough.
    # Contact may be before or after OB formation; do not time-filter the six bars.
    touched = ((window["low"] <= ob.top) & (window["high"] >= ob.bottom)).any()
    if not touched:
        return False

    if not REQUIRE_LAST_CLOSE_OUTSIDE_OB:
        return True
    last_close = float(df.iloc[-1]["close"])
    if direction == "BUY":
        return last_close > ob.top
    return last_close < ob.bottom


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


def evaluate_symbol(exchange, symbol: str) -> Tuple[Optional[Signal], Optional[str], Optional[OrderBlock]]:
    df = fetch_ohlcv(exchange, symbol)
    direction = find_sqzmom_signal(df)
    latest_ob, ob_status = luxalgo_internal_order_blocks(df)

    if direction is None:
        return None, None, latest_ob
    if latest_ob is None:
        return None, f"{symbol}: OB unavailable ({ob_status})", None
    if not ob_confirms_signal(df, latest_ob, direction):
        return None, None, latest_ob

    change_24h, change_1h = get_market_changes(exchange, symbol, df)
    signal = Signal(
        symbol=symbol,
        direction=direction,
        price=float(df.iloc[-1]["close"]),
        change_24h=change_24h,
        change_1h=change_1h,
        ob_top=latest_ob.top,
        ob_bottom=latest_ob.bottom,
        ob_type="Internal Bullish OB" if latest_ob.bias == 1 else "Internal Bearish OB",
        signal_time=int(df.iloc[-1]["timestamp"]),
    )
    return signal, None, latest_ob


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
            response = requests.post(url, json=payload, timeout=TELEGRAM_TIMEOUT)
            response.raise_for_status()
            body = response.json()
            if body.get("ok"):
                return True
            raise RuntimeError(str(body))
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
    # BTC OB is a report-ordering hint only. It never confirms/rejects any altcoin.
    if btc_ob is not None and btc_ob.bias == 1:
        first, second = "BUY", "SELL"
        btc_status = "🟢 Bullish Internal OB"
    elif btc_ob is not None and btc_ob.bias == -1:
        first, second = "SELL", "BUY"
        btc_status = "🔴 Bearish Internal OB"
    else:
        first, second = "BUY", "SELL"
        btc_status = "⚪ OB not found / direction unavailable"

    ordered = [s for s in signals if s.direction == first] + [
        s for s in signals if s.direction == second
    ]
    lines = [
        "📊 SCANNER 10 | Kraken Futures | 5m",
        f"₿ BTC latest 5m OB: {btc_status}",
    ]
    if btc_ob is not None:
        lines.append(f"BTC OB range: {btc_ob.bottom:.8g} — {btc_ob.top:.8g}")
    lines.append(f"Valid signals: {len(ordered)}")
    lines.append("")
    for sig in ordered:
        emoji = "🟢" if sig.direction == "BUY" else "🔴"
        lines.append(
            f"{emoji} {sig.direction} | {sig.symbol}\n"
            f"Price: {sig.price:.8g} | 24h: {fmt_pct(sig.change_24h)} | 1h: {fmt_pct(sig.change_1h)}\n"
            f"OB: {sig.ob_bottom:.8g} — {sig.ob_top:.8g}"
        )
    if unavailable:
        lines.extend(["", "⚠️ Unavailable symbols (isolated errors):"])
        lines.extend(unavailable[:50])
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

    # Evaluate BTC independently first, only to obtain its report-ordering OB.
    btc_candidates = [s for s in symbols if "BTC" in s.upper()]
    for btc_symbol in btc_candidates[:1]:
        try:
            btc_df = fetch_ohlcv(exchange, btc_symbol)
            btc_ob, btc_status = luxalgo_internal_order_blocks(btc_df)
            if btc_ob is None:
                log.info("BTC OB unavailable: %s", btc_status)
            else:
                log.info("BTC latest 5m OB: %s %.8g..%.8g", btc_ob.direction, btc_ob.bottom, btc_ob.top)
            btc_direction = find_sqzmom_signal(btc_df)
            if btc_direction and btc_ob and ob_confirms_signal(btc_df, btc_ob, btc_direction):
                c24, c1 = get_market_changes(exchange, btc_symbol, btc_df)
                signals.append(
                    Signal(
                        btc_symbol, btc_direction, float(btc_df.iloc[-1]["close"]),
                        c24, c1, btc_ob.top, btc_ob.bottom,
                        "Internal Bullish OB" if btc_ob.bias == 1 else "Internal Bearish OB",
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
