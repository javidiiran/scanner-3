#!/usr/bin/env python3
"""Ephemeral 100-market, 30-day walk-forward evaluation of Scanner 4 motors.

Only summary CSV/Markdown outputs are written. Raw candles remain in memory and
are discarded after each symbol. All decisions use closed candles only.
"""
from __future__ import annotations

import bisect
import csv
import gc
import math
import os
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import scanner4_engine as engine

BASE = "https://futures.kraken.com"
INSTRUMENTS_URL = BASE + "/derivatives/api/v3/instruments"
TICKERS_URL = BASE + "/derivatives/api/v3/tickers"
CHART_URL = BASE + "/api/charts/v1/trade/{symbol}/1m"
MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS
FETCH_CHUNK_MINUTES = 4_800
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Scanner4-Research-Backtest/1.0", "Accept": "application/json"})
OUT = Path("backtest-report")
OUT.mkdir(exist_ok=True)


def get_json(url, params=None):
    error = None
    for attempt in range(6):
        try:
            response = SESSION.get(url, params=params, timeout=35)
            if response.status_code == 429 or response.status_code >= 500:
                raise RuntimeError("HTTP " + str(response.status_code))
            response.raise_for_status()
            payload = response.json()
            if payload.get("result") == "error" or payload.get("error"):
                raise RuntimeError(str(payload.get("error") or payload))
            return payload
        except Exception as exc:
            error = exc
            time.sleep(min(20, 1.5 ** attempt))
    raise RuntimeError("Kraken request failed: " + str(error))


def market_universe():
    instruments = get_json(INSTRUMENTS_URL).get("instruments", [])
    tickers = get_json(TICKERS_URL).get("tickers", [])
    ticker_by_symbol = {str(x.get("symbol", "")).upper(): x for x in tickers}
    candidates = []
    for item in instruments:
        symbol = str(item.get("symbol", "")).upper()
        kind = str(item.get("type", "")).lower()
        if not symbol or kind not in {"futures_inverse", "futures_vanilla", "flexible_futures"}:
            continue
        if item.get("tradeable") is False or item.get("suspended") is True:
            continue
        ticker = ticker_by_symbol.get(symbol, {})
        try:
            volume = float(ticker.get("volumeQuote") or 0)
            if volume <= 0:
                volume = float(ticker.get("vol24h") or 0) * float(ticker.get("last") or 0)
        except (TypeError, ValueError):
            volume = 0.0
        # Keep one contract per underlying coin; prefer the most liquid contract.
        base = symbol.split("_")[-1].replace("USD", "").replace("USDT", "").replace("XBT", "BTC")
        if not base:
            continue
        candidates.append((volume, symbol, base))
    candidates.sort(reverse=True)
    unique = {}
    for volume, symbol, base in candidates:
        if base not in unique:
            unique[base] = (volume, symbol)
    return [(base, row[1], row[0]) for base, row in
            sorted(unique.items(), key=lambda item: item[1][0], reverse=True)]


def fetch_minute_candles(symbol, start_ms, end_ms):
    rows = {}
    cursor = (start_ms // MINUTE_MS) * 60
    final_sec = (end_ms // MINUTE_MS) * 60
    span = FETCH_CHUNK_MINUTES * 60
    while cursor <= final_sec:
        stop = min(final_sec, cursor + span - 60)
        payload = get_json(CHART_URL.format(symbol=symbol), {"from": cursor, "to": stop})
        for item in payload.get("candles", []):
            try:
                stamp = int(float(item["time"]))
                if stamp < 100_000_000_000:
                    stamp *= 1000
                candle = {
                    "time": stamp, "open": float(item["open"]), "high": float(item["high"]),
                    "low": float(item["low"]), "close": float(item["close"]),
                    "volume": float(item.get("volume", 0) or 0),
                }
                if stamp < end_ms and stamp + MINUTE_MS <= end_ms:
                    if all(math.isfinite(candle[k]) for k in ("open", "high", "low", "close")):
                        rows[stamp] = candle
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        cursor = stop + 60
        time.sleep(0.08)
    return [rows[k] for k in sorted(rows)]


def resample(minutes, interval_ms):
    groups = {}
    for row in minutes:
        bucket = (row["time"] // interval_ms) * interval_ms
        current = groups.get(bucket)
        if current is None:
            groups[bucket] = {
                "time": bucket, "open": row["open"], "high": row["high"],
                "low": row["low"], "close": row["close"], "volume": row["volume"],
            }
        else:
            current["high"] = max(current["high"], row["high"])
            current["low"] = min(current["low"], row["low"])
            current["close"] = row["close"]
            current["volume"] += row["volume"]
    return [groups[k] for k in sorted(groups)]


def atr_series(candles, period=14):
    trs = []
    for i, row in enumerate(candles):
        if i == 0:
            trs.append(row["high"] - row["low"])
        else:
            prev = candles[i - 1]["close"]
            trs.append(max(row["high"] - row["low"], abs(row["high"] - prev), abs(row["low"] - prev)))
    out = [None] * len(trs)
    if len(trs) >= period:
        value = sum(trs[:period]) / period
        out[period - 1] = value
        for i in range(period, len(trs)):
            value = (value * (period - 1) + trs[i]) / period
            out[i] = value
    return out


def variants_for_motor(motor):
    alignments = {
        1: ["4h_alignment"],
        2: ["4h_alignment", "1h_alignment"],
        3: ["4h_alignment", "1h_alignment", "30m_alignment"],
    }[motor]
    names = alignments + ["15m_slope", "smc", "5m", "1m"]
    result = [{"variant": "baseline", "motor": motor, "overrides": {}}]
    for name in names:
        result.append({"variant": "بدون_" + name, "motor": motor, "overrides": {name: False}})
    return result


def motor_trigger_tf(motor):
    return {1: "1h", 2: "30m", 3: "15m"}[motor]


def call_motor(motor, state, symbol, direction, now_ms, candles, lines, indexes, overrides, minute_close_times):
    i1 = indexes["1m"]
    i5 = indexes["5m"]
    i15 = indexes["15m"]
    i30 = indexes["30m"]
    i1h = indexes["1h"]
    i4h = indexes["4h"]
    if min(i1, i5, i15, i30, i1h, i4h) < 0:
        return None
    def tail(name):
        idx = indexes[name]
        return lines[name][max(0, idx - 2):idx + 1]
    stage = (state or {}).get("stage")
    if stage == "WAIT_1M_TURN":
        # Keep the entire closed 1m slope history since the 1m wait began.
        # The engine must detect a turn even when it happened many minutes ago;
        # passing only the latest three bars silently loses that event.
        wait_started = int((state or {}).get("one_minute_wait_started_at_ms", now_ms))
        start_idx = max(0, bisect.bisect_right(minute_close_times, wait_started) - 2)
        minute_rows = candles["1m"][start_idx:i1 + 1]
        minute_line = lines["1m"][start_idx:i1 + 1]
    else:
        minute_rows = candles["1m"][max(0, i1 - 2):i1 + 1]
        minute_line = tail("1m")
    args = dict(
        state=state, symbol=symbol, allowed_direction=direction, now_ms=now_ms,
        four_hour_line=tail("4h"), one_hour_line=tail("1h"),
        fifteen_minute_line=tail("15m"), five_minute_line=tail("5m"),
        one_minute_line=minute_line, one_minute_candles=minute_rows,
        fifteen_minute_candles=candles["15m"][:i15 + 1],
        filter_overrides=overrides,
    )
    if motor == 1:
        return engine.advance_candidate(
            **args, four_hour_bar_time_ms=candles["4h"][i4]["time"],
            one_hour_bar_time_ms=candles["1h"][i1h]["time"],
        )
    if motor == 2:
        return engine.advance_candidate_second_motor(
            **args, thirty_minute_line=tail("30m"),
            thirty_minute_bar_time_ms=candles["30m"][i30]["time"],
        )
    return engine.advance_candidate_third_motor(
        **args, thirty_minute_line=tail("30m"),
        fifteen_minute_bar_time_ms=candles["15m"][i15]["time"],
    )


def build_trend_events(hourly, atrs, eval_start, eval_end):
    events = []
    closes = [x["time"] + HOUR_MS for x in hourly]
    for i, row in enumerate(hourly):
        stamp = closes[i]
        atr = atrs[i]
        if stamp < eval_start or stamp >= eval_end or not atr or atr <= 0:
            continue
        entry = row["close"]
        found = None
        for future in hourly[i + 1:i + 13]:
            long_target = future["high"] >= entry + 2.0 * atr
            long_stop = future["low"] <= entry - 1.0 * atr
            short_target = future["low"] <= entry - 2.0 * atr
            short_stop = future["high"] >= entry + 1.0 * atr
            if (long_target and long_stop) or (short_target and short_stop) or (long_target and short_target):
                found = "AMBIGUOUS"
                break
            if long_target or long_stop:
                found = "BUY" if long_target else None
                break
            if short_target or short_stop:
                found = "SELL" if short_target else None
                break
        if found in ("BUY", "SELL"):
            if not events or events[-1]["direction"] != found or stamp - events[-1]["time_ms"] >= 12 * HOUR_MS:
                events.append({"time_ms": stamp, "direction": found})
    return events


def signal_outcome(signal, minute_rows, minute_close_times, hourly, hourly_closes, atrs):
    stamp = signal["time_ms"]
    entry = signal["price"]
    hi = bisect.bisect_right(hourly_closes, stamp) - 1
    atr = atrs[hi] if 0 <= hi < len(atrs) else None
    if not atr or atr <= 0 or not entry:
        return None
    start = bisect.bisect_right(minute_close_times, stamp)
    if start >= len(minute_rows):
        return None
    direction = 1 if signal["direction"] == "BUY" else -1
    horizons = {}
    parts = {}
    for hours in (4, 12, 24):
        cutoff = stamp + hours * HOUR_MS
        end = bisect.bisect_right(minute_close_times, cutoff)
        part = minute_rows[start:end]
        parts[hours] = part
        if not part or minute_close_times[end - 1] < cutoff - MINUTE_MS:
            horizons["ret" + str(hours) + "h"] = None
            continue
        close = part[-1]["close"]
        horizons["ret" + str(hours) + "h"] = (close / entry - 1.0) * 100.0 * direction
        if hours == 12:
            mfe = max((x["high"] - entry) * direction for x in part) / atr
            mae = max((entry - x["low"]) * direction for x in part) / atr
            horizons["mfe12_atr"] = mfe
            horizons["mae12_atr"] = mae
    barrier = "unresolved"
    for row in parts.get(12, []):
        target = row["high"] >= entry + 1.5 * atr if direction == 1 else row["low"] <= entry - 1.5 * atr
        stop = row["low"] <= entry - 1.0 * atr if direction == 1 else row["high"] >= entry + 1.0 * atr
        if target and stop:
            barrier = "ambiguous"
            break
        if target:
            barrier = "win"
            break
        if stop:
            barrier = "loss"
            break
    horizons["barrier"] = barrier
    return horizons


def simulate_symbol(symbol, minute_rows, eval_start, eval_end):
    candles = {"1m": minute_rows}
    for tf, ms in (("5m", 5 * MINUTE_MS), ("15m", 15 * MINUTE_MS),
                   ("30m", 30 * MINUTE_MS), ("1h", HOUR_MS), ("4h", 4 * HOUR_MS)):
        candles[tf] = resample(minute_rows, ms)
    lines = {tf: engine.impulse_macd_line(rows) for tf, rows in candles.items()}
    closes = {tf: [x["time"] + {"1m": MINUTE_MS, "5m": 5*MINUTE_MS, "15m": 15*MINUTE_MS,
                                 "30m": 30*MINUTE_MS, "1h": HOUR_MS, "4h": 4*HOUR_MS}[tf]
                   for x in rows] for tf, rows in candles.items()}
    atrs = atr_series(candles["1h"])
    hourly_closes = closes["1h"]
    trend_events = build_trend_events(candles["1h"], atrs, eval_start, eval_end)

    variants = [v for motor in (1, 2, 3) for v in variants_for_motor(motor)]
    states = {(v["motor"], v["variant"], d): None for v in variants for d in ("BUY", "SELL")}
    last_trigger_eval = {(v["motor"], v["variant"], d): -1 for v in variants for d in ("BUY", "SELL")}
    last_15_eval = {(v["motor"], v["variant"], d): -1 for v in variants for d in ("BUY", "SELL")}
    last_5_eval = {(v["motor"], v["variant"], d): -1 for v in variants for d in ("BUY", "SELL")}
    cooldowns = {}
    signals = []
    minute_close_times_all = [x["time"] + MINUTE_MS for x in minute_rows]
    tf_names = ("1m", "5m", "15m", "30m", "1h", "4h")
    for minute_index, minute in enumerate(minute_rows):
        now_ms = minute["time"] + MINUTE_MS
        if now_ms > eval_end:
            break
        indexes = {tf: bisect.bisect_right(closes[tf], now_ms) - 1 for tf in tf_names}
        if min(indexes.values()) < 2:
            continue
        for variant in variants:
            motor, name, overrides = variant["motor"], variant["variant"], variant["overrides"]
            trigger_tf = motor_trigger_tf(motor)
            trigger_idx = indexes[trigger_tf]
            for direction in ("BUY", "SELL"):
                key = (motor, name, direction)
                state = states[key] or {}
                stage = state.get("stage", "IDLE")
                if stage == "WAIT_15M_5M_OB":
                    should_call = indexes["15m"] > last_15_eval[key]
                    if should_call:
                        last_15_eval[key] = indexes["15m"]
                elif stage == "WAIT_5M":
                    should_call = indexes["5m"] > last_5_eval[key]
                    if should_call:
                        last_5_eval[key] = indexes["5m"]
                elif stage == "WAIT_1M_TURN":
                    should_call = True
                else:
                    should_call = trigger_idx > last_trigger_eval[key]
                    if should_call:
                        last_trigger_eval[key] = trigger_idx
                if not should_call:
                    continue
                prior_state = dict(state)
                result = call_motor(motor, state, symbol, direction, now_ms, candles, lines, indexes, overrides, minute_close_times_all)
                if result is None:
                    continue
                states[key] = result.state
                new_stage = (result.state or {}).get("stage", "IDLE")
                if new_stage == "WAIT_15M_5M_OB":
                    last_15_eval[key] = indexes["15m"]
                elif new_stage == "WAIT_5M":
                    last_5_eval[key] = indexes["5m"]
                if result.emitted:
                    event_time = int(result.event_time_ms or now_ms)
                    event_price = float(result.event_price if result.event_price is not None else minute["close"])
                    # Each ablation variant is an independent replay; its cooldown
                    # must not suppress signals from another variant.
                    cd_key = (motor, name, direction)
                    previous = cooldowns.get(cd_key, 0)
                    if previous and event_time - previous < HOUR_MS:
                        continue
                    cooldowns[cd_key] = event_time
                    if eval_start <= event_time < eval_end:
                        signals.append({
                            "symbol": symbol, "motor": motor, "variant": name,
                            "direction": direction, "time_ms": event_time, "price": event_price,
                            "trigger_time_ms": prior_state.get("trigger_time_ms"),
                            "smc_time_ms": prior_state.get("smc_confirmed_at_ms"),
                            "five_minute_time_ms": prior_state.get("five_minute_confirmed_at_ms"),
                        })
    per_variant = []
    per_symbol_rows = []
    minute_close_times = closes["1m"]
    for variant in variants:
        motor, name = variant["motor"], variant["variant"]
        subset = [x for x in signals if x["motor"] == motor and x["variant"] == name]
        outcomes = []
        matched_events = set()
        delays = []
        for sig in subset:
            outcome = signal_outcome(sig, minute_rows, minute_close_times, candles["1h"], hourly_closes, atrs)
            if outcome:
                outcomes.append(outcome)
        for event_index, event in enumerate(trend_events):
            matches = [x for x in subset if x["direction"] == event["direction"]
                       and event["time_ms"] - HOUR_MS <= x["time_ms"] <= event["time_ms"] + 3 * HOUR_MS]
            if matches:
                selected = min(matches, key=lambda x: abs(x["time_ms"] - event["time_ms"]))
                matched_events.add(event_index)
                delays.append((selected["time_ms"] - event["time_ms"]) / 60_000)
        resolved = [x for x in outcomes if x["barrier"] in ("win", "loss")]
        wins = sum(1 for x in resolved if x["barrier"] == "win")
        def mean(key):
            vals = [x[key] for x in outcomes if x.get(key) is not None]
            return round(sum(vals) / len(vals), 4) if vals else None
        row = {
            "symbol": symbol, "motor": motor, "variant": name, "signals": len(subset),
            "resolved_12h": len(resolved), "wins_12h": wins, "outcome_count": len(outcomes),
            "matched_trend_events": len(matched_events),
            "target_before_stop_pct": round(100*wins/len(resolved), 2) if resolved else None,
            "mean_mfe_12h_atr": mean("mfe12_atr"), "mean_mae_12h_atr": mean("mae12_atr"),
            "mean_return_4h_pct": mean("ret4h"), "mean_return_12h_pct": mean("ret12h"),
            "mean_return_24h_pct": mean("ret24h"),
            "trend_events": len(trend_events), "trend_events_captured": len(matched_events),
            "trend_capture_pct": round(100*len(matched_events)/len(trend_events), 2) if trend_events else None,
            "mean_trend_delay_min": round(sum(delays)/len(delays), 2) if delays else None,
        }
        per_symbol_rows.append(row)
    del candles, lines
    gc.collect()
    return per_symbol_rows, signals, len(trend_events)


def write_csv(path, rows):
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main():
    now_ms = int(time.time() * 1000) // MINUTE_MS * MINUTE_MS
    eval_end = now_ms - DAY_MS
    eval_start = eval_end - 30 * DAY_MS
    fetch_start = eval_start - 10 * DAY_MS
    universe = market_universe()
    print("Available unique Futures underlyings:", len(universe), flush=True)
    symbol_rows, all_signals = [], []
    selected = []
    for base, symbol, volume in universe:
        if len(selected) >= 100:
            break
        try:
            print("Fetching", len(selected)+1, base, symbol, flush=True)
            minutes = fetch_minute_candles(symbol, fetch_start, now_ms)
            expected = (now_ms - fetch_start) // MINUTE_MS
            # A missing 1m bar breaks the continuity needed for reliable
            # resampling and MACD replay. Do not silently accept sparse history.
            contiguous = all(
                minutes[i]["time"] - minutes[i - 1]["time"] == MINUTE_MS
                for i in range(1, len(minutes))
            )
            if len(minutes) < expected * 0.995 or not contiguous:
                print("Skipping insufficient history:", symbol, len(minutes), "/", expected, flush=True)
                continue
            rows, signals, trend_count = simulate_symbol(symbol, minutes, eval_start, eval_end)
            symbol_rows.extend(rows)
            all_signals.extend(signals)
            selected.append({"base": base, "symbol": symbol, "volume_quote_24h": volume,
                             "one_minute_bars": len(minutes), "trend_events": trend_count})
            print("Completed", len(selected), symbol, "signals:", len(signals), flush=True)
            del minutes
            gc.collect()
        except Exception as exc:
            print("ERROR", symbol, repr(exc), flush=True)
    if len(selected) != 100:
        write_csv(OUT / "per_symbol.csv", symbol_rows)
        write_csv(OUT / "signals.csv", all_signals)
        write_csv(OUT / "sample_universe.csv", selected)
        raise RuntimeError("Only " + str(len(selected)) + " of 100 valid markets had sufficient history; no 100-market conclusion is allowed.")
    write_csv(OUT / "per_symbol.csv", symbol_rows)
    write_csv(OUT / "signals.csv", all_signals)
    write_csv(OUT / "sample_universe.csv", selected)

    summaries = []
    for motor in (1, 2, 3):
        names = sorted({x["variant"] for x in symbol_rows if x["motor"] == motor})
        for name in names:
            rows = [x for x in symbol_rows if x["motor"] == motor and x["variant"] == name]
            def avg(key):
                vals = [x[key] for x in rows if x.get(key) is not None]
                return round(sum(vals)/len(vals), 4) if vals else None
            def weighted_avg(key, weight_key):
                pairs = [(x[key], x.get(weight_key, 0)) for x in rows
                         if x.get(key) is not None and x.get(weight_key, 0) > 0]
                denominator = sum(weight for _, weight in pairs)
                return round(sum(value * weight for value, weight in pairs) / denominator, 4) if denominator else None
            total_resolved = sum(x["resolved_12h"] for x in rows)
            total_wins = sum(x["wins_12h"] for x in rows)
            total_events = sum(x["trend_events"] for x in rows)
            total_captured = sum(x["trend_events_captured"] for x in rows)
            summaries.append({
                "motor": motor, "variant": name, "symbols": len({x["symbol"] for x in rows}),
                "signals": sum(x["signals"] for x in rows),
                "target_before_stop_pct": round(100 * total_wins / total_resolved, 2) if total_resolved else None,
                "mean_mfe_12h_atr": weighted_avg("mean_mfe_12h_atr", "outcome_count"),
                "mean_mae_12h_atr": weighted_avg("mean_mae_12h_atr", "outcome_count"),
                "mean_return_4h_pct": weighted_avg("mean_return_4h_pct", "outcome_count"),
                "mean_return_12h_pct": weighted_avg("mean_return_12h_pct", "outcome_count"),
                "mean_return_24h_pct": weighted_avg("mean_return_24h_pct", "outcome_count"),
                "trend_events": total_events,
                "trend_events_captured": total_captured,
                "trend_capture_pct": round(100 * total_captured / total_events, 2) if total_events else None,
                "mean_trend_delay_min": weighted_avg("mean_trend_delay_min", "trend_events_captured"),
            })
    write_csv(OUT / "variant_summary.csv", summaries)
    start = datetime.fromtimestamp(eval_start/1000, timezone.utc).isoformat()
    end = datetime.fromtimestamp(eval_end/1000, timezone.utc).isoformat()
    baseline = [x for x in summaries if x["variant"] == "baseline"]
    report = [
        "# Scanner 4 — 100-market, 30-day walk-forward backtest",
        "",
        f"- Evaluation window (UTC): {start} through {end}",
        "- Warm-up: 10 days before the evaluation window.",
        "- Sample: 100 unique, most-liquid eligible Kraken Futures underlyings, one contract per underlying.",
        "- Data: Kraken Futures 1-minute trade candles, resampled in memory to 5m/15m/30m/1h/4h.",
        "- Raw candles are not written to disk or uploaded; only the report tables are retained.",
        "- Signals are evaluated only after closed 1-minute bars. No future candles are exposed to the signal engine.",
        "- Entry outcome: +1.5 ATR target versus -1 ATR stop within 12 hours; same-bar double hits are ambiguous and excluded.",
        "- Trend episode proxy: +2 ATR before -1 ATR within 12 hours on hourly bars; episodes are deduplicated within 12 hours.",
        "- Trend capture window: signal from 1 hour before through 3 hours after the defined trend episode.",
        "",
        "## Baseline comparison",
        "",
        "| Motor | Signals | Target before stop | Trend capture | Mean 12h MFE (ATR) | Mean 12h MAE (ATR) | Mean 12h return | Mean trend delay (min) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in baseline:
        report.append(f"| {row['motor']} | {row['signals']} | {row['target_before_stop_pct']}% | {row['trend_capture_pct']}% | {row['mean_mfe_12h_atr']} | {row['mean_mae_12h_atr']} | {row['mean_return_12h_pct']}% | {row['mean_trend_delay_min']} |")
    report += [
        "",
        "## Filter ablation",
        "",
        "Each row removes exactly one gate while keeping the other gates unchanged. Compare each variant only with the baseline of the same motor.",
        "",
        "| Motor | Variant | Signals | Target before stop | Trend capture | 12h MFE ATR | 12h MAE ATR | 12h return |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summaries:
        report.append(f"| {row['motor']} | {row['variant']} | {row['signals']} | {row['target_before_stop_pct']}% | {row['trend_capture_pct']}% | {row['mean_mfe_12h_atr']} | {row['mean_mae_12h_atr']} | {row['mean_return_12h_pct']}% |")
    report += [
        "",
        "## Interpretation limits",
        "",
        "This is a historical signal-quality comparison, not a live execution simulation. Fees, spread, funding, slippage, liquidation, and market impact are not included. The trend-event definition is an explicit research proxy, not an objective universal definition of trend.",
        "The sample is selected from currently active, liquid Futures underlyings and therefore has survivorship/liquidity-selection bias. Results do not establish future profitability.",
    ]
    (OUT / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print("BACKTEST_COMPLETE symbols=100 signals=" + str(len(all_signals)), flush=True)


if __name__ == "__main__":
    main()
