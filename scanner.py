#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scanner 8 — independent Kraken Futures Impulse MACD scanner.

Uses LazyBear Impulse MACD (lengthMA=34, lengthSignal=9, src=HLC3),
closed 5-minute candles only, and a mandatory 1.5 x ATR(14) price-room filter.
Credentials are supplied through TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

# ------------------------------- Settings ---------------------------------
VERSION = "Scanner 8"
BASE_FUTURES = "https://futures.kraken.com/derivatives/api/v3"
BASE_CHARTS = "https://futures.kraken.com/api/charts/v1"
TIMEFRAME = "5m"
CANDLE_MS = 5 * 60 * 1000
CANDLE_COUNT = 500
LENGTH_MA = 34
LENGTH_SIGNAL = 9
ATR_LENGTH = 14
PRICE_ROOM_MULTIPLIER = 1.5
PRICE_ROOM_LOOKBACK = 12
REQUEST_TIMEOUT = 20
SCAN_INTERVAL_MINUTES = 5
STATE_FILE = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner8_impulse_macd_v1"
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID") or "").strip()
WORKERS = max(1, min(16, int(os.getenv("SCAN_WORKERS", "8"))))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("scanner8")
SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": "Scanner8-ImpulseMACD/1.0"})


@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Signal:
    symbol: str
    direction: str
    signal_time: int
    close: float
    md_previous: float
    sb_previous: float
    md_current: float
    sb_current: float
    atr: float
    room: float
    room_required: float
    change24h: float
    change1h: float


def get_json(url: str, params: dict[str, Any] | None = None) -> dict:
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if response.status_code == 429 or response.status_code >= 500:
                raise requests.HTTPError(f"HTTP {response.status_code}")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("result") == "error":
                raise ValueError("Unexpected Kraken API response")
            return payload
        except Exception as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Kraken request failed: {last_error}")


def as_float(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def first_float(obj: dict, names: tuple[str, ...]) -> float | None:
    for name in names:
        value = as_float(obj.get(name))
        if value is not None:
            return value
    return None


def get_markets() -> tuple[list[dict], dict[str, dict]]:
    instruments_payload = get_json(f"{BASE_FUTURES}/instruments")
    tickers_payload = get_json(f"{BASE_FUTURES}/tickers")
    instruments = instruments_payload.get("instruments") or instruments_payload.get("markets") or []
    tickers = tickers_payload.get("tickers") or []
    ticker_map: dict[str, dict] = {}
    for ticker in tickers:
        if not isinstance(ticker, dict):
            continue
        symbol = ticker.get("symbol") or ticker.get("product_id")
        if symbol:
            ticker_map[str(symbol).upper()] = ticker
    return (instruments if isinstance(instruments, list) else []), ticker_map


def flag_is_true(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return value is True or (isinstance(value, (int, float)) and value != 0)


def is_active_contract(inst: dict) -> bool:
    symbol = str(inst.get("symbol") or "").upper()
    if not symbol or not (symbol.startswith("PF_") or symbol.startswith("PI_")):
        return False
    if any(flag_is_true(inst.get(key)) for key in ("suspended", "isSuspended", "delisted", "isExpired", "expired")):
        return False
    status = str(inst.get("status") or inst.get("state") or "").lower()
    if status and status not in {"online", "active", "open", "tradeable", "tradable"}:
        return False
    kind = str(inst.get("type") or inst.get("contractType") or "").lower()
    if any(word in kind for word in ("index", "dated", "quarterly", "monthly")):
        return False
    return True


def market_universe(instruments: list[dict], ticker_map: dict[str, dict]) -> list[tuple[str, dict]]:
    result: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for inst in instruments:
        if not isinstance(inst, dict) or not is_active_contract(inst):
            continue
        symbol = str(inst.get("symbol") or inst.get("tradeable") or "").upper()
        ticker = ticker_map.get(symbol)
        if not ticker or symbol in seen:
            continue
        if flag_is_true(ticker.get("suspended")) or flag_is_true(ticker.get("isExpired")):
            continue
        status = str(ticker.get("status") or "").lower()
        if status in {"suspended", "delisted", "offline", "expired"}:
            continue
        seen.add(symbol)
        result.append((symbol, ticker))
    return result


def fetch_closed_candles(symbol: str) -> list[Candle]:
    payload = get_json(f"{BASE_CHARTS}/trade/{symbol}/{TIMEFRAME}", {"count": CANDLE_COUNT})
    now_ms = int(time.time() * 1000)
    parsed: dict[int, Candle] = {}
    for item in payload.get("candles") or []:
        try:
            ts = int(item["time"])
            if ts + CANDLE_MS > now_ms:
                continue
            o, h = as_float(item.get("open")), as_float(item.get("high"))
            lo, c = as_float(item.get("low")), as_float(item.get("close"))
            vol = as_float(item.get("volume")) or 0.0
            if None in (o, h, lo, c) or h < lo or lo > min(o, c) or h < max(o, c):
                continue
            parsed[ts] = Candle(ts, o, h, lo, c, vol)
        except (KeyError, TypeError, ValueError):
            continue
    return [parsed[ts] for ts in sorted(parsed)]


def is_fresh(candles: list[Candle]) -> bool:
    if not candles:
        return False
    now_ms = int(time.time() * 1000)
    expected = (now_ms // CANDLE_MS) * CANDLE_MS - CANDLE_MS
    return 0 <= expected - candles[-1].time <= CANDLE_MS


def sma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if length <= 0:
        return out
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= length:
            running -= values[i - length]
        if i >= length - 1:
            out[i] = running / length
    return out


def smma(values: list[float], length: int) -> list[float | None]:
    """TradingView ta.sma seed followed by Wilder-style recursive SMMA."""
    out: list[float | None] = [None] * len(values)
    if length <= 0 or len(values) < length:
        return out
    seed = sum(values[:length]) / length
    out[length - 1] = seed
    prev = seed
    for i in range(length, len(values)):
        prev = (prev * (length - 1) + values[i]) / length
        out[i] = prev
    return out


def ema(values: list[float | None], length: int) -> list[float | None]:
    """Pine-style EMA: seed from the first non-na input, then recurse."""
    out: list[float | None] = [None] * len(values)
    if length <= 0:
        return out
    alpha = 2.0 / (length + 1.0)
    prev: float | None = None
    for i, value in enumerate(values):
        if value is None:
            continue
        if prev is None:
            prev = float(value)
        else:
            prev = alpha * float(value) + (1.0 - alpha) * prev
        out[i] = prev
    return out


def zlema(values: list[float], length: int) -> list[float | None]:
    """LazyBear's ZLEMA helper: EMA(src) + (EMA(src) - EMA(EMA(src)))."""
    ema1 = ema(values, length)
    ema2 = ema(ema1, length)
    out: list[float | None] = [None] * len(values)
    for i, first in enumerate(ema1):
        second = ema2[i]
        if first is not None and second is not None:
            out[i] = first + (first - second)
    return out


def impulse_macd(candles: list[Candle]) -> tuple[list[float | None], list[float | None]]:
    """LazyBear Impulse MACD core (original channel-clipped md formula)."""
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    src = [(c.high + c.low + c.close) / 3.0 for c in candles]
    hi_smma = smma(highs, LENGTH_MA)
    lo_smma = smma(lows, LENGTH_MA)
    src_zlema = zlema(src, LENGTH_MA)
    md: list[float | None] = [None] * len(candles)
    for i in range(len(candles)):
        hi, lo, mi = hi_smma[i], lo_smma[i], src_zlema[i]
        if hi is None or lo is None or mi is None:
            continue
        # Original LazyBear logic: retain only the amount outside the
        # SMMA(high)/SMMA(low) channel; inside the channel md is exactly zero.
        if mi > hi:
            md[i] = mi - hi
        elif mi < lo:
            md[i] = mi - lo
        else:
            md[i] = 0.0
    valid_md = [x if x is not None else 0.0 for x in md]
    sb = sma(valid_md, LENGTH_SIGNAL)
    # Do not treat the artificial zero warm-up as valid indicator values.
    for i in range(len(md)):
        if md[i] is None or i < LENGTH_MA + LENGTH_SIGNAL - 2:
            sb[i] = None
    return md, sb


def atr_values(candles: list[Candle], length: int = ATR_LENGTH) -> list[float | None]:
    tr: list[float] = []
    for i, candle in enumerate(candles):
        if i == 0:
            tr.append(candle.high - candle.low)
        else:
            prev_close = candles[i - 1].close
            tr.append(max(candle.high - candle.low, abs(candle.high - prev_close), abs(candle.low - prev_close)))
    # Wilder ATR, seeded with the first length true ranges.
    out: list[float | None] = [None] * len(candles)
    if len(tr) < length:
        return out
    prev = sum(tr[:length]) / length
    out[length - 1] = prev
    for i in range(length, len(tr)):
        prev = (prev * (length - 1) + tr[i]) / length
        out[i] = prev
    return out


def ticker_change24(ticker: dict) -> float:
    last = first_float(ticker, ("last", "lastPrice"))
    open24 = first_float(ticker, ("open24h", "open24H"))
    if last is None or open24 is None or open24 <= 0:
        return 0.0
    return (last / open24 - 1.0) * 100.0


def change_1h(candles: list[Candle]) -> float:
    if len(candles) < 13 or candles[-13].close <= 0:
        return 0.0
    return (candles[-1].close / candles[-13].close - 1.0) * 100.0


def btc_symbol(symbols: list[str]) -> str | None:
    preferred = ("PF_XBTUSD", "PI_XBTUSD", "PF_BTCUSD", "PI_BTCUSD")
    for candidate in preferred:
        if candidate in symbols:
            return candidate
    for symbol in symbols:
        if "XBT" in symbol or "BTC" in symbol:
            return symbol
    return None


def price_room(candles: list[Candle], atr: float, direction: str) -> tuple[float, float, bool]:
    window = candles[-PRICE_ROOM_LOOKBACK:]
    close = candles[-1].close
    if direction == "BUY":
        room = max(c.high for c in window) - close
    else:
        room = close - min(c.low for c in window)
    required = PRICE_ROOM_MULTIPLIER * atr
    return room, required, room >= required


def crossover_direction(md_previous: float, sb_previous: float, md_current: float, sb_current: float) -> str | None:
    if md_previous <= sb_previous and md_current > sb_current:
        return "BUY"
    if md_previous >= sb_previous and md_current < sb_current:
        return "SELL"
    return None


def evaluate_symbol(symbol: str, ticker: dict) -> tuple[Signal | None, dict]:
    candles = fetch_closed_candles(symbol)
    if len(candles) < max(LENGTH_MA + LENGTH_SIGNAL + 5, ATR_LENGTH + 2, PRICE_ROOM_LOOKBACK):
        raise ValueError("Insufficient closed candles")
    if not is_fresh(candles):
        raise ValueError("Delayed candle data")
    md, sb = impulse_macd(candles)
    atr = atr_values(candles)
    i = len(candles) - 1
    if any(x is None for x in (md[i - 1], sb[i - 1], md[i], sb[i], atr[i])):
        raise ValueError("Indicator warm-up incomplete")
    prev_md, prev_sb = float(md[i - 1]), float(sb[i - 1])
    now_md, now_sb = float(md[i]), float(sb[i])
    direction = crossover_direction(prev_md, prev_sb, now_md, now_sb)
    bias = "BUY" if now_md > now_sb else "SELL" if now_md < now_sb else "NEUTRAL"
    room = required = 0.0
    signal = None
    if direction:
        room, required, passed = price_room(candles, float(atr[i]), direction)
        if passed:
            signal = Signal(
                symbol=symbol, direction=direction, signal_time=candles[-1].time,
                close=candles[-1].close, md_previous=prev_md, sb_previous=prev_sb,
                md_current=now_md, sb_current=now_sb, atr=float(atr[i]), room=room,
                room_required=required, change24h=ticker_change24(ticker),
                change1h=change_1h(candles),
            )
    status = {
        "bias": bias, "md": now_md, "sb": now_sb,
        "atr": float(atr[i]), "close": candles[-1].close,
        "room_buy": price_room(candles, float(atr[i]), "BUY")[:2],
        "room_sell": price_room(candles, float(atr[i]), "SELL")[:2],
        "change24h": ticker_change24(ticker), "change1h": change_1h(candles),
    }
    return signal, status


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"last_signal_keys": {}}
    with STATE_FILE.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("state.json must contain a JSON object")
    state = data.get(STATE_KEY, {"last_signal_keys": {}})
    if not isinstance(state, dict) or not isinstance(state.get("last_signal_keys", {}), dict):
        raise ValueError("Scanner 8 state is invalid")
    return state


def save_state(state: dict) -> None:
    root: dict = {}
    if STATE_FILE.exists():
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            root = loaded
    root[STATE_KEY] = state
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(root, handle, ensure_ascii=False, indent=2)
    tmp.replace(STATE_FILE)


def fmt_pct(value: float) -> str:
    return f"{value:+.2f}%"


def fmt_price(value: float) -> str:
    return f"{value:.10g}"


def build_report(btc: str, btc_status: dict | None, signals: list[Signal]) -> str:
    lines = [f"{VERSION} | Kraken Futures | 5m"]
    if btc_status:
        bias = btc_status["bias"]
        bias_icon = "🟢" if bias == "BUY" else "🔴" if bias == "SELL" else "⚪"
        buy_room, buy_need = btc_status["room_buy"]
        sell_room, sell_need = btc_status["room_sell"]
        if buy_room >= buy_need:
            btc_room = "BUY room: PASS"
        elif sell_room >= sell_need:
            btc_room = "SELL room: PASS"
        else:
            btc_room = "Price room: FILTERED"
        lines.append(
            f"BTC STATUS: {bias_icon} {bias} | md: {btc_status['md']:.8g} "
            f"| sb: {btc_status['sb']:.8g} | {btc_room} | "
            f"24h: {fmt_pct(btc_status['change24h'])} | 1h: {fmt_pct(btc_status['change1h'])}"
        )
    else:
        lines.append("BTC STATUS: unavailable")

    btc_bias = btc_status.get("bias", "NEUTRAL") if btc_status else "NEUTRAL"
    aligned = [s for s in signals if s.symbol != btc and s.direction == btc_bias]
    opposing = [s for s in signals if s.symbol != btc and s.direction != btc_bias]
    aligned.sort(key=lambda s: (-s.change24h if s.direction == "BUY" else s.change24h, s.symbol))
    opposing.sort(key=lambda s: (-s.change24h if s.direction == "BUY" else s.change24h, s.symbol))
    btc_signals = [s for s in signals if s.symbol == btc]
    ordered = btc_signals + aligned + opposing
    if not ordered:
        lines.append("No confirmed crossover signals.")
        return "\n".join(lines)

    if aligned:
        lines.append("\nBTC-ALIGNED SIGNALS")
        for s in aligned:
            lines.append(format_signal(s))
    if opposing:
        lines.append("\nOPPOSING SIGNALS")
        for s in opposing:
            lines.append(format_signal(s))
    if btc_signals:
        lines.insert(2, "\nBTC SIGNAL")
        lines.insert(3, format_signal(btc_signals[0]))
    return "\n".join(lines)


def format_signal(signal: Signal) -> str:
    icon = "🟢" if signal.direction == "BUY" else "🔴"
    return (
        f"{icon} {signal.direction} | {signal.symbol} | "
        f"24h: {fmt_pct(signal.change24h)} | 1h: {fmt_pct(signal.change1h)}"
    )


def send_telegram(message: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Telegram credentials missing: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        response = SESSION.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError("Telegram API rejected the message")
        return True
    except Exception as exc:
        log.error("Telegram delivery failed: %s", exc)
        return False


def run_scan() -> int:
    state = load_state()
    last_keys: dict = state.get("last_signal_keys", {})
    instruments, ticker_map = get_markets()
    universe = market_universe(instruments, ticker_map)
    if not universe:
        log.error("No active Kraken Futures contracts found")
        return 1
    symbols = [symbol for symbol, _ in universe]
    btc = btc_symbol(symbols)
    if not btc:
        log.error("BTC Futures contract not found in active universe")
        return 1

    signals: list[Signal] = []
    statuses: dict[str, dict] = {}
    errors = 0
    # BTC first so its direction is available for prioritizing the final report.
    ordered_universe = sorted(universe, key=lambda x: (x[0] != btc, x[0]))
    for symbol, ticker in ordered_universe:
        try:
            signal, status = evaluate_symbol(symbol, ticker)
            statuses[symbol] = status
            if signal:
                signal_key = f"{signal.direction}:{signal.signal_time}"
                if last_keys.get(symbol) != signal_key:
                    signals.append(signal)
        except Exception as exc:
            errors += 1
            log.warning("Skipped %s: %s", symbol, exc)
        time.sleep(0.03)

    btc_status = statuses.get(btc)
    if btc_status is None:
        log.error("BTC data unavailable; suppressing report")
        return 1
    if not signals:
        log.info("No new confirmed signals; scanned=%d errors=%d", len(universe), errors)
        return 0

    message = build_report(btc, btc_status, signals)
    # Reserve signal keys before delivery to avoid duplicate alerts after ambiguous failures.
    new_keys = dict(last_keys)
    for signal in signals:
        new_keys[signal.symbol] = f"{signal.direction}:{signal.signal_time}"
    save_state({"last_signal_keys": new_keys})
    if not send_telegram(message):
        return 1
    log.info("Report sent; contracts=%d signals=%d errors=%d", len(universe), len(signals), errors)
    return 0


def self_test() -> None:
    # Exact last-two-closed-candle crossover checks.
    assert crossover_direction(0.0, 0.0, 1.0, 0.5) == "BUY"
    assert crossover_direction(0.0, 0.0, -1.0, -0.5) == "SELL"
    assert crossover_direction(1.0, 0.0, 2.0, 1.0) is None
    sample = [Candle(i * CANDLE_MS, 100+i, 102+i, 99+i, 101+i) for i in range(160)]
    md, sb = impulse_macd(sample)
    atr = atr_values(sample)
    assert md[-1] is not None and sb[-1] is not None and atr[-1] is not None
    # Independently verify that md is clipped to the SMMA channel exactly
    # as in LazyBear's source, rather than using the channel midpoint.
    highs = [c.high for c in sample]
    lows = [c.low for c in sample]
    src = [(c.high + c.low + c.close) / 3.0 for c in sample]
    hi_ref, lo_ref, mi_ref = smma(highs, LENGTH_MA), smma(lows, LENGTH_MA), zlema(src, LENGTH_MA)
    for j in range(LENGTH_MA - 1, len(sample)):
        if mi_ref[j] > hi_ref[j]:
            expected_md = mi_ref[j] - hi_ref[j]
        elif mi_ref[j] < lo_ref[j]:
            expected_md = mi_ref[j] - lo_ref[j]
        else:
            expected_md = 0.0
        assert math.isclose(float(md[j]), expected_md, rel_tol=1e-12, abs_tol=1e-12)
    room, required, passed = price_room(sample, float(atr[-1]), "BUY")
    assert room >= 0 and required > 0 and isinstance(passed, bool)
    assert is_fresh([Candle((int(time.time()*1000)//CANDLE_MS)*CANDLE_MS-CANDLE_MS, 1, 2, 0.5, 1.5)])
    print("Scanner 8 self-tests: OK")


def main() -> None:
    if "--self-test" in sys.argv:
        self_test()
        return
    try:
        raise SystemExit(run_scan())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        log.exception("Scanner 8 failed: %s", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
