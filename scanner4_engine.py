"""Scanner 4 signal state machine.

This module is intentionally independent from Scanner 3's signal engines.
It contains pure indicator/state logic; exchange adapters and Telegram I/O live
in separate modules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

FOUR_HOURS_MS = 4 * 60 * 60 * 1000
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
) -> list[float]:
    """Return LazyBear-style Impulse MACD main line (MD), not its signal line.

    MD = HLC3 - midpoint(highest(high, length_ma), lowest(low, length_ma)).
    The signal SMA and histogram are deliberately not used for slope events.
    """
    rows = list(candles)
    if not rows:
        return []
    if length_ma < 1 or length_signal < 1:
        raise ValueError("indicator lengths must be >= 1")
    highs = [float(row["high"]) for row in rows]
    lows = [float(row["low"]) for row in rows]
    sources = [
        (float(row["high"]) + float(row["low"]) + float(row["close"])) / 3.0
        for row in rows
    ]
    line: list[float] = []
    for i, source in enumerate(sources):
        start = max(0, i - length_ma + 1)
        highest = max(highs[start : i + 1])
        lowest = min(lows[start : i + 1])
        midpoint = (highest + lowest) / 2.0
        line.append(source - midpoint)
    return line


def slope_values(line: Iterable[float]) -> list[int]:
    """Encode each closed-candle slope: +1 up, -1 down, 0 flat."""
    values = [float(value) for value in line]
    result: list[int] = []
    for previous, current in zip(values, values[1:]):
        delta = current - previous
        result.append(1 if delta > 0 else (-1 if delta < 0 else 0))
    return result


def slope_turn(line: Iterable[float], direction: str) -> bool:
    """True only when the latest slope reverses toward the requested direction."""
    slopes = slope_values(line)
    target = 1 if direction == "BUY" else -1 if direction == "SELL" else 0
    return bool(target and len(slopes) >= 2 and slopes[-1] == target and slopes[-2] == -target)


def daily_allowed_direction(daily_candles: Iterable[dict[str, Any]]) -> str | None:
    """Majority color of the latest three CLOSED daily candles."""
    rows = list(daily_candles)[-3:]
    if len(rows) < 3:
        return None
    green = sum(float(row["close"]) > float(row["open"]) for row in rows)
    red = sum(float(row["close"]) < float(row["open"]) for row in rows)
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


def advance_candidate(
    state: dict[str, Any] | None,
    *,
    symbol: str,
    allowed_direction: str | None,
    now_ms: int,
    four_hour_line: Iterable[float],
    one_hour_line: Iterable[float],
    fifteen_minute_line: Iterable[float],
    five_minute_line: Iterable[float],
    one_minute_line: Iterable[float],
    four_hour_bar_time_ms: int,
) -> CandidateResult:
    """Advance 4h trigger -> four-hour filter window -> unlimited 1m wait.

    The IDLE state retains the last consumed 4h trigger timestamp so a single
    closed 4h candle cannot re-arm on every scan after expiry or signal.
    """
    current = dict(state or {})
    last_trigger = int(current.get("last_4h_trigger_bar_time_ms", -1))
    if allowed_direction not in ("BUY", "SELL"):
        return CandidateResult({"stage": "IDLE", "last_4h_trigger_bar_time_ms": last_trigger},
                               reason="no_daily_majority")
    if current.get("direction") not in (None, allowed_direction):
        current = {"stage": "IDLE", "last_4h_trigger_bar_time_ms": last_trigger}

    stage = current.get("stage", "IDLE")
    if stage == "WAIT_4H_FILTERS":
        if now_ms - int(current["created_at_ms"]) >= FOUR_HOURS_MS:
            return CandidateResult(
                {"stage": "IDLE", "last_4h_trigger_bar_time_ms": last_trigger},
                reason="stage1_expired",
            )
        filters_ok = (
            last_two_slopes_match(one_hour_line, allowed_direction)
            and latest_slope_matches(fifteen_minute_line, allowed_direction)
            and latest_slope_matches(five_minute_line, allowed_direction)
        )
        if filters_ok:
            minute_slopes = slope_values(one_minute_line)
            current["stage"] = "WAIT_1M_TURN"
            current["stage2_at_ms"] = now_ms
            current["last_1m_slope"] = minute_slopes[-1] if minute_slopes else 0
            return CandidateResult(current, reason="stage2_entered")
        return CandidateResult(current, reason="waiting_4h_filters")

    if stage == "WAIT_1M_TURN":
        minute_slopes = slope_values(one_minute_line)
        latest = minute_slopes[-1] if minute_slopes else 0
        target = 1 if allowed_direction == "BUY" else -1
        previous = int(current.get("last_1m_slope", 0))
        current["last_1m_slope"] = latest
        if previous == -target and latest == target:
            return CandidateResult(
                {"stage": "IDLE", "last_4h_trigger_bar_time_ms": last_trigger},
                emitted=True,
                reason="one_minute_slope_turn",
            )
        return CandidateResult(current, reason="waiting_1m_turn")

    # Any non-zero 4h slope reversal is valid; no minimum magnitude threshold.
    if four_hour_bar_time_ms > last_trigger and slope_turn(four_hour_line, allowed_direction):
        return CandidateResult({
            "symbol": symbol,
            "direction": allowed_direction,
            "stage": "WAIT_4H_FILTERS",
            "created_at_ms": now_ms,
            "trigger_bar_time_ms": four_hour_bar_time_ms,
            "last_4h_trigger_bar_time_ms": four_hour_bar_time_ms,
        }, reason="four_hour_trigger")
    return CandidateResult(
        current if current else {"stage": "IDLE", "last_4h_trigger_bar_time_ms": last_trigger},
        reason="no_trigger",
    )

def _self_test() -> None:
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
    assert slope_turn([0.0, 1.0, 0.5], "SELL")
    assert slope_turn([0.0, -1.0, -0.5], "BUY")
    assert last_two_slopes_match([0, 1, 2], "BUY")
    assert latest_slope_matches([0, 1], "BUY")

    # Trigger -> all three filters -> unlimited 1m reversal -> signal.
    state = advance_candidate(
        None, symbol="TEST", allowed_direction="BUY", now_ms=1000,
        four_hour_line=[0, -1, -0.5], one_hour_line=[0, 1, 2],
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], four_hour_bar_time_ms=900,
    )
    assert state.state and state.state["stage"] == "WAIT_4H_FILTERS"
    state = advance_candidate(
        state.state, symbol="TEST", allowed_direction="BUY", now_ms=2000,
        four_hour_line=[0, -1, -0.5], one_hour_line=[0, 1, 2],
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1], four_hour_bar_time_ms=900,
    )
    assert state.state and state.state["stage"] == "WAIT_1M_TURN"
    state = advance_candidate(
        state.state, symbol="TEST", allowed_direction="BUY", now_ms=99_000_000,
        four_hour_line=[0, -1, -0.5], one_hour_line=[0, 1, 2],
        fifteen_minute_line=[0, 1], five_minute_line=[0, 1],
        one_minute_line=[0, -1, 0], four_hour_bar_time_ms=900,
    )
    assert state.emitted and state.state and state.state["stage"] == "IDLE"

    # Stage 1 expires after four hours.
    expired = advance_candidate(
        {"symbol": "TEST", "direction": "BUY", "stage": "WAIT_4H_FILTERS",
         "created_at_ms": 1, "last_4h_trigger_bar_time_ms": 900},
        symbol="TEST", allowed_direction="BUY", now_ms=FOUR_HOURS_MS + 2,
        four_hour_line=[0, -1, -0.5], one_hour_line=[0, 0, 0],
        fifteen_minute_line=[0, 0], five_minute_line=[0, 0],
        one_minute_line=[0, 0], four_hour_bar_time_ms=900,
    )
    assert expired.state and expired.state["stage"] == "IDLE" and expired.reason == "stage1_expired"


if __name__ == "__main__":
    _self_test()
    print("Scanner 4 engine self-tests: OK")
