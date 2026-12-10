"""Scanner 4 signal state machine.

This module is intentionally independent from Scanner 3's signal engines.
It contains pure indicator/state logic; exchange adapters and Telegram I/O live
in separate modules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

FOUR_HOURS_MS = 4 * 60 * 60 * 1000
FIVE_MINUTE_WAIT_MS = 30 * 60 * 1000
DEFAULT_LENGTH_MA = 34
DEFAULT_LENGTH_SIGNAL = 9


def _ema(values: list[float], period: int) -> list[float]:
    if period < 1:
        raise ValueError("period must be >= 1")
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append(alpha * float(value) + (1.0 - alpha) * out[-1])
    return out


def _sma(values: list[float], period: int) -> list[float]:
    if period < 1:
        raise ValueError("period must be >= 1")
    out: list[float] = []
    running = 0.0
    for i, value in enumerate(values):
        running += float(value)
        if i >= period:
            running -= float(values[i - period])
        out.append(running / min(i + 1, period))
    return out


def impulse_macd_line(
    candles: Iterable[dict[str, Any]],
    length_ma: int = DEFAULT_LENGTH_MA,
    length_signal: int = DEFAULT_LENGTH_SIGNAL,
) -> list[float | None]:
    """Exact Scanner 3 LazyBear Impulse MACD MD main line (no signal crossover).

    SMMA(high/low, 34), ZLEMA(HLC3, 34); MD is ZLEMA minus the
    corresponding SMMA band, or zero while ZLEMA remains inside the bands.
    """
    rows = list(candles)
    if not rows:
        return []
    if length_ma < 1 or length_signal < 1:
        raise ValueError("indicator lengths must be >= 1")
    highs = [float(row["high"]) for row in rows]
    lows = [float(row["low"]) for row in rows]
    source = [(float(row["high"]) + float(row["low"]) + float(row["close"])) / 3.0
              for row in rows]

    def smma(values: list[float]) -> list[float | None]:
        out: list[float | None] = [None] * len(values)
        if len(values) < length_ma:
            return out
        current = sum(values[:length_ma]) / length_ma
        out[length_ma - 1] = current
        for i in range(length_ma, len(values)):
            current = (current * (length_ma - 1) + values[i]) / length_ma
            out[i] = current
        return out

    ema1 = _ema(source, length_ma)
    ema2 = _ema(ema1, length_ma)
    zlema = [first + (first - second) for first, second in zip(ema1, ema2)]
    hi, lo = smma(highs), smma(lows)
    md: list[float | None] = []
    for i, value in enumerate(zlema):
        if hi[i] is None or lo[i] is None:
            md.append(None)
        elif value > float(hi[i]):
            md.append(value - float(hi[i]))
        elif value < float(lo[i]):
            md.append(value - float(lo[i]))
        else:
            md.append(0.0)
    return md


def slope_values(line: Iterable[float | None]) -> list[int]:
    """Encode valid consecutive closed-candle slopes: +1 up, -1 down, 0 flat."""
    values = list(line)
    result: list[int] = []
    for previous, current in zip(values, values[1:]):
        if previous is None or current is None:
            result.append(0)
            continue
        delta = float(current) - float(previous)
        result.append(1 if delta > 0 else (-1 if delta < 0 else 0))
    return result


def slope_turn(line: Iterable[float], direction: str) -> bool:
    """True only when the latest slope reverses toward the requested direction."""
    slopes = slope_values(line)
    target = 1 if direction == "BUY" else -1 if direction == "SELL" else 0
    return bool(target and len(slopes) >= 2 and slopes[-1] == target and slopes[-2] != target)


def daily_allowed_direction(daily_candles: Iterable[dict[str, Any]]) -> str | None:
    """Majority color of the latest three valid CLOSED daily candles.

    Walk backward through the supplied closed-candle history and skip rows
    whose OHLC direction data is missing, malformed, or non-finite. A valid
    doji (open == close) remains a real candle and contributes neither vote.
    """
    import math

    selected: list[tuple[float, float]] = []
    for row in reversed(list(daily_candles)):
        try:
            open_price = float(row["open"])
            close_price = float(row["close"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not (math.isfinite(open_price) and math.isfinite(close_price)):
            continue
        selected.append((open_price, close_price))
        if len(selected) == 3:
            break

    if len(selected) < 3:
        return None
    green = sum(close > open_ for open_, close in selected)
    red = sum(close < open_ for open_, close in selected)
    if green >= 2:
        return "BUY"
    if red >= 2:
        return "SELL"
    return None


def last_two_slopes_match(line: Iterable[float], direction: str) -> bool:
    slopes = slope_values(line)
    target = 1 if direction == "BUY" else -1 if direction == "SELL" else 0
    return bool(target and len(slopes) >= 2 and slopes[-2:] == [target, target])


def latest_slope_matches(line: Iterable[float], direction: str) -> bool:
    slopes = slope_values(line)
    target = 1 if direction == "BUY" else -1 if direction == "SELL" else 0
    return bool(target and slopes and slopes[-1] == target)


@dataclass
class CandidateResult:
    state: dict[str, Any] | None
    emitted: bool = False
    reason: str = ""
    reasons: tuple[str, ...] = ()
    event_time_ms: int | None = None
    event_price: float | None = None


def _advance_downstream_candidate(
    state: dict[str, Any], *, symbol: str, allowed_direction: str, now_ms: int,
    fifteen_minute_line: Iterable[float], five_minute_line: Iterable[float],
    one_minute_line: Iterable[float], one_minute_candles: Iterable[dict[str, Any]],
    fifteen_minute_candles: Iterable[dict[str, Any]], motor: int,
    filter_overrides: dict[str, bool] | None = None,
) -> CandidateResult:
    """One-way path: 15m slope + SMC -> 5m (30m max) -> 1m (unlimited)."""
    current = dict(state)
    filters = filter_overrides or {}
    def emit_at_current(reason: str) -> CandidateResult:
        rows_now = list(one_minute_candles)
        event_time = int(rows_now[-1].get("time", 0)) + 60 * 1000 if rows_now else now_ms
        try:
            event_price = float(rows_now[-1]["close"]) if rows_now else None
        except (KeyError, TypeError, ValueError, OverflowError):
            event_price = None
        return CandidateResult({"stage": "IDLE"}, emitted=True, reason=reason,
                               reasons=(reason,), event_time_ms=event_time, event_price=event_price)
    stage = current.get("stage", "IDLE")
    if stage == "WAIT_15M_5M_OB" and now_ms - int(current.get("created_at_ms", now_ms)) >= FOUR_HOURS_MS:
        return CandidateResult({"stage": "IDLE"}, reason="stage1_expired", reasons=("stage1_expired",))
    if stage == "WAIT_15M_5M_OB":
        if filters.get("15m_slope", True) and not latest_slope_matches(fifteen_minute_line, allowed_direction):
            return CandidateResult(current, reason="waiting_15m_slope", reasons=("waiting_15m_slope",))
        candles15 = list(fifteen_minute_candles)
        after_ms = int(current.get("downstream_after_ms", current.get("one_hour_turn_bar_time_ms", 0)))
        min_ob_index = next((i for i,row in enumerate(candles15)
                             if int(row.get("time",0)) >= after_ms),len(candles15))
        ob, smc_reason = (aligned_15m_order_block_breakout_diagnostic(candles15,allowed_direction,min_ob_index)
                          if filters.get("smc", True) else (None, "smc_filter_bypassed"))
        if filters.get("smc", True) and ob is None:
            return CandidateResult(current,reason=smc_reason,
                                   reasons=("fifteen_minute_slope_confirmed",smc_reason))
        minute_slopes=slope_values(one_minute_line)
        current["stage"]="WAIT_5M" if filters.get("5m", True) else "WAIT_1M_TURN"
        current["smc_confirmed_at_ms"]=now_ms
        current["five_minute_wait_started_at_ms"]=now_ms
        current["smc_order_block"]=ob or {}
        if not filters.get("5m", True):
            current["five_minute_confirmed_at_ms"]=now_ms
            current["one_minute_wait_started_at_ms"]=now_ms
            current["last_1m_slope"]=minute_slopes[-1] if minute_slopes else 0
            if not filters.get("1m", True):
                return emit_at_current("one_minute_filter_bypassed")
        return CandidateResult(current,reason="smc_confirmed" if filters.get("smc", True) else "smc_filter_bypassed",
                               reasons=("fifteen_minute_slope_confirmed" if filters.get("15m_slope", True) else "fifteen_minute_slope_bypassed",
                                        "smc_confirmed" if filters.get("smc", True) else "smc_filter_bypassed"))
    if stage == "WAIT_5M":
        wait_started=int(current.get("five_minute_wait_started_at_ms",now_ms))
        if filters.get("5m", True) and now_ms-wait_started > FIVE_MINUTE_WAIT_MS:
            return CandidateResult({"stage":"IDLE"},reason="five_minute_timeout",
                                   reasons=("five_minute_timeout",))
        if (not filters.get("5m", True)) or latest_slope_matches(five_minute_line,allowed_direction):
            minute_slopes=slope_values(one_minute_line)
            current["stage"]="WAIT_1M_TURN"
            current["five_minute_confirmed_at_ms"]=now_ms
            current["one_minute_wait_started_at_ms"]=now_ms
            current["last_1m_slope"]=minute_slopes[-1] if minute_slopes else 0
            if not filters.get("1m", True):
                return emit_at_current("one_minute_filter_bypassed")
            return CandidateResult(current,reason="five_minute_slope_confirmed",
                                   reasons=("five_minute_slope_confirmed",))
        return CandidateResult(current,reason="waiting_5m_slope",reasons=("waiting_5m_slope",))
    if stage == "WAIT_1M_TURN":
        if not filters.get("1m", True):
            rows_now=list(one_minute_candles)
            event_time=int(rows_now[-1].get("time",0))+60*1000 if rows_now else now_ms
            try: event_price=float(rows_now[-1]["close"]) if rows_now else None
            except (KeyError,TypeError,ValueError,OverflowError): event_price=None
            return CandidateResult({"stage":"IDLE"},emitted=True,reason="one_minute_filter_bypassed",
                                   reasons=("one_minute_filter_bypassed",),event_time_ms=event_time,event_price=event_price)
        minute_values=list(one_minute_line)
        minute_slopes=slope_values(minute_values)
        target=1 if allowed_direction=="BUY" else -1
        rows1m=list(one_minute_candles)
        stage1m_at=int(current.get("one_minute_wait_started_at_ms",current.get("stage2_at_ms",now_ms)))
        found_turn=False
        event_time_ms=None
        event_price=None
        if rows1m and len(rows1m)==len(minute_values):
            for candle_index in range(2,len(rows1m)):
                closed_at=int(rows1m[candle_index].get("time",0))+60*1000
                prior_slope=minute_slopes[candle_index-2]
                current_slope=minute_slopes[candle_index-1]
                if closed_at>stage1m_at and prior_slope!=target and current_slope==target:
                    found_turn=True
                    event_time_ms=closed_at
                    try: event_price=float(rows1m[candle_index]["close"])
                    except (KeyError,TypeError,ValueError,OverflowError): event_price=None
                    break
        else:
            latest=minute_slopes[-1] if minute_slopes else 0
            previous=int(current.get("last_1m_slope",0))
            found_turn=previous!=target and latest==target
            current["last_1m_slope"]=latest
            if found_turn: event_time_ms=now_ms
        if found_turn:
            return CandidateResult({"stage":"IDLE"},emitted=True,reason="one_minute_slope_turn",
                                   reasons=("one_minute_slope_turn",),event_time_ms=event_time_ms,
                                   event_price=event_price)
        return CandidateResult(current,reason="waiting_1m_turn",reasons=("waiting_1m_turn",))
    return CandidateResult({"stage":"IDLE"},reason="candidate_idle",reasons=("candidate_idle",))

def advance_candidate(
    state: dict[str, Any] | None, *, symbol: str, allowed_direction: str | None,
    now_ms: int, four_hour_line: Iterable[float], one_hour_line: Iterable[float],
    fifteen_minute_line: Iterable[float], five_minute_line: Iterable[float],
    one_minute_line: Iterable[float], four_hour_bar_time_ms: int = 0,
    one_minute_candles: Iterable[dict[str, Any]] = (),
    one_hour_bar_time_ms: int | None = None,
    fifteen_minute_candles: Iterable[dict[str, Any]] = (),
    filter_overrides: dict[str, bool] | None = None,
) -> CandidateResult:
    """Motor 1: fresh 1h MACD slope turn, aligned with the 4h slope."""
    current = dict(state or {})
    consumed = int(current.get("last_1h_trigger_bar_time_ms", -1))
    if allowed_direction not in ("BUY", "SELL"):
        return CandidateResult({"stage": "IDLE"}, reason="invalid_signal_direction",
                               reasons=("invalid_signal_direction",))
    if current.get("direction") not in (None, allowed_direction):
        current = {"stage": "IDLE", "last_1h_trigger_bar_time_ms": consumed}
    if current.get("stage") in ("WAIT_15M_5M_OB", "WAIT_5M", "WAIT_1M_TURN") and current.get("motor") == 1:
        result = _advance_downstream_candidate(
            current, symbol=symbol, allowed_direction=allowed_direction, now_ms=now_ms,
            fifteen_minute_line=fifteen_minute_line, five_minute_line=five_minute_line,
            one_minute_line=one_minute_line, one_minute_candles=one_minute_candles,
            fifteen_minute_candles=fifteen_minute_candles, motor=1,
            filter_overrides=filter_overrides,
        )
        if result.state is not None:
            result.state["motor"] = 1
            result.state["last_1h_trigger_bar_time_ms"] = consumed
        return result
    # Discard all legacy Motor 1 states created by the removed 4h-trigger design.
    if current.get("stage") in ("WAIT_1H_TURN", "WAIT_15M_5M_OB", "WAIT_1M_TURN"):
        current = {"stage": "IDLE", "last_1h_trigger_bar_time_ms": consumed}
    aligned_4h = (not (filter_overrides or {}).get("4h_alignment", True)) or latest_slope_matches(four_hour_line, allowed_direction)
    bar_time = int(one_hour_bar_time_ms or 0)
    fresh_bar = bar_time > consumed
    turned = fresh_bar and slope_turn(one_hour_line, allowed_direction)
    checks = []
    if aligned_4h:
        checks.append("four_hour_alignment_confirmed")
    else:
        checks.append("four_hour_alignment_failed")
    if turned:
        checks.append("one_hour_trigger_confirmed")
    else:
        checks.append("waiting_1h_trigger")
    if not aligned_4h or not turned:
        failures = [item for item in checks if item.endswith("_failed") or item.startswith("waiting_")]
        return CandidateResult(current or {"stage": "IDLE"}, reason=failures[0], reasons=tuple(checks))
    created = {
        "symbol": symbol, "direction": allowed_direction, "stage": "WAIT_15M_5M_OB",
        "created_at_ms": now_ms, "trigger_time_ms": bar_time + 60 * 60 * 1000, "motor": 1,
        "last_1h_trigger_bar_time_ms": bar_time,
        "downstream_after_ms": bar_time + 60 * 60 * 1000,
    }
    return CandidateResult(created, reason="one_hour_trigger_confirmed", reasons=tuple(checks))


def advance_candidate_second_motor(
    state: dict[str, Any] | None, *, symbol: str, allowed_direction: str | None,
    now_ms: int, four_hour_line: Iterable[float], one_hour_line: Iterable[float],
    thirty_minute_line: Iterable[float], fifteen_minute_line: Iterable[float],
    five_minute_line: Iterable[float], one_minute_line: Iterable[float],
    thirty_minute_bar_time_ms: int, one_minute_candles: Iterable[dict[str, Any]] = (),
    fifteen_minute_candles: Iterable[dict[str, Any]] = (),
    filter_overrides: dict[str, bool] | None = None,
) -> CandidateResult:
    """Motor 2: fresh 30m turn, aligned with both 1h and 4h slopes."""
    current = dict(state or {})
    consumed = int(current.get("last_30m_trigger_bar_time_ms", -1))
    if allowed_direction not in ("BUY", "SELL"):
        return CandidateResult({"stage": "IDLE"}, reason="invalid_signal_direction",
                               reasons=("invalid_signal_direction",))
    if current.get("direction") not in (None, allowed_direction):
        current = {"stage": "IDLE", "last_30m_trigger_bar_time_ms": consumed}
    if current.get("stage") in ("WAIT_15M_5M_OB", "WAIT_5M", "WAIT_1M_TURN") and current.get("motor") == 2:
        result = _advance_downstream_candidate(
            current, symbol=symbol, allowed_direction=allowed_direction, now_ms=now_ms,
            fifteen_minute_line=fifteen_minute_line, five_minute_line=five_minute_line,
            one_minute_line=one_minute_line, one_minute_candles=one_minute_candles,
            fifteen_minute_candles=fifteen_minute_candles, motor=2,
            filter_overrides=filter_overrides,
        )
        if result.state is not None:
            result.state["motor"] = 2
            result.state["last_30m_trigger_bar_time_ms"] = consumed
        return result
    overrides = filter_overrides or {}
    aligned_4h = (not overrides.get("4h_alignment", True)) or latest_slope_matches(four_hour_line, allowed_direction)
    aligned_1h = (not overrides.get("1h_alignment", True)) or latest_slope_matches(one_hour_line, allowed_direction)
    fresh_bar = int(thirty_minute_bar_time_ms) > consumed
    turned = fresh_bar and slope_turn(thirty_minute_line, allowed_direction)
    checks = []
    checks.append("four_hour_alignment_confirmed" if aligned_4h else "four_hour_alignment_failed")
    checks.append("one_hour_alignment_confirmed" if aligned_1h else "one_hour_alignment_failed")
    checks.append("thirty_minute_trigger_confirmed" if turned else "waiting_30m_trigger")
    failures = [item for item in checks if item.endswith("_failed") or item.startswith("waiting_")]
    if failures:
        return CandidateResult(current or {"stage": "IDLE"}, reason=failures[0], reasons=tuple(checks))
    created = {
        "symbol": symbol, "direction": allowed_direction, "stage": "WAIT_15M_5M_OB",
        "created_at_ms": now_ms, "trigger_time_ms": int(thirty_minute_bar_time_ms) + 30 * 60 * 1000, "motor": 2,
        "last_30m_trigger_bar_time_ms": int(thirty_minute_bar_time_ms),
        "downstream_after_ms": int(thirty_minute_bar_time_ms) + 30 * 60 * 1000,
    }
    return CandidateResult(created, reason="thirty_minute_trigger_confirmed", reasons=tuple(checks))


def advance_candidate_third_motor(
    state: dict[str, Any] | None, *, symbol: str, allowed_direction: str | None,
    now_ms: int, four_hour_line: Iterable[float], one_hour_line: Iterable[float],
    thirty_minute_line: Iterable[float], fifteen_minute_line: Iterable[float],
    five_minute_line: Iterable[float], one_minute_line: Iterable[float],
    fifteen_minute_bar_time_ms: int, one_minute_candles: Iterable[dict[str, Any]] = (),
    fifteen_minute_candles: Iterable[dict[str, Any]] = (),
    filter_overrides: dict[str, bool] | None = None,
) -> CandidateResult:
    """Motor 3: fresh 15m turn, aligned with 30m, 1h, and 4h slopes."""
    current = dict(state or {})
    consumed = int(current.get("last_15m_trigger_bar_time_ms", -1))
    if allowed_direction not in ("BUY", "SELL"):
        return CandidateResult({"stage": "IDLE"}, reason="invalid_signal_direction",
                               reasons=("invalid_signal_direction",))
    if current.get("direction") not in (None, allowed_direction):
        current = {"stage": "IDLE", "last_15m_trigger_bar_time_ms": consumed}
    if current.get("stage") in ("WAIT_15M_5M_OB", "WAIT_5M", "WAIT_1M_TURN") and current.get("motor") == 3:
        result = _advance_downstream_candidate(
            current, symbol=symbol, allowed_direction=allowed_direction, now_ms=now_ms,
            fifteen_minute_line=fifteen_minute_line, five_minute_line=five_minute_line,
            one_minute_line=one_minute_line, one_minute_candles=one_minute_candles,
            fifteen_minute_candles=fifteen_minute_candles, motor=3,
            filter_overrides=filter_overrides,
        )
        if result.state is not None:
            result.state["motor"] = 3
            result.state["last_15m_trigger_bar_time_ms"] = consumed
        return result
    overrides = filter_overrides or {}
    aligned_4h = (not overrides.get("4h_alignment", True)) or latest_slope_matches(four_hour_line, allowed_direction)
    aligned_1h = (not overrides.get("1h_alignment", True)) or latest_slope_matches(one_hour_line, allowed_direction)
    aligned_30m = (not overrides.get("30m_alignment", True)) or latest_slope_matches(thirty_minute_line, allowed_direction)
    fresh_bar = int(fifteen_minute_bar_time_ms) > consumed
    turned = fresh_bar and slope_turn(fifteen_minute_line, allowed_direction)
    checks = []
    checks.append("four_hour_alignment_confirmed" if aligned_4h else "four_hour_alignment_failed")
    checks.append("one_hour_alignment_confirmed" if aligned_1h else "one_hour_alignment_failed")
    checks.append("thirty_minute_alignment_confirmed" if aligned_30m else "thirty_minute_alignment_failed")
    checks.append("fifteen_minute_trigger_confirmed" if turned else "waiting_15m_trigger")
    failures = [item for item in checks if item.endswith("_failed") or item.startswith("waiting_")]
    if failures:
        return CandidateResult(current or {"stage": "IDLE"}, reason=failures[0], reasons=tuple(checks))
    created = {
        "symbol": symbol, "direction": allowed_direction, "stage": "WAIT_15M_5M_OB",
        "created_at_ms": now_ms, "trigger_time_ms": int(fifteen_minute_bar_time_ms) + 15 * 60 * 1000, "motor": 3,
        "last_15m_trigger_bar_time_ms": int(fifteen_minute_bar_time_ms),
        "downstream_after_ms": int(fifteen_minute_bar_time_ms) + 15 * 60 * 1000,
    }
    return CandidateResult(created, reason="fifteen_minute_trigger_confirmed", reasons=tuple(checks))


# Exact Scanner 3 / Scanner 10.3 LuxAlgo SMC Order Block port (15m).
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_DISPLAY_COUNT = 5


@dataclass
class _SMCOrderBlock:
    bar_high: float
    bar_low: float
    bias: int
    source_index: int
    created_index: int


def _smc_true_ranges(candles: list[dict[str, Any]]) -> list[float]:
    out = []
    for i, candle in enumerate(candles):
        high, low, close = float(candle["high"]), float(candle["low"]), float(candle["close"])
        if i == 0:
            out.append(high - low)
        else:
            previous_close = float(candles[i - 1]["close"])
            out.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    return out


def _smc_rma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    current = sum(values[:length]) / length
    out[length - 1] = current
    for i in range(length, len(values)):
        current = (current * (length - 1) + values[i]) / length
        out[i] = current
    return out


def _smc_pine_leg_values(candles: list[dict[str, Any]], length: int) -> list[int]:
    n = len(candles)
    legs = [0] * n
    state = 0
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    for i in range(n):
        if i >= length:
            pivot_i = i - length
            recent_high = max(highs[i-length+1:i+1])
            recent_low = min(lows[i-length+1:i+1])
            new_leg_high = highs[pivot_i] > recent_high
            new_leg_low = lows[pivot_i] < recent_low
            if new_leg_high:
                state = 0
            elif new_leg_low:
                state = 1
        legs[i] = state
    return legs


def _smc_pine_pivot_levels(candles: list[dict[str, Any]], length: int):
    legs = _smc_pine_leg_values(candles, length)
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    out_high = [None] * len(candles)
    out_low = [None] * len(candles)
    pivot_high = pivot_low = None
    previous_leg = legs[0] if legs else 0
    for i in range(1, len(candles)):
        if legs[i] != previous_leg:
            candidate = i - length
            if candidate >= 0:
                if legs[i] == 1:
                    pivot_low = lows[candidate]
                else:
                    pivot_high = highs[candidate]
        previous_leg = legs[i]
        out_high[i], out_low[i] = pivot_high, pivot_low
    if out_high:
        out_high[0] = out_low[0] = None
    return out_high, out_low


def _smc_build_order_blocks(candles: list[dict[str, Any]], length=SMC_INTERNAL_LENGTH, kind="internal"):
    n = len(candles)
    if n < max(SMC_OB_ATR_LENGTH, length) + 2:
        return []
    atr = _smc_rma(_smc_true_ranges(candles), SMC_OB_ATR_LENGTH)
    parsed_high, parsed_low = [], []
    for i, bar in enumerate(candles):
        high, low = float(bar["high"]), float(bar["low"])
        high_volatility = atr[i] is not None and (high - low) >= 2.0 * atr[i]
        parsed_high.append(low if high_volatility else high)
        parsed_low.append(high if high_volatility else low)
    legs = _smc_pine_leg_values(candles, length)
    if kind == "internal":
        swing_high_levels, swing_low_levels = _smc_pine_pivot_levels(candles, SMC_SWING_LENGTH)
    else:
        swing_high_levels = swing_low_levels = None
    pivot_high = pivot_low = None
    pivot_high_index = pivot_low_index = -1
    pivot_high_crossed = pivot_low_crossed = False
    active = []
    previous_leg = legs[0]
    for i in range(1, n):
        if legs[i] != previous_leg:
            candidate = i - length
            if candidate >= 0:
                if legs[i] == 1:
                    pivot_low, pivot_low_index, pivot_low_crossed = float(candles[candidate]["low"]), candidate, False
                else:
                    pivot_high, pivot_high_index, pivot_high_crossed = float(candles[candidate]["high"]), candidate, False
        previous_leg = legs[i]
        high_extra = (kind != "internal" or
                      (pivot_high is not None and swing_high_levels[i] is not None
                       and pivot_high != swing_high_levels[i]))
        low_extra = (kind != "internal" or
                     (pivot_low is not None and swing_low_levels[i] is not None
                      and pivot_low != swing_low_levels[i]))
        previous_close, close = float(candles[i-1]["close"]), float(candles[i]["close"])
        if (high_extra and pivot_high is not None and not pivot_high_crossed
                and previous_close <= pivot_high and close > pivot_high):
            pivot_high_crossed = True
            if i > pivot_high_index:
                idx = min(range(max(0, pivot_high_index), i), key=lambda k: parsed_low[k])
                active.insert(0, _SMCOrderBlock(parsed_high[idx], parsed_low[idx], 1, idx, i))
                if len(active) > 100:
                    active.pop()
        if (low_extra and pivot_low is not None and not pivot_low_crossed
                and previous_close >= pivot_low and close < pivot_low):
            pivot_low_crossed = True
            if i > pivot_low_index:
                idx = max(range(max(0, pivot_low_index), i), key=lambda k: parsed_high[k])
                active.insert(0, _SMCOrderBlock(parsed_high[idx], parsed_low[idx], -1, idx, i))
                if len(active) > 100:
                    active.pop()
        survivors = []
        for ob in active:
            high, low = float(candles[i]["high"]), float(candles[i]["low"])
            invalid = (ob.bias == -1 and high > ob.bar_high) or (ob.bias == 1 and low < ob.bar_low)
            if not invalid:
                survivors.append(ob)
        active = survivors
    return active[:SMC_OB_DISPLAY_COUNT]


def _smc_build_all_boxes(candles: list[dict[str, Any]]):
    boxes = []
    if SMC_INTERNAL_ENABLED:
        boxes.extend(("internal", ob) for ob in _smc_build_order_blocks(candles, SMC_INTERNAL_LENGTH, "internal"))
    if SMC_SWING_ENABLED:
        boxes.extend(("swing", ob) for ob in _smc_build_order_blocks(candles, SMC_SWING_LENGTH, "swing"))
    return boxes


def _smc_price_bounds(ob: _SMCOrderBlock):
    return min(ob.bar_high, ob.bar_low), max(ob.bar_high, ob.bar_low)


def aligned_15m_order_block_breakout_diagnostic(
    candles: Iterable[dict[str, Any]], direction: str, min_created_index: int = 0,
) -> tuple[dict[str, Any] | None, str]:
    """Return both the valid SMC breakout and its precise rejection reason."""
    rows = list(candles)
    if len(rows) < max(SMC_OB_ATR_LENGTH, SMC_SWING_LENGTH) + 2:
        return None, "smc_insufficient_history"
    boxes = _smc_build_all_boxes(rows)
    if not boxes:
        return None, "smc_no_order_block"
    expected_bias = 1 if direction == "BUY" else -1
    directional = [(kind, ob) for kind, ob in boxes if ob.bias == expected_bias]
    if not directional:
        return None, "smc_no_direction_aligned_order_block"
    candidates = []
    for kind, ob in directional:
        if ob.created_index < min_created_index:
            continue
        lo, hi = _smc_price_bounds(ob)
        if hi > lo:
            candidates.append((ob.created_index, 0 if kind == "internal" else 1, kind, ob, lo, hi))
    if not candidates:
        return None, "smc_no_new_order_block_after_trigger"
    created_index, _, kind, ob, lo, hi = min(candidates, key=lambda x: (x[0], x[1]))
    breakout_index = None
    for i in range(created_index, len(rows)):
        close = float(rows[i]["close"])
        if (direction == "BUY" and close > hi) or (direction == "SELL" and close < lo):
            breakout_index = i
            break
    if breakout_index is None:
        return None, "smc_box_not_broken"
    if breakout_index != len(rows) - 1:
        return None, "smc_breakout_not_latest_closed_candle"
    last_close = float(rows[-1]["close"])
    if not ((last_close > hi) if direction == "BUY" else (last_close < lo)):
        return None, "smc_close_not_beyond_box"
    return ({
        "direction": direction, "ob_kind": kind, "ob_bias": ob.bias,
        "ob_low": lo, "ob_high": hi, "ob_source_index": ob.source_index,
        "ob_created_index": created_index, "breakout_index": breakout_index,
        "breakout_close": float(rows[breakout_index]["close"]),
    }, "smc_confirmed")


def aligned_15m_order_block_breakout(
    candles: Iterable[dict[str, Any]], direction: str, min_created_index: int = 0,
) -> dict[str, Any] | None:
    """Compatibility wrapper: return the OB only when its latest closed candle breaks out."""
    ob, _ = aligned_15m_order_block_breakout_diagnostic(candles, direction, min_created_index)
    return ob

def _self_test() -> None:
    global aligned_15m_order_block_breakout, aligned_15m_order_block_breakout_diagnostic, _smc_build_all_boxes
    assert daily_allowed_direction([
        {"open": 10, "close": 11},
        {"open": 11, "close": 12},
        {"open": 12, "close": 11},
    ]) == "BUY"
    assert daily_allowed_direction([
        {"open": 10, "close": 9},
        {"open": 9, "close": 8},
        {"open": 8, "close": 9},
    ]) == "SELL"
    assert daily_allowed_direction([
        {"open": 10, "close": 11},
        {"open": 10, "close": 9},
        {"open": 10, "close": 10},
    ]) is None
    # Invalid/missing latest candle is skipped; use the next older valid
    # closed candle so that the vote always uses the latest three valid rows.
    assert daily_allowed_direction([
        {"open": 10, "close": 9},
        {"open": 10, "close": 11},
        {"close": 99},  # missing open: invalid daily candle
        {"open": 10, "close": 11},
    ]) == "BUY"
    assert daily_allowed_direction([
        {"open": 10, "close": 9},
        {"open": 10, "close": 11},
    ]) is None
    assert daily_allowed_direction([
        {"open": 10, "close": 9},
        {"open": 10, "close": float("nan")},
        {"open": 10, "close": 11},
        {"open": 10, "close": 11},
    ]) == "BUY"
    assert slope_turn([0.0, 1.0, 0.5], "SELL")
    assert slope_turn([0.0, -1.0, -0.5], "BUY")
    assert last_two_slopes_match([0, 1, 2], "BUY")
    assert latest_slope_matches([0, 1], "BUY")
    motor2 = advance_candidate_second_motor(
        None, symbol="TEST", allowed_direction="BUY", now_ms=10000,
        four_hour_line=[0, 1, 2], one_hour_line=[0, 1, 2],
        thirty_minute_line=[0, -1, 0.5], fifteen_minute_line=[0, 1],
        five_minute_line=[0, 1], one_minute_line=[0, -1],
        thirty_minute_bar_time_ms=9000,
    )
    assert motor2.state and motor2.state["stage"] == "WAIT_15M_5M_OB"
    assert motor2.state["motor"] == 2

    # Motor 1: the only trigger is a fresh 1h turn; 4h is alignment only.
    motor1 = advance_candidate(
        None, symbol="TEST", allowed_direction="BUY", now_ms=1000,
        four_hour_line=[0, 1, 2], one_hour_line=[0, -1, 0.5],
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], four_hour_bar_time_ms=0,
        one_hour_bar_time_ms=900, fifteen_minute_candles=[],
    )
    assert motor1.state and motor1.state["stage"] == "WAIT_15M_5M_OB"
    assert motor1.state["motor"] == 1
    assert motor1.reason == "one_hour_trigger_confirmed"
    motor1_bad_alignment = advance_candidate(
        None, symbol="TEST", allowed_direction="BUY", now_ms=1000,
        four_hour_line=[0, -1, -2], one_hour_line=[0, -1, 0.5],
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], one_hour_bar_time_ms=900,
    )
    assert "four_hour_alignment_failed" in motor1_bad_alignment.reasons

    # Motor 3: 15m trigger, with 30m/1h/4h alignment, then shared filters.
    motor3 = advance_candidate_third_motor(
        None, symbol="TEST", allowed_direction="BUY", now_ms=10000,
        four_hour_line=[0, 1, 2], one_hour_line=[0, 1, 2],
        thirty_minute_line=[0, 1, 2], fifteen_minute_line=[0, -1, 0.5],
        five_minute_line=[0, 1], one_minute_line=[0, -1],
        fifteen_minute_bar_time_ms=9000,
    )
    assert motor3.state and motor3.state["stage"] == "WAIT_15M_5M_OB"
    assert motor3.state["motor"] == 3
    assert motor3.reason == "fifteen_minute_trigger_confirmed"
    motor3_bad_alignment = advance_candidate_third_motor(
        None, symbol="TEST", allowed_direction="BUY", now_ms=10000,
        four_hour_line=[0, 1, 2], one_hour_line=[0, 1, 2],
        thirty_minute_line=[0, -1, -2], fifteen_minute_line=[0, -1, 0.5],
        five_minute_line=[0, 1], one_minute_line=[0, -1],
        fifteen_minute_bar_time_ms=9000,
    )
    assert "thirty_minute_alignment_failed" in motor3_bad_alignment.reasons

    # Stage 2 replays closed 1m candles so a turn is not lost between scans.
    replay = advance_candidate(
        {"symbol":"TEST","direction":"BUY","stage":"WAIT_1M_TURN",
         "created_at_ms":1,"stage2_at_ms":120_000,"last_1m_slope":-1,"motor":1,
         "last_1h_trigger_bar_time_ms":900},
        symbol="TEST", allowed_direction="BUY", now_ms=240_000,
        four_hour_line=[0,-1,-0.5], one_hour_line=[0,-1,0.5],
        fifteen_minute_line=[0,1], five_minute_line=[0,1],
        one_minute_line=[0,-1,0,1],
        one_minute_candles=[
            {"time":0},{"time":60_000},{"time":120_000},{"time":180_000}
        ],
        four_hour_bar_time_ms=900,
    )
    assert replay.emitted and replay.reason == "one_minute_slope_turn"

    # Exercise the complete 1h -> 15m/5m/OB -> 1m transition without
    # depending on a live market fixture for the OB breakout itself.
    original_diagnostic = aligned_15m_order_block_breakout_diagnostic
    try:
        aligned_15m_order_block_breakout_diagnostic = lambda *args, **kwargs: ({
            "direction":"BUY","ob_kind":"internal","ob_low":10.0,"ob_high":11.0
        }, "smc_confirmed")
        gate = advance_candidate(
            {"symbol":"TEST","direction":"BUY","stage":"WAIT_15M_5M_OB",
             "created_at_ms":1,"motor":1,"last_1h_trigger_bar_time_ms":900,
             "downstream_after_ms":150_000},
            symbol="TEST", allowed_direction="BUY", now_ms=200_000,
            four_hour_line=[0,-1,-0.5], one_hour_line=[0,-1,0.5],
            fifteen_minute_line=[0,1], five_minute_line=[0,1],
            one_minute_line=[0,-1], four_hour_bar_time_ms=900,
            fifteen_minute_candles=[{"time":180_000}],
        )
        assert gate.state and gate.state["stage"] == "WAIT_5M"
        assert gate.state["smc_order_block"]["ob_kind"] == "internal"
        five_gate = advance_candidate(
            gate.state, symbol="TEST", allowed_direction="BUY", now_ms=250_000,
            four_hour_line=[0,-1,-0.5], one_hour_line=[0,-1,0.5],
            fifteen_minute_line=[0,1], five_minute_line=[0,1],
            one_minute_line=[0,-1], one_minute_candles=[],
            four_hour_bar_time_ms=900,
        )
        assert five_gate.state and five_gate.state["stage"] == "WAIT_1M_TURN"
        completed = advance_candidate(
            five_gate.state, symbol="TEST", allowed_direction="BUY", now_ms=400_000,
            four_hour_line=[0,0,0], one_hour_line=[0,0,0],
            fifteen_minute_line=[0,-1], five_minute_line=[0,-1],
            one_minute_line=[0,-1,0,1],
            one_minute_candles=[
                {"time":120_000,"close":100.0},{"time":180_000,"close":101.0},
                {"time":240_000,"close":102.0},{"time":300_000,"close":103.0}
            ],
            four_hour_bar_time_ms=900,
        )
        assert completed.emitted and completed.reason == "one_minute_slope_turn"
        assert completed.event_time_ms == 300_000
        assert completed.event_price == 102.0
        assert completed.state and completed.state["last_1h_trigger_bar_time_ms"] == 900
        no_repeat = advance_candidate(
            completed.state, symbol="TEST", allowed_direction="BUY", now_ms=500_000,
            four_hour_line=[0, 1, 2], one_hour_line=[0, -1, 0.5],
            fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
            one_minute_line=[0, -1], one_hour_bar_time_ms=900,
        )
        assert no_repeat.state and no_repeat.state.get("stage") == "IDLE"
        assert "waiting_1h_trigger" in no_repeat.reasons
    finally:
        aligned_15m_order_block_breakout_diagnostic = original_diagnostic

    # Exercise the real SMC OB builder on a deterministic 260-candle fixture.
    smc_fixture = []
    for i in range(260):
        close = 100.0 + i * 0.02 + ((i % 7) - 3) * 0.1
        open_price = close - (0.03 if i % 2 else -0.03)
        smc_fixture.append({
            "time": i * 900_000, "open": open_price,
            "high": max(open_price, close) + 0.5,
            "low": min(open_price, close) - 0.5,
            "close": close, "volume": 100.0,
        })
    smc_boxes = _smc_build_all_boxes(smc_fixture)
    assert isinstance(smc_boxes, list)
    for kind, ob in smc_boxes:
        assert kind in ("internal", "swing")
        assert ob.bias in (-1, 1)
        assert 0 <= ob.source_index < ob.created_index < len(smc_fixture)
        assert ob.bar_high != ob.bar_low

    # Golden SMC-builder fixture: a confirmed 50-bar swing high is broken
    # by the final closed candle, producing a bullish swing OB.
    swing_fixture = []
    for i in range(SMC_OB_ATR_LENGTH + 2):
        row = {"time": i * 900_000, "open": 100.0, "high": 101.0,
               "low": 99.0, "close": 100.0, "volume": 100.0}
        if i == 80:
            row.update({"high": 101.0, "low": 90.0, "close": 95.0})
        if 151 <= i <= 200:
            row.update({"high": 105.0, "low": 100.0, "close": 100.5})
        if i == 150:
            row.update({"high": 110.0, "low": 100.0, "close": 105.0})
        if i == 201:
            row.update({"high": 113.0, "low": 111.0, "close": 112.0})
        swing_fixture.append(row)
    swing_obs = _smc_build_order_blocks(swing_fixture, SMC_SWING_LENGTH, "swing")
    assert len(swing_obs) == 1
    assert swing_obs[0].bias == 1 and swing_obs[0].created_index == 201
    assert swing_obs[0].source_index < swing_obs[0].created_index

    # Golden lifecycle fixture: confirmed OB -> latest-candle close breakout;
    # reject an OB formed too late and reject a breakout followed by re-entry.
    original_boxes = _smc_build_all_boxes
    try:
        fixed_ob = _SMCOrderBlock(11.0, 10.0, 1, 198, 200)
        _smc_build_all_boxes = lambda rows: [("internal", fixed_ob)]
        breakout_rows = [{"time": i * 900_000, "open": 10.5, "high": 10.8,
                          "low": 10.2, "close": 10.5, "volume": 1.0}
                         for i in range(SMC_OB_ATR_LENGTH + 2)]
        breakout_rows[-1].update({"high": 11.7, "close": 11.5})
        breakout = aligned_15m_order_block_breakout(breakout_rows, "BUY", 200)
        assert breakout == {
            "direction": "BUY", "ob_kind": "internal", "ob_bias": 1,
            "ob_low": 10.0, "ob_high": 11.0, "ob_source_index": 198,
            "ob_created_index": 200, "breakout_index": len(breakout_rows)-1,
            "breakout_close": 11.5,
        }
        assert aligned_15m_order_block_breakout(breakout_rows, "BUY", 201) is None
        reentry_rows = breakout_rows + [{"time": len(breakout_rows)*900_000,
                                         "open": 10.5, "high": 10.9, "low": 10.7,
                                         "close": 10.8, "volume": 1.0}]
        assert aligned_15m_order_block_breakout(reentry_rows, "BUY", 200) is None
    finally:
        _smc_build_all_boxes = original_boxes

    five_minute_at_deadline = advance_candidate(
        {"symbol":"TEST","direction":"BUY","stage":"WAIT_5M","created_at_ms":1,
         "motor":1,"five_minute_wait_started_at_ms":1000,"last_1h_trigger_bar_time_ms":900},
        symbol="TEST",allowed_direction="BUY",now_ms=1000+FIVE_MINUTE_WAIT_MS,
        four_hour_line=[0,1,2],one_hour_line=[0,1,2],fifteen_minute_line=[0,1],
        five_minute_line=[0,1],one_minute_line=[0,1])
    assert five_minute_at_deadline.state and five_minute_at_deadline.state["stage"]=="WAIT_1M_TURN"
    assert five_minute_at_deadline.reason=="five_minute_slope_confirmed"

    five_minute_expired = advance_candidate(
        {"symbol":"TEST","direction":"BUY","stage":"WAIT_5M","created_at_ms":1,
         "motor":1,"five_minute_wait_started_at_ms":1000,"last_1h_trigger_bar_time_ms":900},
        symbol="TEST",allowed_direction="BUY",now_ms=1001+FIVE_MINUTE_WAIT_MS,
        four_hour_line=[0,1,2],one_hour_line=[0,1,2],fifteen_minute_line=[0,1],
        five_minute_line=[0,-1],one_minute_line=[0,1])
    assert five_minute_expired.state and five_minute_expired.state["stage"]=="IDLE"
    assert five_minute_expired.reason=="five_minute_timeout"

    unlimited_1m = advance_candidate(
        {"symbol":"TEST","direction":"BUY","stage":"WAIT_1M_TURN","created_at_ms":1,
         "one_minute_wait_started_at_ms":2,"motor":1,"last_1m_slope":-1,
         "last_1h_trigger_bar_time_ms":900},
        symbol="TEST",allowed_direction="BUY",now_ms=FOUR_HOURS_MS*10,
        four_hour_line=[0,1,2],one_hour_line=[0,1,2],fifteen_minute_line=[0,1],
        five_minute_line=[0,-1],one_minute_line=[0,-1])
    assert unlimited_1m.state and unlimited_1m.state["stage"]=="WAIT_1M_TURN"
    assert unlimited_1m.reason=="waiting_1m_turn"

    # Stage 1 also expires while waiting for the 15m/SMC gate.
    expired_ob = advance_candidate(
        {"symbol": "TEST", "direction": "BUY", "stage": "WAIT_15M_5M_OB",
         "created_at_ms": 1, "motor": 1, "downstream_after_ms": 1000},
        symbol="TEST", allowed_direction="BUY", now_ms=FOUR_HOURS_MS + 2,
        four_hour_line=[0, -1, -0.5], one_hour_line=[0, -1, 0.5],
        fifteen_minute_line=[0, 0], five_minute_line=[0, 0],
        one_minute_line=[0, 0], four_hour_bar_time_ms=900,
    )
    assert expired_ob.state and expired_ob.state["stage"] == "IDLE" and expired_ob.reason == "stage1_expired"

    # Every motor's shared pre-1m confirmation stage expires after four hours.
    expired = advance_candidate(
        {"symbol": "TEST", "direction": "BUY", "stage": "WAIT_15M_5M_OB",
         "created_at_ms": 1, "motor": 1, "downstream_after_ms": 1000},
        symbol="TEST", allowed_direction="BUY", now_ms=FOUR_HOURS_MS + 2,
        four_hour_line=[0, 1, 2], one_hour_line=[0, 1, 2],
        fifteen_minute_line=[0, 0], five_minute_line=[0, 0],
        one_minute_line=[0, 0], one_hour_bar_time_ms=900,
    )
    assert expired.state and expired.state["stage"] == "IDLE" and expired.reason == "stage1_expired"


if __name__ == "__main__":
    _self_test()
    print("Scanner 4 engine self-tests: OK")
