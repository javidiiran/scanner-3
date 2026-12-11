"""Scanner 4 signal state machine.

This module is intentionally independent from Scanner 3's signal engines.
It contains pure indicator/state logic; exchange adapters and Telegram I/O live
in separate modules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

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


def impulse_macd_histogram_endpoints(
    candles: Iterable[dict[str, Any]],
    length_ma: int = DEFAULT_LENGTH_MA,
    length_signal: int = DEFAULT_LENGTH_SIGNAL,
) -> list[float | None]:
    """Return LazyBear Impulse-MACD histogram bar endpoints for slope analysis.

    MD is the plotted histogram bar value: ZLEMA(HLC3, 34) minus the
    corresponding SMMA(high/low) band, or zero inside the band. Joining
    consecutive MD bar endpoints creates the slope line. No MD/Signal
    crossover or position test is used for signal direction.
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

 
def impulse_macd_line(candles, length_ma=DEFAULT_LENGTH_MA, length_signal=DEFAULT_LENGTH_SIGNAL):
    """Backward-compatible name for the LazyBear histogram endpoint line."""
    return impulse_macd_histogram_endpoints(candles, length_ma, length_signal)


def slope_values(line: Iterable[float | None]) -> list[int]:
    """Encode consecutive histogram-endpoint slopes: +1 up, -1 down, 0 flat/unavailable."""
    import math
    values = list(line)
    result: list[int] = []
    for previous, current in zip(values, values[1:]):
        if previous is None or current is None:
            result.append(0)
            continue
        try:
            delta = float(current) - float(previous)
        except (TypeError, ValueError, OverflowError):
            result.append(0)
            continue
        if not math.isfinite(delta):
            result.append(0)
        else:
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
    details: dict[str, Any] | None = None


FIVE_MINUTE_WAIT_MS = 30 * 60 * 1000

def advance_motor_candidate(
    state: dict[str, Any] | None, *,
    motor_id: str, symbol: str, basket_id: str,
    allowed_direction: str | None, now_ms: int,
    trigger_line: Iterable[float | None], trigger_bar_time_ms: int,
    trigger_interval_ms: int, alignment_lines: dict[str, Iterable[float | None]],
    fifteen_minute_line: Iterable[float | None],
    five_minute_line: Iterable[float | None],
    one_minute_line: Iterable[float | None],
    five_minute_bar_time_ms: int,
    one_minute_candles: Iterable[dict[str, Any]],
    fifteen_minute_candles: Iterable[dict[str, Any]],
    trigger_candles: Iterable[dict[str, Any]] = (),
    five_minute_candles: Iterable[dict[str, Any]] = (),
    cooldown_until_ms: int = 0,
) -> CandidateResult:
    """Three motors with four-candle trigger windows and a shared entry path.

    A closed trigger-timeframe slope turn stays eligible for four full trigger
    intervals. Higher-timeframe alignment and the 15m SMC price breakout may
    complete independently inside that window. Then the shared path is 5m
    histogram slope within 30m -> unlimited wait for a fresh 1m slope turn.
    Earlier gates are never re-evaluated.
    """
    current = dict(state or {})
    consumed_trigger = int(current.get("last_trigger_bar_time_ms", -1))
    if allowed_direction not in ("BUY", "SELL"):
        return CandidateResult(
            {"stage": "IDLE", "last_trigger_bar_time_ms": consumed_trigger},
            reason="invalid_signal_direction",
        )

    stage = str(current.get("stage", "IDLE"))
    if current.get("direction") not in (None, allowed_direction):
        current = {"stage": "IDLE", "last_trigger_bar_time_ms": consumed_trigger}
        stage = "IDLE"

    # Cooldown is scoped to this symbol+motor+direction across basket memberships.
    if int(cooldown_until_ms or 0) > now_ms:
        blocked_bar = (int(trigger_bar_time_ms) if stage == "IDLE"
                       else int(current.get("trigger_bar_time_ms", consumed_trigger)))
        return CandidateResult(
            {"stage": "IDLE", "last_trigger_bar_time_ms": max(consumed_trigger, blocked_bar)},
            reason="cooldown_active",
        )

    # A trigger remains eligible for four full trigger-timeframe intervals
    # after its closed trigger candle. Replay closed trigger bars so a turn
    # between market cycles is not missed.
    def newest_recent_trigger():
        rows = list(trigger_candles)
        values = list(trigger_line)
        target = 1 if allowed_direction == "BUY" else -1
        if rows and len(rows) == len(values):
            slopes = slope_values(values)
            for index in range(len(rows) - 1, 1, -1):
                bar_time = int(rows[index].get("time", 0))
                closed_at = bar_time + int(trigger_interval_ms)
                if closed_at > now_ms or now_ms > closed_at + 4 * int(trigger_interval_ms):
                    continue
                if bar_time <= consumed_trigger:
                    continue
                if slopes[index - 2] != target and slopes[index - 1] == target:
                    return bar_time, closed_at
            return None
        # Backward-compatible path for direct callers without candle rows.
        bar_time = int(trigger_bar_time_ms)
        closed_at = bar_time + int(trigger_interval_ms)
        if bar_time > consumed_trigger and closed_at <= now_ms and slope_turn(values, allowed_direction):
            return bar_time, closed_at
        return None

    if stage == "IDLE":
        recent = newest_recent_trigger()
        if recent is None:
            return CandidateResult(
                current or {"stage": "IDLE", "last_trigger_bar_time_ms": consumed_trigger},
                reason="no_recent_trigger_within_four_candles",
            )
        trigger_bar, trigger_close = recent
        current = {
            "symbol": symbol,
            "direction": allowed_direction,
            "motor_id": motor_id,
            "basket_id": basket_id,
            "stage": "WAIT_TRIGGER_WINDOW",
            "created_at_ms": int(now_ms),
            "trigger_bar_time_ms": trigger_bar,
            "trigger_confirmed_at_ms": trigger_close,
            "trigger_deadline_ms": trigger_close + 4 * int(trigger_interval_ms),
            "last_trigger_bar_time_ms": trigger_bar,
            "alignment_confirmed_at_ms": None,
            "smc_confirmed_at_ms": None,
        }
        stage = "WAIT_TRIGGER_WINDOW"

    if stage == "WAIT_TRIGGER_WINDOW":
        deadline = int(current.get(
            "trigger_deadline_ms",
            int(current.get("trigger_confirmed_at_ms", 0)) + 4 * int(trigger_interval_ms),
        ))
        trigger_close = int(current.get("trigger_confirmed_at_ms", 0))

        # Higher-timeframe direction must be aligned inside the trigger
        # window. Never accept a newly observed alignment after its deadline.
        if (now_ms <= deadline and current.get("alignment_confirmed_at_ms") is None
                and all(latest_slope_matches(line, allowed_direction)
                        for line in alignment_lines.values())):
            current["alignment_confirmed_at_ms"] = int(now_ms)

        # Replay every closed 15m candle inside the trigger window. The OB may
        # have formed before the trigger; what must happen in-window is the
        # price close breaking that valid, direction-aligned box. Checking
        # prefixes also prevents a later scan from missing a short-lived break.
        if current.get("smc_confirmed_at_ms") is None:
            candles15 = list(fifteen_minute_candles)
            for candle_index, candle in enumerate(candles15):
                closed_at = int(candle.get("time", 0)) + 15 * 60 * 1000
                if closed_at <= trigger_close or closed_at > deadline or closed_at > now_ms:
                    continue
                ob = aligned_15m_order_block_breakout(
                    candles15[:candle_index + 1], allowed_direction, 0
                )
                if ob:
                    current["smc_order_block"] = ob
                    current["smc_confirmed_at_ms"] = closed_at
                    break

        if (current.get("alignment_confirmed_at_ms") is not None
                and current.get("smc_confirmed_at_ms") is not None):
            current["stage"] = "WAIT_5M"
            current["stage_started_at_ms"] = int(current["smc_confirmed_at_ms"])
            current["last_5m_checked_bar_time_ms"] = -1
            return CandidateResult(current, reason="trigger_window_conditions_confirmed")

        if now_ms > deadline:
            return CandidateResult(
                {"stage": "IDLE",
                 "last_trigger_bar_time_ms": int(current.get("last_trigger_bar_time_ms", consumed_trigger))},
                reason="four_candle_trigger_window_expired",
            )
        if current.get("alignment_confirmed_at_ms") is None and current.get("smc_confirmed_at_ms") is None:
            wait_reason = "waiting_alignment_and_smc"
        elif current.get("alignment_confirmed_at_ms") is None:
            wait_reason = "waiting_higher_timeframe_alignment"
        else:
            wait_reason = "waiting_15m_smc_breakout"
        return CandidateResult(current, reason=wait_reason)

    if stage == "WAIT_5M":
        smc_time = int(current.get("smc_confirmed_at_ms", 0))
        deadline = smc_time + FIVE_MINUTE_WAIT_MS
        target = 1 if allowed_direction == "BUY" else -1
        rows5 = list(five_minute_candles)
        line5 = list(five_minute_line)
        five_confirmed_at = None

        # Replay every closed 5m candle in the 30-minute window. A slow market
        # cycle must not miss a valid confirmation that happened between scans.
        if rows5 and len(rows5) == len(line5):
            slopes5 = slope_values(line5)
            for candle_index in range(2, len(rows5)):
                closed_at = int(rows5[candle_index].get("time", 0)) + 5 * 60 * 1000
                if closed_at <= smc_time or closed_at > deadline or closed_at > now_ms:
                    continue
                if slopes5[candle_index - 2] != target and slopes5[candle_index - 1] == target:
                    five_confirmed_at = closed_at
                    break
        else:
            # Compatibility fallback for callers that supply only the latest 5m bar.
            five_bar = int(five_minute_bar_time_ms)
            five_close = five_bar + 5 * 60 * 1000
            if (five_close > smc_time and five_close <= deadline and five_close <= now_ms
                    and five_bar > int(current.get("last_5m_checked_bar_time_ms", -1))
                    and slope_turn(line5, allowed_direction)):
                five_confirmed_at = five_close
                current["last_5m_checked_bar_time_ms"] = five_bar

        if five_confirmed_at is None:
            if now_ms > deadline:
                return CandidateResult(
                    {"stage": "IDLE",
                     "last_trigger_bar_time_ms": int(current.get("last_trigger_bar_time_ms", consumed_trigger))},
                    reason="five_minute_confirmation_timeout",
                )
            return CandidateResult(current, reason="waiting_5m_histogram_slope")

        current["stage"] = "WAIT_1M"
        current["five_minute_confirmed_at_ms"] = five_confirmed_at
        current["stage_started_at_ms"] = five_confirmed_at
        current["last_1m_checked_bar_time_ms"] = five_confirmed_at
        return CandidateResult(current, reason="5m_histogram_slope_confirmed")

    if stage == "WAIT_1M":
        rows1 = list(one_minute_candles)
        minute_values = list(one_minute_line)
        if not rows1 or len(rows1) != len(minute_values):
            return CandidateResult(current, reason="waiting_1m_candles")
        slopes = slope_values(minute_values)
        target = 1 if allowed_direction == "BUY" else -1
        stage_started = int(current.get("stage_started_at_ms", now_ms))
        last_checked = int(current.get("last_1m_checked_bar_time_ms", stage_started))
        newest_checked = last_checked
        for candle_index in range(2, len(rows1)):
            closed_at = int(rows1[candle_index].get("time", 0)) + 60 * 1000
            if closed_at <= stage_started or closed_at <= last_checked or closed_at > now_ms:
                continue
            prior_slope = slopes[candle_index - 2]
            current_slope = slopes[candle_index - 1]
            newest_checked = max(newest_checked, closed_at)
            if prior_slope != target and current_slope == target:
                details = {
                    "symbol": symbol,
                    "direction": allowed_direction,
                    "motor_id": motor_id,
                    "basket_id": current.get("basket_id", basket_id),
                    "trigger_bar_time_ms": int(current.get("trigger_bar_time_ms", 0)),
                    "trigger_confirmed_at_ms": int(current.get("trigger_confirmed_at_ms", 0)),
                    "smc_confirmed_at_ms": int(current.get("smc_confirmed_at_ms", 0)),
                    "five_minute_confirmed_at_ms": int(current.get("five_minute_confirmed_at_ms", 0)),
                    "one_minute_confirmed_at_ms": closed_at,
                    "confirmed_at": closed_at,
                    "signal_price": float(rows1[candle_index]["close"]),
                    "smc_order_block": current.get("smc_order_block", {}),
                }
                return CandidateResult(
                    {"stage": "IDLE",
                     "last_trigger_bar_time_ms": int(current.get("last_trigger_bar_time_ms", consumed_trigger))},
                    emitted=True, reason="one_minute_histogram_slope_turn",
                    details=details,
                )
        current["last_1m_checked_bar_time_ms"] = newest_checked
        return CandidateResult(current, reason="waiting_1m_histogram_slope_turn")

    return CandidateResult(
        {"stage": "IDLE", "last_trigger_bar_time_ms": consumed_trigger},
        reason="unknown_candidate_stage_reset",
    )


# Exact Scanner 3 / Scanner 10.3 LuxAlgo SMC Order Block port (15m).
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_DISPLAY_COUNT = 5
# Signal validation searches the full active OB set; chart display stays limited to five.
SMC_OB_SIGNAL_COUNT = 100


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


def _smc_build_order_blocks(candles: list[dict[str, Any]], length=SMC_INTERNAL_LENGTH, kind="internal", limit=SMC_OB_DISPLAY_COUNT):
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
    return active[:max(1, int(limit))]


def _smc_build_all_boxes(candles: list[dict[str, Any]], for_signal: bool = False):
    boxes = []
    if SMC_INTERNAL_ENABLED:
        boxes.extend(("internal", ob) for ob in _smc_build_order_blocks(
            candles, SMC_INTERNAL_LENGTH, "internal",
            SMC_OB_SIGNAL_COUNT if for_signal else SMC_OB_DISPLAY_COUNT,
        ))
    if SMC_SWING_ENABLED:
        boxes.extend(("swing", ob) for ob in _smc_build_order_blocks(
            candles, SMC_SWING_LENGTH, "swing",
            SMC_OB_SIGNAL_COUNT if for_signal else SMC_OB_DISPLAY_COUNT,
        ))
    return boxes


def _smc_price_bounds(ob: _SMCOrderBlock):
    return min(ob.bar_high, ob.bar_low), max(ob.bar_high, ob.bar_low)


def aligned_15m_order_block_breakout(candles: Iterable[dict[str, Any]], direction: str, min_created_index: int = 0) -> dict[str, Any] | None:
    """Confirm against the newest active INTERNAL 15m order block only.

    The newest active internal box must match the signal direction. The latest
    supplied candle is expected to be closed by the caller; its close must be
    at or beyond the direction-facing edge of that box. No historical breakout
    candle or separate breakout-time window is required.
    """
    rows = list(candles)
    if direction not in ("BUY", "SELL"):
        return None
    if len(rows) < max(SMC_OB_ATR_LENGTH, SMC_INTERNAL_LENGTH) + 2:
        return None

    # _smc_build_order_blocks returns active boxes newest-first. Deliberately
    # inspect only the newest internal box: do not fall back to an older box
    # when the latest box has the opposite bias or is not confirmed by price.
    internal_boxes = _smc_build_order_blocks(
        rows, SMC_INTERNAL_LENGTH, "internal", limit=1
    )
    if not internal_boxes:
        return None
    ob = internal_boxes[0]
    if ob.created_index < min_created_index:
        return None

    expected_bias = 1 if direction == "BUY" else -1
    if ob.bias != expected_bias:
        return None

    lo, hi = _smc_price_bounds(ob)
    if hi <= lo:
        return None

    last_close = float(rows[-1]["close"])
    confirmed = last_close >= hi if direction == "BUY" else last_close <= lo
    if not confirmed:
        return None

    return {
        "direction": direction, "ob_kind": "internal", "ob_bias": ob.bias,
        "ob_low": lo, "ob_high": hi, "ob_source_index": ob.source_index,
        "ob_created_index": ob.created_index, "breakout_index": len(rows) - 1,
        "breakout_close": last_close,
        "confirmation_rule": "latest_closed_candle_at_or_beyond_latest_internal_ob_edge",
    }

def _self_test() -> None:
    global aligned_15m_order_block_breakout, _smc_build_order_blocks
    assert daily_allowed_direction([
        {"open": 10, "close": 11}, {"open": 11, "close": 12},
        {"open": 12, "close": 11},
    ]) == "BUY"
    assert daily_allowed_direction([
        {"open": 10, "close": 9}, {"open": 9, "close": 8},
        {"open": 8, "close": 9},
    ]) == "SELL"
    assert daily_allowed_direction([
        {"open": 10, "close": 11}, {"open": 10, "close": 9},
        {"open": 10, "close": 10},
    ]) is None
    assert slope_turn([0.0, 1.0, 0.5], "SELL")
    assert slope_turn([0.0, -1.0, -0.5], "BUY")
    assert last_two_slopes_match([0, 1, 2], "BUY")
    assert latest_slope_matches([0, 1], "BUY")
    assert not latest_slope_matches([0, 1], "SELL")
    assert slope_values([0.0, float("nan")]) == [0]

    # The slope series must equal the actual LazyBear MD histogram bar values.
    import scanner as market
    macd_fixture = []
    for i in range(100):
        close = 100.0 + i * 0.11 + ((i % 7) - 3) * 0.04
        macd_fixture.append(market.Candle(
            time=i * 60_000, open=close - 0.03, high=close + 0.4,
            low=close - 0.4, close=close, volume=100.0,
        ))
    expected_md, _ = market.impulse_macd_series(macd_fixture)
    actual_md = impulse_macd_histogram_endpoints([
        {"high": candle.high, "low": candle.low, "close": candle.close}
        for candle in macd_fixture
    ])
    assert len(actual_md) == len(expected_md)
    for actual, expected in zip(actual_md, expected_md):
        assert (actual is None and expected is None) or (
            actual is not None and expected is not None and abs(float(actual) - float(expected)) < 1e-10
        )

    # Three distinct triggers, same higher-timeframe alignment + shared path.
    aligned = {"4h": [0, 1, 2]}
    trigger = advance_motor_candidate(
        None, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
        allowed_direction="BUY", now_ms=3_660_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=3_600_000, alignment_lines=aligned,
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert trigger.state and trigger.state["stage"] == "WAIT_TRIGGER_WINDOW"
    assert trigger.state["trigger_confirmed_at_ms"] == 3_660_000
    assert trigger.state["trigger_deadline_ms"] == 18_060_000

    trigger2 = advance_motor_candidate(
        None, motor_id="motor2", symbol="TEST", basket_id="spot_adxer",
        allowed_direction="BUY", now_ms=1_860_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=1_800_000,
        alignment_lines={"4h": [0, 1, 2], "1h": [0, 1, 2]},
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert trigger2.state and trigger2.state["motor_id"] == "motor2"
    assert trigger2.state["trigger_deadline_ms"] == 9_060_000

    trigger3 = advance_motor_candidate(
        None, motor_id="motor3", symbol="TEST", basket_id="futures_movers",
        allowed_direction="BUY", now_ms=960_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=900_000,
        alignment_lines={"4h": [0, 1, 2], "1h": [0, 1, 2], "30m": [0, 1, 2]},
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert trigger3.state and trigger3.state["motor_id"] == "motor3"
    assert trigger3.state["trigger_deadline_ms"] == 4_560_000

    # Alignment gates are different by motor; 4h is never a trigger.
    blocked = advance_motor_candidate(
        None, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
        allowed_direction="BUY", now_ms=3_660_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert blocked.state and blocked.state["stage"] == "WAIT_TRIGGER_WINDOW"
    assert blocked.reason == "waiting_alignment_and_smc"

    # A closed trigger turn from an earlier bar is retained for four intervals.
    # SMC may happen first; later HTF alignment completes the same window.
    trigger_rows = [
        {"time": 0}, {"time": 3_600_000}, {"time": 7_200_000},
    ]
    window_start = advance_motor_candidate(
        None, motor_id="motor1", symbol="WINDOW", basket_id="futures_adxer",
        allowed_direction="BUY", now_ms=10_800_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=7_200_000,
        trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
        trigger_candles=trigger_rows,
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert window_start.state and window_start.state["stage"] == "WAIT_TRIGGER_WINDOW"
    assert window_start.state["trigger_bar_time_ms"] == 7_200_000
    assert window_start.state["trigger_deadline_ms"] == 25_200_000

    original_window_ob = aligned_15m_order_block_breakout
    try:
        aligned_15m_order_block_breakout = lambda *args, **kwargs: {
            "direction": "BUY", "ob_kind": "internal", "ob_low": 10.0, "ob_high": 11.0
        }
        smc_first = advance_motor_candidate(
            window_start.state, motor_id="motor1", symbol="WINDOW", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=11_700_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=7_200_000,
            trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
            trigger_candles=trigger_rows,
            fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
            one_minute_line=[0, -1], five_minute_bar_time_ms=0,
            one_minute_candles=[], fifteen_minute_candles=[{"time": 10_800_000}],
        )
        assert smc_first.state and smc_first.state["stage"] == "WAIT_TRIGGER_WINDOW"
        assert smc_first.state["smc_confirmed_at_ms"] == 11_700_000
        aligned_later = advance_motor_candidate(
            smc_first.state, motor_id="motor1", symbol="WINDOW", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=12_000_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=7_200_000,
            trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, 1, 2]},
            trigger_candles=trigger_rows,
            fifteen_minute_line=[0, -1], five_minute_line=[0, 1],
            one_minute_line=[0, -1], five_minute_bar_time_ms=0,
            one_minute_candles=[], fifteen_minute_candles=[{"time": 10_800_000}],
        )
        assert aligned_later.state and aligned_later.state["stage"] == "WAIT_5M"
        assert aligned_later.reason == "trigger_window_conditions_confirmed"

        expired_window = advance_motor_candidate(
            window_start.state, motor_id="motor1", symbol="WINDOW", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=25_200_001,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=7_200_000,
            trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
            trigger_candles=trigger_rows,
            fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
            one_minute_line=[0, -1], five_minute_bar_time_ms=0,
            one_minute_candles=[], fifteen_minute_candles=[],
        )
        assert expired_window.state and expired_window.state["stage"] == "IDLE"
        assert expired_window.reason == "four_candle_trigger_window_expired"
    finally:
        aligned_15m_order_block_breakout = original_window_ob

    # Sequential shared gates: 15m SMC price breakout (without a 15m
    # slope gate) -> aligned 5m slope within 30m -> 1m slope turn.
    original_ob = aligned_15m_order_block_breakout
    try:
        aligned_15m_order_block_breakout = lambda *args, **kwargs: {
            "direction": "BUY", "ob_kind": "internal", "ob_low": 10.0, "ob_high": 11.0
        }
        post_trigger_state = dict(trigger.state)
        post_trigger_state["trigger_confirmed_at_ms"] = 900_000
        post_trigger_state["alignment_confirmed_at_ms"] = 900_000
        post_trigger_state["trigger_deadline_ms"] = 15_300_000
        waiting5 = advance_motor_candidate(
            post_trigger_state, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=1_800_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
            trigger_interval_ms=3_600_000, alignment_lines=aligned,
            # 15m MACD may be opposite here: after the trigger, 15m is SMC-only.
            fifteen_minute_line=[0, -1], five_minute_line=[0, 1],
            one_minute_line=[0, -1], five_minute_bar_time_ms=1_800_000,
            one_minute_candles=[], fifteen_minute_candles=[{"time": 900_000}],
        )
        assert waiting5.state and waiting5.state["stage"] == "WAIT_5M"
        assert waiting5.reason == "trigger_window_conditions_confirmed"
        assert waiting5.state["smc_confirmed_at_ms"] == 1_800_000

        waiting1 = advance_motor_candidate(
            waiting5.state, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=2_100_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
            trigger_interval_ms=3_600_000, alignment_lines=aligned,
            fifteen_minute_line=[0, -1], five_minute_line=[0, -1, 0],
            one_minute_line=[0, -1, 0, 1],
            five_minute_bar_time_ms=1_800_000,
            five_minute_candles=[
                {"time": 1_200_000}, {"time": 1_500_000}, {"time": 1_800_000},
            ],
            one_minute_candles=[],
            fifteen_minute_candles=[{"time": 900_000}],
        )
        assert waiting1.state and waiting1.state["stage"] == "WAIT_1M"
        assert waiting1.state["five_minute_confirmed_at_ms"] == 2_100_000

        # A later cycle can replay a valid 5m confirmation from within the 30m window.
        replay5 = advance_motor_candidate(
            waiting5.state, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=3_000_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
            trigger_interval_ms=3_600_000, alignment_lines=aligned,
            fifteen_minute_line=[0, 1], five_minute_line=[0, -1, 0, 1],
            one_minute_line=[0, -1], five_minute_bar_time_ms=2_700_000,
            five_minute_candles=[
                {"time": 1_800_000}, {"time": 2_100_000},
                {"time": 2_400_000}, {"time": 2_700_000},
            ],
            one_minute_candles=[], fifteen_minute_candles=[{"time": 900_000}],
        )
        assert replay5.state and replay5.state["stage"] == "WAIT_1M"
        assert replay5.state["five_minute_confirmed_at_ms"] == 2_700_000

        replay = advance_motor_candidate(
            waiting1.state, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
            allowed_direction="BUY", now_ms=2_400_000,
            trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
            trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
            fifteen_minute_line=[0, -1], five_minute_line=[0, -1],
            one_minute_line=[0, -1, 0, 1],
            five_minute_bar_time_ms=2_100_000,
            one_minute_candles=[
                {"time": 2_100_000, "close": 10.0},
                {"time": 2_160_000, "close": 10.1},
                {"time": 2_220_000, "close": 10.2},
                {"time": 2_280_000, "close": 10.3},
            ],
            fifteen_minute_candles=[{"time": 900_000}],
        )
        assert replay.emitted and replay.details
        assert replay.details["signal_price"] == 10.2
        assert replay.details["confirmed_at"] == 2_280_000
    finally:
        aligned_15m_order_block_breakout = original_ob

    # 5m confirmation expires after the 30-minute window.
    timeout_state = dict(waiting5.state)
    timeout_state["smc_confirmed_at_ms"] = 1_000_000
    expired = advance_motor_candidate(
        timeout_state, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
        allowed_direction="BUY", now_ms=3_000_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=3_600_000, alignment_lines=aligned,
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=2_800_000,
        one_minute_candles=[], fifteen_minute_candles=[],
    )
    assert expired.state and expired.state["stage"] == "IDLE"
    assert expired.reason == "five_minute_confirmation_timeout"

    # One-hour cooldown blocks a repeat for the same symbol+motor+direction.
    cooled = advance_motor_candidate(
        None, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
        allowed_direction="BUY", now_ms=200_000,
        trigger_line=[0, -1, 0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=3_600_000, alignment_lines=aligned,
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
        cooldown_until_ms=300_000,
    )
    assert cooled.reason == "cooldown_active"
    opposite_direction = advance_motor_candidate(
        None, motor_id="motor1", symbol="TEST", basket_id="futures_adxer",
        allowed_direction="SELL", now_ms=3_660_000,
        trigger_line=[0, 1, -0.5], trigger_bar_time_ms=60_000,
        trigger_interval_ms=3_600_000, alignment_lines={"4h": [0, -1, -2]},
        fifteen_minute_line=[0, -1], five_minute_line=[0, -1],
        one_minute_line=[0, 1], five_minute_bar_time_ms=0,
        one_minute_candles=[], fifteen_minute_candles=[],
        cooldown_until_ms=0,
    )
    assert opposite_direction.state and opposite_direction.state["stage"] == "WAIT_TRIGGER_WINDOW"

    # SMC confirmation uses only the newest active INTERNAL OB and accepts
    # equality at the directional edge; it must not fall back to an older box.
    original_builder = _smc_build_order_blocks
    try:
        _smc_build_order_blocks = lambda candles, length, kind, limit=SMC_OB_DISPLAY_COUNT: [
            _SMCOrderBlock(11.0, 10.0, 1, 200, 250)
        ][:limit]
        buy_edge = aligned_15m_order_block_breakout(
            [{"close": 11.0}] * 260, "BUY"
        )
        assert buy_edge and buy_edge["ob_kind"] == "internal"
        assert buy_edge["breakout_close"] == 11.0
        assert aligned_15m_order_block_breakout(
            [{"close": 10.99}] * 260, "BUY"
        ) is None
        assert aligned_15m_order_block_breakout(
            [{"close": 10.0}] * 260, "SELL"
        ) is None
        _smc_build_order_blocks = lambda candles, length, kind, limit=SMC_OB_DISPLAY_COUNT: [
            _SMCOrderBlock(11.0, 10.0, -1, 200, 250)
        ][:limit]
        sell_edge = aligned_15m_order_block_breakout(
            [{"close": 10.0}] * 260, "SELL"
        )
        assert sell_edge and sell_edge["ob_bias"] == -1
        assert aligned_15m_order_block_breakout(
            [{"close": 10.01}] * 260, "SELL"
        ) is None
        assert aligned_15m_order_block_breakout(
            [{"close": 11.0}] * 260, "BUY"
        ) is None
    finally:
        _smc_build_order_blocks = original_builder

    # The actual SMC builder remains exercised with a deterministic 260-bar fixture.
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
    signal_smc_boxes = _smc_build_all_boxes(smc_fixture, for_signal=True)
    assert isinstance(smc_boxes, list)
    assert isinstance(signal_smc_boxes, list)
    assert SMC_OB_SIGNAL_COUNT >= SMC_OB_DISPLAY_COUNT
    for kind, ob in smc_boxes:
        assert kind in ("internal", "swing")
        assert ob.bias in (-1, 1)
        assert 0 <= ob.source_index < ob.created_index < len(smc_fixture)
        assert ob.bar_high != ob.bar_low

    print("Scanner 4 engine self-tests: OK")


if __name__ == "__main__":
    _self_test()
    print("Scanner 4 engine self-tests: OK")
