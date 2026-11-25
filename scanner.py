#!/usr/bin/env python3
"""Scanner 1: FVG Sniper [JOAT] + BigBeluga Log Regression confirmation.
Independent Kraken Futures scanner. Closed candles only.
Signal engine follows the supplied Pine v6 source; Log Regression is a
separate confirmation applied to either of the latest two closed candles.
"""
from __future__ import annotations

import os
import time
import math
import logging
from bisect import bisect_right
from dataclasses import dataclass
from typing import Optional, List, Dict, Tuple

import ccxt
import requests

# ---------------- Configuration (FVG Sniper source defaults) ----------------
TIMEFRAME = "15m"
HTF_TIMEFRAME = "4h"
SCAN_INTERVAL_SECONDS = 300
OHLCV_PAGE_LIMIT = 500  # Kraken Futures commonly caps OHLCV responses at 500
FIFTEEN_MIN_HISTORY = 310       # covers 220-bar gap life, LogReg and 96 bars (24h)
HTF_HISTORY = 1000              # long EMA warm-up; pagination fetches this in multiple pages
LOGREG_LENGTH = 150
MAX_GAPS = 14
MAX_AGE = 220
ATR_LEN = 14
MIN_GAP_ATR = 0.25
MIN_BODY_RATIO = 0.45
MIN_GRADE = 4.0
VOL_AVG_LEN = 20
HTF_EMA_LEN = 50
USE_HTF = True
REQ_BULL_CLOSE = True
ALLOW_BULL = True
ALLOW_BEAR = True
USE_REJECTION = True
USE_IFVG = True

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("scanner1")


@dataclass
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Gap:
    direction: int  # +1 bullish, -1 bearish
    top: float
    bot: float
    grade: float
    created_ts: int
    age: int = 0
    extreme: float = 0.0
    mitigated: bool = False
    inverted: bool = False
    reacted: bool = False


def ema(values: List[float], length: int) -> Optional[float]:
    """TradingView ta.ema semantics: seed with the first non-na source value."""
    if not values or length <= 0:
        return None
    alpha = 2.0 / (length + 1.0)
    current = values[0]
    for value in values[1:]:
        current = alpha * value + (1.0 - alpha) * current
    return current


def rma(values: List[float], length: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < length:
        return out
    current = sum(values[:length]) / length
    out[length - 1] = current
    for i in range(length, len(values)):
        current = (current * (length - 1) + values[i]) / length
        out[i] = current
    return out


def sma(values: List[float], length: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= length:
            running -= values[i - length]
        if i >= length - 1:
            out[i] = running / length
    return out


def true_ranges(bars: List[Bar]) -> List[float]:
    out: List[float] = []
    prev_close: Optional[float] = None
    for bar in bars:
        if prev_close is None:
            out.append(bar.high - bar.low)
        else:
            out.append(max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close)))
        prev_close = bar.close
    return out


def logreg_current_line_values(closes: List[float]) -> Optional[Tuple[float, float]]:
    """Return the BigBeluga plotted midline at the previous and current bars.

    The Pine source regresses log(src[i]) with x=i+1, then draws a straight
    TradingView line.new segment from (bar_index[length], exp(intercept+slope*length))
    to (bar_index, exp(intercept)).  Since line.new is straight in price space,
    the value one bar left of the current endpoint is a linear interpolation
    between those two endpoint prices, not a second rolling regression and not
    exp(intercept+slope).
    """
    n = LOGREG_LENGTH
    if len(closes) < n:
        return None
    window = closes[-n:]
    if any(v <= 0 or not math.isfinite(v) for v in window):
        return None

    sum_x = n * (n + 1) / 2.0
    sum_x2 = n * (n + 1) * (2 * n + 1) / 6.0
    sum_y = 0.0
    sum_xy = 0.0
    # Pine: for i = 0 to length-1; src[0] is newest and per=i+1.
    for i in range(n):
        y = math.log(window[-1 - i])
        x = i + 1.0
        sum_y += y
        sum_xy += x * y

    denominator = n * sum_x2 - sum_x * sum_x
    if denominator == 0:
        return None
    slope = (n * sum_xy - sum_x * sum_y) / denominator
    intercept = (sum_y - slope * sum_x) / n
    try:
        reg_start = math.exp(intercept + slope * n)
        reg_end = math.exp(intercept)
    except OverflowError:
        return None
    if not (math.isfinite(reg_start) and math.isfinite(reg_end)):
        return None

    # Exact y-coordinate on Pine's straight line.new segment, one bar before
    # the current bar and at the current bar, respectively.
    previous_value = reg_end + (reg_start - reg_end) / n
    current_value = reg_end
    return previous_value, current_value


def logreg_confirm(bars: List[Bar], direction: int) -> bool:
    """Confirm against the exact current BigBeluga plotted midline segment.

    Compare the full range (wick/body) of each of the last two CLOSED candles
    with the corresponding point on the same current 150-bar regression line.
    Touching the line is sufficient; either candle may satisfy the condition.
    """
    if len(bars) < LOGREG_LENGTH:
        return False
    line_values = logreg_current_line_values([b.close for b in bars])
    if line_values is None:
        return False
    previous_mid, current_mid = line_values
    checks = ((bars[-2], previous_mid), (bars[-1], current_mid))
    for candle, mid in checks:
        if direction == 1 and candle.low <= mid:
            return True
        if direction == -1 and candle.high >= mid:
            return True
    return False


def htf_ema_series(bars: List[Bar]) -> List[Optional[float]]:
    """TradingView ta.ema(close, 50): first source seeds EMA, then recurse each bar."""
    closes = [b.close for b in bars]
    result: List[Optional[float]] = [None] * len(bars)
    if not closes:
        return result
    alpha = 2.0 / (HTF_EMA_LEN + 1.0)
    current = closes[0]
    result[0] = current
    for i in range(1, len(closes)):
        current = alpha * closes[i] + (1.0 - alpha) * current
        result[i] = current
    return result


def htf_bias_at(when_ms: int, htf_bars: List[Bar], htf_emas: List[Optional[float]],
                htf_duration_ms: int, chart_duration_ms: int,
                starts: Optional[List[int]] = None) -> Optional[int]:
    """Last 4h candle fully closed by the close time of the chart candle."""
    close_time = when_ms + chart_duration_ms
    if starts is None:
        starts = [b.ts for b in htf_bars]
    idx = bisect_right(starts, close_time - htf_duration_ms) - 1
    if idx < 0 or idx >= len(htf_bars) or htf_emas[idx] is None:
        return None
    return 1 if htf_bars[idx].close > htf_emas[idx] else -1


def parse_ohlcv(rows) -> List[Bar]:
    parsed: List[Bar] = []
    for row in rows:
        try:
            if len(row) < 6:
                continue
            ts = int(row[0])
            values = [float(row[i]) for i in range(1, 6)]
            if not all(math.isfinite(v) for v in values):
                continue
            parsed.append(Bar(ts, values[0], values[1], values[2], values[3], values[4]))
        except (TypeError, ValueError, OverflowError):
            # A malformed candle should not invalidate the rest of this symbol's history.
            continue
    return parsed


def fetch_history(exchange, symbol: str, timeframe: str, wanted: int) -> List[Bar]:
    """Fetch and paginate OHLCV without assuming one response contains all history."""
    tf_ms = int(exchange.parse_timeframe(timeframe) * 1000)
    now = exchange.milliseconds()
    # Ask from the required start and page forward; retain a small safety margin.
    start = now - (wanted + 8) * tf_ms
    cursor = start
    collected: Dict[int, list] = {}
    page_limit = min(OHLCV_PAGE_LIMIT, max(100, wanted + 8))
    # Some endpoints return fewer rows than requested even when older rows
    # remain available. Keep paging until the requested time boundary is reached
    # (or the API returns no forward progress), not merely until a short page.
    max_pages = max(10, math.ceil((wanted + 8) / 100) + 5)
    for _ in range(max_pages):
        batch = exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=page_limit)
        if not batch:
            break
        for row in batch:
            collected[int(row[0])] = row
        newest = max(int(row[0]) for row in batch)
        next_cursor = newest + tf_ms
        if next_cursor <= cursor or newest >= now - tf_ms:
            break
        cursor = next_cursor
    cutoff = now - tf_ms  # exclude the currently-forming candle
    rows = [collected[k] for k in sorted(collected) if k <= cutoff]
    return parse_ohlcv(rows)[-wanted:]


def get_markets(exchange) -> List[str]:
    markets = exchange.load_markets()
    symbols = []
    for symbol, market in markets.items():
        if market.get("active") is False:
            continue
        if market.get("spot") or market.get("type") == "spot":
            continue
        if not (market.get("swap") or market.get("future") or market.get("contract")):
            continue
        # Kraken Futures contract markets should expose a settlement currency or
        # an explicit linear/inverse contract flag in CCXT's normalized metadata.
        if market.get("settle") is None and not market.get("linear") and not market.get("inverse"):
            continue
        symbols.append(symbol)
    return sorted(set(symbols))


def market_tick_size(exchange, market: dict) -> Optional[float]:
    """Use explicit exchange tick metadata or CCXT precision mode; never invent a tick."""
    info = market.get("info") or {}
    for key in ("tickSize", "tick_size", "minPriceIncrement", "priceIncrement", "tick_size_in_quote"):
        raw = info.get(key)
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return value
        except (TypeError, ValueError):
            pass
    precision = (market.get("precision") or {}).get("price")
    try:
        p = float(precision)
        if p > 0 and math.isfinite(p):
            mode = getattr(exchange, "precisionMode", None)
            if mode == getattr(ccxt, "TICK_SIZE", object()):
                return p
            if mode == getattr(ccxt, "DECIMAL_PLACES", object()) and p.is_integer() and p >= 0:
                return 10.0 ** (-int(p))
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def calc_change(bars: List[Bar], periods: int) -> Optional[float]:
    if len(bars) <= periods or bars[-periods - 1].close == 0:
        return None
    return (bars[-1].close / bars[-periods - 1].close - 1.0) * 100.0


def process_fvg(bars: List[Bar], biases: List[Optional[int]], tick_size: Optional[float] = None) -> Tuple[bool, bool]:
    """Replay gaps using each candle's own completed-4h EMA bias.

    The returned booleans represent signals on the final closed 15m candle only.
    """
    if len(bars) != len(biases) or len(bars) < max(ATR_LEN + 3, VOL_AVG_LEN + 3):
        return False, False
    atrs = rma(true_ranges(bars), ATR_LEN)
    vols = sma([b.volume for b in bars], VOL_AVG_LEN)
    gaps: List[Gap] = []
    last_buy = last_sell = False
    for i, bar in enumerate(bars):
        if i < 2:
            continue
        atr = atrs[i]
        # Pine's safeAtr falls back to syminfo.mintick when ATR is na/zero.
        if atr is None or not math.isfinite(atr) or atr <= 0:
            if tick_size is None or tick_size <= 0:
                continue
            safe_atr = tick_size
        else:
            safe_atr = atr
        bias = biases[i]
        buy_signal = sell_signal = False

        # Update old gaps newest-to-oldest before detecting this candle's new gap.
        for gap in reversed(gaps):
            gap.age += 1
            if gap.direction == 1:
                gap.extreme = min(gap.extreme, bar.low)
                if bar.low <= gap.bot:
                    gap.mitigated = True
                if not gap.inverted and bar.close < gap.bot:
                    gap.inverted = True
                    if USE_IFVG and (bias is None or bias <= 0) and gap.grade >= MIN_GRADE:
                        sell_signal = True
                if USE_REJECTION and not gap.mitigated and not gap.inverted and not gap.reacted and gap.age >= 1:
                    touched = bar.low <= gap.top and bar.low >= gap.bot and bar.close > gap.bot
                    candle_ok = (not REQ_BULL_CLOSE) or bar.close > bar.open
                    if touched and candle_ok and gap.grade >= MIN_GRADE and (bias is None or bias >= 0):
                        gap.reacted = True
                        buy_signal = True
            else:
                gap.extreme = max(gap.extreme, bar.high)
                if bar.high >= gap.top:
                    gap.mitigated = True
                if not gap.inverted and bar.close > gap.top:
                    gap.inverted = True
                    if USE_IFVG and (bias is None or bias >= 0) and gap.grade >= MIN_GRADE:
                        buy_signal = True
                if USE_REJECTION and not gap.mitigated and not gap.inverted and not gap.reacted and gap.age >= 1:
                    touched = bar.high >= gap.bot and bar.high <= gap.top and bar.close < gap.top
                    candle_ok = (not REQ_BULL_CLOSE) or bar.close < bar.open
                    if touched and candle_ok and gap.grade >= MIN_GRADE and (bias is None or bias <= 0):
                        gap.reacted = True
                        sell_signal = True

        gaps = [g for g in gaps if g.age <= MAX_AGE]

        # FVG detection uses current candle and candle two bars earlier.
        prev2 = bars[i - 2]
        bull = bar.low > prev2.high
        bear = bar.high < prev2.low
        if bull or bear:
            top = bar.low if bull else prev2.low
            bot = prev2.high if bull else bar.high
            gap_atr = (top - bot) / safe_atr
            displacement = bars[i - 1]
            candle_range = displacement.high - displacement.low
            denominator = max(candle_range, tick_size or 0.0)
            if denominator <= 0:
                # No real mintick metadata and a zero-range candle: it cannot qualify.
                body_ratio = 0.0
            else:
                body_ratio = abs(displacement.close - displacement.open) / denominator
            disp3 = (displacement.high - displacement.low) / safe_atr
            vol_avg = vols[i]
            # Preserve Pine source semantics: hasVol checks current volume,
            # while the numerator is the displacement candle's volume.
            has_vol = bar.volume > 0
            vol_score = (
                min(displacement.volume / vol_avg, 2.0) / 2.0
                if has_vol and vol_avg is not None and vol_avg > 0 else 0.5
            )
            if gap_atr >= MIN_GAP_ATR and body_ratio >= MIN_BODY_RATIO:
                size_score = min(gap_atr / 1.0, 1.0)
                disp_score = min(disp3 / 2.0, 1.0)
                grade = min(10.0, (size_score * 0.40 + disp_score * 0.35 + vol_score * 0.25) * 10.0)
                # IMPORTANT: Pine stores every gap passing size/body filters,
                # even when grade < minGrade. minGrade is checked only when a
                # rejection or IFVG signal fires. Keeping low-grade gaps is
                # necessary because they still occupy the 14-gap array cap and
                # can be mitigated/inverted before later gaps are removed.
                if bull and ALLOW_BULL:
                    gaps.append(Gap(1, top, bot, grade, bar.ts, extreme=bar.low))
                if bear and ALLOW_BEAR:
                    gaps.append(Gap(-1, top, bot, grade, bar.ts, extreme=bar.high))
                if len(gaps) > MAX_GAPS:
                    gaps = gaps[-MAX_GAPS:]

        if i == len(bars) - 1:
            last_buy, last_sell = buy_signal, sell_signal
    return last_buy, last_sell


def split_telegram_message(message: str, limit: int = 3800) -> List[str]:
    """Split at line boundaries under Telegram's 4096-character message limit."""
    chunks: List[str] = []
    current = ""
    for line in message.splitlines() or [message]:
        # Defensive handling for an unexpectedly long single line.
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


def send_telegram(message: str) -> None:
    chunks = split_telegram_message(message)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("Telegram credentials missing; report printed only")
        for chunk in chunks:
            print(chunk)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    total = len(chunks)
    for index, chunk in enumerate(chunks, 1):
        payload = chunk if total == 1 else f"[{index}/{total}]\n{chunk}"
        response = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": payload}, timeout=20)
        response.raise_for_status()
        if index < total:
            time.sleep(0.15)


def fmt_pct(value: Optional[float]) -> str:
    return "N/A" if value is None else f"{value:+.2f}%"


def sort_signal_rows(rows: List[Tuple[str, dict, int]], side: int) -> None:
    """BUY: biggest positive 24h first; SELL: most negative 24h first."""
    if side == 1:
        rows.sort(key=lambda row: row[1]["change24"] if row[1]["change24"] is not None else float("-inf"), reverse=True)
    else:
        rows.sort(key=lambda row: row[1]["change24"] if row[1]["change24"] is not None else float("inf"))


def find_btc_symbol(exchange, symbols: List[str]) -> Optional[str]:
    markets = exchange.markets or {}
    candidates = []
    for symbol in symbols:
        market = markets.get(symbol, {})
        base = str(market.get("base") or "").upper()
        if base in ("BTC", "XBT"):
            # Prefer perpetual swaps over dated futures, then USD-quoted contracts.
            score = (2 if market.get("swap") else 0) + (1 if str(market.get("quote", "")).upper() in ("USD", "USDT") else 0)
            candidates.append((score, symbol))
    return max(candidates)[1] if candidates else None


def run_scan(exchange) -> None:
    symbols = get_markets(exchange)
    log.info("Scanning %d Kraken Futures markets", len(symbols))
    results: Dict[str, dict] = {}
    unavailable: List[str] = []
    btc_symbol = find_btc_symbol(exchange, symbols)
    markets = exchange.markets or {}
    tf_ms = int(exchange.parse_timeframe(TIMEFRAME) * 1000)
    htf_ms = int(exchange.parse_timeframe(HTF_TIMEFRAME) * 1000)

    for symbol in symbols:
        try:
            bars = fetch_history(exchange, symbol, TIMEFRAME, FIFTEEN_MIN_HISTORY)
            if len(bars) < max(300, LOGREG_LENGTH + 1):
                raise RuntimeError(f"insufficient 15m history ({len(bars)})")
            age_ms = exchange.milliseconds() - (bars[-1].ts + tf_ms)
            if age_ms > 15 * 60 * 1000:
                raise RuntimeError("15m data delayed")

            if USE_HTF:
                htf_bars = fetch_history(exchange, symbol, HTF_TIMEFRAME, HTF_HISTORY)
                if len(htf_bars) < HTF_EMA_LEN:
                    raise RuntimeError(f"insufficient closed 4h history for EMA50 ({len(htf_bars)})")
                htf_emas = htf_ema_series(htf_bars)
                htf_starts = [b.ts for b in htf_bars]
                biases = [htf_bias_at(b.ts, htf_bars, htf_emas, htf_ms, tf_ms, htf_starts) for b in bars]
                current_bias = biases[-1]
            else:
                biases = [0] * len(bars)
                current_bias = 0

            tick_size = market_tick_size(exchange, markets.get(symbol, {}))
            buy_raw, sell_raw = process_fvg(bars, biases, tick_size=tick_size)
            buy = buy_raw and logreg_confirm(bars, 1)
            sell = sell_raw and logreg_confirm(bars, -1)
            # A signal with no usable current HTF EMA cannot be considered confirmed.
            if USE_HTF and current_bias is None:
                buy = sell = False

            results[symbol] = {
                "buy": bool(buy), "sell": bool(sell),
                "change24": calc_change(bars, 96),
                "change1": calc_change(bars, 4),
                "bias": current_bias,
            }
        except Exception as exc:
            log.warning("Skipping %s: %s", symbol, exc)
            unavailable.append(symbol)

    btc = results.get(btc_symbol) if btc_symbol else None
    lines = ["📡 SCANNER 1 | KRAKEN FUTURES"]
    btc_signal = bool(btc and (btc["buy"] or btc["sell"]))

    if btc_signal:
        if btc["buy"]:
            lines.append(f"🟢 BUY | BTC | 24h {fmt_pct(btc['change24'])} | 1h {fmt_pct(btc['change1'])}")
        if btc["sell"]:
            lines.append(f"🔴 SELL | BTC | 24h {fmt_pct(btc['change24'])} | 1h {fmt_pct(btc['change1'])}")

        alt_rows: List[Tuple[str, dict, int]] = []
        for symbol, item in results.items():
            if symbol == btc_symbol:
                continue
            if item["buy"]:
                alt_rows.append((symbol, item, 1))
            if item["sell"]:
                alt_rows.append((symbol, item, -1))

        # One BTC direction: matching alts first, then opposite alts.
        # If BTC simultaneously emits both directions, keep every alt signal and
        # group deterministically by BUY then SELL rather than discarding a side.
        if btc["buy"] and not btc["sell"]:
            aligned = [r for r in alt_rows if r[2] == 1]
            opposite = [r for r in alt_rows if r[2] == -1]
            sort_signal_rows(aligned, 1)
            sort_signal_rows(opposite, -1)
            ordered = aligned + opposite
        elif btc["sell"] and not btc["buy"]:
            aligned = [r for r in alt_rows if r[2] == -1]
            opposite = [r for r in alt_rows if r[2] == 1]
            sort_signal_rows(aligned, -1)
            sort_signal_rows(opposite, 1)
            ordered = aligned + opposite
        else:
            buys = [r for r in alt_rows if r[2] == 1]
            sells = [r for r in alt_rows if r[2] == -1]
            sort_signal_rows(buys, 1)
            sort_signal_rows(sells, -1)
            ordered = buys + sells

        for symbol, item, side in ordered:
            lines.append(f"{'🟢 BUY' if side == 1 else '🔴 SELL'} | {symbol} | 24h {fmt_pct(item['change24'])} | 1h {fmt_pct(item['change1'])}")
    else:
        if btc:
            bias = btc.get("bias")
            bias_text = "BULLISH" if bias == 1 else "BEARISH" if bias == -1 else "UNAVAILABLE"
            lines.append(f"BTC 4H EMA50 BIAS: {bias_text} | 24h {fmt_pct(btc['change24'])} | 1h {fmt_pct(btc['change1'])}")
            if bias in (1, -1):
                aligned = []
                opposite = []
                for symbol, item in results.items():
                    if symbol == btc_symbol:
                        continue
                    if item["buy"]:
                        (aligned if bias == 1 else opposite).append((symbol, item, 1))
                    if item["sell"]:
                        (aligned if bias == -1 else opposite).append((symbol, item, -1))
                sort_signal_rows(aligned, bias)
                sort_signal_rows(opposite, -bias)
                for symbol, item, side in aligned + opposite:
                    lines.append(f"{'🟢 BUY' if side == 1 else '🔴 SELL'} | {symbol} | 24h {fmt_pct(item['change24'])} | 1h {fmt_pct(item['change1'])}")
        else:
            lines.append("BTC STATUS: UNAVAILABLE / DATA DELAYED")

    if unavailable:
        lines.append("⚠️ UNAVAILABLE / DATA DELAYED: " + ", ".join(unavailable[:40]))
        if len(unavailable) > 40:
            lines.append(f"... and {len(unavailable) - 40} more")
    send_telegram("\n".join(lines))


def main() -> None:
    exchange = ccxt.krakenfutures({"enableRateLimit": True, "timeout": 30000})
    exchange.options["defaultType"] = "future"
    while True:
        started = time.time()
        try:
            run_scan(exchange)
        except Exception:
            log.exception("Global scan failure")
            send_telegram("⚠️ SCANNER 1: GLOBAL DATA/API ERROR; scan report unavailable")
        elapsed = time.time() - started
        time.sleep(max(5, SCAN_INTERVAL_SECONDS - elapsed))


if __name__ == "__main__":
    main()
