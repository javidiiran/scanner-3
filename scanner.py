#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scanner 11 — independent Kraken Futures 5m Internal Order Block scanner.

Derived implementation of LuxAlgo Smart Money Concepts Internal Structure / OB logic.
Original concept/source: LuxAlgo, Smart Money Concepts [LuxAlgo], Pine Script v5.
License of the referenced source: CC BY-NC-SA 4.0.
This is an independent, unofficial Python implementation; it is not endorsed by LuxAlgo.

Scanner 11.1: SMC Internal OB only.
Scanner 11.2: same engine plus ADX(14)>25 and directional DI confirmation.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

# ----------------------------- Configuration -----------------------------
BASE_FUTURES = "https://futures.kraken.com/derivatives/api/v3"
BASE_CHARTS = "https://futures.kraken.com/api/charts/v1"
TIMEFRAME = "5m"
CANDLE_MS = 5 * 60 * 1000
CANDLE_COUNT = 500
PIVOT_LENGTH = 5
ATR_LENGTH = 200
MAX_INTERNAL_OBS = 20
UNIVERSE_SIDE_COUNT = 20
SCANNER_VERSION = os.getenv("SCANNER_VERSION", "11.1").strip()
REQUEST_TIMEOUT = 15
STATE_FILE = os.getenv("SCANNER_STATE_FILE", "state.json")
COOLDOWN_CANDLES = 5

# Optional environment overrides. Compatible with common GitHub Secret names.
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID") or "").strip()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "WARNING").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("scanner11")

SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": "Scanner11/1.0"})


@dataclass
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class OrderBlock:
    top: float
    bottom: float
    bias: int                 # +1 bullish, -1 bearish
    created_index: int
    created_time: int

    @property
    def midpoint(self) -> float:
        return (self.top + self.bottom) / 2.0


def _get_json(url: str, params: Optional[dict] = None) -> dict:
    response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Unexpected API response")
    if data.get("error") and data.get("error") != "":
        raise ValueError(str(data.get("error")))
    return data


def _as_float(value: Any) -> Optional[float]:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _first_float(obj: dict, keys: Iterable[str]) -> Optional[float]:
    for key in keys:
        value = _as_float(obj.get(key))
        if value is not None:
            return value
    return None


def get_market_data() -> Tuple[List[dict], Dict[str, dict]]:
    instruments_data = _get_json(f"{BASE_FUTURES}/instruments")
    tickers_data = _get_json(f"{BASE_FUTURES}/tickers")
    instruments = instruments_data.get("instruments") or instruments_data.get("markets") or []
    tickers = tickers_data.get("tickers") or []
    ticker_map = {}
    for ticker in tickers:
        if isinstance(ticker, dict):
            symbol = ticker.get("symbol") or ticker.get("product_id")
            if symbol:
                ticker_map[str(symbol).upper()] = ticker
    if not isinstance(instruments, list):
        instruments = []
    return instruments, ticker_map


def _is_perpetual_or_tradeable(inst: dict) -> bool:
    symbol = str(inst.get("symbol") or inst.get("tradeable") or "").upper()
    if not symbol:
        return False
    kind = str(inst.get("type") or inst.get("contractType") or "").lower()
    # Kraken perpetual contracts use PI_/PF_ prefixes; exclude dated futures and indices.
    if not (symbol.startswith("PI_") or symbol.startswith("PF_")):
        return False
    if any(bool(inst.get(k)) for k in ("suspended", "isSuspended", "delisted")):
        return False
    status = str(inst.get("status") or inst.get("state") or "").lower()
    if status and status not in {"online", "active", "open", "tradeable", "tradable"}:
        return False
    if kind and any(word in kind for word in ("index", "dated", "quarterly", "monthly")):
        return False
    return True


def _ticker_daily_change(ticker: dict) -> Optional[float]:
    """Return the actual 24h percentage change using Kraken ticker prices.

    Kraken Futures ticker `change` is an absolute price difference, not a
    percentage. Calculate percentage change from last and open24h instead.
    """
    last = _first_float(ticker, ("last", "lastPrice"))
    open24 = _first_float(ticker, ("open24h", "open24H"))
    if last is None or open24 is None or open24 <= 0:
        return None

    change = ((last - open24) / open24) * 100.0
    return change if math.isfinite(change) else None


def select_universe(instruments: List[dict], ticker_map: Dict[str, dict]) -> List[Tuple[str, float, dict]]:
    ranked = []
    for inst in instruments:
        try:
            if not isinstance(inst, dict) or not _is_perpetual_or_tradeable(inst):
                continue
            symbol = str(inst.get("symbol") or inst.get("tradeable")).upper()
            ticker = ticker_map.get(symbol)
            if not ticker or bool(ticker.get("suspended")):
                continue
            status = str(ticker.get("status") or "").lower()
            if status in {"suspended", "delisted", "offline", "expired"}:
                continue
            change = _ticker_daily_change(ticker)
            if change is None:
                continue
            ranked.append((symbol, change, ticker))
        except Exception:
            # A malformed instrument/ticker must not affect other contracts.
            continue
    ranked.sort(key=lambda item: item[1], reverse=True)
    gainers = ranked[:UNIVERSE_SIDE_COUNT]
    losers = sorted(ranked, key=lambda item: item[1])[:UNIVERSE_SIDE_COUNT]
    combined: List[Tuple[str, float, dict]] = []
    seen = set()
    for item in gainers + losers:
        if item[0] not in seen:
            combined.append(item)
            seen.add(item[0])
    return combined


def fetch_closed_candles(symbol: str) -> List[Candle]:
    url = f"{BASE_CHARTS}/trade/{symbol}/{TIMEFRAME}"
    payload = _get_json(url, {"count": CANDLE_COUNT})
    raw = payload.get("candles") or []
    now_ms = int(time.time() * 1000)
    candles: List[Candle] = []
    for item in raw:
        try:
            ts = int(item.get("time"))
            # Only candles whose full 5-minute interval has elapsed are eligible.
            if ts + CANDLE_MS > now_ms:
                continue
            o = _as_float(item.get("open")); h = _as_float(item.get("high"))
            lo = _as_float(item.get("low")); c = _as_float(item.get("close"))
            v = _as_float(item.get("volume")) or 0.0
            if None in (o, h, lo, c) or h < lo:
                continue
            candles.append(Candle(ts, o, h, lo, c, v))
        except Exception:
            continue
    candles.sort(key=lambda c: c.time)
    # Remove duplicate timestamps, keeping the last valid record.
    unique: Dict[int, Candle] = {c.time: c for c in candles}
    return [unique[t] for t in sorted(unique)]



def is_latest_candle_fresh(candles: List[Candle], now_ms: Optional[int] = None) -> bool:
    """Reject feeds whose latest fully closed 5m candle is more than one bar late."""
    if not candles:
        return False
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    expected_latest_open = (now_ms // CANDLE_MS) * CANDLE_MS - CANDLE_MS
    latest_open = candles[-1].time
    # Allow at most one missing closed interval; suppress materially delayed feeds.
    return 0 <= expected_latest_open - latest_open <= CANDLE_MS


def load_cooldown_state() -> Dict[str, int]:
    """Read Scanner 11's namespaced cooldowns without disturbing other state keys."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return {}
        raw = data.get("scanner11_cooldowns", {})
        if not isinstance(raw, dict):
            return {}
        result: Dict[str, int] = {}
        for symbol, until in raw.items():
            try:
                result[str(symbol).upper()] = int(until)
            except (TypeError, ValueError):
                continue
        return result
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("Could not read Scanner 11 cooldown state: %s", exc)
        return {}


def save_cooldown_state(cooldowns: Dict[str, int]) -> bool:
    """Atomically update only Scanner 11's state namespace."""
    data: Dict[str, Any] = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            existing = json.load(handle)
        if isinstance(existing, dict):
            data = existing
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("Could not preserve existing state; writing Scanner 11 state only: %s", exc)

    data["scanner11_cooldowns"] = {
        symbol: int(until) for symbol, until in cooldowns.items()
    }
    temp_path = f"{STATE_FILE}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temp_path, STATE_FILE)
        return True
    except Exception as exc:
        log.error("Could not save Scanner 11 cooldown state: %s", exc)
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return False


def _true_ranges(candles: List[Candle]) -> List[float]:
    result = []
    previous_close = None
    for c in candles:
        if previous_close is None:
            tr = c.high - c.low
        else:
            tr = max(c.high - c.low, abs(c.high - previous_close), abs(c.low - previous_close))
        result.append(tr)
        previous_close = c.close
    return result


def _wilder_rma(values: List[float], length: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < length:
        return out
    seed = sum(values[:length]) / length
    out[length - 1] = seed
    prev = seed
    for i in range(length, len(values)):
        prev = (prev * (length - 1) + values[i]) / length
        out[i] = prev
    return out


def calculate_atr(candles: List[Candle], length: int = ATR_LENGTH) -> List[Optional[float]]:
    return _wilder_rma(_true_ranges(candles), length)


def calculate_dmi_adx(candles: List[Candle], di_length: int = 14, adx_length: int = 14):
    n = len(candles)
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = _true_ranges(candles)
    for i in range(1, n):
        up = candles[i].high - candles[i - 1].high
        down = candles[i - 1].low - candles[i].low
        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0
    atr_rma = _wilder_rma(tr, di_length)
    plus_rma = _wilder_rma(plus_dm, di_length)
    minus_rma = _wilder_rma(minus_dm, di_length)
    plus_di: List[Optional[float]] = [None] * n
    minus_di: List[Optional[float]] = [None] * n
    dx: List[float] = [0.0] * n
    for i in range(n):
        if atr_rma[i] is None or atr_rma[i] == 0:
            continue
        plus_di[i] = 100.0 * (plus_rma[i] or 0.0) / atr_rma[i]
        minus_di[i] = 100.0 * (minus_rma[i] or 0.0) / atr_rma[i]
        denom = (plus_di[i] or 0.0) + (minus_di[i] or 0.0)
        dx[i] = 100.0 * abs((plus_di[i] or 0.0) - (minus_di[i] or 0.0)) / denom if denom else 0.0
    # Pine ta.dmi() starts ADX only after a full DI window, then smooths
    # the valid DX stream for adx_length additional observations.
    adx: List[Optional[float]] = [None] * n
    first_dx = di_length - 1
    seed_end = first_dx + adx_length
    if n >= seed_end:
        seed = sum(dx[first_dx:seed_end]) / adx_length
        seed_index = seed_end - 1
        adx[seed_index] = seed
        previous = seed
        for i in range(seed_end, n):
            previous = (previous * (adx_length - 1) + dx[i]) / adx_length
            adx[i] = previous
    return adx, plus_di, minus_di


def build_internal_order_blocks(candles: List[Candle]) -> List[OrderBlock]:
    """Port of LuxAlgo internal structure + OB creation/mitigation defaults.

    Internal pivot length=5; ATR(200) volatility parsing; High/Low mitigation.
    Only closed candles are passed to this function.
    """
    if len(candles) < max(ATR_LENGTH + PIVOT_LENGTH + 3, 210):
        return []
    atr = calculate_atr(candles, ATR_LENGTH)
    parsed_high: List[float] = []
    parsed_low: List[float] = []
    for i, c in enumerate(candles):
        a = atr[i]
        if a is not None and (c.high - c.low) >= 2.0 * a:
            parsed_high.append(c.low)
            parsed_low.append(c.high)
        else:
            parsed_high.append(c.high)
            parsed_low.append(c.low)

    last_internal_high: Optional[Tuple[float, int]] = None
    last_internal_low: Optional[Tuple[float, int]] = None
    high_crossed = False
    low_crossed = False
    trend = 0
    blocks: List[OrderBlock] = []

    for i in range(PIVOT_LENGTH, len(candles)):
        candidate_index = i - PIVOT_LENGTH
        # Pine: high[5] > ta.highest(5), low[5] < ta.lowest(5).
        window = candles[i - PIVOT_LENGTH + 1:i + 1]
        candidate = candles[candidate_index]
        if window and candidate.high > max(x.high for x in window):
            last_internal_high = (candidate.high, candidate_index)
            high_crossed = False
        if window and candidate.low < min(x.low for x in window):
            last_internal_low = (candidate.low, candidate_index)
            low_crossed = False

        current_close = candles[i].close
        previous_close = candles[i - 1].close
        bullish_break = (last_internal_high is not None and not high_crossed
                         and previous_close <= last_internal_high[0] < current_close)
        bearish_break = (last_internal_low is not None and not low_crossed
                         and previous_close >= last_internal_low[0] > current_close)

        if bullish_break:
            high_crossed = True
            pivot_price, pivot_index = last_internal_high
            # Bullish OB: lowest parsed low between pivot and structure break.
            segment = range(max(0, pivot_index), i)
            if not segment:
                continue
            ob_index = min(segment, key=lambda j: parsed_low[j])
            blocks.append(OrderBlock(max(parsed_high[ob_index], parsed_low[ob_index]),
                                     min(parsed_high[ob_index], parsed_low[ob_index]), 1,
                                     i, candles[i].time))
            trend = 1
        if bearish_break:
            low_crossed = True
            pivot_price, pivot_index = last_internal_low
            # Bearish OB: highest parsed high between pivot and structure break.
            segment = range(max(0, pivot_index), i)
            if not segment:
                continue
            ob_index = max(segment, key=lambda j: parsed_high[j])
            blocks.append(OrderBlock(max(parsed_high[ob_index], parsed_low[ob_index]),
                                     min(parsed_high[ob_index], parsed_low[ob_index]), -1,
                                     i, candles[i].time))
            trend = -1

        # LuxAlgo default HIGH/LOW mitigation: strict breach removes the OB.
        active = []
        bar = candles[i]
        for ob in blocks:
            invalid = (ob.bias == -1 and bar.high > ob.top) or (ob.bias == 1 and bar.low < ob.bottom)
            if not invalid:
                active.append(ob)
        blocks = active[-100:]

    return blocks[-MAX_INTERNAL_OBS:]


def _nearest_block(blocks: List[OrderBlock], price: float) -> Optional[OrderBlock]:
    if not blocks:
        return None
    return min(blocks, key=lambda ob: abs(price - ob.midpoint))


def _format_ob(ob: Optional[OrderBlock]) -> str:
    if ob is None:
        return "ناموجود"
    side = "BUY 🟢" if ob.bias == 1 else "SELL 🔴"
    return f"{side} | {ob.bottom:.10g} – {ob.top:.10g}"


def _signal_for_symbol(candles: List[Candle], blocks: List[OrderBlock], version: str) -> Optional[str]:
    if len(candles) < 3 or not blocks:
        return None
    # The two candles immediately before the latest closed candle are touch-only.
    touch_candles = candles[-3:-1]
    last = candles[-1]
    adx = plus_di = minus_di = None
    if version == "11.2":
        adx_values, plus_values, minus_values = calculate_dmi_adx(candles, 14, 14)
        adx, plus_di, minus_di = adx_values[-1], plus_values[-1], minus_values[-1]
        if adx is None or plus_di is None or minus_di is None or not (adx > 25.0):
            return None

    for ob in reversed(blocks):
        touched = any(c.low <= ob.top and c.high >= ob.bottom for c in touch_candles)
        if not touched:
            continue
        if ob.bias == 1 and last.low > ob.top:
            if version == "11.2" and not (plus_di > minus_di):
                continue
            return "BUY"
        if ob.bias == -1 and last.high < ob.bottom:
            if version == "11.2" and not (minus_di > plus_di):
                continue
            return "SELL"
    return None


def _change_1h(candles: List[Candle]) -> Optional[float]:
    if len(candles) < 13:
        return None
    old = candles[-13].close
    latest = candles[-1].close
    if old == 0:
        return None
    return (latest / old - 1.0) * 100.0


def _fmt_pct(value: Optional[float]) -> str:
    return "N/A" if value is None else f"{value:+.2f}%"


def _btc_header(btc_candles: Optional[List[Candle]]) -> str:
    # BTC metadata is optional: failure leaves this section blank and never blocks reporting.
    if not btc_candles or not is_latest_candle_fresh(btc_candles):
        return "BTC Internal OB (5m):\nآخرین: \nنزدیک‌ترین:"
    try:
        blocks = build_internal_order_blocks(btc_candles)
        latest = blocks[-1] if blocks else None
        nearest = _nearest_block(blocks, btc_candles[-1].close)
        return ("BTC Internal OB (5m):\n"
                f"آخرین: {_format_ob(latest)}\n"
                f"نزدیک‌ترین: {_format_ob(nearest)}")
    except Exception:
        return "BTC Internal OB (5m):\nآخرین: \nنزدیک‌ترین:"


def send_telegram(message: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Telegram credentials are missing")
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        response = SESSION.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "disable_web_page_preview": True,
        }, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        body = response.json()
        return bool(body.get("ok"))
    except Exception as exc:
        log.error("Telegram send failed: %s", exc)
        return False


def run_scan() -> int:
    version = SCANNER_VERSION if SCANNER_VERSION in {"11.1", "11.2"} else "11.1"
    try:
        instruments, ticker_map = get_market_data()
    except Exception as exc:
        log.error("Could not load market universe: %s", exc)
        return 1

    universe = select_universe(instruments, ticker_map)
    if not universe:
        log.warning("No eligible contracts in the selected universe")
        return 0

    # Persistent, per-symbol cooldown. A signal on candle T blocks T+1 ... T+5;
    # the first eligible candle again is T+6.
    cooldowns = load_cooldown_state()
    pending_cooldowns: Dict[str, int] = {}

    btc_symbol = "PI_XBTUSD"
    btc_candles: Optional[List[Candle]] = None
    try:
        fetched_btc = fetch_closed_candles(btc_symbol)
        if is_latest_candle_fresh(fetched_btc):
            btc_candles = fetched_btc
    except Exception as exc:
        log.warning("BTC metadata unavailable: %s", exc)

    signals: List[dict] = []
    for symbol, daily_change, ticker in universe:
        try:
            candles = fetch_closed_candles(symbol)
            if len(candles) < 3 or not is_latest_candle_fresh(candles):
                continue

            current_closed_ts = candles[-1].time
            cooldown_until = cooldowns.get(symbol, 0)
            if current_closed_ts <= cooldown_until:
                continue

            blocks = build_internal_order_blocks(candles)
            signal = _signal_for_symbol(candles, blocks, version)
            if not signal:
                continue

            one_hour = _change_1h(candles)
            signals.append({
                "symbol": symbol,
                "signal": signal,
                "daily": daily_change,
                "hourly": one_hour,
            })
            pending_cooldowns[symbol] = current_closed_ts + COOLDOWN_CANDLES * CANDLE_MS

        except Exception as exc:
            # Per-symbol isolation: silently skip this contract; continue with all others.
            log.warning("Skipped %s due to symbol-local data/processing issue: %s", symbol, exc)
            continue
        finally:
            time.sleep(0.05)

    buys = sorted((x for x in signals if x["signal"] == "BUY"),
                  key=lambda x: x["daily"], reverse=True)
    sells = sorted((x for x in signals if x["signal"] == "SELL"),
                   key=lambda x: x["daily"])

    if not buys and not sells:
        return 0

    lines = [_btc_header(btc_candles), "", f"Scanner {version} | Kraken Futures | 5m"]
    for item in buys + sells:
        icon = "🟢" if item["signal"] == "BUY" else "🔴"
        lines.append(
            f"{icon} {item['signal']} | {item['symbol']} | "
            f"24h: {_fmt_pct(item['daily'])} | 1h: {_fmt_pct(item['hourly'])}"
        )
    message = "\n".join(lines)

    # Start cooldown only after the Telegram alert was successfully accepted.
    if not send_telegram(message):
        return 1
    if pending_cooldowns:
        cooldowns.update(pending_cooldowns)
        save_cooldown_state(cooldowns)
    return 0


def main() -> None:
    try:
        code = run_scan()
    except Exception as exc:
        # Last-resort guard; never expose raw error text to Telegram.
        log.exception("Unexpected scanner-level error: %s", exc)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
