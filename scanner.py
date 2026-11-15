#!/usr/bin/env python3
"""Scanner 9 - BTC-only Kraken Futures, 15m SQZMOM + 15m Pure Momentum confirmation.

All calculations use CLOSED candles only. BTC follows the same signal path as
all other symbols. BTC direction (or, without a BTC signal, its latest closed
15m Pure Momentum color) controls display priority only; opposite signals are
still reported after aligned signals.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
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
SQZ_TIMEFRAME = "15m"
PMO_TIMEFRAME = "15m"
SQZ_INTERVAL_MS = 15 * 60 * 1000
PMO_INTERVAL_MS = 15 * 60 * 1000
CANDLE_LIMIT = 500
WORKERS = max(2, min(20, int(os.getenv("SCAN_WORKERS", "10"))))
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
# New key isolates this version from earlier FVG-based Scanner 7 state.
STATE_KEY = "scanner9_btc_sqzmom15m_pure_momentum15m_v1"

# LazyBear SQZMOM source inputs. Histogram val uses KC length 20; the other
# inputs are retained here to document the exact source defaults.
BB_LENGTH = 20
BB_MULT = 2.0
KC_LENGTH = 20
KC_MULT = 1.5
USE_TRUE_RANGE = True

# Pure Momentum Oscillator (MisinkoMaster) source defaults.
PMO_LENGTH = 45
PMO_LONG_THRESHOLD = 0.05
PMO_SHORT_THRESHOLD = -0.05

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S UTC",
)
LOG = logging.getLogger("scanner9")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Scanner9-BTC-SQZMOM15m-PureMomentum15m/1.0", "Accept": "application/json"})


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


def fetch_candles(symbol: str, timeframe: str, interval_ms: int) -> list[Candle]:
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


BUY_PATTERNS = {
    ("LIGHT_RED", "DARK_RED", "DARK_RED"),
    ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN"),
}
SELL_PATTERNS = {
    ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"),
    ("DARK_RED", "LIGHT_RED", "LIGHT_RED"),
}


def detect_sqzmom_signal(candles: list[Candle]) -> tuple[str | None, list[str] | None, str | None]:
    histogram = sqzmom_histogram(candles)
    colors = histogram_colors(histogram)
    latest_color = colors[-1] if colors else None
    last_three = colors[-3:]
    if len(last_three) != 3 or any(color is None for color in last_three):
        return None, None, latest_color
    pattern = tuple(str(color) for color in last_three)
    if pattern in BUY_PATTERNS:
        return "BUY", list(pattern), latest_color
    if pattern in SELL_PATTERNS:
        return "SELL", list(pattern), latest_color
    return None, list(pattern), latest_color


# ---------------------------------------------------------------------------
# Pure Momentum Oscillator (MisinkoMaster) - Pine v6 calculation semantics
# ---------------------------------------------------------------------------
def ema(values: list[float], length: int) -> list[float | None]:
    """Pine-style recursive EMA with the first source value as its seed."""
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


def wma(values: list[float | None], length: int) -> list[float | None]:
    """TradingView ta.wma: newest sample receives the greatest weight."""
    out: list[float | None] = [None] * len(values)
    denominator = length * (length + 1) / 2.0
    for i in range(length - 1, len(values)):
        window = values[i - length + 1:i + 1]
        if any(value is None for value in window):
            continue
        out[i] = sum((j + 1) * float(window[j]) for j in range(length)) / denominator
    return out


def rma(values: list[float], length: int) -> list[float | None]:
    """Wilder's RMA used by Pine ta.atr, seeded with the first SMA."""
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    current = sum(values[:length]) / length
    out[length - 1] = current
    for i in range(length, len(values)):
        current = ((current * (length - 1)) + values[i]) / length
        out[i] = current
    return out


def pure_momentum_colors(candles: list[Candle]) -> list[str | None]:
    """Return the PMO line/candle trend color for every candle.

    Pine source:
      EMA OHLC -> doubled-deviation OHLC -> WMA(45) -> cda
      change = (cda - cda[1]) / ATR(45)
      change > 0.05 => trend=1 (GREEN)
      change < -0.05 => trend=-1 (RED)
      otherwise retain the previous trend.

    The plotted Momentum line and the indicator-painted candles use the same
    `trend` variable, so their colors are identical. Original price candle
    colors are deliberately not used.
    """
    n = len(candles)
    if not n:
        return []

    raw = {
        "open": [c.open for c in candles],
        "high": [c.high for c in candles],
        "low": [c.low for c in candles],
        "close": [c.close for c in candles],
    }
    smoothed_ema = {key: ema(values, PMO_LENGTH) for key, values in raw.items()}
    doubled: dict[str, list[float | None]] = {}
    for key, values in raw.items():
        doubled[key] = [
            values[i] * 2.0 - float(smoothed_ema[key][i])
            if smoothed_ema[key][i] is not None else None
            for i in range(n)
        ]

    oda = wma(doubled["open"], PMO_LENGTH)
    hda = wma(doubled["high"], PMO_LENGTH)
    lda = wma(doubled["low"], PMO_LENGTH)
    cda = wma(doubled["close"], PMO_LENGTH)

    true_ranges: list[float] = []
    for i, candle in enumerate(candles):
        if i == 0:
            true_ranges.append(candle.high - candle.low)
        else:
            previous_close = candles[i - 1].close
            true_ranges.append(max(
                candle.high - candle.low,
                abs(candle.high - previous_close),
                abs(candle.low - previous_close),
            ))
    atr_values = rma(true_ranges, PMO_LENGTH)

    trend = 0
    colors: list[str | None] = [None] * n
    for i in range(n):
        change = None
        if (i > 0 and cda[i] is not None and cda[i - 1] is not None
                and atr_values[i] not in (None, 0)):
            change = (float(cda[i]) - float(cda[i - 1])) / float(atr_values[i])
        if change is not None:
            if change > PMO_LONG_THRESHOLD:
                trend = 1
            elif change < PMO_SHORT_THRESHOLD:
                trend = -1
        # Pine's source maps trend==1 to green and every other state to red.
        colors[i] = "GREEN" if trend == 1 else "RED"
    return colors


def analyze_candles(sqz_candles: list[Candle], pmo_candles: list[Candle]) -> dict[str, Any]:
    """Evaluate BTC using closed 15m SQZMOM and the latest closed 15m Pure Momentum candle."""
    minimum = max(60, PMO_LENGTH + 2)
    if len(sqz_candles) < minimum or len(pmo_candles) < minimum:
        return {"reason": "insufficient_history", "sqz_count": len(sqz_candles),
                "pmo_count": len(pmo_candles)}
    if candle_is_stale(sqz_candles[-1], SQZ_INTERVAL_MS):
        return {"reason": "stale_candles", "timeframe": SQZ_TIMEFRAME,
                "candle_time": sqz_candles[-1].time}
    if candle_is_stale(pmo_candles[-1], PMO_INTERVAL_MS):
        return {"reason": "stale_candles", "timeframe": PMO_TIMEFRAME,
                "candle_time": pmo_candles[-1].time}

    sqz_direction, pattern, last_sqz_color = detect_sqzmom_signal(sqz_candles)
    pmo_colors = pure_momentum_colors(pmo_candles)
    # Confirmation uses only the color of the latest CLOSED 15m PMO candle.
    last_pmo_color = pmo_colors[-1] if pmo_colors else None
    pmo_direction = "BUY" if last_pmo_color == "GREEN" else "SELL" if last_pmo_color == "RED" else None
    confirmed_direction = sqz_direction if sqz_direction == pmo_direction else None
    return {
        "reason": "signal" if confirmed_direction else "no_signal",
        "direction": confirmed_direction,
        "sqzmom_direction": sqz_direction,
        "sqzmom_pattern": pattern,
        "last_sqzmom_color": last_sqz_color or "N/A",
        "last_pmo_color": last_pmo_color or "N/A",
        "pmo_direction": pmo_direction or "N/A",
        "candle_time": pmo_candles[-1].time,
        "sqz_candle_time": sqz_candles[-1].time,
        "change1h": change_1h(sqz_candles, SQZ_INTERVAL_MS),
    }


def analyze_btc(symbol: str) -> tuple[str, dict[str, Any]]:
    try:
        # SQZMOM and Pure Momentum confirmation both use 15m candles.
        candles_15m = fetch_candles(symbol, SQZ_TIMEFRAME, SQZ_INTERVAL_MS)
        candles_pmo_15m = fetch_candles(symbol, PMO_TIMEFRAME, PMO_INTERVAL_MS)
        return symbol, analyze_candles(candles_15m, candles_pmo_15m)
    except Exception as exc:
        LOG.warning("BTC market analysis failed: %s", exc)
        return symbol, {"reason": "fetch_or_analysis_error", "error": str(exc)}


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


def change_1h(candles: list[Candle], interval_ms: int = SQZ_INTERVAL_MS) -> float | None:
    """Last closed close versus the close exactly one hour earlier."""
    bars_per_hour = 60 * 60 * 1000 // interval_ms
    needed = bars_per_hour + 1
    if len(candles) < needed:
        return None
    last_bars = candles[-needed:]
    if any(last_bars[i].time - last_bars[i - 1].time != interval_ms for i in range(1, needed)):
        return None
    reference, latest = last_bars[0].close, last_bars[-1].close
    if reference == 0:
        return None
    return (latest / reference - 1.0) * 100.0


def fmt_pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value:+.2f}%"


def signal_line(item: dict[str, Any], prefix: str = "") -> str:
    direction = item["direction"]
    icon = "🟢" if direction == "BUY" else "🔴"
    return (f"{prefix}{icon} {item['symbol']} | {direction} | "
            f"24h: {fmt_pct(item.get('change24h'))} | 1h: {fmt_pct(item.get('change1h'))}")


def rank_directional_tickers(tickers: dict[str, dict], direction: str,
                              excluded_symbol: str,
                              tradable_symbols: set[str] | None = None) -> list[tuple[str, dict, float | None]]:
    """Rank tradable non-BTC contracts moving in the BTC signal direction.

    BUY includes only positive 24h performers; SELL includes only negative
    performers. The strongest directional movers are returned first.
    """
    if direction not in ("BUY", "SELL"):
        raise ValueError(f"Unsupported signal direction: {direction}")
    rows = []
    for symbol, ticker in tickers.items():
        if symbol == excluded_symbol:
            continue
        if tradable_symbols is not None and symbol not in tradable_symbols:
            continue
        change = ticker_change_24h(ticker)
        if change is None:
            continue
        # Do not mix opposite-direction or flat contracts into the shortlist.
        if direction == "BUY" and change <= 0:
            continue
        if direction == "SELL" and change >= 0:
            continue
        rows.append((symbol, ticker, change))
    if direction == "BUY":
        rows.sort(key=lambda row: row[2], reverse=True)
    else:
        rows.sort(key=lambda row: row[2])
    return rows[:30]


def build_report(btc_symbol: str, direction: str, btc_ticker: dict | None,
                 btc_change1h: float | None,
                 movers: list[dict[str, Any]]) -> str:
    title = "Scanner 9 | Kraken Futures | SQZMOM 15m + Pure Momentum 15m"
    btc_item = {
        "symbol": btc_symbol,
        "direction": direction,
        "change24h": ticker_change_24h(btc_ticker),
        "change1h": btc_change1h,
    }
    lines = [title, "", "BITCOIN SIGNAL", signal_line(btc_item, prefix="BTC: "),
             "", f"TOP 30 KRAKEN FUTURES — {direction} DIRECTION (24h RANKING)"]
    if movers:
        lines.extend(signal_line(item) for item in movers)
    else:
        lines.append("No eligible contracts with available 24h performance data.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# State and Telegram
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"schema_version": 1, STATE_KEY: {"last_reported_signal_key": None}}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read state file {STATE_PATH}: {exc}") from exc
    if not isinstance(state, dict):
        raise RuntimeError("state.json must contain a JSON object")
    data = state.setdefault(STATE_KEY, {})
    data.setdefault("last_reported_signal_key", None)
    state["schema_version"] = 1
    return state


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def send_telegram(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        LOG.warning("Telegram secrets are not configured; report is printed to Actions log only")
        LOG.info("REPORT\n%s", message)
        return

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

    for chunk in chunks:
        response = SESSION.post(url, json={
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }, timeout=25)
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram rejected message: {result}")


def run() -> int:
    state = load_state()
    scanner_state = state[STATE_KEY]

    # Fetch the exchange universe and BTC first. No altcoin indicator signals are scanned.
    instruments = get_instruments()
    btc_symbol = pick_btc_symbol(instruments)
    btc_name, btc_data = analyze_btc(btc_symbol)
    if btc_name != btc_symbol:
        raise RuntimeError("BTC analysis returned an unexpected symbol")

    # Per requirement: no BTC confirmed signal means absolutely no Telegram report.
    if btc_data.get("reason") != "signal" or btc_data.get("direction") not in ("BUY", "SELL"):
        reason = str(btc_data.get("reason", "unknown"))
        # A genuine lack of a setup remains silent by design. Data/transport
        # failures and stale or insufficient candles get an explicit alert.
        if reason == "no_signal":
            LOG.info("No confirmed BTC signal; no report sent.")
            return 0
        if reason == "stale_candles":
            alert = ("Scanner 9 | DATA DELAY\n"
                     f"BTC {btc_symbol}: latest closed {btc_data.get('timeframe', '15m')} candle is stale. "
                     "Signal report suppressed.")
        elif reason == "insufficient_history":
            alert = ("Scanner 9 | DATA UNAVAILABLE\n"
                     f"BTC {btc_symbol}: insufficient closed-candle history "
                     f"(SQZMOM={btc_data.get('sqz_count', 0)}, PMO={btc_data.get('pmo_count', 0)}). "
                     "Signal report suppressed.")
        else:
            alert = ("Scanner 9 | DATA ERROR\n"
                     f"BTC {btc_symbol}: {btc_data.get('error', reason)}. Signal report suppressed.")
        LOG.warning("BTC data problem; sending diagnostic alert. reason=%s", reason)
        send_telegram(alert)
        return 0

    direction = btc_data["direction"]
    # One notification per newly closed SQZMOM setup; the 5-minute polling loop
    # will not resend the same 15-minute signal on each intervening poll.
    signal_key = f"{direction}:{btc_data['sqz_candle_time']}:{btc_data['candle_time']}"
    if scanner_state.get("last_reported_signal_key") == signal_key:
        LOG.info("BTC signal already reported: %s", signal_key)
        return 0

    # Fetch the full ticker board only after a new confirmed BTC signal exists,
    # keeping the no-signal and duplicate-signal paths as fast as possible.
    tickers = get_tickers()

    # Rank all tradable contracts by 24h movement in BTC's direction, then fetch
    # closed 15m candles for the selected 30 to calculate their 1h change.
    tradable_symbols = {
        str(item.get("symbol", "")).upper() for item in instruments
        if item.get("symbol") and item.get("tradeable") is not False
        and item.get("suspended") is not True
    }
    eligible = rank_directional_tickers(tickers, direction, btc_symbol, tradable_symbols)
    movers: list[dict[str, Any]] = []
    errors = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(fetch_candles, symbol, "15m", 15 * 60 * 1000): (symbol, change24)
            for symbol, _ticker, change24 in eligible
        }
        for future in as_completed(futures):
            symbol, change24 = futures[future]
            try:
                candles = future.result()
                one_hour = (change_1h(candles)
                            if candles and not candle_is_stale(candles[-1], 15 * 60 * 1000)
                            else None)
                movers.append({
                    "symbol": symbol,
                    "direction": direction,
                    "change24h": change24,
                    "change1h": one_hour,
                })
            except Exception as exc:
                errors += 1
                LOG.warning("1h performance unavailable for %s: %s", symbol, exc)

    # Restore the daily ranking order after concurrent requests.
    rank_index = {symbol: index for index, (symbol, _ticker, _change) in enumerate(eligible)}
    movers.sort(key=lambda item: rank_index.get(item["symbol"], 10_000))

    message = build_report(
        btc_symbol, direction, tickers.get(btc_symbol), btc_data.get("change1h"), movers,
    )
    send_telegram(message)
    scanner_state["last_reported_signal_key"] = signal_key
    save_state(state)
    LOG.info("REPORT_SENT direction=%s btc_signal_key=%s movers=%s errors=%s",
             direction, signal_key, len(movers), errors)
    return 0


# ---------------------------------------------------------------------------
# Small self-tests: run with `python scanner.py --self-test`.
# ---------------------------------------------------------------------------
def _self_test() -> None:
    expected = {
        ("LIGHT_RED", "DARK_RED", "DARK_RED"): "BUY",
        ("DARK_GREEN", "LIGHT_GREEN", "LIGHT_GREEN"): "BUY",
        ("LIGHT_GREEN", "DARK_GREEN", "DARK_GREEN"): "SELL",
        ("DARK_RED", "LIGHT_RED", "LIGHT_RED"): "SELL",
    }
    for pattern, direction in expected.items():
        actual = "BUY" if pattern in BUY_PATTERNS else "SELL" if pattern in SELL_PATTERNS else None
        assert actual == direction

    assert SQZ_TIMEFRAME == "15m" and PMO_TIMEFRAME == "15m"
    assert SQZ_INTERVAL_MS == 15 * 60 * 1000
    assert PMO_INTERVAL_MS == 15 * 60 * 1000

    rising = [Candle(i * PMO_INTERVAL_MS, 100 + i, 101 + i, 99 + i, 100.5 + i)
              for i in range(160)]
    falling = [Candle(i * PMO_INTERVAL_MS, 260 - i, 261 - i, 259 - i, 260.5 - i)
               for i in range(160)]
    assert pure_momentum_colors(rising)[-1] == "GREEN"
    assert pure_momentum_colors(falling)[-1] == "RED"

    rising_15m = [Candle(i * SQZ_INTERVAL_MS, 100 + i, 101 + i, 99 + i, 100.5 + i)
                  for i in range(160)]
    assert abs(change_1h(rising_15m) - ((259.5 / 255.5 - 1.0) * 100.0)) < 1e-9

    tickers = {
        "A": {"change24h": 5.0}, "B": {"change24h": -7.0},
        "C": {"change24h": 12.0}, "BTC": {"change24h": 2.0},
    }
    assert [r[0] for r in rank_directional_tickers(tickers, "BUY", "BTC")] == ["C", "A"]
    assert [r[0] for r in rank_directional_tickers(tickers, "SELL", "BTC")] == ["B"]
    assert len(rank_directional_tickers(tickers, "BUY", "BTC")) <= 30
    assert all(row[2] > 0 for row in rank_directional_tickers(tickers, "BUY", "BTC"))
    assert all(row[2] < 0 for row in rank_directional_tickers(tickers, "SELL", "BTC"))

    report = build_report("PF_XBTUSD", "BUY", {"change24h": 2.0}, 0.5, [
        {"symbol": "ALT1", "direction": "BUY", "change24h": 8.0, "change1h": 1.0}
    ])
    assert report.index("BTC:") < report.index("ALT1")
    assert "BTC: 🟢 PF_XBTUSD" in report and "🟢 ALT1" in report
    report_sell = build_report("PF_XBTUSD", "SELL", {"change24h": -2.0}, -0.5, [
        {"symbol": "ALT2", "direction": "SELL", "change24h": -8.0, "change1h": -1.0}
    ])
    assert "BTC: 🔴 PF_XBTUSD" in report_sell and "🔴 ALT2" in report_sell
    print("Scanner 9 self-tests: OK")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        _self_test()
    else:
        try:
            sys.exit(run())
        except Exception as exc:
            LOG.exception("Scanner 9 failed")
            # Report infrastructure/API failures to Telegram as well as logs.
            # Keep the process exit code non-zero so GitHub Actions marks failure.
            try:
                send_telegram(f"Scanner 9 | DATA ERROR\n{type(exc).__name__}: {exc}")
            except Exception:
                LOG.exception("Could not send Scanner 9 data-error alert to Telegram")
            sys.exit(1)
