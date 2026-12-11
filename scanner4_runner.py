#!/usr/bin/env python3
"""Scanner 4 market adapter, basket builder, state persistence and Telegram reports.

The signal state machine is implemented only in scanner4_engine.py.  This
module reuses Scanner 3's Kraken transport/indicator/report primitives, never
its signal engine or run entry point.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import scanner as market
import scanner4_engine as engine

LOG = logging.getLogger("scanner4")
STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
STATE_KEY = "scanner4_live_v1"
WORKERS = max(2, min(12, int(os.getenv("SCAN_WORKERS", "8"))))
ALWAYS_WATCH_SYMBOLS = ("PF_XBTUSD", "PF_XAUTUSD")
TEHRAN = market.REPORT_TIMEZONE
TIMEFRAMES = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}
TF_KEYS = {"1m":"c1m","5m":"c5","15m":"c15","30m":"c30","1h":"c1h","4h":"c4h","1d":"c1d"}
TG = requests.Session()
_CACHE_LOCK = threading.Lock()
CANDLE_CACHE: dict[tuple[str, str], tuple[int, list[Any]]] = {}
_CYCLE_LOCK = threading.Lock()


def _serialize_cycle(function):
    def wrapped(*args, **kwargs):
        with _CYCLE_LOCK:
            return function(*args, **kwargs)
    return wrapped


def _fetch_cached_candles(symbol: str, timeframe: str, interval_ms: int):
    key = (symbol, timeframe)
    now_ms = int(time.time() * 1000)
    with _CACHE_LOCK:
        cached = CANDLE_CACHE.get(key)
    if cached:
        refresh_at, candles = cached
        if candles and now_ms < refresh_at and not market.candle_is_stale(candles[-1], interval_ms, now_ms):
            return candles
    candles = market.fetch_candles(symbol, timeframe, interval_ms)
    if candles:
        # A candle with open time T is followed by the next fully closed bar at T+2*interval.
        refresh_at = int(candles[-1].time) + 2 * interval_ms
        with _CACHE_LOCK:
            CANDLE_CACHE[key] = (refresh_at, candles)
    return candles


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": 5,
        STATE_KEY: {
            "scanner4_version": 3,
            "basket_rebuild_hour_utc": None,
            "futures_basket": [],
            "spot_basket": [],
            "movers_basket": [],
            "volume_growth_basket": [],
            "basket_schema_version": 2,
            "basket_metrics": {},
            "always_watch_status": {},
            "last_always_watch_status_report_hour_utc": None,
            "removed_until_rebuild": [],
            "removed_memberships_until_rebuild": [],
            "candidates": {},
            "signal_cooldowns_until_ms": {},
            "post_smc_macd_monitors": {},
            "post_smc_macd_event_keys": [],
            "daily_signal_history": [],
            "pending_signal_delivery": [],
            "daily_signal_history_date_tehran": None,
            "last_cycle_filter_rejections": {},
            "last_cycle_filter_rejections_at_ms": None,
            "report_date_tehran": None,
            "report_counter_tehran": 0,
            "initial_status_report_sent": False,
        },
    }


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return _default_state()
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read {STATE_PATH}: {exc}") from exc
    if not isinstance(state, dict):
        raise RuntimeError("state.json must contain a JSON object")
    state["schema_version"] = 5
    data = state.setdefault(STATE_KEY, {})
    defaults = _default_state()[STATE_KEY]
    for key, value in defaults.items():
        data.setdefault(key, value)
    for key in ("futures_basket", "spot_basket", "movers_basket", "volume_growth_basket", "removed_until_rebuild", "removed_memberships_until_rebuild", "daily_signal_history", "pending_signal_delivery", "post_smc_macd_event_keys"):
        if not isinstance(data.get(key), list):
            data[key] = []
    for key in ("basket_metrics", "candidates", "last_cycle_filter_rejections", "always_watch_status", "signal_cooldowns_until_ms", "post_smc_macd_monitors"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    # Candidate states from the pre-window state machine are incompatible
    # with the per-motor four-candle trigger window. Preserve cooldowns only
    # when already using the immediately preceding three-motor schema.
    version = int(data.get("scanner4_version", 1) or 1)
    if version != 3:
        data["candidates"] = {}
        if version < 2:
            data["signal_cooldowns_until_ms"] = {}
        data["scanner4_version"] = 3
        data["initial_status_report_sent"] = False
        data["last_always_watch_status_report_hour_utc"] = None
    return state


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Merge a concurrent daily-clear request before writing the scanner snapshot.
    lock_path = STATE_PATH.with_suffix(".lock")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    with lock_path.open("a+", encoding="utf-8") as lock:
        if fcntl:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                persisted = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                persisted = {}
            old = persisted.get(STATE_KEY, {}) if isinstance(persisted, dict) else {}
            current = state.setdefault(STATE_KEY, {})
            old_generation = int(old.get("daily_reset_generation", 0) or 0)
            local_generation = int(current.get("daily_reset_generation", 0) or 0)
            if old_generation > local_generation:
                current["daily_reset_generation"] = old_generation
                current["daily_signal_history"] = []
                current["daily_signal_history_date_tehran"] = datetime.now(TEHRAN).date().isoformat()
            # Preserve a Telegram basket-removal click that races an active scan.
            # A new hourly basket generation intentionally clears the old removals.
            old_hour = old.get("basket_rebuild_hour_utc")
            current_hour = current.get("basket_rebuild_hour_utc")
            if old_hour == current_hour:
                removed = set(old.get("removed_until_rebuild", []) or []) | set(current.get("removed_until_rebuild", []) or [])
                current["removed_until_rebuild"] = sorted(removed)
                for symbol in removed:
                    prefix = str(symbol) + "|"
                    for key in list(current.setdefault("candidates", {})):
                        if key.startswith(prefix):
                            current["candidates"].pop(key, None)
                    for key in list(current.setdefault("signal_cooldowns_until_ms", {})):
                        if key.startswith(prefix):
                            current["signal_cooldowns_until_ms"].pop(key, None)
                old_memberships = set(old.get("removed_memberships_until_rebuild", []) or [])
                local_memberships = set(current.get("removed_memberships_until_rebuild", []) or [])
                # If the persisted state has a deletion the running cycle has not seen,
                # retain the already-replaced persisted basket lists.
                if old_memberships - local_memberships:
                    for basket_key in ("futures_basket", "spot_basket", "movers_basket", "volume_growth_basket"):
                        if basket_key in old:
                            current[basket_key] = old[basket_key]
                removed_memberships = old_memberships | local_memberships
                current["removed_memberships_until_rebuild"] = sorted(removed_memberships)
                basket_id_to_key = {
                    "futures_adxer": "futures_basket",
                    "spot_adxer": "spot_basket",
                    "futures_movers": "movers_basket",
                    "futures_volume_growth": "volume_growth_basket",
                }
                for membership in removed_memberships:
                    try:
                        removed_basket_id, symbol = membership.split("|", 1)
                    except (AttributeError, ValueError):
                        continue
                    active_baskets = [
                        basket_id for basket_id, basket_key in basket_id_to_key.items()
                        if symbol in current.get(basket_key, [])
                        and f"{basket_id}|{symbol}" not in removed_memberships
                    ]
                    if active_baskets:
                        # Candidate state is global per symbol+motor+direction.
                        # If its original basket membership was removed, keep the
                        # candidate but attribute its eventual signal to a live basket.
                        replacement_basket = active_baskets[0]
                        for candidate_key, candidate in current.setdefault("candidates", {}).items():
                            if (candidate_key.startswith(symbol + "|")
                                    and isinstance(candidate, dict)
                                    and candidate.get("basket_id") == removed_basket_id):
                                candidate["basket_id"] = replacement_basket
                    else:
                        prefix = symbol + "|"
                        for key in list(current.setdefault("candidates", {})):
                            if key.startswith(prefix):
                                current["candidates"].pop(key, None)
                        for key in list(current.setdefault("signal_cooldowns_until_ms", {})):
                            if key.startswith(prefix):
                                current["signal_cooldowns_until_ms"].pop(key, None)
            fd, temp_name = tempfile.mkstemp(prefix="scanner4-state-", suffix=".tmp", dir=str(STATE_PATH.parent))
            os.close(fd)
            temp = Path(temp_name)
            temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temp.replace(STATE_PATH)
        finally:
            if fcntl:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def clear_daily_signals() -> int:
    state = load_state()
    data = state[STATE_KEY]
    count = len(data.get("daily_signal_history", []))
    data["daily_signal_history"] = []
    data["daily_signal_history_date_tehran"] = datetime.now(TEHRAN).date().isoformat()
    data["daily_reset_generation"] = int(data.get("daily_reset_generation", 0) or 0) + 1
    save_state(state)
    return count


def _asset_key(symbol: str, pair: str | None = None) -> str:
    raw = str(pair or "").upper().strip()
    if "/" in raw:
        base = raw.split("/", 1)[0]
    elif ":" in raw:
        base = raw.split(":", 1)[0]
    else:
        raw = str(symbol).upper().replace("SPOT:", "")
        for prefix in ("PF_", "PI_", "FI_", "FF_"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
        base = raw.split("/", 1)[0] if "/" in raw else raw
        if "_" in base and len(base.rsplit("_", 1)[1]) == 6 and base.rsplit("_", 1)[1].isdigit():
            base = base.rsplit("_", 1)[0]
        for quote in ("USDT", "USDC", "USD", "EUR", "GBP"):
            if base.endswith(quote) and len(base) > len(quote):
                base = base[:-len(quote)]
                break
    base = base.replace("XBT", "BTC")
    return base or str(symbol).upper()


def _metric_asset_key(symbol: str, metrics: dict[str, dict[str, Any]]) -> str:
    item = metrics.get(symbol, {})
    return str(item.get("asset_key") or _asset_key(symbol)).upper()


def _closed_dicts(candles) -> list[dict[str, Any]]:
    return [{"time": int(c.time), "open": float(c.open), "high": float(c.high),
             "low": float(c.low), "close": float(c.close), "volume": float(c.volume)}
            for c in candles]


def _daily_rank_one(symbol: str, market_type: str, asset_key: str):
    """Build daily ranking fields without making them a prerequisite for movers."""
    result: dict[str, Any] = {
        "market_type": market_type, "asset_key": asset_key,
        "adx_1d": None, "er_1d": None, "daily_score": None,
        "change1d": None, "change7d": None,
    }
    try:
        candles = _fetch_cached_candles(symbol, "1d", TIMEFRAMES["1d"])
        if len(candles) >= 2 and not market.candle_is_stale(candles[-1], TIMEFRAMES["1d"]):
            result["change1d"] = round((candles[-1].close / candles[-2].close - 1) * 100, 2) if candles[-2].close else None
            if len(candles) >= 8 and candles[-8].close:
                result["change7d"] = round((candles[-1].close / candles[-8].close - 1) * 100, 2)
        if len(candles) >= 35 and not market.candle_is_stale(candles[-1], TIMEFRAMES["1d"]):
            adx_series = market.adx_values(candles, 14)
            adx = adx_series[-1] if adx_series else None
            er = market._daily_efficiency_ratio(candles, 14)
            if adx is not None and er is not None and math.isfinite(float(adx)) and math.isfinite(float(er)):
                result.update({
                    "adx_1d": round(float(adx), 2),
                    "er_1d": round(float(er), 3),
                    "daily_score": round(float(market._daily_strength_score(float(adx), float(er))), 2),
                })
    except Exception as exc:
        LOG.debug("Daily ADX/ER unavailable for %s: %s", symbol, exc)
    return symbol, result


def _rolling_24h_change(candles, now_ms: int | None = None) -> float | None:
    """Close-to-close rolling 24h change from 25 consecutive CLOSED 1h candles."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    interval = TIMEFRAMES["1h"]
    closed = [c for c in candles if int(c.time) + interval <= now_ms]
    if len(closed) < 25:
        return None
    window = closed[-25:]
    if any(int(b.time) - int(a.time) != interval for a, b in zip(window, window[1:])):
        return None
    baseline, latest = window[0], window[-1]
    if float(baseline.close) <= 0:
        return None
    return round((float(latest.close) / float(baseline.close) - 1.0) * 100.0, 2)


def _rolling_24h_volume_growth(candles, now_ms: int | None = None) -> float | None:
    """Percent growth in total traded volume: latest closed 24h vs prior closed 24h."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    interval = TIMEFRAMES["1h"]
    closed = [c for c in candles if int(c.time) + interval <= now_ms]
    if len(closed) < 48:
        return None
    window = closed[-48:]
    if any(int(b.time) - int(a.time) != interval for a, b in zip(window, window[1:])):
        return None
    try:
        volumes = [float(c.volume) for c in window]
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if any(not math.isfinite(v) or v < 0 for v in volumes):
        return None
    previous, latest = sum(volumes[:24]), sum(volumes[24:])
    if previous <= 0:
        return None
    return round((latest / previous - 1.0) * 100.0, 2)


def _refresh_futures_24h_changes(metrics: dict[str, dict[str, Any]], future_meta: dict[str, str]) -> None:
    """Refresh rolling price and volume comparisons on each UTC-hour basket rebuild."""
    def fetch_one(symbol: str):
        try:
            candles = _fetch_cached_candles(symbol, "1h", TIMEFRAMES["1h"])
            return symbol, _rolling_24h_change(candles), _rolling_24h_volume_growth(candles)
        except Exception as exc:
            LOG.warning("Rolling 24h price/volume metrics unavailable for %s: %s", symbol, exc)
            return symbol, None, None
    with ThreadPoolExecutor(max_workers=min(WORKERS, 8)) as pool:
        jobs = [pool.submit(fetch_one, symbol) for symbol in future_meta]
        for future in as_completed(jobs):
            symbol, change, volume_growth = future.result()
            item = metrics.setdefault(symbol, {"market_type": "FUTURES", "asset_key": future_meta[symbol]})
            item["market_type"] = "FUTURES"
            item["asset_key"] = future_meta[symbol]
            item["change24h"] = change
            item["volume_change24h"] = volume_growth
            item["change24h_updated_at_ms"] = int(time.time() * 1000)


def _unique_market_movers(metrics: dict[str, dict[str, Any]], positive: bool) -> list[dict[str, Any]]:
    """Best rolling-24h mover per Futures underlying; independent of ADX/ER."""
    grouped: dict[str, dict[str, Any]] = {}
    for symbol, item in metrics.items():
        if item.get("market_type") != "FUTURES":
            continue
        try:
            change = float(item.get("change24h"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(change) or change == 0:
            continue
        asset = str(item.get("asset_key") or _asset_key(symbol)).upper()
        candidate = {**item, "asset_key": asset, "symbol": symbol, "change24h": change}
        previous = grouped.get(asset)
        if previous is None or abs(change) > abs(float(previous["change24h"])):
            grouped[asset] = candidate
    return [item for item in grouped.values()
            if (float(item["change24h"]) > 0 if positive else float(item["change24h"]) < 0)]

def _unique_market_volume_growth(metrics: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Best positive 24h volume-growth contract per Futures underlying."""
    grouped: dict[str, dict[str, Any]] = {}
    for symbol, item in metrics.items():
        if item.get("market_type") != "FUTURES":
            continue
        try:
            growth = float(item.get("volume_change24h"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(growth) or growth <= 0:
            continue
        asset = str(item.get("asset_key") or _asset_key(symbol)).upper()
        candidate = {**item, "asset_key": asset, "symbol": symbol, "volume_change24h": growth}
        previous = grouped.get(asset)
        if previous is None or growth > float(previous["volume_change24h"]):
            grouped[asset] = candidate
    return sorted(grouped.values(), key=lambda x: (-float(x["volume_change24h"]), x["asset_key"], x["symbol"]))


def _unique_market_rank(metrics: dict[str, dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    grouped = {}
    for symbol, item in metrics.items():
        if item.get("market_type") != kind or item.get("daily_score") is None:
            continue
        asset = str(item.get("asset_key") or symbol).upper()
        previous = grouped.get(asset)
        if previous is None or (float(item["daily_score"]), symbol) > (float(previous["daily_score"]), previous["symbol"]):
            grouped[asset] = {**item, "asset_key": asset, "symbol": symbol}
    return sorted(grouped.values(), key=lambda x: (-float(x["daily_score"]), x["asset_key"], x["symbol"]))


def select_baskets(metrics: dict[str, dict[str, Any]]) -> tuple[list[str], list[str], list[str], list[str]]:
    """Build ADX/ER baskets, price movers, and Futures 24h volume-growth basket."""
    futures_ranked = _unique_market_rank(metrics, "FUTURES")
    spot_ranked = _unique_market_rank(metrics, "SPOT")
    futures_selected = futures_ranked[:20]
    futures_assets = {x["asset_key"] for x in futures_selected}
    # Basket 2 excludes every underlying asset already present in Basket 1.
    spot_selected = [x for x in spot_ranked if x["asset_key"] not in futures_assets][:20]
    gainers = sorted(_unique_market_movers(metrics, positive=True),
                     key=lambda x: (-float(x["change24h"]), x["asset_key"], x["symbol"]))[:10]
    losers = sorted(_unique_market_movers(metrics, positive=False),
                    key=lambda x: (float(x["change24h"]), x["asset_key"], x["symbol"]))[:10]
    for rank, item in enumerate(gainers, 1):
        metrics[item["symbol"]]["movers_rank"] = rank
        metrics[item["symbol"]]["movers_side"] = "TOP_GAINER"
    for rank, item in enumerate(losers, 1):
        metrics[item["symbol"]]["movers_rank"] = rank
        metrics[item["symbol"]]["movers_side"] = "TOP_LOSER"
    volume_growth = _unique_market_volume_growth(metrics)[:10]
    for rank, item in enumerate(volume_growth, 1):
        metrics[item["symbol"]]["volume_growth_rank"] = rank
    return ([x["symbol"] for x in futures_selected],
            [x["symbol"] for x in spot_selected],
            [x["symbol"] for x in gainers + losers],
            [x["symbol"] for x in volume_growth])


def build_baskets(cached_metrics: dict[str, dict[str, Any]] | None = None,
                  refresh_daily: bool = True) -> tuple[list[str], list[str], list[str], list[str], dict[str, dict[str, Any]]]:
    futures = market.get_instruments()
    spot = market.get_spot_instruments()
    future_tickers = market.get_tickers()
    spot_tickers = market.get_spot_tickers(spot)
    future_meta = {}
    spot_meta = {}
    for item in futures:
        symbol = str(item.get("symbol", "")).upper()
        if symbol:
            pair = str((future_tickers.get(symbol) or {}).get("pair") or item.get("pair") or "")
            future_meta[symbol] = _asset_key(symbol, pair)
    for item in spot:
        symbol = str(item.get("symbol", "")).upper()
        if symbol:
            ticker = spot_tickers.get(symbol) or {}
            pair = str(ticker.get("pair") or item.get("pair") or "")
            spot_meta[symbol] = _asset_key(symbol, pair)

    tasks = []
    active_meta = {}
    for symbol, asset in future_meta.items():
        active_meta[symbol] = ("FUTURES", asset)
    for symbol, asset in spot_meta.items():
        active_meta[symbol] = ("SPOT", asset)
    cached_metrics = cached_metrics if isinstance(cached_metrics, dict) else {}
    metrics = {symbol: dict(cached_metrics[symbol]) for symbol in active_meta
               if not refresh_daily and symbol in cached_metrics}
    for symbol, (kind, asset) in active_meta.items():
        if refresh_daily or symbol not in metrics:
            tasks.append((symbol, kind, asset))
    with ThreadPoolExecutor(max_workers=min(4, WORKERS)) as pool:
        jobs = [pool.submit(_daily_rank_one, symbol, kind, asset) for symbol, kind, asset in tasks]
        for future in as_completed(jobs):
            try:
                symbol, value = future.result()
                if value:
                    metrics[symbol] = value
            except Exception:
                LOG.exception("Daily ADX/ER worker failed")

    _refresh_futures_24h_changes(metrics, future_meta)
    futures_basket, spot_basket, movers_basket, volume_growth_basket = select_baskets(metrics)
    # Expose rank/total consistently for all eligible symbols in each market.
    for kind in ("FUTURES", "SPOT"):
        ranked = _unique_market_rank(metrics, kind)
        positions = {x["asset_key"]: (i, len(ranked)) for i, x in enumerate(ranked, 1)}
        for symbol, item in metrics.items():
            if item["market_type"] == kind:
                item["daily_rank"], item["daily_rank_total"] = positions.get(item["asset_key"], (None, len(ranked)))
    LOG.info("Scanner 4 baskets built: futures=%d/20 spot=%d/20 price_movers=%d/20 volume_growth=%d/10 metrics=%d",
             len(futures_basket), len(spot_basket), len(movers_basket), len(volume_growth_basket), len(metrics))
    return futures_basket, spot_basket, movers_basket, volume_growth_basket, metrics


def _market_metrics(symbol: str, daily: list, hourly: list) -> dict[str, Any]:
    daily_change = ((daily[-1].close / daily[-2].close - 1) * 100) if len(daily) >= 2 and daily[-2].close else None
    weekly_change = ((daily[-1].close / daily[-8].close - 1) * 100) if len(daily) >= 8 and daily[-8].close else None
    hourly_change = ((hourly[-1].close / hourly[-2].close - 1) * 100) if len(hourly) >= 2 and hourly[-2].close else None
    return {"change1d": daily_change, "change7d": weekly_change, "change1h": hourly_change}


def _get_symbol_bundle(symbol: str):
    bundle = {}
    errors = []
    for tf, interval in TIMEFRAMES.items():
        try:
            candles = _fetch_cached_candles(symbol, tf, interval)
            if not candles:
                errors.append(tf + ":empty")
                continue
            if market.candle_is_stale(candles[-1], interval):
                errors.append(tf + ":stale")
                continue
            bundle[TF_KEYS[tf]] = candles
        except Exception as exc:
            errors.append(tf + ":" + str(exc)[:100])
    if len(bundle.get("c1m", [])) < 45 or len(bundle.get("c5", [])) < 40 or len(bundle.get("c15", [])) < 202 or len(bundle.get("c30", [])) < 40:
        return symbol, None, "insufficient_history:" + ",".join(errors)
    for tf in ("c1h", "c4h", "c1d"):
        if len(bundle.get(tf, [])) < 40:
            return symbol, None, "insufficient_history:" + tf
    return symbol, bundle, "ok" if not errors else "partial:" + ",".join(errors)


def _line(candles) -> list[float | None]:
    return engine.impulse_macd_histogram_endpoints(_closed_dicts(candles))


def _latest_histogram_slope(line):
    values = list(line)
    if len(values) < 2 or values[-1] is None or values[-2] is None:
        return None
    slopes = engine.slope_values(values)
    return slopes[-1] if slopes else None


def _slope_label(value):
    if value is None:
        return "N/A"
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return "N/A"
    return "مثبت" if number > 0 else "منفی" if number < 0 else "خنثی"


def _history_add(data: dict[str, Any], signals: list[dict[str, Any]], today: str) -> None:
    history = data.get("daily_signal_history")
    if not isinstance(history, list):
        history = []
    known = {(x.get("symbol"), x.get("direction"), int(x.get("signal_time_ms", 0) or 0),
               x.get("basket_id"), x.get("motor_id"))
              for x in history if isinstance(x, dict)}
    for item in signals:
        stamp = int(item["confirmed_at"])
        signal_day = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).astimezone(TEHRAN).date().isoformat()
        if signal_day != today:
            LOG.warning("Signal timestamp does not belong to today's Tehran date; not relabeling: %s", item)
            continue
        row = {"symbol": item["symbol"], "direction": item["direction"],
               "signal_time_ms": stamp, "signal_price": item["signal_price"],
               "basket_id": item.get("basket_id"), "motor_id": item.get("motor_id"),
               "trigger_bar_time_ms": item.get("trigger_bar_time_ms"),
               "trigger_confirmed_at_ms": item.get("trigger_confirmed_at_ms"),
               "smc_confirmed_at_ms": item.get("smc_confirmed_at_ms"),
               "five_minute_confirmed_at_ms": item.get("five_minute_confirmed_at_ms"),
               "one_minute_confirmed_at_ms": item.get("one_minute_confirmed_at_ms"),
               "histogram_endpoint_slopes": item.get("histogram_endpoint_slopes", {})}
        key = (row["symbol"], row["direction"], stamp, row["basket_id"], row["motor_id"])
        if key not in known:
            history.append(row)
            known.add(key)
    data["daily_signal_history"] = history


def _local_time(stamp):
    try:
        if stamp is None:
            return "N/A"
        return datetime.fromtimestamp(int(stamp) / 1000, tz=timezone.utc).astimezone(TEHRAN).strftime("%H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        return "N/A"


def _fmt(value, suffix="%"):
    try:
        return f"{float(value):+.2f}{suffix}" if value is not None and math.isfinite(float(value)) else "N/A"
    except (TypeError, ValueError, OverflowError):
        return "N/A"


def _circle(value):
    try:
        n = float(value)
        return "🟢" if n > 0 else "🔴" if n < 0 else "⚪"
    except (TypeError, ValueError):
        return "⚪"

def _indicator_circle(value):
    normalized = str(value or "").strip().upper().replace(" ", "_")
    if normalized in ("BUY", "STRONG_BUY", "BULLISH", "UP", "POSITIVE"):
        return "🟢"
    if normalized in ("SELL", "STRONG_SELL", "BEARISH", "DOWN", "NEGATIVE"):
        return "🔴"
    return "⚪"


def _indicator_rows(ratings: dict[str, Any], impulse: dict[str, Any]) -> list[str]:
    tfs = ("5m", "15m", "30m", "1h", "4h", "1d")
    rating_row = "Technical Ratings (5m→1d): " + " | ".join(
        f"{tf}: {_indicator_circle(ratings.get(tf))}" for tf in tfs)
    macd_row = "Impulse MD/Signal (نمایشی؛ معیار شیب نیست) (5m→1d): " + " | ".join(
        f"{tf}: {_indicator_circle(impulse.get(tf))}" for tf in tfs)
    return [rating_row, macd_row]


def _motor_label(motor_id: str | None) -> str:
    if motor_id == "motor1":
        return "موتور ۱ | تریگر ۱ساعته، پنجره ۴ کندلی + هم‌جهتی ۴ساعته"
    if motor_id == "motor2":
        return "موتور ۲ | تریگر ۳۰دقیقه، پنجره ۴ کندلی + هم‌جهتی ۱ساعته و ۴ساعته"
    if motor_id == "motor3":
        return "موتور ۳ | تریگر ۱۵دقیقه، پنجره ۴ کندلی + هم‌جهتی ۳۰دقیقه، ۱ساعته و ۴ساعته"
    if motor_id == "post_smc_macd5":
        return "موتور مستقل پس از گزارش موتور ۱ | تغییر رنگ هیستوگرام ۵دقیقه"
    return "موتور نامشخص"


def _basket_label(basket_id: str | None) -> str:
    return {
        "futures_adxer": "سبد ۱ | فیوچرز ADX+ER",
        "spot_adxer": "سبد ۲ | اسپات ADX+ER",
        "futures_movers": "سبد ۳ | رشد/افت قیمت ۲۴ساعته",
        "futures_volume_growth": "سبد ۴ | رشد حجم ۲۴ساعته فیوچرز",
        "always_watch": "پایش دائمی BTC/طلا",
    }.get(basket_id, "سبد نامشخص")


def _basket_text(data: dict[str, Any], removed: set[str]) -> tuple[str, list[list[dict[str, str]]]]:
    futures = list(data.get("futures_basket", []))
    spot = list(data.get("spot_basket", []))
    movers = list(data.get("movers_basket", []))
    volume_growth = list(data.get("volume_growth_basket", []))
    metrics = data.get("basket_metrics", {})
    lines = ["🧺 سبدهای فعال Scanner 4",
             f"سبد ۱ فیوچرز ADX+ER: {len(futures)}/20",
             f"سبد ۲ اسپات ADX+ER: {len(spot)}/20",
             f"سبد ۳ فیوچرز رشد/افت قیمت ۲۴ساعته: {len(movers)}/20",
             f"سبد ۴ فیوچرز رشد حجم ۲۴ساعته: {len(volume_growth)}/10"]
    keyboard = []
    for basket_id, market_name, symbols in (("futures_adxer", "سبد ۱ | FUTURES ADX+ER", futures),
                                           ("spot_adxer", "سبد ۲ | SPOT ADX+ER", spot),
                                           ("futures_movers", "سبد ۳ | FUTURES PRICE MOVERS", movers),
                                           ("futures_volume_growth", "سبد ۴ | FUTURES VOLUME GROWTH", volume_growth)):
        lines.append("")
        lines.append("━━ " + market_name + " ━━")
        for symbol in symbols:
            m = metrics.get(symbol, {})
            is_movers = market_name.startswith("سبد ۳")
            is_volume_growth = basket_id == "futures_volume_growth"
            rank_label = (f"رتبه رشد/افت {m.get('movers_rank')}/10 {m.get('movers_side')}"
                          if is_movers else
                          f"رتبه رشد حجم {m.get('volume_growth_rank','N/A')}/10 | رشد حجم ۲۴h {_fmt(m.get('volume_change24h'))}"
                          if is_volume_growth else
                          f"رتبه ADX/ER {m.get('daily_rank','N/A')}/{m.get('daily_rank_total','N/A')}")
            movement_label = (f"24h price {_fmt(m.get('change24h'))}" if is_movers else
                              f"24h volume {_fmt(m.get('volume_change24h'))}" if is_volume_growth else
                              f"1d {_fmt(m.get('change1d'))}")
            lines.append(f"{_circle(m.get('change7d'))} {symbol} | روند روزانه: {m.get('daily_direction','N/A')} | 7d {_fmt(m.get('change7d'))} | {movement_label} | 1h {_fmt(m.get('change1h'))} | ADX {m.get('adx_1d','N/A')} ER {m.get('er_1d','N/A')} | {rank_label}")
            callback = f"scanner4_remove:{basket_id}:{symbol}"
            keyboard.append([{"text": "🗑 " + symbol[:28], "callback_data": callback}])
    return "\n".join(lines), keyboard


def _telegram_post(method: str, payload: dict[str, Any], files=None, timeout=30):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        LOG.warning("Telegram secrets are not configured; report not delivered.")
        return None
    url = f"https://api.telegram.org/bot{token}/{method}"
    response = TG.post(url, data=payload, files=files, timeout=timeout)
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} rejected request: {result}")
    return result.get("result")


def _send_text(text: str, reply_markup: dict | None = None) -> bool:
    chunks = []
    current = ""
    for line in text.splitlines():
        candidate = current + ("\n" if current else "") + line
        if len(candidate) > 3900 and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    try:
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
                       "text": chunk, "disable_web_page_preview": "true"}
            if i == 0 and reply_markup:
                payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
            if _telegram_post("sendMessage", payload) is None:
                return False
        return bool(chunks)
    except Exception:
        LOG.exception("Scanner 4 Telegram text delivery failed")
        return False


def send_control_panel():
    return _send_text("🎛 کنترل پنل اسکنر ۴", {
        "inline_keyboard": [
            [{"text": "▶ START SCAN", "callback_data": "scanner4_start"},
             {"text": "■ STOP SCAN", "callback_data": "scanner4_stop"}],
            [{"text": "📋 MANUAL REPORT", "callback_data": "scanner4_manual_report"}],
            [{"text": "🧺 لیست ارزها", "callback_data": "scanner4_basket_list"}],
            [{"text": "🗑 حذف سیگنال های روزانه", "callback_data": "scanner4_clear_daily_signals"}],
        ]
    })


def _report_number(data):
    today = datetime.now(TEHRAN).date().isoformat()
    number = int(data.get("report_counter_tehran", 0) or 0) + 1 if data.get("report_date_tehran") == today else 1
    data["report_date_tehran"] = today
    data["report_counter_tehran"] = number
    return today, number


def _always_watch_status_text(data: dict[str, Any], signals: list[dict[str, Any]] | None = None) -> str:
    status = data.get("always_watch_status", {})
    lines = ["━━ وضعیت دائمی بیت‌کوین و طلا ━━"]
    labels = {"PF_XBTUSD": "BTC (بیت‌کوین)", "PF_XAUTUSD": "XAUT (طلا)"}
    signal_by_asset = {
        _asset_key(item.get("symbol", "")): item
        for item in (signals or [])
        if item.get("motor_id") in ("motor1", "motor2", "motor3")
        and _asset_key(item.get("symbol", "")) in ("BTC", "XAUT")
    }
    for symbol in ("PF_XBTUSD", "PF_XAUTUSD"):
        item = status.get(symbol, {})
        if not item:
            lines.append(f"{labels[symbol]} | دادهٔ وضعیت هنوز دریافت نشده")
            continue
        if item.get("error"):
            lines.append(f"{labels[symbol]} | دریافت داده ناموفق: {item['error']}")
            continue
        direction = item.get("direction") or "بدون جهت روزانه"
        lines.append(f"{labels[symbol]} | قیمت: {market._format_price(item.get('price'))} | جهت روزانه: {direction} | 7d: {_fmt(item.get('change7d'))} | 1d: {_fmt(item.get('change1d'))} | 1h: {_fmt(item.get('change1h'))}")
        lines.extend(_indicator_rows(item.get("report_technical_ratings", {}),
                                     item.get("report_impulse_macd", {})))
        lines.extend(_momentum_color_rows(item))
        signal = signal_by_asset.get(_asset_key(symbol))
        if signal:
            lines.append(
                f"سیگنال نهایی: {signal.get('direction', 'N/A')} | "
                f"{_motor_label(signal.get('motor_id'))} | {_basket_label(signal.get('basket_id'))} | "
                f"قیمت صدور: {market._format_price(signal.get('signal_price'))}"
            )
            lines.append(
                "زمان‌ها (تهران): "
                f"تریگر {_local_time(signal.get('trigger_confirmed_at_ms'))} | "
                f"شکست SMC {_local_time(signal.get('smc_confirmed_at_ms'))} | "
                f"تأیید ۵m {_local_time(signal.get('five_minute_confirmed_at_ms'))} | "
                f"تأیید نهایی ۱m {_local_time(signal.get('one_minute_confirmed_at_ms', signal.get('confirmed_at')))}"
            )
            ob = signal.get("smc_order_block", {})
            lines.append(f"SMC: {ob.get('ob_kind','N/A')} | OB [{ob.get('ob_low','N/A')} .. {ob.get('ob_high','N/A')}]")
    return "\n".join(lines)


def _signal_text(signals: list[dict[str, Any]], data: dict[str, Any], manual=False) -> str:
    today, number = _report_number(data)
    lines = [
        f"🔷 𝗥𝗘𝗣𝗢𝗥𝗧 #{str(number).translate(str.maketrans('0123456789','𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵'))} | Scanner 4 | چهار سبد + سه موتور + موتور مستقل SMC/5m",
        "معیار شیب موتورهای اصلی: اتصال انتهای میله‌های هیستوگرام Impulse MACD (MD)؛ جهت شیب از تغییر مقدار MD بین کندل‌های بسته محاسبه می‌شود.",
        "موتور مستقل پس از گزارش موتور ۱: پنجره یک‌ساعته برای تغییر رنگ هیستوگرام SQZMOM پنج‌دقیقه؛ هر رویداد معتبر یک سیگنال جداگانه و بدون محدودیت تکرار.",
        "موتور ۱: تریگر ۱ساعته + هم‌جهتی ۴ساعته؛ موتور ۲: تریگر ۳۰دقیقه + هم‌جهتی ۱ساعته/۴ساعته؛ موتور ۳: تریگر ۱۵دقیقه + هم‌جهتی ۳۰دقیقه/۱ساعته/۴ساعته.",
        "مسیر مشترک: پس از تریگر، فقط شکست قیمت از باکس معتبر SMC در ۱۵دقیقه؛ سپس هم‌جهتی شیب ۵دقیقه حداکثر تا ۳۰ دقیقه؛ سپس تغییر شیب ۱دقیقه بدون محدودیت زمانی؛ بدون بازگشت به مراحل قبل.",
        f"تاریخ تهران: {today} | زمان: {datetime.now(TEHRAN).strftime('%H:%M:%S')}",
        "",
        _always_watch_status_text(data, signals),
    ]

    metrics_by_symbol = data.get("basket_metrics", {})

    def daily_change(item):
        changes = item.get("changes", {})
        value = changes.get("change1d") if isinstance(changes, dict) else None
        if value is None:
            value = metrics_by_symbol.get(item.get("symbol"), {}).get("change1d")
        try:
            number_value = float(value)
            return number_value if math.isfinite(number_value) else None
        except (TypeError, ValueError, OverflowError):
            return None

    # BTC and XAUT are reported above in fixed order; only altcoin SMC
    # breakouts remain in this list. Sort by signed 1d change, strongest first.
    altcoin_signals = [
        item for item in signals
        if item.get("motor_id") != "post_smc_macd5"
        and _asset_key(item.get("symbol", "")) not in ("BTC", "XAUT")
    ]
    altcoin_signals.sort(
        key=lambda item: (
            daily_change(item) is None,
            -(daily_change(item) if daily_change(item) is not None else 0.0),
            str(item.get("symbol", "")),
        )
    )

    lines.extend(["", "━━ آلت‌کوین‌های عبورکرده از باکس SMC | مرتب‌شده بر اساس تغییر روزانه ━━"])
    if not altcoin_signals:
        lines.append("در این چرخه آلت‌کوینی از باکس SMC عبور نکرده و سیگنال نهایی ندارد.")
    for item in altcoin_signals:
        direction = item["direction"]
        icon = "🟢" if direction == "BUY" else "🔴"
        symbol = item["symbol"]
        metrics = metrics_by_symbol.get(symbol, {})
        market_name = "SPOT" if str(symbol).startswith("SPOT:") else "FUTURES"
        motor_label = _motor_label(item.get("motor_id"))
        basket_label = _basket_label(item.get("basket_id"))
        lines.append(
            f"{icon} {symbol} | {direction} | {motor_label} | {basket_label} | "
            f"MARKET: {market_name} | قیمت صدور: {market._format_price(item.get('signal_price'))}"
        )

        # Technical Rating for this symbol is always printed before its SMC details.
        if not manual:
            lines.extend(_indicator_rows(
                item.get("report_technical_ratings", {}),
                item.get("report_impulse_macd", {}),
            ))
        lines.extend(_momentum_color_rows(item))

        changes = item.get("changes", {})
        if not isinstance(changes, dict):
            changes = {}
        change_1d = changes.get("change1d", metrics.get("change1d"))
        change_7d = changes.get("change7d", metrics.get("change7d"))
        change_1h = changes.get("change1h", metrics.get("change1h"))
        lines.append(f"تغییرات: 1d {_fmt(change_1d)} | 7d {_fmt(change_7d)} | 1h {_fmt(change_1h)}")

        if item.get("basket_id") == "futures_movers":
            rank_text = f"رتبه رشد/افت قیمت: {metrics.get('movers_rank','N/A')}/10 ({metrics.get('movers_side','N/A')}) | تغییر قیمت ۲۴ساعته: {_fmt(metrics.get('change24h'))}"
        elif item.get("basket_id") == "futures_volume_growth":
            rank_text = f"رتبه رشد حجم: {metrics.get('volume_growth_rank','N/A')}/10 | رشد حجم ۲۴ساعته در مقایسه با ۲۴ساعت قبل: {_fmt(metrics.get('volume_change24h'))}"
        elif item.get("basket_id") == "always_watch":
            rank_text = "پایش دائمی BTC/طلا؛ خارج از سهمیهٔ چهار سبد"
        else:
            rank_text = f"رتبه ADX/ER روزانه: {metrics.get('daily_rank','N/A')}/{metrics.get('daily_rank_total','N/A')} | ADX: {metrics.get('adx_1d','N/A')} | ER: {metrics.get('er_1d','N/A')} | امتیاز: {metrics.get('daily_score','N/A')}"
        lines.append(rank_text)

        lines.append(
            "زمان‌ها (تهران): "
            f"تریگر {_local_time(item.get('trigger_confirmed_at_ms'))} | "
            f"شکست SMC {_local_time(item.get('smc_confirmed_at_ms'))} | "
            f"تأیید ۵m {_local_time(item.get('five_minute_confirmed_at_ms'))} | "
            f"تأیید نهایی ۱m {_local_time(item.get('one_minute_confirmed_at_ms', item.get('confirmed_at')))}"
        )
        slope_values = item.get("histogram_endpoint_slopes", {})
        lines.append(
            "شیب خط اتصال انتهای هیستوگرام MD: "
            + " | ".join(
                f"{tf}: {_slope_label(slope_values.get(tf))}"
                for tf in ("1m", "5m", "15m", "30m", "1h", "4h")
            )
        )
        ob = item.get("smc_order_block", {})
        lines.append(
            f"SMC: {ob.get('ob_kind','N/A')} | OB [{ob.get('ob_low','N/A')} .. {ob.get('ob_high','N/A')}] | "
            "عبور قیمت با کندل بسته 15m"
        )
        transition = item.get("post_smc_color_transition")
        if transition:
            color_names = {
                "LIGHT_GREEN":"سبز روشن", "DARK_GREEN":"سبز تیره",
                "LIGHT_RED":"قرمز روشن", "DARK_RED":"قرمز تیره",
            }
            lines.append(
                "تغییر رنگ تأییدکننده 5m: "
                f"{color_names.get(transition.get('from'), 'N/A')} ← "
                f"{color_names.get(transition.get('to'), 'N/A')} | "
                f"زمان بسته‌شدن: {_local_time(transition.get('closed_at_ms'))}"
            )
        lines.append("")

    post_smc_signals = [item for item in signals if item.get("motor_id") == "post_smc_macd5"]
    if post_smc_signals:
        lines.extend(["", "━━ هشدارهای موتور مستقل پس از گزارش موتور ۱ | همه رویدادهای ۵m ━━"])
        color_names = {
            "LIGHT_GREEN":"سبز روشن", "DARK_GREEN":"سبز تیره",
            "LIGHT_RED":"قرمز روشن", "DARK_RED":"قرمز تیره",
        }
        for item in post_smc_signals:
            icon = "🟢" if item.get("direction") == "BUY" else "🔴"
            symbol = item.get("symbol", "N/A")
            changes = item.get("changes", {}) or {}
            ob = item.get("smc_order_block", {}) or {}
            transition = item.get("post_smc_color_transition", {}) or {}
            lines.append(
                f"{icon} {symbol} | {item.get('direction')} | قیمت بسته‌شدن ۵m: "
                f"{market._format_price(item.get('signal_price'))} | "
                f"زمان: {_local_time(item.get('confirmed_at'))}"
            )
            lines.extend(_indicator_rows(
                item.get("report_technical_ratings", {}),
                item.get("report_impulse_macd", {}),
            ))
            lines.extend(_momentum_color_rows(item))
            lines.append(
                f"تغییرات زنده: 1d {_fmt(changes.get('change1d'))} | "
                f"7d {_fmt(changes.get('change7d'))} | 1h {_fmt(changes.get('change1h'))}"
            )
            lines.append(
                f"SMC: {'سبز' if item.get('direction') == 'BUY' else 'قرمز'} | "
                f"Internal OB [{ob.get('ob_low', 'N/A')} .. {ob.get('ob_high', 'N/A')}]"
            )
            lines.append(
                "تغییر رنگ هیستوگرام ۵m: "
                f"{color_names.get(transition.get('from'), 'N/A')} → "
                f"{color_names.get(transition.get('to'), 'N/A')} | "
                "پنجره پایش: ۶۰ دقیقه پس از ارسال گزارش موتور ۱"
            )
            lines.append("")

    removed = set(data.get("removed_until_rebuild", []))
    lines.append(f"سبد ۱ Futures ADX+ER: {len(data.get('futures_basket', []))}/20 | سبد ۲ Spot ADX+ER: {len(data.get('spot_basket', []))}/20 | سبد ۳ Futures Price Movers: {len(data.get('movers_basket', []))}/20 | سبد ۴ Futures Volume Growth: {len(data.get('volume_growth_basket', []))}/10")
    active_memberships = sum(1 for key in ("futures_basket","spot_basket","movers_basket","volume_growth_basket")
                             for symbol in data.get(key, []) if symbol not in removed)
    lines.append(f"تعداد اعضای فعال با احتساب هم‌پوشانی: {active_memberships}")
    return "\n".join(lines)

def _manual_report_text(data: dict[str, Any]) -> str:
    today = datetime.now(TEHRAN).date().isoformat()
    history = data.get("daily_signal_history", [])
    if data.get("daily_signal_history_date_tehran") != today:
        history = []
    symbols = sorted({str(x.get("symbol", "")).upper() for x in history if isinstance(x, dict)})
    prices = {}
    for symbol in symbols:
        try:
            candles = _fetch_cached_candles(symbol, "1m", TIMEFRAMES["1m"])
            prices[symbol] = candles[-1].close if candles and not market.candle_is_stale(candles[-1], TIMEFRAMES["1m"]) else None
        except Exception:
            prices[symbol] = None
    counts = data.get("last_cycle_filter_rejections", {})
    checked = data.get("last_cycle_filter_rejections_at_ms")
    try:
        checked_label = datetime.fromtimestamp(checked / 1000, tz=timezone.utc).astimezone(TEHRAN).strftime("%Y-%m-%d %H:%M:%S") if checked else "هنوز چرخه‌ای ثبت نشده"
    except Exception:
        checked_label = "نامشخص"
    lines = [
        "📋 گزارش دستی Scanner 4", f"تاریخ گزارش (تهران): {today}",
        f"زمان آخرین چرخه اسکن: {checked_label}", "",
        "📊 آمار چرخه و فیلترها",
    ]
    lines.extend(f"{key}: {value}" for key, value in sorted(counts.items()))
    lines.extend(["", _always_watch_status_text(data),
                  f"سیگنال‌های منتظر ارسال تلگرام: {len(data.get('pending_signal_delivery', []))}",
                  "", "━━ سیگنال‌های روزانه ━━"])
    valid_history = []
    for row in history:
        if not isinstance(row, dict):
            continue
        try:
            stamp = int(row.get("signal_time_ms", row.get("confirmed_at", 0)) or 0)
            if stamp > 0:
                valid_history.append(row)
        except (TypeError, ValueError, OverflowError):
            continue
    valid_history.sort(key=lambda row: int(row.get("signal_time_ms", row.get("confirmed_at", 0)) or 0))
    basket_names = {"futures_adxer":"سبد ۱ فیوچرز ADX+ER", "spot_adxer":"سبد ۲ اسپات ADX+ER",
                    "futures_movers":"سبد ۳ رشد/افت قیمت فیوچرز",
                    "futures_volume_growth":"سبد ۴ رشد حجم فیوچرز", "always_watch":"پایش دائمی BTC/طلا"}
    if not valid_history:
        lines.append("امروز هنوز سیگنالی ثبت نشده است.")
    else:
        lines.append(f"همه سیگنال‌های امروز به ترتیب زمان صدور | تعداد: {len(valid_history)}")
        for index, row in enumerate(valid_history, 1):
            stamp = int(row.get("signal_time_ms", row.get("confirmed_at", 0)) or 0)
            local_time = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).astimezone(TEHRAN).strftime("%H:%M:%S")
            symbol = str(row.get("symbol", "N/A")).upper()
            direction = str(row.get("direction", "N/A")).upper()
            issued_price = row.get("signal_price")
            current_price = prices.get(symbol)
            adverse = False
            try:
                if direction == "BUY":
                    adverse = float(current_price) < float(issued_price)
                elif direction == "SELL":
                    adverse = float(current_price) > float(issued_price)
            except (TypeError, ValueError, OverflowError):
                pass
            marker = ("🟢" if direction == "BUY" else "🔴" if direction == "SELL" else "⚪") + ("❌" if adverse else "")
            basket = _basket_label(row.get("basket_id"))
            motor = _motor_label(row.get("motor_id"))
            trigger_time = _local_time(row.get("trigger_confirmed_at_ms"))
            smc_time = _local_time(row.get("smc_confirmed_at_ms"))
            five_time = _local_time(row.get("five_minute_confirmed_at_ms"))
            lines.append(f"{index}. {local_time} | {symbol} | {direction} {marker} | {motor} | {basket} | قیمت صدور: {market._format_price(issued_price)} | قیمت فعلی: {market._format_price(current_price)}")
            lines.append(f"   تریگر: {trigger_time} | SMC: {smc_time} | تأیید ۵m: {five_time}")
            slope_values = row.get("histogram_endpoint_slopes", {})
            lines.append("   شیب هیستوگرام MD: " + " | ".join(
                f"{tf}: {_slope_label(slope_values.get(tf))}"
                for tf in ("1m", "5m", "15m", "30m", "1h", "4h")
            ))
    # Manual report intentionally omits six-timeframe Technical Ratings and Impulse MACD.
    return "\n".join(lines)


def _send_basket_with_delete_controls(data):
    removed = set(data.get("removed_until_rebuild", []))
    text, keyboard = _basket_text(data, removed)
    # Keep Telegram's callback payload below its 64-byte limit and cap rows per message.
    if not keyboard:
        return _send_text(text)
    delivered = True
    for start in range(0, len(keyboard), 20):
        rows = keyboard[start:start + 20]
        markup = {"inline_keyboard": rows}
        delivered = _send_text(text if start == 0 else "ادامه دکمه‌های حذف اعضای سبد", markup) and delivered
    return delivered


def _create_scanner4_1h_chart(symbol: str, output_dir: str, filename: str) -> str:
    """Render 50 closed 1h candles, 15m SMC boxes, 1h Impulse MD/Signal and 1h RSI/EMA signal."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    candles_all = _fetch_cached_candles(symbol, "1h", TIMEFRAMES["1h"])
    candles15 = _fetch_cached_candles(symbol, "15m", TIMEFRAMES["15m"])
    warmup = market.IMPULSE_LENGTH + market.IMPULSE_SIGNAL_LENGTH + 20
    if len(candles_all) < max(50, warmup):
        raise RuntimeError(f"Insufficient closed 1h candles for Scanner 4 chart: {len(candles_all)}")
    if len(candles15) < max(market.SMC_OB_ATR_LENGTH, market.SMC_SWING_LENGTH) + 2:
        raise RuntimeError(f"Insufficient closed 15m SMC history for {symbol}: {len(candles15)}")

    md_all, md_signal_all = market.impulse_macd_series(candles_all)
    rsi_all = market.rsi_values([float(bar.close) for bar in candles_all], 14)
    valid_rsi = [float(value) for value in rsi_all if value is not None]
    rsi_ema = market.ema(valid_rsi, 9)
    rsi_signal_all = [None] * (len(rsi_all) - len(valid_rsi)) + rsi_ema

    candles = candles_all[-50:]
    md = md_all[-50:]
    md_signal = md_signal_all[-50:]
    rsi = rsi_all[-50:]
    rsi_signal = rsi_signal_all[-50:]
    if any(value is None for series in (md, md_signal, rsi, rsi_signal) for value in series):
        raise RuntimeError(f"Could not calculate complete 1h indicators for {symbol}")

    plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": 0.22})
    fig, (price_ax, macd_ax, rsi_ax) = plt.subplots(
        3, 1, figsize=(14, 11), sharex=True,
        gridspec_kw={"height_ratios": [3.2, 1.5, 1.35]}, constrained_layout=True,
    )
    market._draw_candles(price_ax, candles)
    visible_low = min(bar.low for bar in candles)
    visible_high = max(bar.high for bar in candles)
    price_span = max(visible_high - visible_low, abs(visible_high) * 0.001)
    y_min, y_max = visible_low - price_span * 0.08, visible_high + price_span * 0.08

    # Calculate Order Blocks exclusively from closed 15m candles, then project their
    # source timestamps onto the 1h price chart; the displayed candles remain 1h.
    smc_boxes = market._smc_build_all_boxes(candles15)
    first_1h_time = int(candles[0].time)
    last_1h_time = int(candles[-1].time)
    box_count = 0
    for kind, ob in smc_boxes:
        lo, hi = market._smc_price_bounds(ob)
        if not (math.isfinite(lo) and math.isfinite(hi) and hi > y_min and lo < y_max):
            continue
        if ob.source_index < 0 or ob.source_index >= len(candles15):
            continue
        source_time = int(candles15[ob.source_index].time)
        if source_time > last_1h_time + TIMEFRAMES["1h"]:
            continue
        left = max(0.0, (source_time - first_1h_time) / TIMEFRAMES["1h"])
        if left > 49:
            continue
        color = market.SMC_COLORS.get((kind, ob.bias), "#9CA3AF")
        price_ax.add_patch(Rectangle(
            (left - 0.42, lo), 49.75 - (left - 0.42), hi - lo,
            facecolor=color, edgecolor=color, alpha=0.25, linewidth=1.1, zorder=1,
        ))
        price_ax.text(49.4, (lo + hi) / 2,
                      f"15m {kind.upper()} {'BULL' if ob.bias == 1 else 'BEAR'}",
                      color=color, fontsize=7, ha="right", va="center",
                      bbox={"facecolor": "#111827", "edgecolor": "none", "alpha": 0.72, "pad": 1.1},
                      zorder=5)
        box_count += 1

    price_ax.set_title(
        f"{symbol} | 1h price (50 closed candles) | SMC Order Blocks from 15m ({box_count})",
        fontsize=12, weight="bold",
    )
    price_ax.set_ylabel("Price")
    x = list(range(50))
    md_values = [float(value) for value in md]
    md_signal_values = [float(value) for value in md_signal]
    macd_ax.plot(x, md_values, color="#2962FF", linewidth=1.6, label="Impulse MACD Line (MD)")
    macd_ax.plot(x, md_signal_values, color="#FF6D00", linewidth=1.5, label="Impulse Signal")
    macd_ax.axhline(0, color="#888888", linewidth=0.8, alpha=0.8)
    macd_ax.set_ylabel("Impulse MACD")
    macd_ax.legend(loc="upper left", ncol=2, frameon=False)

    rsi_values = [float(value) for value in rsi]
    rsi_signal_values = [float(value) for value in rsi_signal]
    rsi_ax.plot(x, rsi_values, color="#7E57C2", linewidth=1.6, label="RSI (14)")
    rsi_ax.plot(x, rsi_signal_values, color="#FBC02D", linewidth=1.5, label="RSI Signal (EMA 9)")
    rsi_ax.axhline(70, color="#EF5350", linestyle="--", linewidth=0.8, alpha=0.8)
    rsi_ax.axhline(50, color="#888888", linestyle=":", linewidth=0.8, alpha=0.8)
    rsi_ax.axhline(30, color="#26A69A", linestyle="--", linewidth=0.8, alpha=0.8)
    rsi_ax.set_ylim(0, 100)
    rsi_ax.set_ylabel("RSI")
    rsi_ax.legend(loc="upper left", ncol=2, frameon=False)
    market._format_chart_time_axis(rsi_ax, candles)

    path = str(Path(output_dir) / filename)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def _send_chart_images(signals):
    # Signal-symbol charts first; BTC and gold are always appended after every report.
    import tempfile
    images = []
    chart_symbols = []
    seen_symbols = set()
    always_watch = set(ALWAYS_WATCH_SYMBOLS)
    for item in signals or []:
        symbol = item["symbol"]
        if symbol not in always_watch and symbol not in seen_symbols:
            seen_symbols.add(symbol)
            chart_symbols.append(symbol)
    # BTC and gold are deliberately the final two chart attachments after each report.
    for symbol in ALWAYS_WATCH_SYMBOLS:
        if symbol not in seen_symbols:
            seen_symbols.add(symbol)
            chart_symbols.append(symbol)

    with tempfile.TemporaryDirectory(prefix="scanner4-charts-") as directory:
        for symbol in chart_symbols:
            try:
                path = _create_scanner4_1h_chart(symbol, directory, symbol.replace(":", "_") + "_1h.png")
                if Path(path).is_file() and Path(path).stat().st_size > 1000:
                    with Path(path).open("rb") as handle:
                        if handle.read(8) == b"\\x89PNG\\r\\n\\x1a\\n":
                            images.append((path, symbol + " | 1h price + 15m SMC + Impulse MACD + RSI"))
            except Exception as exc:
                LOG.warning("Scanner 4 chart failed for %s: %s", symbol, exc)
        for path, caption in images:
            try:
                with open(path, "rb") as handle:
                    _telegram_post("sendPhoto", {"chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
                                                  "caption": caption[:1000]},
                                   files={"photo": (Path(path).name, handle, "image/png")}, timeout=90)
            except Exception as exc:
                LOG.warning("Scanner 4 photo delivery failed for %s: %s", caption, exc)

def send_report(signals: list[dict[str, Any]], state: dict[str, Any], manual=False) -> bool:
    data = state[STATE_KEY]
    delivered = send_control_panel()
    # Basket names and per-symbol delete controls belong only in the manual report.
    message = _manual_report_text(data) if manual else _signal_text(signals, data, manual=False)
    delivered = _send_text(message) and delivered
    if delivered:
        _send_chart_images(signals)
    return delivered


def _wma_nullable(values: list[float | None], length: int) -> list[float | None]:
    """Weighted moving average that preserves indicator warm-up gaps."""
    out: list[float | None] = [None] * len(values)
    denominator = length * (length + 1) / 2.0
    for index in range(length - 1, len(values)):
        window = values[index - length + 1:index + 1]
        if any(value is None for value in window):
            continue
        out[index] = sum(float(value) * weight
                         for weight, value in enumerate(window, 1)) / denominator
    return out


def _pure_momentum_colors(candles) -> list[str | None]:
    """MisinkoMaster Pure Momentum colors on closed bars; report-only."""
    rows = list(candles)
    if not rows:
        return []
    length = 45
    close_ema = market.ema([float(c.close) for c in rows], length)
    doubled_close = [
        (2.0 * float(c.close) - float(close_ema[i])) if close_ema[i] is not None else None
        for i, c in enumerate(rows)
    ]
    cda = _wma_nullable(doubled_close, length)
    atr = market.atr_values(rows, length)
    colors: list[str | None] = [None] * len(rows)
    trend = None
    for i in range(1, len(rows)):
        if cda[i] is None or cda[i - 1] is None or atr[i] is None or float(atr[i]) <= 0:
            colors[i] = trend
            continue
        change = (float(cda[i]) - float(cda[i - 1])) / float(atr[i])
        if change > 0.05:
            trend = "GREEN"
        elif change < -0.05:
            trend = "RED"
        colors[i] = trend
    return colors


def _momentum_color_fields(bundle) -> dict[str, str | None]:
    candles15 = bundle.get("c15", [])
    if not candles15:
        return {"sqzmom_15m_color": None, "pure_momentum_15m_color": None}
    sqz = market.histogram_colors(market.sqzmom_histogram(candles15))
    pure = _pure_momentum_colors(candles15)
    return {
        "sqzmom_15m_color": sqz[-1] if sqz else None,
        "pure_momentum_15m_color": pure[-1] if pure else None,
    }


def _momentum_color_rows(item: dict[str, Any]) -> list[str]:
    labels = {
        "LIGHT_GREEN": "سبز روشن", "DARK_GREEN": "سبز تیره",
        "LIGHT_RED": "قرمز روشن", "DARK_RED": "قرمز تیره",
        "GREEN": "سبز", "RED": "قرمز",
    }
    sqz = item.get("sqzmom_15m_color")
    pure = item.get("pure_momentum_15m_color")
    return [
        "رنگ آخرین کندل بسته ۱۵m: "
        f"SQZMOM: {labels.get(sqz, 'N/A')} | Pure Momentum: {labels.get(pure, 'N/A')}"
    ]


def _activate_post_smc_macd_monitors(data: dict[str, Any],
                                     reported_signals: list[dict[str, Any]],
                                     activated_at_ms: int) -> int:
    """Start a fresh 60-minute window only after the original motor report is delivered."""
    monitors = data.setdefault("post_smc_macd_monitors", {})
    activated = 0
    for signal in reported_signals:
        if not isinstance(signal, dict) or signal.get("motor_id") != "motor1":
            continue
        symbol = str(signal.get("symbol", ""))
        direction = str(signal.get("direction", "")).upper()
        smc_time = int(signal.get("smc_confirmed_at_ms", 0) or 0)
        signal_time = int(signal.get("confirmed_at", 0) or 0)
        if not symbol or direction not in ("BUY", "SELL") or smc_time <= 0:
            continue
        monitor_key = f"{symbol}|{direction}|{signal_time or smc_time}"
        if monitor_key in monitors:
            continue
        monitors[monitor_key] = {
            "symbol": symbol, "direction": direction,
            "motor_id": signal.get("motor_id"),
            "basket_id": signal.get("basket_id"),
            "trigger_bar_time_ms": signal.get("trigger_bar_time_ms"),
            "trigger_confirmed_at_ms": signal.get("trigger_confirmed_at_ms"),
            "smc_confirmed_at_ms": smc_time,
            "smc_order_block": signal.get("smc_order_block", {}),
            "activated_at_ms": activated_at_ms,
            "monitor_started_at_ms": activated_at_ms,
            "expires_at_ms": activated_at_ms + 60 * 60 * 1000,
            "last_checked_bar_time_ms": -1,
        }
        activated += 1
    return activated


def _advance_post_smc_macd_engine(data: dict[str, Any], bundles: dict[str, Any],
                                  now_ms: int) -> list[dict[str, Any]]:
    """Independent one-hour post-report 5m SQZMOM color-transition monitor."""
    monitors = data.setdefault("post_smc_macd_monitors", {})
    event_keys = set(data.setdefault("post_smc_macd_event_keys", []))
    emitted = []
    sell_transitions = {("LIGHT_GREEN", "DARK_GREEN"), ("DARK_RED", "LIGHT_RED")}
    buy_transitions = {("LIGHT_RED", "DARK_RED"), ("DARK_GREEN", "LIGHT_GREEN")}
    for monitor_key, monitor in list(monitors.items()):
        if not isinstance(monitor, dict):
            monitors.pop(monitor_key, None)
            continue
        symbol = str(monitor.get("symbol", ""))
        direction = str(monitor.get("direction", "")).upper()
        smc_time = int(monitor.get("smc_confirmed_at_ms", 0) or 0)
        monitor_started_at = int(monitor.get("monitor_started_at_ms",
                                              monitor.get("activated_at_ms", smc_time)) or smc_time)
        expires_at = int(monitor.get("expires_at_ms", monitor_started_at + 60 * 60 * 1000) or 0)
        bundle = bundles.get(symbol)
        if bundle and direction in ("BUY", "SELL"):
            candles5 = bundle.get("c5", [])
            colors = market.histogram_colors(market.sqzmom_histogram(candles5))
            last_checked = int(monitor.get("last_checked_bar_time_ms", -1) or -1)
            transitions = buy_transitions if direction == "BUY" else sell_transitions
            newest_checked = last_checked
            for index in range(1, min(len(candles5), len(colors))):
                candle = candles5[index]
                bar_time = int(candle.time)
                closed_at = bar_time + TIMEFRAMES["5m"]
                if bar_time <= last_checked or closed_at <= monitor_started_at or closed_at > now_ms or closed_at > expires_at:
                    continue
                previous_color, current_color = colors[index - 1], colors[index]
                newest_checked = max(newest_checked, bar_time)
                if previous_color is None or current_color is None:
                    continue
                if (previous_color, current_color) not in transitions:
                    continue
                event_key = f"{symbol}|{direction}|{bar_time}"
                if event_key in event_keys:
                    continue
                event_keys.add(event_key)
                emitted.append({
                    "symbol": symbol, "direction": direction,
                    "motor_id": "post_smc_macd5",
                    "basket_id": monitor.get("basket_id"),
                    "trigger_bar_time_ms": monitor.get("trigger_bar_time_ms"),
                    "trigger_confirmed_at_ms": monitor.get("trigger_confirmed_at_ms"),
                    "smc_confirmed_at_ms": smc_time,
                    "five_minute_confirmed_at_ms": closed_at,
                    "one_minute_confirmed_at_ms": None,
                    "confirmed_at": closed_at, "signal_time_ms": closed_at,
                    "signal_price": float(candle.close),
                    "smc_order_block": monitor.get("smc_order_block", {}),
                    "post_smc_color_transition": {
                        "from": previous_color, "to": current_color,
                        "bar_time_ms": bar_time, "closed_at_ms": closed_at,
                    },
                    "post_smc_monitor_expires_at_ms": expires_at,
                })
            monitor["last_checked_bar_time_ms"] = newest_checked
        if now_ms > expires_at:
            monitors.pop(monitor_key, None)
    data["post_smc_macd_event_keys"] = sorted(event_keys)[-2000:]
    return emitted


def _signal_reporting(item, bundle):
    # All display values below are report-only; existing motor gates are untouched.
    ratings, impulse = market.fetch_signal_reporting_indicators(item["symbol"], bundle)
    item["report_technical_ratings"] = ratings
    item["report_impulse_macd"] = impulse
    item.update(_momentum_color_fields(bundle))


@_serialize_cycle
def run_cycle(manual_report=False) -> int:
    state = load_state()
    data = state[STATE_KEY]
    now = int(time.time() * 1000)
    today = datetime.now(TEHRAN).date().isoformat()
    if data.get("daily_signal_history_date_tehran") != today:
        data["daily_signal_history_date_tehran"] = today
        data["daily_signal_history"] = []

    utc_hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    utc_date = datetime.now(timezone.utc).date().isoformat()
    if (data.get("basket_rebuild_hour_utc") != utc_hour
            or data.get("basket_schema_version") != 2
            or not any(data.get(k) for k in ("futures_basket", "spot_basket", "movers_basket", "volume_growth_basket"))):
        refresh_daily = data.get("daily_metrics_date_utc") != utc_date or not data.get("basket_metrics")
        futures, spot, movers, volume_growth, metrics = build_baskets(
            cached_metrics=data.get("basket_metrics", {}),
            refresh_daily=refresh_daily,
        )
        data["futures_basket"] = futures
        data["spot_basket"] = spot
        data["movers_basket"] = movers
        data["volume_growth_basket"] = volume_growth
        data["basket_schema_version"] = 2
        data["basket_metrics"] = metrics
        data["daily_metrics_date_utc"] = utc_date if refresh_daily else data.get("daily_metrics_date_utc")
        data["basket_rebuild_hour_utc"] = utc_hour
        data["removed_until_rebuild"] = []
        data["removed_memberships_until_rebuild"] = []
        data["removed_memberships_until_rebuild"] = []

    if manual_report:
        active = list(dict.fromkeys([x for key in ("futures_basket","spot_basket","movers_basket","volume_growth_basket")
                                    for x in data.get(key, [])
                                    if x not in set(data.get("removed_until_rebuild", []))]))
        represented_assets = {str(data.get("basket_metrics", {}).get(x, {}).get("asset_key") or _asset_key(x)).upper()
                              for x in active}
        active.extend(x for x in ALWAYS_WATCH_SYMBOLS if _asset_key(x) not in represented_assets)
        def display_one(symbol):
            try:
                daily = _fetch_cached_candles(symbol, "1d", TIMEFRAMES["1d"])
                hourly = _fetch_cached_candles(symbol, "1h", TIMEFRAMES["1h"])
                asset = str(data.get("basket_metrics", {}).get(symbol, {}).get("asset_key") or _asset_key(symbol)).upper()
                minute = _fetch_cached_candles(symbol, "1m", TIMEFRAMES["1m"]) if asset in ("BTC", "XAUT") else []
                return symbol, daily, hourly, minute
            except Exception:
                return symbol, [], [], []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            jobs = [pool.submit(display_one, symbol) for symbol in active]
            for future in as_completed(jobs):
                symbol, daily, hourly, minute = future.result()
                metrics = data.setdefault("basket_metrics", {}).setdefault(symbol, {})
                changes = _market_metrics(symbol, daily, hourly)
                metrics.update(changes)
                metrics["daily_direction"] = engine.daily_allowed_direction(_closed_dicts(daily))
                asset = str(metrics.get("asset_key") or _asset_key(symbol)).upper()
                canonical_always = {"BTC": "PF_XBTUSD", "XAUT": "PF_XAUTUSD"}.get(asset)
                if canonical_always:
                    status_item = {
                        "symbol": symbol,
                        "price": float(minute[-1].close) if minute and not market.candle_is_stale(minute[-1], TIMEFRAMES["1m"]) else None,
                        "direction": metrics["daily_direction"],
                        **{k: round(float(v), 3) if v is not None else None for k, v in changes.items()},
                        "updated_at_ms": int(time.time() * 1000),
                    }
                    try:
                        _, report_bundle, report_status = _get_symbol_bundle(symbol)
                        if report_bundle:
                            _signal_reporting(status_item, report_bundle)
                        else:
                            raise RuntimeError(report_status)
                    except Exception as exc:
                        LOG.warning("Manual always-watch report indicators unavailable for %s: %s", symbol, exc)
                        status_item["report_technical_ratings"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
                        status_item["report_impulse_macd"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
                    data.setdefault("always_watch_status", {})[canonical_always] = status_item
        send_report([], state, manual=True)
        save_state(state)
        return 0

    removed = set(data.get("removed_until_rebuild", []))
    removed_memberships = set(data.get("removed_memberships_until_rebuild", []))
    basket_memberships = []
    for basket_id, basket_key in (("futures_adxer","futures_basket"),
                                  ("spot_adxer","spot_basket"),
                                  ("futures_movers","movers_basket"),
                                  ("futures_volume_growth","volume_growth_basket")):
        basket_memberships.extend((symbol, basket_id) for symbol in data.get(basket_key, [])
                                  if symbol not in removed and f"{basket_id}|{symbol}" not in removed_memberships)
    # Avoid a second BTC/XAUT membership when a dated or alternate contract
    # for the same underlying is already selected in any basket.
    assigned_assets = {str(data.get("basket_metrics", {}).get(symbol, {}).get("asset_key") or _asset_key(symbol)).upper()
                       for symbol, _ in basket_memberships}
    basket_memberships.extend((symbol, "always_watch") for symbol in ALWAYS_WATCH_SYMBOLS
                              if _asset_key(symbol) not in assigned_assets)
    active_monitors = data.setdefault("post_smc_macd_monitors", {})
    monitor_symbols = {
        str(monitor.get("symbol"))
        for monitor in active_monitors.values()
        if isinstance(monitor, dict)
        and int(monitor.get("expires_at_ms", 0) or 0) >= now
        and monitor.get("symbol")
    }
    symbols = list(dict.fromkeys(
        [symbol for symbol, _ in basket_memberships] + sorted(monitor_symbols)
    ))
    bundles = {}
    errors = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = {pool.submit(_get_symbol_bundle, symbol): symbol for symbol in symbols}
        for future in as_completed(jobs):
            symbol = jobs[future]
            try:
                _, bundle, status = future.result()
            except Exception as exc:
                bundle, status = None, "worker_error:" + str(exc)
            if bundle:
                bundles[symbol] = bundle
            else:
                errors[symbol] = status

    for symbol in symbols:
        if symbol in errors:
            asset = str(data.get("basket_metrics", {}).get(symbol, {}).get("asset_key") or _asset_key(symbol)).upper()
            canonical_always = {"BTC": "PF_XBTUSD", "XAUT": "PF_XAUTUSD"}.get(asset)
            if canonical_always:
                data.setdefault("always_watch_status", {})[canonical_always] = {
                    "error": errors[symbol], "updated_at_ms": now,
                }

    for symbol, bundle in bundles.items():
        metrics = data.setdefault("basket_metrics", {}).setdefault(symbol, {})
        changes = _market_metrics(symbol, bundle["c1d"], bundle["c1h"])
        metrics.update(changes)
        metrics["daily_direction"] = engine.daily_allowed_direction(_closed_dicts(bundle["c1d"]))
        asset = str(metrics.get("asset_key") or _asset_key(symbol)).upper()
        canonical_always = {"BTC": "PF_XBTUSD", "XAUT": "PF_XAUTUSD"}.get(asset)
        if canonical_always:
            status_item = {
                "symbol": symbol,
                "price": float(bundle["c1m"][-1].close), "direction": metrics["daily_direction"],
                **{k: round(float(v), 3) if v is not None else None for k, v in changes.items()},
                "updated_at_ms": now,
            }
            try:
                _signal_reporting(status_item, bundle)
            except Exception as exc:
                LOG.warning("Always-watch report indicators unavailable for %s: %s", symbol, exc)
                status_item["report_technical_ratings"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
                status_item["report_impulse_macd"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
            data.setdefault("always_watch_status", {})[canonical_always] = status_item

    signals = []
    reasons = {}
    candidates = data.setdefault("candidates", {})
    cooldowns = data.setdefault("signal_cooldowns_until_ms", {})
    motor_inputs = {"motor1": 0, "motor2": 0, "motor3": 0}
    motor_outputs = {"motor1": 0, "motor2": 0, "motor3": 0}
    for key, until in list(cooldowns.items()):
        try:
            if int(until) <= now:
                cooldowns.pop(key, None)
        except (TypeError, ValueError):
            cooldowns.pop(key, None)

    for symbol, basket_id in basket_memberships:
        bundle = bundles.get(symbol)
        if not bundle:
            reasons["data_unavailable"] = reasons.get("data_unavailable", 0) + 1
            continue
        lines = {
            "1m": _line(bundle["c1m"]),
            "5m": _line(bundle["c5"]),
            "15m": _line(bundle["c15"]),
            "30m": _line(bundle["c30"]),
            "1h": _line(bundle["c1h"]),
            "4h": _line(bundle["c4h"]),
        }
        trigger_specs = {
            "motor1": {
                "tf": "1h", "interval": TIMEFRAMES["1h"],
                "align": {"4h": lines["4h"]},
            },
            "motor2": {
                "tf": "30m", "interval": TIMEFRAMES["30m"],
                "align": {"1h": lines["1h"], "4h": lines["4h"]},
            },
            "motor3": {
                "tf": "15m", "interval": TIMEFRAMES["15m"],
                "align": {"30m": lines["30m"], "1h": lines["1h"], "4h": lines["4h"]},
            },
        }
        for signal_direction in ("BUY", "SELL"):
            for motor_id, spec in trigger_specs.items():
                motor_inputs[motor_id] += 1
                candidate_key = f"{symbol}|{motor_id}|{signal_direction}"
                cooldown_key = f"{symbol}|{motor_id}|{signal_direction}"
                candidate_state = candidates.get(candidate_key)
                trigger_candles = bundle[TF_KEYS[spec["tf"]]]
                result = engine.advance_motor_candidate(
                    candidate_state,
                    motor_id=motor_id,
                    symbol=symbol,
                    basket_id=basket_id,
                    allowed_direction=signal_direction,
                    now_ms=now,
                    trigger_line=lines[spec["tf"]],
                    trigger_bar_time_ms=int(trigger_candles[-1].time),
                    trigger_interval_ms=spec["interval"],
                    alignment_lines=spec["align"],
                    trigger_candles=_closed_dicts(trigger_candles),
                    fifteen_minute_line=lines["15m"],
                    five_minute_line=lines["5m"],
                    one_minute_line=lines["1m"],
                    five_minute_bar_time_ms=int(bundle["c5"][-1].time),
                    five_minute_candles=_closed_dicts(bundle["c5"]),
                    one_minute_candles=_closed_dicts(bundle["c1m"]),
                    fifteen_minute_candles=_closed_dicts(bundle["c15"]),
                    cooldown_until_ms=int(cooldowns.get(cooldown_key, 0) or 0),
                )
                candidates[candidate_key] = result.state or {"stage": "IDLE"}
                if result.reason:
                    reason_key = motor_id + ":" + result.reason
                    reasons[reason_key] = reasons.get(reason_key, 0) + 1
                if result.emitted and result.details:
                    motor_outputs[motor_id] += 1
                    item = dict(result.details)
                    item["histogram_endpoint_slopes"] = {
                        tf: _latest_histogram_slope(line) for tf, line in lines.items()
                    }
                    item["changes"] = _market_metrics(symbol, bundle["c1d"], bundle["c1h"])
                    signals.append(item)
                    cooldowns[cooldown_key] = int(item["confirmed_at"]) + 60 * 60 * 1000

    # Run the separate post-SMC monitor after the original motors have updated
    # their candidate states. This engine has no cooldown or signal-count cap.
    post_smc_signals = _advance_post_smc_macd_engine(data, bundles, now)
    signals.extend(post_smc_signals)

    # Honor basket deletions received while the current market fetch was in flight.
    latest_state = load_state()
    latest_data = latest_state.get(STATE_KEY, {})
    latest_removed = set(latest_data.get("removed_until_rebuild", []) or [])
    latest_removed_memberships = set(latest_data.get("removed_memberships_until_rebuild", []) or [])
    if latest_removed or latest_removed_memberships:
        basket_memberships = [(symbol, basket_id) for symbol, basket_id in basket_memberships
                              if symbol not in latest_removed
                              and f"{basket_id}|{symbol}" not in latest_removed_memberships]
        still_used = ({symbol for symbol, _ in basket_memberships}
                      | monitor_symbols | set(ALWAYS_WATCH_SYMBOLS))
        symbols = [symbol for symbol in symbols if symbol in still_used]
        bundles = {symbol: bundle for symbol, bundle in bundles.items() if symbol in still_used}
        removed.update(latest_removed)
        active_baskets_by_symbol = {}
        for active_symbol, active_basket in basket_memberships:
            active_baskets_by_symbol.setdefault(active_symbol, []).append(active_basket)
        retained_signals = []
        for item in signals:
            signal_symbol = item["symbol"]
            if signal_symbol in latest_removed:
                continue
            original_membership = f"{item.get('basket_id')}|{signal_symbol}"
            if original_membership in latest_removed_memberships:
                alternatives = active_baskets_by_symbol.get(signal_symbol, [])
                if not alternatives:
                    continue
                item["basket_id"] = alternatives[0]
            retained_signals.append(item)
        signals = retained_signals

    # Deduplicate and persist every confirmed signal before attempting delivery.
    known = {(x.get("symbol"), x.get("direction"), int(x.get("signal_time_ms", 0) or 0),
               x.get("basket_id"), x.get("motor_id"))
              for x in data.get("daily_signal_history", []) if isinstance(x, dict)}
    fresh = []
    for item in signals:
        key = (item["symbol"], item["direction"], int(item["confirmed_at"]), item.get("basket_id"), item.get("motor_id"))
        if key not in known:
            fresh.append(item)
            known.add(key)
    signals = fresh

    for item in signals:
        bundle = bundles.get(item["symbol"], {})
        item["changes"] = _market_metrics(item["symbol"], bundle.get("c1d", []), bundle.get("c1h", []))
        try:
            _signal_reporting(item, bundle)
        except Exception as exc:
            LOG.warning("Report indicators unavailable for %s: %s", item["symbol"], exc)
            item["report_technical_ratings"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
            item["report_impulse_macd"] = {tf: "N/A" for tf in ("5m","15m","30m","1h","4h","1d")}

    _history_add(data, signals, today)
    pending_delivery = data.setdefault("pending_signal_delivery", [])
    pending_keys = {
        (item.get("symbol"), item.get("direction"), int(item.get("confirmed_at", 0) or 0),
         item.get("basket_id"), item.get("motor_id"))
        for item in pending_delivery if isinstance(item, dict)
    }
    for item in signals:
        pending_key = (item.get("symbol"), item.get("direction"), int(item.get("confirmed_at", 0) or 0),
                       item.get("basket_id"), item.get("motor_id"))
        if pending_key not in pending_keys:
            pending_delivery.append(item)
            pending_keys.add(pending_key)

    counts = {
        "symbols_scanned": len(symbols),
        "futures_symbols_scanned": sum(1 for x in symbols if not x.startswith("SPOT:")),
        "spot_symbols_scanned": sum(1 for x in symbols if x.startswith("SPOT:")),
        "data_errors": len(errors),
        "daily_direction_missing": sum(1 for x in bundles if engine.daily_allowed_direction(_closed_dicts(bundles[x]["c1d"])) is None),
        "candidates_waiting": sum(1 for x in candidates.values() if x.get("stage") not in (None, "IDLE")),
        "signals_emitted": len(signals),
        "active_signal_cooldowns": sum(1 for value in cooldowns.values() if int(value) > now),
        **{f"{motor_id}:input": motor_inputs[motor_id] for motor_id in motor_inputs},
        **{f"{motor_id}:output": motor_outputs[motor_id] for motor_id in motor_outputs},
        **{f"{motor_id}:pending": sum(
            1 for key, candidate in candidates.items()
            if f"|{motor_id}|" in key and isinstance(candidate, dict)
            and candidate.get("stage") not in (None, "IDLE")
        ) for motor_id in motor_inputs},
        **reasons,
    }
    data["last_cycle_filter_rejections"] = counts
    data["last_cycle_filter_rejections_at_ms"] = now
    LOG.info("Scanner 4 cycle: symbols=%d data_errors=%d signals=%d pending=%d reasons=%s",
             len(symbols), len(errors), len(signals), counts["candidates_waiting"], reasons)
    # Persist both the signal history and its delivery queue before Telegram I/O.
    save_state(state)

    report_signals = list(data.get("pending_signal_delivery", []))
    if report_signals or not data.get("initial_status_report_sent"):
        delivered = send_report(report_signals, state, manual=False)
        if delivered:
            activated = _activate_post_smc_macd_monitors(
                data, report_signals, int(time.time() * 1000)
            )
            if activated:
                LOG.info("Activated %d independent post-SMC 5m monitor window(s) after report delivery", activated)
            data["pending_signal_delivery"] = []
            data["initial_status_report_sent"] = True
            data["last_always_watch_status_report_hour_utc"] = utc_hour
            save_state(state)
        else:
            LOG.error("Scanner 4 report delivery failed; %d signal(s) remain queued for retry",
                      len(report_signals))
    elif data.get("last_always_watch_status_report_hour_utc") != utc_hour:
        if _send_text(_always_watch_status_text(data)):
            data["last_always_watch_status_report_hour_utc"] = utc_hour
            save_state(state)
    return 0


def send_manual_report():
    return run_cycle(manual_report=True)


def send_basket_list():
    state = load_state()
    return _send_basket_with_delete_controls(state[STATE_KEY])


def _replacement_symbol(data: dict[str, Any], basket_id: str, removed_symbol: str) -> str | None:
    metrics = data.get("basket_metrics", {})
    removed_memberships = set(data.get("removed_memberships_until_rebuild", []))
    if basket_id == "futures_adxer":
        current = list(data.get("futures_basket", []))
        used = {_metric_asset_key(x, metrics) for x in current if x != removed_symbol}
        spot_assets = {_metric_asset_key(x, metrics) for x in data.get("spot_basket", [])}
        ranked = _unique_market_rank(metrics, "FUTURES")
        return next((x["symbol"] for x in ranked
                     if x["asset_key"] not in used | spot_assets
                     and f"{basket_id}|{x['symbol']}" not in removed_memberships
                     and x["symbol"] != removed_symbol), None)
    if basket_id == "spot_adxer":
        current = list(data.get("spot_basket", []))
        used = {_metric_asset_key(x, metrics) for x in current if x != removed_symbol}
        futures_assets = {_metric_asset_key(x, metrics) for x in data.get("futures_basket", [])}
        ranked = _unique_market_rank(metrics, "SPOT")
        return next((x["symbol"] for x in ranked
                     if x["asset_key"] not in used | futures_assets
                     and f"{basket_id}|{x['symbol']}" not in removed_memberships
                     and x["symbol"] != removed_symbol), None)
    if basket_id == "futures_volume_growth":
        current = list(data.get("volume_growth_basket", []))
        used_assets = {str(metrics.get(x, {}).get("asset_key") or _asset_key(x)).upper()
                       for x in current if x != removed_symbol}
        ranked = _unique_market_volume_growth(metrics)
        return next((x["symbol"] for x in ranked
                     if x["symbol"] != removed_symbol and x["asset_key"] not in used_assets
                     and f"{basket_id}|{x['symbol']}" not in removed_memberships), None)
    if basket_id == "futures_movers":
        current = list(data.get("movers_basket", []))
        item = metrics.get(removed_symbol, {})
        side = item.get("movers_side")
        change = item.get("change24h")
        if side not in ("TOP_GAINER", "TOP_LOSER"):
            try:
                side = "TOP_GAINER" if float(change) > 0 else "TOP_LOSER"
            except (TypeError, ValueError):
                return None
        positive = side == "TOP_GAINER"
        ranked = sorted(_unique_market_movers(metrics, positive=positive),
                        key=lambda x: ((-float(x["change24h"])) if positive else float(x["change24h"]),
                                       x["asset_key"], x["symbol"]))
        used_symbols = set(current) - {removed_symbol}
        used_assets = {str(metrics.get(x, {}).get("asset_key") or _asset_key(x)).upper() for x in used_symbols}
        eligible = [x["symbol"] for x in ranked
                    if x["symbol"] != removed_symbol and x["asset_key"] not in used_assets
                    and f"{basket_id}|{x['symbol']}" not in removed_memberships]
        return eligible[0] if eligible else None
    return None


def handle_remove(basket_id: str, symbol: str) -> tuple[bool, str | None]:
    basket_keys = {"futures_adxer": "futures_basket", "spot_adxer": "spot_basket",
                   "futures_movers": "movers_basket",
                   "futures_volume_growth": "volume_growth_basket"}
    basket_key = basket_keys.get(basket_id)
    if not basket_key:
        return False, None
    state = load_state()
    data = state[STATE_KEY]
    basket = data.get(basket_key, [])
    if symbol not in basket:
        return False, None
    replacement = _replacement_symbol(data, basket_id, symbol)
    index = basket.index(symbol)
    basket.pop(index)
    if replacement:
        basket.insert(index, replacement)
    data.setdefault("removed_memberships_until_rebuild", []).append(f"{basket_id}|{symbol}")
    data["removed_memberships_until_rebuild"] = sorted(set(data["removed_memberships_until_rebuild"]))
    candidates = data.get("candidates", {})
    remaining_membership = any(
        symbol in data.get(key, [])
        for key in ("futures_basket", "spot_basket", "movers_basket", "volume_growth_basket")
    )
    if not remaining_membership:
        prefix = symbol + "|"
        for key in list(candidates):
            if key.startswith(prefix):
                candidates.pop(key, None)
        for key in list(data.setdefault("signal_cooldowns_until_ms", {})):
            if key.startswith(prefix):
                data["signal_cooldowns_until_ms"].pop(key, None)
    save_state(state)
    return True, replacement


def _self_test():
    global _fetch_cached_candles
    assert _asset_key("PF_XBTUSD") == "BTC"
    assert _asset_key("SPOT:XBTUSD", "XBT/USD") == "BTC"
    assert _asset_key("FF_XBTUSD_261225") == "BTC"
    assert _asset_key("SPOT:BTC/USD") == "BTC"
    hourly_fixture = [type("CandleFixture", (), {"time": i * TIMEFRAMES["1h"], "close": 100.0 + (10.0 if i == 24 else 0.0),
                                                   "volume": 10.0 if i < 24 else 20.0})()
                      for i in range(48)]
    assert _rolling_24h_change(hourly_fixture, now_ms=25 * TIMEFRAMES["1h"]) == 10.0
    assert _rolling_24h_change(hourly_fixture, now_ms=24 * TIMEFRAMES["1h"]) is None
    assert _rolling_24h_change(hourly_fixture[1:], now_ms=25 * TIMEFRAMES["1h"]) is None
    gap_fixture = [
        type("GapCandleFixture", (), {"time": c.time, "close": c.close, "volume": c.volume})()
        for c in hourly_fixture[:25]
    ]
    gap_fixture[10].time += 60_000
    assert _rolling_24h_change(gap_fixture, now_ms=25 * TIMEFRAMES["1h"]) is None
    assert _rolling_24h_volume_growth(hourly_fixture, now_ms=48 * TIMEFRAMES["1h"]) == 100.0
    assert market._daily_strength_score(40.0, 0.6) == 50.0
    assert market._daily_strength_score(-5.0, 1.5) == 50.0
    daily_er_fixture = [type("DailyCandleFixture", (), {
        "time": i * market.DAILY_INTERVAL_MS, "close": 100.0 + 2.0 * i
    })() for i in range(15)]
    assert market._daily_efficiency_ratio(daily_er_fixture, 14) == 1.0
    daily_er_fixture[7].time += 1
    assert market._daily_efficiency_ratio(daily_er_fixture, 14) is None
    trend_fixture = [type("OHLCFixture", (), {
        "high": 101.0 + i, "low": 99.0 + i, "close": 100.0 + i, "volume": 100.0
    })() for i in range(30)]
    assert market.adx_values(trend_fixture, 14)[-1] == 100.0
    flat_rating_fixture = [type("RatingFixture", (), {
        "high": 101.0, "low": 99.0, "close": 100.0, "volume": 100.0
    })() for _ in range(260)]
    assert market.calculate_technical_rating(flat_rating_fixture) == "NEUTRAL"
    sample = {}
    for i in range(25):
        sample[f"PF_F{i}USD"] = {"market_type":"FUTURES","asset_key":f"F{i}","daily_score":100-i,
                                  "change1d": (25-i) if i < 12 else -(i-11),
                                  "change24h": (25-i) if i < 12 else -(i-11),
                                  "volume_change24h": 30-i}
    for i in range(25):
        sample[f"SPOT:S{i}USD"] = {"market_type":"SPOT","asset_key":f"S{i}","daily_score":100-i}
    for i in range(5):
        sample[f"SPOT:F{i}USD"] = {"market_type":"SPOT","asset_key":f"F{i}","daily_score":200-i}
    sample["PF_UNRANKEDUSD"] = {"market_type":"FUTURES","asset_key":"UNRANKED","daily_score":None,"change24h":99.0}
    futures, spot, movers, volume_growth = select_baskets(sample)
    assert "PF_UNRANKEDUSD" in movers, "Basket 3 must not require daily ADX/ER"
    assert len(futures) == 20 and len(set(futures)) == 20
    assert len(spot) == 20 and len(set(spot)) == 20
    assert not ({f"F{i}" for i in range(20)} & {sample[x]["asset_key"] for x in spot})
    assert len(movers) == 20
    assert len({sample[x]["asset_key"] for x in movers}) == len(movers)
    assert len(volume_growth) == 10 and volume_growth[0] == "PF_F0USD"
    assert all(sample[x]["volume_change24h"] > 0 for x in volume_growth)
    assert set(movers) & set(futures), "Basket 3 is allowed to overlap Basket 1"
    replacement_data = {"basket_metrics": sample, "futures_basket": futures,
                        "spot_basket": spot, "movers_basket": movers,
                        "volume_growth_basket": volume_growth,
                        "removed_memberships_until_rebuild": []}
    assert _replacement_symbol(replacement_data, "futures_adxer", futures[0]) == "PF_F20USD"
    assert _replacement_symbol(replacement_data, "spot_adxer", spot[0]) == "SPOT:S20USD"
    assert _replacement_symbol(replacement_data, "futures_movers", movers[0]) == "PF_F9USD"
    assert _replacement_symbol(replacement_data, "futures_volume_growth", volume_growth[0]) == "PF_F10USD"
    assert _fmt(1.25) == "+1.25%"
    assert _slope_label(1) == "مثبت"
    assert _slope_label(-1) == "منفی"
    assert _slope_label(0) == "خنثی"
    assert _slope_label(None) == "N/A"
    original_fetch_cached = _fetch_cached_candles
    try:
        chart_fixture = {}
        for timeframe, count, interval in (("1h", 100, TIMEFRAMES["1h"]),
                                           ("15m", 320, TIMEFRAMES["15m"])):
            rows = []
            for i in range(count):
                close = 100.0 + i * 0.1 + ((i % 5) - 2) * 0.03
                rows.append(market.Candle(
                    time=i * interval, open=close - 0.05,
                    high=close + 0.4, low=close - 0.4, close=close, volume=100.0,
                ))
            chart_fixture[timeframe] = rows
        _fetch_cached_candles = lambda symbol, timeframe, interval: chart_fixture[timeframe]
        with tempfile.TemporaryDirectory(prefix="scanner4-chart-test-") as directory:
            chart_path = _create_scanner4_1h_chart("PF_TESTUSD", directory, "test.png")
            assert Path(chart_path).is_file() and Path(chart_path).stat().st_size > 1000
            with Path(chart_path).open("rb") as chart_file:
                assert chart_file.read(8) == b"\x89PNG\r\n\x1a\n"
    finally:
        _fetch_cached_candles = original_fetch_cached
    assert _motor_label("motor1").startswith("موتور ۱ | تریگر ۱ساعته، پنجره ۴ کندلی")
    assert _motor_label("motor2").startswith("موتور ۲ | تریگر ۳۰دقیقه، پنجره ۴ کندلی")
    assert _motor_label("motor3").startswith("موتور ۳ | تریگر ۱۵دقیقه، پنجره ۴ کندلی")
    assert _motor_label("post_smc_macd5").startswith("موتور مستقل پس از گزارش موتور ۱")
    assert _basket_label("futures_adxer").startswith("سبد ۱")
    assert _basket_label("spot_adxer").startswith("سبد ۲")
    assert _basket_label("futures_movers").startswith("سبد ۳")
    assert _basket_label("futures_volume_growth").startswith("سبد ۴")
    assert _circle(1) == "🟢" and _circle(-1) == "🔴" and _circle(0) == "⚪"
    assert _indicator_circle("BUY") == "🟢" and _indicator_circle("STRONG_SELL") == "🔴"
    assert _indicator_circle("NEUTRAL") == "⚪" and _indicator_circle("N/A") == "⚪"
    assert all("BUY" not in row and "SELL" not in row for row in _indicator_rows(
        {"5m":"BUY"}, {"5m":"SELL"}))
    assert _pure_momentum_colors([]) == []
    assert _momentum_color_rows({"sqzmom_15m_color":"LIGHT_GREEN",
                                 "pure_momentum_15m_color":"RED"})[0].endswith(
        "SQZMOM: سبز روشن | Pure Momentum: قرمز")
    print("Scanner 4 runner self-tests: OK")


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    if "--self-test" in sys.argv:
        _self_test()
    elif "--manual-report-only" in sys.argv:
        raise SystemExit(send_manual_report())
    else:
        raise SystemExit(run_cycle())
