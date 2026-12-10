#!/usr/bin/env python3
"""Causal structural 4h trend-start catalogue with a separate 1h early-warning path.

This study deliberately does not define a trend start only by an Impulse-MACD cross.
It compares structural and momentum event families on closed candles, then simulates
next-bar entries with conservative stops. Research only; never changes production.
"""
from __future__ import annotations
import argparse, bisect, csv, datetime, gzip, json, math, statistics
from collections import defaultdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scanner as s

TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
HORIZON = {"1h": 48, "4h": 42}
BREAKOUT_WINDOWS = (10, 20)
STOP_ATR = 1.5
TARGET_R = 1.5
COST_BPS = (5, 10, 20)


def load_coverage(data_dir):
    with (data_dir / "coverage.csv").open(newline="", encoding="utf-8") as f:
        return {(r["symbol"], r["venue"], r["timeframe"]): r for r in csv.DictReader(f)}


def load_candles(data_dir, row):
    if not row or not row.get("file"):
        return []
    path = data_dir / row["file"]
    if not path.exists():
        return []
    out = []
    with gzip.open(path, "rt", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                stamp = r.get("timestamp_ms") or r.get("time")
                out.append(s.Candle(
                    time=int(float(stamp)), open=float(r["open"]),
                    high=float(r["high"]), low=float(r["low"]),
                    close=float(r["close"]), volume=float(r.get("volume") or 0),
                ))
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
    by_time = {x.time: x for x in out}
    return [by_time[k] for k in sorted(by_time)]


def contiguous(candles, start, end, interval):
    return all(candles[j].time - candles[j-1].time == interval
               for j in range(start + 1, end + 1))


def simulate(candles, i, direction, atr, interval, horizon):
    entry_i = i + 1
    end = entry_i + horizon - 1
    if end >= len(candles) or not contiguous(candles, i, end, interval):
        return None
    entry = float(candles[entry_i].open)
    risk = float(atr) * STOP_ATR
    if not math.isfinite(risk) or risk <= 0 or entry <= 0:
        return None
    sign = 1 if direction == "BUY" else -1
    stop = entry - sign * risk
    target = entry + sign * risk * TARGET_R
    outcome, exit_price, exit_i = "TIMEOUT", float(candles[end].close), end
    for j in range(entry_i, end + 1):
        bar = candles[j]
        stop_hit = bar.low <= stop if direction == "BUY" else bar.high >= stop
        target_hit = bar.high >= target if direction == "BUY" else bar.low <= target
        if stop_hit and target_hit:
            outcome, exit_price, exit_i = "LOSS_SAME_BAR_CONSERVATIVE", stop, j
            break
        if stop_hit:
            outcome, exit_price, exit_i = "LOSS", stop, j
            break
        if target_hit:
            outcome, exit_price, exit_i = "WIN", target, j
            break
    before_exit = candles[entry_i:exit_i]
    highs = [entry, exit_price] + [float(x.high) for x in before_exit]
    lows = [entry, exit_price] + [float(x.low) for x in before_exit]
    if direction == "BUY":
        mfe = (max(highs) - entry) / risk
        mae = (min(lows) - entry) / risk
    else:
        mfe = (entry - min(lows)) / risk
        mae = (entry - max(highs)) / risk
    gross = ((exit_price - entry) / risk) * sign
    return {
        "outcome": outcome, "realized_r": gross, "mfe_r": mfe, "mae_r": mae,
        "entry_price": entry, "exit_price": exit_price,
        "exit_time_ms": candles[exit_i].time + interval,
        **{f"net_r_{bps}bps": gross - (entry * bps / 10000.0) / risk for bps in COST_BPS},
    }


def build_features(candles):
    n = len(candles)
    atr = s.atr_values(candles, 14)
    adx = s.adx_values(candles, 14)
    md, sig = s.impulse_macd_series(candles)
    sqz = s.sqzmom_histogram(candles)
    colors = s.histogram_colors(sqz)
    ema20 = s.ema([float(x.close) for x in candles], 20)
    features = []
    for i, c in enumerate(candles):
        prior20 = candles[max(0, i-20):i]
        prior10 = candles[max(0, i-10):i]
        prior40 = candles[max(0, i-40):i]
        prev_atr = atr[i-1] if i > 0 else None
        tr = max(c.high-c.low, abs(c.high-candles[i-1].close), abs(c.low-candles[i-1].close)) if i else c.high-c.low
        atr_hist = [float(x) for x in atr[max(0, i-60):i] if x is not None and math.isfinite(float(x))]
        atr_rank = (sum(x <= float(prev_atr) for x in atr_hist) / len(atr_hist)) if atr_hist and prev_atr else None
        prior_vol = [float(x.volume) for x in prior20 if float(x.volume) > 0]
        vol_med = statistics.median(prior_vol) if prior_vol else None
        vol_ratio = float(c.volume) / vol_med if vol_med and vol_med > 0 else None
        rng = max(0.0, float(c.high)-float(c.low))
        clv = (float(c.close)-float(c.low))/rng if rng > 0 else 0.5
        hist = float(md[i])-float(sig[i]) if md[i] is not None and sig[i] is not None else None
        hist_prev = float(md[i-3])-float(sig[i-3]) if i >= 3 and md[i-3] is not None and sig[i-3] is not None else None
        er = s._timeframe_efficiency_ratio(candles[:i+1], 14) if i >= 14 else None
        hi20 = max((float(x.high) for x in prior20), default=None)
        lo20 = min((float(x.low) for x in prior20), default=None)
        hi10 = max((float(x.high) for x in prior10), default=None)
        lo10 = min((float(x.low) for x in prior10), default=None)
        hi40 = max((float(x.high) for x in prior40), default=None)
        lo40 = min((float(x.low) for x in prior40), default=None)
        features.append({
            "atr": float(atr[i]) if atr[i] is not None else None,
            "adx": float(adx[i]) if adx[i] is not None else None,
            "adx_rising": bool(adx[i] is not None and i >= 3 and adx[i-3] is not None and adx[i] > adx[i-3]),
            "er": float(er) if er is not None else None,
            "atr_rank_60": atr_rank,
            "tr_atr_prev": tr / float(prev_atr) if prev_atr and prev_atr > 0 else None,
            "volume_ratio_20": vol_ratio,
            "close_location": clv,
            "body_atr": abs(float(c.close)-float(c.open))/float(prev_atr) if prev_atr and prev_atr > 0 else None,
            "range20_atr": (hi20-lo20)/float(prev_atr) if hi20 is not None and lo20 is not None and prev_atr and prev_atr > 0 else None,
            "prior_high20": hi20, "prior_low20": lo20,
            "prior_high10": hi10, "prior_low10": lo10,
            "prior_high40": hi40, "prior_low40": lo40,
            "ema20_slope_atr": (float(ema20[i])-float(ema20[i-3]))/float(prev_atr) if i >= 3 and ema20[i] is not None and ema20[i-3] is not None and prev_atr else None,
            "impulse_hist": hist,
            "impulse_hist_change3": hist-hist_prev if hist is not None and hist_prev is not None else None,
            "sqzmom": float(sqz[i]) if sqz[i] is not None else None,
            "sqzmom_color": colors[i],
            "roc3": float(c.close)/float(candles[i-3].close)-1 if i >= 3 and candles[i-3].close else None,
        })
    return features


def candidates_for_series(candles, features, timeframe, asset, venue, daily, hourly, btc_daily=None, btc_same_tf=None):
    interval = TF_MS[timeframe]
    horizon = HORIZON[timeframe]
    rows = []
    daily_close_times = [x.time + TF_MS["1d"] for x in daily]
    daily_closes = [float(x.close) for x in daily]
    daily_ema = s.ema(daily_closes, 20) if daily else []
    daily_features = build_features(daily) if daily else []
    hourly_close_times = [x.time + TF_MS["1h"] for x in hourly]
    hourly_closes = [float(x.close) for x in hourly]
    hourly_ema = s.ema(hourly_closes, 20) if hourly else []
    btc_daily_close_times = [x.time + TF_MS["1d"] for x in (btc_daily or [])]
    btc_daily_closes = [float(x.close) for x in (btc_daily or [])]
    btc_daily_ema = s.ema(btc_daily_closes, 20) if btc_daily else []
    btc_daily_features = build_features(btc_daily) if btc_daily else []
    btc_tf_close_times = [x.time + interval for x in (btc_same_tf or [])]
    btc_tf_closes = [float(x.close) for x in (btc_same_tf or [])]
    for i in range(65, len(candles)-horizon-1):
        f = features[i]
        p = features[i-1]
        if f["atr"] is None or f["prior_high20"] is None or f["prior_low20"] is None:
            continue
        c, prev = candles[i], candles[i-1]
        families = []
        # Structural range breaks: the prior range is fixed before the current close.
        for window, high_key, low_key in (
            (10, "prior_high10", "prior_low10"),
            (20, "prior_high20", "prior_low20"),
            (40, "prior_high40", "prior_low40"),
        ):
            high, low = f[high_key], f[low_key]
            prev_high, prev_low = p[high_key], p[low_key]
            if high is not None and prev_high is not None and c.close > high and prev.close <= prev_high:
                families.append((f"range_break_{window}", "BUY"))
            if low is not None and prev_low is not None and c.close < low and prev.close >= prev_low:
                families.append((f"range_break_{window}", "SELL"))
        # Liquidity sweep followed by close reclaim of the pre-existing range.
        for window, low_key, high_key in (
            (10, "prior_low10", "prior_high10"),
            (20, "prior_low20", "prior_high20"),
            (40, "prior_low40", "prior_high40"),
        ):
            low, high = f[low_key], f[high_key]
            if low is not None and c.low < low and c.close > low and f["close_location"] >= 0.65:
                families.append((f"sweep_reclaim_{window}", "BUY"))
            if high is not None and c.high > high and c.close < high and f["close_location"] <= 0.35:
                families.append((f"sweep_reclaim_{window}", "SELL"))
        # Compression-to-expansion: low prior ATR percentile, then directional range expansion.
        if p["atr_rank_60"] is not None and p["atr_rank_60"] <= 0.30 and f["tr_atr_prev"] is not None and f["tr_atr_prev"] >= 1.20:
            if f["close_location"] >= 0.70:
                families.append(("compression_release", "BUY"))
            if f["close_location"] <= 0.30:
                families.append(("compression_release", "SELL"))
        # Exact LazyBear transition is a control feature, not the only event definition.
        prev_h, cur_h = p["impulse_hist"], f["impulse_hist"]
        if prev_h is not None and cur_h is not None:
            if prev_h <= 0 < cur_h:
                families.append(("impulse_transition", "BUY"))
            if prev_h >= 0 > cur_h:
                families.append(("impulse_transition", "SELL"))
        if f["volume_ratio_20"] is not None and f["volume_ratio_20"] >= 1.50:
            for fam, side in list(families):
                if fam.startswith("range_break_"):
                    families.append(("volume_" + fam, side))
        if not families:
            continue
        # Context uses only the last fully closed daily/hourly bars at this timestamp.
        event_close = c.time + interval
        di = bisect.bisect_right(daily_close_times, event_close) - 1
        hi = bisect.bisect_right(hourly_close_times, event_close) - 1
        bi = bisect.bisect_right(btc_daily_close_times, event_close) - 1
        bti = bisect.bisect_right(btc_tf_close_times, event_close) - 1
        daily_dir = "BUY" if di >= 24 and daily_ema[di] is not None and daily_closes[di] > daily_ema[di] else "SELL" if di >= 24 and daily_ema[di] is not None and daily_closes[di] < daily_ema[di] else None
        hourly_dir = "BUY" if hi >= 24 and hourly_ema[hi] is not None and hourly_closes[hi] > hourly_ema[hi] else "SELL" if hi >= 24 and hourly_ema[hi] is not None and hourly_closes[hi] < hourly_ema[hi] else None
        btc_daily_dir = "BUY" if bi >= 24 and btc_daily_ema[bi] is not None and btc_daily_closes[bi] > btc_daily_ema[bi] else "SELL" if bi >= 24 and btc_daily_ema[bi] is not None and btc_daily_closes[bi] < btc_daily_ema[bi] else None
        daily_adx = daily_features[di].get("adx") if di >= 0 and daily_features else None
        daily_adx_rising = daily_features[di].get("adx_rising") if di >= 0 and daily_features else None
        daily_er = daily_features[di].get("er") if di >= 0 and daily_features else None
        btc_daily_adx = btc_daily_features[bi].get("adx") if bi >= 0 and btc_daily_features else None
        btc_daily_er = btc_daily_features[bi].get("er") if bi >= 0 and btc_daily_features else None
        asset_daily_roc3 = daily_closes[di] / daily_closes[di-3] - 1 if di >= 3 and daily_closes[di-3] else None
        asset_daily_roc7 = daily_closes[di] / daily_closes[di-7] - 1 if di >= 7 and daily_closes[di-7] else None
        btc_daily_roc3 = btc_daily_closes[bi] / btc_daily_closes[bi-3] - 1 if bi >= 3 and btc_daily_closes[bi-3] else None
        btc_daily_roc7 = btc_daily_closes[bi] / btc_daily_closes[bi-7] - 1 if bi >= 7 and btc_daily_closes[bi-7] else None
        btc_tf_roc3 = btc_tf_closes[bti] / btc_tf_closes[bti-3] - 1 if bti >= 3 and btc_tf_closes[bti-3] else None
        relative_roc3_vs_btc = f["roc3"] - btc_tf_roc3 if f["roc3"] is not None and btc_tf_roc3 is not None else None
        relative_daily_roc3_vs_btc = asset_daily_roc3 - btc_daily_roc3 if asset_daily_roc3 is not None and btc_daily_roc3 is not None else None
        relative_daily_roc7_vs_btc = asset_daily_roc7 - btc_daily_roc7 if asset_daily_roc7 is not None and btc_daily_roc7 is not None else None
        for family, direction in families:
            result = simulate(candles, i, direction, f["atr"], interval, horizon)
            if result is None:
                continue
            rows.append({
                "asset": asset, "venue": venue, "timeframe": timeframe,
                "family": family, "direction": direction,
                "signal_time_ms": event_close, "signal_time_utc": __import__("datetime").datetime.fromtimestamp(event_close/1000, __import__("datetime").timezone.utc).isoformat(),
                "daily_direction": daily_dir, "hourly_direction": hourly_dir,
                "btc_daily_direction": btc_daily_dir,
                "daily_aligned": daily_dir == direction if daily_dir else None,
                "hourly_aligned": hourly_dir == direction if hourly_dir else None,
                "btc_daily_aligned": btc_daily_dir == direction if btc_daily_dir else None,
                "daily_adx": daily_adx, "daily_adx_rising": daily_adx_rising, "daily_er": daily_er,
                "btc_daily_adx": btc_daily_adx, "btc_daily_er": btc_daily_er,
                "relative_roc3_vs_btc": relative_roc3_vs_btc,
                "relative_daily_roc3_vs_btc": relative_daily_roc3_vs_btc,
                "relative_daily_roc7_vs_btc": relative_daily_roc7_vs_btc,
                **{k: f[k] for k in ("atr_rank_60","tr_atr_prev","volume_ratio_20","adx","adx_rising","er","close_location","body_atr","range20_atr","ema20_slope_atr","impulse_hist","impulse_hist_change3","sqzmom","sqzmom_color","roc3")},
                **result,
            })
    return rows


def dedupe(rows):
    kept, last = [], {}
    for row in sorted(rows, key=lambda x: (x["asset"],x["venue"],x["timeframe"],x["family"],x["direction"],x["signal_time_ms"])):
        key=(row["asset"],row["venue"],row["timeframe"],row["family"],row["direction"])
        cooldown = 42 * TF_MS[row["timeframe"]]
        if row["signal_time_ms"] - last.get(key, -10**30) < cooldown:
            continue
        kept.append(row)
        last[key]=row["signal_time_ms"]
    return kept


def unique_episodes(rows):
    episodes = []
    last = {}
    for row in sorted(rows, key=lambda x: (x["asset"], x["venue"], x["timeframe"], x["direction"], x["signal_time_ms"])):
        key = (row["asset"], row["venue"], row["timeframe"], row["direction"])
        cooldown = 42 * TF_MS[row["timeframe"]]
        previous = last.get(key)
        if previous is not None and row["signal_time_ms"] - previous["signal_time_ms"] <= cooldown:
            previous["families"].add(row["family"])
            previous["last_time_ms"] = row["signal_time_ms"]
        else:
            episode = {"asset": row["asset"], "venue": row["venue"], "timeframe": row["timeframe"],
                       "direction": row["direction"], "signal_time_ms": row["signal_time_ms"],
                       "last_time_ms": row["signal_time_ms"], "families": {row["family"]}}
            episodes.append(episode)
            last[key] = episode
    for episode in episodes:
        episode["families"] = sorted(episode["families"])
    return episodes


def early_warning_linkage(episodes):
    structural_families = {"range_break_20", "sweep_reclaim_20", "sweep_reclaim_40", "compression_release"}
    early_families = {"range_break_10", "range_break_20", "sweep_reclaim_10", "sweep_reclaim_20", "sweep_reclaim_40", "compression_release"}
    four_hour = [e for e in episodes if e["timeframe"] == "4h" and set(e["families"]) & structural_families]
    one_hour = [e for e in episodes if e["timeframe"] == "1h" and set(e["families"]) & early_families]
    by_key = defaultdict(list)
    for event in four_hour:
        by_key[(event["asset"], event["venue"], event["direction"])].append(event["signal_time_ms"])
    result = {}
    for venue in ("spot", "futures"):
        result[venue] = {}
        for side in ("BUY", "SELL"):
            sample = [e for e in one_hour if e["venue"] == venue and e["direction"] == side]
            leads = []
            for event in sample:
                future = [t for t in by_key[(event["asset"], venue, side)] if 0 <= t - event["signal_time_ms"] <= 24 * 3_600_000]
                if future:
                    leads.append((min(future) - event["signal_time_ms"]) / 60_000)
            result[venue][side] = {
                "one_hour_early_episodes": len(sample),
                "matched_to_4h_structural_start_within_24h": len(leads),
                "unmatched_within_24h": len(sample) - len(leads),
                "match_rate": len(leads) / len(sample) if sample else None,
                "median_lead_minutes": statistics.median(leads) if leads else None,
                "mean_lead_minutes": statistics.mean(leads) if leads else None,
            }
    return result


def candidate_filter_report(rows):
    variants = {
        "daily_aligned": lambda r: r.get("daily_aligned") is True,
        "daily_aligned_atr_rank_le_25pct": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25,
        "plus_adx_not_rising": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and not r.get("adx_rising", False),
        "plus_adx_not_rising_volume_lt4": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and not r.get("adx_rising", False) and r.get("volume_ratio_20") is not None and r["volume_ratio_20"] < 4.0,
        "plus_btc_daily_bearish": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("btc_daily_direction") == "SELL",
        "plus_relative_4h_weakness": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("relative_roc3_vs_btc") is not None and r["relative_roc3_vs_btc"] < 0,
        "plus_relative_daily_7d_weakness": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("relative_daily_roc7_vs_btc") is not None and r["relative_daily_roc7_vs_btc"] < 0,
        "plus_daily_adx_gt20": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("daily_adx") is not None and r["daily_adx"] > 20,
        "plus_daily_er_gt025": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("daily_er") is not None and r["daily_er"] > 0.25,
        "plus_daily_er_gt035": lambda r: r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("daily_er") is not None and r["daily_er"] > 0.35,
    }
    families = ("sweep_reclaim_20", "range_break_10", "compression_release")
    out = {}
    for venue in ("spot", "futures"):
        out[venue] = {}
        for family in families:
            out[venue][family] = {}
            base = [r for r in rows if r["timeframe"] == "4h" and r["venue"] == venue and r["family"] == family and r["direction"] == "SELL"]
            for name, predicate in variants.items():
                selected = [r for r in base if predicate(r)]
                monthly = defaultdict(list)
                for row in selected:
                    month = datetime.datetime.fromtimestamp(row["signal_time_ms"] / 1000, datetime.timezone.utc).strftime("%Y-%m")
                    monthly[month].append(row)
                out[venue][family][name] = {
                    "summary": summarize(selected),
                    "monthly": {m: summarize(v) for m, v in sorted(monthly.items())},
                }
    return out


def summarize(rows):
    if not rows:
        return {"signals":0}
    wins=sum(x["outcome"]=="WIN" for x in rows)
    losses=sum(x["outcome"].startswith("LOSS") for x in rows)
    timeouts=sum(x["outcome"]=="TIMEOUT" for x in rows)
    resolved=wins+losses
    out={"signals":len(rows),"resolved":resolved,"wins":wins,"losses":losses,"timeouts":timeouts,
         "win_rate":wins/resolved if resolved else None}
    for key in ("realized_r","mfe_r","mae_r","net_r_5bps","net_r_10bps","net_r_20bps"):
        vals=[float(x[key]) for x in rows if x.get(key) is not None]
        out["avg_"+key]=sum(vals)/len(vals) if vals else None
        out["median_"+key]=statistics.median(vals) if vals else None
    out["assets"]=len({x["asset"] for x in rows})
    out["daily_aligned_n"]=sum(x.get("daily_aligned") is True for x in rows)
    out["daily_aligned_net10"]=(
        sum(x["net_r_10bps"] for x in rows if x.get("daily_aligned") is True) /
        sum(x.get("daily_aligned") is True for x in rows)
    ) if any(x.get("daily_aligned") is True for x in rows) else None
    return out


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data",default="scanner3_research_data")
    ap.add_argument("--output",default="scanner3_structural_trend_start.json")
    args=ap.parse_args()
    data=Path(args.data); coverage=load_coverage(data)
    assets=sorted({k[0] for k in coverage})
    rows=[]
    for venue in ("spot","futures"):
        btc_daily=load_candles(data,coverage.get(("BTC",venue,"1d")))
        for asset in assets:
            daily=load_candles(data,coverage.get((asset,venue,"1d")))
            hourly=load_candles(data,coverage.get((asset,venue,"1h")))
            for tf in ("4h","1h"):
                candles=load_candles(data,coverage.get((asset,venue,tf)))
                if len(candles)<100:
                    continue
                btc_same_tf=load_candles(data,coverage.get(("BTC",venue,tf)))
                features=build_features(candles)
                rows.extend(candidates_for_series(candles,features,tf,asset,venue,daily,hourly,btc_daily,btc_same_tf))
    clustered=dedupe(rows)
    episodes=unique_episodes(rows)
    linkage=early_warning_linkage(episodes)
    filters=candidate_filter_report(clustered)
    report={}
    for tf in ("4h","1h"):
        report[tf]={}
        for venue in ("spot","futures"):
            report[tf][venue]={}
            for family in sorted({x["family"] for x in rows if x["timeframe"]==tf and x["venue"]==venue}):
                report[tf][venue][family]={}
                for side in ("BUY","SELL"):
                    raw=[x for x in rows if x["timeframe"]==tf and x["venue"]==venue and x["family"]==family and x["direction"]==side]
                    ded=[x for x in clustered if x["timeframe"]==tf and x["venue"]==venue and x["family"]==family and x["direction"]==side]
                    report[tf][venue][family][side]={"raw":summarize(raw),"deduplicated":summarize(ded)}
    payload={
        "dataset":{"assets":len(assets),"coverage_rows":len(coverage),"spot_assets":len({k[0] for k in coverage if k[1]=="spot"}),"futures_assets":len({k[0] for k in coverage if k[1]=="futures"})},
        "method":"Independent causal structural candidates on closed 4h and 1h candles; next-bar open entries; 1.5 ATR stop; 1.5R target; conservative same-bar stop first; full-horizon MFE/MAE excluded from trade-lifetime metrics.",
        "candidate_families":["range_break_10","range_break_20","range_break_40","volume_range_break_10","volume_range_break_20","volume_range_break_40","sweep_reclaim_10","sweep_reclaim_20","sweep_reclaim_40","compression_release","impulse_transition"],
        "raw_candidate_count":len(rows),
        "family_deduplicated_candidate_count":len(clustered),
        "unique_directional_episode_count":len(episodes),
        "unique_directional_episodes_by_timeframe_venue":{
            tf:{venue:sum(e["timeframe"]==tf and e["venue"]==venue for e in episodes) for venue in ("spot","futures")}
            for tf in ("4h","1h")
        },
        "early_warning_linkage":linkage,
        "candidate_filter_report":filters,
        "summary":report,"records":rows,
        "limitations":[
            "The 4h structural candidates are research labels, not production-approved trend signals.",
            "Spot lower-timeframe entry execution is not evaluated here; Spot 4h/1h trend discovery is evaluated separately from Futures.",
            "No historical order-book, funding, open-interest or liquidation series is synthesized.",
            "The 1h path is an early-warning candidate; it is not allowed to replace 4h confirmation until its independent value is proven.",
            "Asset/time holdout and bootstrap confidence intervals must be run after the candidate families are frozen.",
        ],
    }
    out=Path(args.output); out.write_text(json.dumps(payload,indent=2,allow_nan=False),encoding="utf-8")
    if rows:
        with out.with_suffix(".csv").open("w",newline="",encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0].keys()));w.writeheader();w.writerows(rows)
    md=["# Scanner 3 — structural 4h trend-start and 1h early-warning study","",
        f"- Frozen assets: {payload['dataset']['assets']}; raw candidates: {len(rows)}; family-deduplicated candidates: {len(clustered)}; unique directional episodes across families: {len(episodes)}.",
        "- Trend candidates include 10/20/40-bar range breaks and liquidity sweeps, compression releases and exact Impulse-MACD transitions.",
        "- Impulse-MACD is one control family, not the sole trend-start definition.",
        "- All features use closed candles; entries use the next bar open; future candles are used only for trade outcomes.","",
        "## 1h early-warning linkage to a 4h structural start",""]
    for venue, sides in linkage.items():
        for side, item in sides.items():
            md.append(f"- {venue} {side}: {item['one_hour_early_episodes']} 1h episodes; {item['matched_to_4h_structural_start_within_24h']} matched to a same-direction 4h structural event within 24h; median lead {item['median_lead_minutes']} minutes.")
    md += ["","## 4h bearish sweep/reclaim context ablation",""]
    for venue, families in filters.items():
        md.append(f"### {venue}")
        for family, variants in families.items():
            md.append(f"#### {family}")
            for name, item in variants.items():
                x=item["summary"]
                md.append(f"- {name}: n={x.get('signals',0)}, assets={x.get('assets',0)}, net10={x.get('avg_net_r_10bps')}, net20={x.get('avg_net_r_20bps')}.")
            md.append("")
    md += ["","## Results by timeframe, venue, family and direction",""]
    for tf,venues in report.items():
        md += [f"### {tf}",""]
        for venue,families in venues.items():
            md += [f"#### {venue}",""]
            for family,sides in families.items():
                for side,scopes in sides.items():
                    x=scopes["deduplicated"]
                    md.append(f"- {family} {side}: n={x.get('signals',0)}, assets={x.get('assets',0)}, win rate={x.get('win_rate')}, net R 5/10/20 bps={x.get('avg_net_r_5bps')}/{x.get('avg_net_r_10bps')}/{x.get('avg_net_r_20bps')}.")
            md.append("")
    md += ["## Limitations",""]+["- "+x for x in payload["limitations"]]
    out.with_suffix(".md").write_text("\n".join(md)+"\n",encoding="utf-8")
    print(json.dumps({"raw_candidate_count":len(rows),"family_deduplicated_candidate_count":len(clustered),"unique_directional_episode_count":len(episodes),"summary":report},indent=2,allow_nan=False))


if __name__=="__main__":
    main()
