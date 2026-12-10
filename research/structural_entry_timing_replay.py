#!/usr/bin/env python3
"""Entry timing after a filtered 4h structural SELL sweep/reclaim.

The 4h setup is fixed from the first structural catalogue. This script compares
next-5m, SQZMOM, 5m sweep/reclaim and EMA20-reclaim entries after that 4h event.
Research only; no production signal code is changed.
"""
from __future__ import annotations
import argparse, csv, json, random, statistics
from pathlib import Path
import structural_trend_start_study as structural
import trend_cross_entry_replay as replay

METHODS = (
    "immediate_5m", "sqzmom5", "sqzmom5_15m_impulse",
    "sweep_reclaim5", "sweep_reclaim5_15m_impulse",
    "ema20_reclaim5", "ema20_reclaim5_15m_impulse", "pullback_sqzmom5",
)
VARIANTS = {
    "core_daily_bearish_atr_rank_le_25pct": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25,
    "core_plus_adx_not_rising": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and not r.get("adx_rising", False),
    "core_plus_adx_not_rising_volume_lt4": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and not r.get("adx_rising", False) and r.get("volume_ratio_20") is not None and r["volume_ratio_20"] < 4.0,
}


def stats(rows):
    if not rows:
        return {"signals": 0}
    out = replay.summarize_basic(rows)
    out["assets"] = len({r["asset"] for r in rows})
    out["timeouts"] = sum(r.get("outcome") == "TIMEOUT" for r in rows)
    out["median_net_r_10bps"] = statistics.median(r["net_r_10bps"] for r in rows)
    return out


def diagnostics(rows, seed=3972026):
    if not rows:
        return {"time_split": {}, "asset_folds": [], "asset_bootstrap_95": {}}
    ordered = sorted(rows, key=lambda r: r["signal_time_ms"])
    cut = ordered[int(0.70 * (len(ordered) - 1))]["signal_time_ms"]
    train = [r for r in rows if r["signal_time_ms"] <= cut]
    test = [r for r in rows if r["signal_time_ms"] > cut]
    assets = sorted({r["asset"] for r in rows})
    folds = []
    for i in range(5):
        held = set(assets[i::5])
        sample = [r for r in rows if r["asset"] in held]
        folds.append({"fold": i + 1, "assets": len(held), **stats(sample)})
    groups = {a: [r for r in rows if r["asset"] == a] for a in assets}
    rng = random.Random(seed)
    boot10, boot20 = [], []
    for _ in range(3000):
        sample = []
        for _ in assets:
            sample.extend(groups[rng.choice(assets)])
        boot10.append(statistics.mean(r["net_r_10bps"] for r in sample))
        boot20.append(statistics.mean(r["net_r_20bps"] for r in sample))
    boot10.sort(); boot20.sort()
    return {
        "time_split": {"cut_time_ms": cut, "train": stats(train), "diagnostic_later_period": stats(test),
                       "warning": "Diagnostic only: the setup and variants were selected after inspecting the same 100-asset sample."},
        "asset_folds": folds,
        "asset_bootstrap_95": {"net_r_10bps": [boot10[75], boot10[2924]],
                               "net_r_20bps": [boot20[75], boot20[2924]]},
    }


def discover_filtered_events(data_dir, coverage):
    all_rows = []
    assets = sorted({k[0] for k in coverage if k[1] == "futures"})
    for asset in assets:
        daily = structural.load_candles(data_dir, coverage.get((asset, "futures", "1d")))
        hourly = structural.load_candles(data_dir, coverage.get((asset, "futures", "1h")))
        candles = structural.load_candles(data_dir, coverage.get((asset, "futures", "4h")))
        if len(candles) < 100:
            continue
        feats = structural.build_features(candles)
        all_rows.extend(structural.candidates_for_series(candles, feats, "4h", asset, "futures", daily, hourly))
    family_rows = structural.dedupe(all_rows)
    base_rows = [r for r in family_rows if r["timeframe"] == "4h" and r["venue"] == "futures"
                 and r["family"] == "sweep_reclaim_20" and r["direction"] == "SELL"]
    return base_rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="scanner3_research_data")
    ap.add_argument("--output", default="scanner3_structural_entry_timing.json")
    args = ap.parse_args()
    data_dir = Path(args.data)
    coverage = replay.load_coverage(data_dir)
    structural_rows = discover_filtered_events(data_dir, coverage)
    all_records, variant_debug, candidate_counts = [], {}, {}

    for variant, predicate in VARIANTS.items():
        selected = [r for r in structural_rows if predicate(r)]
        candidate_counts[variant] = {
            "events": len(selected), "assets": len({r["asset"] for r in selected}),
            "start_time_min_ms": min((r["signal_time_ms"] for r in selected), default=None),
            "start_time_max_ms": max((r["signal_time_ms"] for r in selected), default=None),
        }
        events = [{
            "asset": r["asset"], "venue": "futures", "timeframe": "4h",
            "direction": "SELL", "event_time_ms": int(r["signal_time_ms"]),
            "daily_direction": r.get("daily_direction"),
            "btc_daily_direction": None,
        } for r in selected]
        records, debug = replay.entry_family_replay(data_dir, coverage, events)
        for row in records:
            row["candidate_variant"] = variant
            row["start_family"] = "sweep_reclaim_20"
            row["start_time_ms"] = int(row["signal_time_ms"] - row["entry_delay_minutes"] * 60_000)
        all_records.extend(records)
        variant_debug[variant] = debug["futures"]["4h"]

    report = {}
    diagnostic_report = {}
    for variant in VARIANTS:
        report[variant] = {}
        diagnostic_report[variant] = {}
        for method in METHODS:
            report[variant][method] = {}
            diagnostic_report[variant][method] = {}
            for stop in (1.0, 1.5, 2.0):
                subset_all = [r for r in all_records if r["candidate_variant"] == variant
                              and r["method"] == method and r["stop_atr"] == stop]
                subset_liquid = [r for r in subset_all if r.get("liquid_entry")]
                report[variant][method][str(stop)] = {
                    "all": stats(subset_all), "liquid_entry": stats(subset_liquid),
                }
                diagnostic_report[variant][method][str(stop)] = diagnostics(subset_liquid)

    payload = {
        "method": "4h bearish 20-bar high sweep/reclaim, daily bearish context and low prior ATR percentile; next 5m entry timing; 1.5R target; 1.0/1.5/2.0 ATR stop sensitivities; 5/10/20 bps round-trip costs.",
        "dataset": {"assets": 100, "futures_contracts": len({k[0] for k in coverage if k[1] == "futures"})},
        "setup_definition": {
            "start_family": "sweep_reclaim_20",
            "direction": "SELL",
            "structure": "4h high exceeds the prior 20-bar high, then closes back below that level with close-location value <= 0.35",
            "core_context": "daily direction SELL and prior ATR rank over 60 observations <= 0.25",
            "graded_confluences": ["ADX not rising over three 4h bars", "volume ratio versus prior 20 bars below 4.0"],
            "entry_window": "first 8 hours after the closed 4h structural event",
        },
        "candidate_event_counts": candidate_counts,
        "entry_debug_by_variant": variant_debug,
        "summary": report,
        "diagnostics": diagnostic_report,
        "records": all_records,
        "limitations": [
            "The 4h setup was selected after inspecting the same 100-asset study; all current time and asset splits are diagnostic, not untouched final tests.",
            "This first entry-timing run uses Futures only. Spot 5m/15m overlap is too short for the same historical window.",
            "The current replay tests a single 8-hour post-start entry window and fixed 1.5R target; later work must test other windows and structural invalidation stops.",
            "A 1m candle is not used as a mandatory trend-start gate.",
            "No historical order-book, funding, open-interest or liquidation data is synthesized.",
        ],
    }
    out = Path(args.output)
    out.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    if all_records:
        with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(all_records[0].keys()))
            w.writeheader(); w.writerows(all_records)
    md = ["# Scanner 3 — entry timing after 4h structural SELL sweep/reclaim", "",
          f"- Filtered 4h structural events: {sum(x['events'] for x in candidate_counts.values())} variant-event rows across nested variants.",
          "- The core setup is a 4h bearish high-sweep/reclaim in a daily-bearish, low-ATR-percentile regime.",
          "- The nested variants compare ADX-not-rising and moderate-volume confluence.",
          "- Entries use only closed lower-timeframe candles and the next 5m open; 1m is not a mandatory gate.", ""]
    for variant, methods in report.items():
        md += [f"## {variant}", ""]
        md.append(f"- Eligible 4h start events: {candidate_counts[variant]['events']} across {candidate_counts[variant]['assets']} Futures assets.")
        for method, stops in methods.items():
            for stop, scopes in stops.items():
                x = scopes["liquid_entry"]
                md.append(f"- {method}, stop {stop} ATR: n={x.get('signals',0)}, assets={x.get('assets',0)}, win rate={x.get('win_rate')}, net R 5/10/20 bps={x.get('avg_net_r_5bps')}/{x.get('avg_net_r_10bps')}/{x.get('avg_net_r_20bps')}.")
        md.append("")
    md += ["## Limitations", ""] + ["- " + x for x in payload["limitations"]]
    out.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({"candidate_event_counts": candidate_counts, "summary": report}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
