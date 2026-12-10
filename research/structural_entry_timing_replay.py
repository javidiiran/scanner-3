#!/usr/bin/env python3
"""Causal lower-timeframe entry replay after 4h structural bearish starts."""
from __future__ import annotations
import argparse, csv, json, random, statistics
from pathlib import Path
import structural_trend_start_study as structural
import trend_cross_entry_replay as replay

FAMILIES = ("sweep_reclaim_20", "range_break_10", "compression_release")
METHODS = (
    "immediate_5m", "sqzmom5", "sqzmom5_15m_impulse", "sqzmom5_15m_color",
    "sweep_reclaim5", "sweep_reclaim5_15m_impulse",
    "ema20_reclaim5", "ema20_reclaim5_15m_impulse", "pullback_sqzmom5",
)
PRE_EVENT_METHODS = ("pre_cross_last_sqzmom5", "pre_cross_last_sweep_reclaim5")
VARIANTS = {
    "core_daily_bearish_atr_rank_le_25pct": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25,
    "core_plus_4h_adx_not_rising": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and not r.get("adx_rising", False),
    "core_plus_adx_not_rising_volume_lt4": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and not r.get("adx_rising", False) and r.get("volume_ratio_20") is not None and r["volume_ratio_20"] < 4.0,
    "core_plus_btc_daily_bearish": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25 and r.get("btc_daily_direction") == "SELL",
    "core_plus_relative_12h_weakness_vs_btc": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and r.get("relative_roc3_vs_btc") is not None and r["relative_roc3_vs_btc"] < 0,
    "core_plus_daily_relative_7d_weakness": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and r.get("relative_daily_roc7_vs_btc") is not None and r["relative_daily_roc7_vs_btc"] < 0,
    "core_plus_daily_adx_gt20": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and r.get("daily_adx") is not None and r["daily_adx"] > 20,
    "core_plus_daily_er_gt025": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and r.get("daily_er") is not None and r["daily_er"] > 0.25,
    "core_plus_daily_er_gt035": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and r.get("daily_er") is not None and r["daily_er"] > 0.35,
}


def stats(rows):
    if not rows:
        return {"signals": 0}
    out = replay.summarize_basic(rows)
    out["assets"] = len({r["asset"] for r in rows})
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
    for _ in range(2000):
        sample = []
        for _ in assets:
            sample.extend(groups[rng.choice(assets)])
        boot10.append(statistics.mean(r["net_r_10bps"] for r in sample))
        boot20.append(statistics.mean(r["net_r_20bps"] for r in sample))
    boot10.sort(); boot20.sort()
    return {
        "time_split": {"cut_time_ms": cut, "train": stats(train), "diagnostic_later_period": stats(test),
                       "warning": "Diagnostic only: candidate structures and context variants were selected after inspecting this 100-asset sample."},
        "asset_folds": folds,
        "asset_bootstrap_95": {"net_r_10bps": [boot10[50], boot10[1949]],
                               "net_r_20bps": [boot20[50], boot20[1949]]},
    }


def discover_events(data_dir, coverage):
    all_rows = []
    assets = sorted({k[0] for k in coverage if k[1] == "futures"})
    btc_daily = structural.load_candles(data_dir, coverage.get(("BTC", "futures", "1d")))
    btc_4h = structural.load_candles(data_dir, coverage.get(("BTC", "futures", "4h")))
    for asset in assets:
        daily = structural.load_candles(data_dir, coverage.get((asset, "futures", "1d")))
        hourly = structural.load_candles(data_dir, coverage.get((asset, "futures", "1h")))
        candles = structural.load_candles(data_dir, coverage.get((asset, "futures", "4h")))
        if len(candles) < 100:
            continue
        feats = structural.build_features(candles)
        all_rows.extend(structural.candidates_for_series(
            candles, feats, "4h", asset, "futures", daily, hourly, btc_daily, btc_4h
        ))
    family_rows = structural.dedupe(all_rows)
    return [r for r in family_rows if r["timeframe"] == "4h" and r["venue"] == "futures"
            and r["family"] in FAMILIES and r["direction"] == "SELL"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="scanner3_research_data")
    ap.add_argument("--output", default="scanner3_structural_entry_timing.json")
    args = ap.parse_args()
    data_dir = Path(args.data)
    coverage = replay.load_coverage(data_dir)
    structural_rows = discover_events(data_dir, coverage)

    candidate_counts = {variant: {} for variant in VARIANTS}
    events = []
    for variant, predicate in VARIANTS.items():
        for family in FAMILIES:
            selected = [r for r in structural_rows if r["family"] == family and predicate(r)]
            candidate_counts[variant][family] = {
                "events": len(selected), "assets": len({r["asset"] for r in selected}),
                "start_time_min_ms": min((r["signal_time_ms"] for r in selected), default=None),
                "start_time_max_ms": max((r["signal_time_ms"] for r in selected), default=None),
            }
            for r in selected:
                events.append({
                    "asset": r["asset"], "venue": "futures", "timeframe": "4h",
                    "direction": "SELL", "event_time_ms": int(r["signal_time_ms"]),
                    "daily_direction": r.get("daily_direction"),
                    "btc_daily_direction": r.get("btc_daily_direction"),
                    "family": family, "candidate_variant": variant,
                })

    all_records, debug = replay.entry_family_replay(data_dir, coverage, events)
    report, diagnostics_report, pre_event_report = {}, {}, {}
    for variant in VARIANTS:
        report[variant], diagnostics_report[variant], pre_event_report[variant] = {}, {}, {}
        for family in FAMILIES:
            report[variant][family], diagnostics_report[variant][family], pre_event_report[variant][family] = {}, {}, {}
            for method in METHODS:
                report[variant][family][method] = {}
                diagnostics_report[variant][family][method] = {}
                for stop in (1.0, 1.5, 2.0):
                    subset = [r for r in all_records if r.get("candidate_variant") == variant
                              and r.get("event_family") == family and r["method"] == method and r["stop_atr"] == stop]
                    liquid = [r for r in subset if r.get("liquid_entry")]
                    report[variant][family][method][str(stop)] = {"all": stats(subset), "liquid_entry": stats(liquid)}
                    diagnostics_report[variant][family][method][str(stop)] = diagnostics(liquid)

            for method in PRE_EVENT_METHODS:
                pre_event_report[variant][family][method] = {}
                for stop in (1.0, 1.5, 2.0):
                    subset = [r for r in all_records if r.get("candidate_variant") == variant
                              and r.get("event_family") == family and r["method"] == method and r["stop_atr"] == stop
                              and r.get("liquid_entry")]
                    pre_event_report[variant][family][method][str(stop)] = stats(subset)

    payload = {
        "method": "4h structural bearish start followed by 5m/15m entry timing; next 5m open; 1.5R target; 1.0/1.5/2.0 ATR stop sensitivities; 5/10/20 bps round-trip costs.",
        "families": list(FAMILIES), "methods": list(METHODS),
        "dataset": {"assets": 100, "futures_contracts": len({k[0] for k in coverage if k[1] == "futures"})},
        "setup_definition": {
            "sweep_reclaim_20": "4h high sweeps prior 20-bar high and closes back below, close-location <=0.35",
            "range_break_10": "4h close breaks below prior 10-bar low after prior close was above",
            "compression_release": "4h downside expansion after low prior ATR percentile",
            "core_context": "daily direction SELL and prior 4h ATR rank over 60 observations <=0.25",
            "graded_context": ["4h ADX not rising", "4h volume ratio <4", "BTC daily direction", "asset 12h relative weakness vs BTC", "daily ADX and ER"],
            "entry_window": "first 8 hours after the closed 4h structural event",
        },
        "candidate_event_counts": candidate_counts,
        "entry_debug": debug,
        "summary": report,
        "diagnostics": diagnostics_report,
        "pre_event_lookahead_diagnostics_not_live_entries": pre_event_report,
        "records": all_records,
        "limitations": [
            "Candidate structures and context variants were selected after inspecting the same 100-asset sample; current folds and time splits are diagnostics, not untouched final tests.",
            "This first entry-timing replay uses Futures only. Spot 5m/15m history does not yet overlap the full 4h event history.",
            "The replay currently uses one 8-hour post-start window and a fixed 1.5R target; later work must test other windows and structure-based invalidation stops.",
            "Pre-event methods are look-ahead diagnostics and must not be used as live entries.",
            "No historical order-book, funding, open-interest or liquidation data is synthesized.",
        ],
    }
    out = Path(args.output)
    out.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    if all_records:
        with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(all_records[0].keys()))
            w.writeheader(); w.writerows(all_records)
    md = ["# Scanner 3 — 4h structural start and 5m/15m entry timing", "",
          "- Primary anchor: closed 4h structure, with daily context.",
          "- Three candidate start types: failed upside sweep/reclaim, downside 10-bar range break, and compression-to-downside expansion.",
          "- 1h is not a mandatory confirmation; 1h-to-4h same-direction lead linkage was weak.",
          "- Entries use closed lower-timeframe candles and next-5m open; 1m is not a mandatory trend-start gate.", ""]
    for variant in VARIANTS:
        md.append(f"## {variant}")
        for family in FAMILIES:
            md.append(f"### {family}: {candidate_counts[variant][family]['events']} eligible starts across {candidate_counts[variant][family]['assets']} Futures assets")
            for method in ("immediate_5m", "pullback_sqzmom5", "sqzmom5_15m_color", "sweep_reclaim5_15m_impulse"):
                for stop in ("1.5", "2.0"):
                    x = report[variant][family][method][stop]["liquid_entry"]
                    md.append(f"- {method}, stop {stop} ATR: n={x.get('signals',0)}, assets={x.get('assets',0)}, win={x.get('win_rate')}, net10={x.get('avg_net_r_10bps')}, net20={x.get('avg_net_r_20bps')}.")
        md.append("")
    md += ["## Pre-event look-ahead diagnostics (not live entries)", ""]
    md += ["- See JSON field pre_event_lookahead_diagnostics_not_live_entries; these methods select an entry before a later-known 4h event and are not causal live rules.",
           "", "## Limitations", ""] + ["- " + x for x in payload["limitations"]]
    out.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({"candidate_event_counts": candidate_counts, "entry_summary": report}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
