#!/usr/bin/env python3
"""Causal 4h multi-family start and 5m entry replay on the frozen Futures sample.

Compares three bearish structural starts, their mirrored bullish controls, and a
seven-day de-duplicated composite. Uses closed candles, next-bar entries and
realistic cost sensitivities. Research only; never changes production signals.
"""
from __future__ import annotations
import argparse, csv, json, random, statistics
from collections import defaultdict
from pathlib import Path
import structural_trend_start_study as structural
import trend_cross_entry_replay as replay

FAMILIES = (
    ("failed_upside_sweep", "sweep_reclaim_20", "SELL"),
    ("downside_range_break_10", "range_break_10", "SELL"),
    ("compression_release_down", "compression_release", "SELL"),
    ("bullish_downside_sweep_control", "sweep_reclaim_20", "BUY"),
    ("upside_range_break_10_control", "range_break_10", "BUY"),
    ("compression_release_up_control", "compression_release", "BUY"),
)
VARIANTS = {
    "core_daily_aligned_low_atr": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25,
    "plus_adx_not_rising": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and not r.get("adx_rising", False),
    "plus_adx_not_rising_volume_lt4": lambda r:
        r.get("daily_aligned") is True and r.get("atr_rank_60") is not None and r["atr_rank_60"] <= 0.25
        and not r.get("adx_rising", False) and r.get("volume_ratio_20") is not None and r["volume_ratio_20"] < 4.0,
}
METHODS = ("immediate_5m", "sqzmom5", "sqzmom5_15m_color", "sqzmom5_15m_impulse",
           "pullback_sqzmom5", "sweep_reclaim5", "ema20_reclaim5")
STOPS = (1.0, 1.5, 2.0)
CLUSTER_MS = 7 * 24 * 60 * 60 * 1000


def load_structural_rows(data_dir, coverage):
    rows = []
    assets = sorted({k[0] for k in coverage if k[1] == "futures"})
    btc_daily = structural.load_candles(data_dir, coverage.get(("BTC", "futures", "1d")))
    btc_4h = structural.load_candles(data_dir, coverage.get(("BTC", "futures", "4h")))
    for index, asset in enumerate(assets, 1):
        daily = structural.load_candles(data_dir, coverage.get((asset, "futures", "1d")))
        hourly = structural.load_candles(data_dir, coverage.get((asset, "futures", "1h")))
        candles = structural.load_candles(data_dir, coverage.get((asset, "futures", "4h")))
        if len(candles) < 100:
            continue
        features = structural.build_features(candles)
        rows.extend(structural.candidates_for_series(
            candles, features, "4h", asset, "futures", daily, hourly, btc_daily, btc_4h))
        if index % 10 == 0:
            print(f"Structural scan: {index}/{len(assets)} Futures assets", flush=True)
    return structural.dedupe(rows)


def make_events(rows, family_name, variant_name):
    return [{
        "asset": r["asset"], "venue": "futures", "timeframe": "4h",
        "direction": r["direction"], "event_time_ms": int(r["signal_time_ms"]),
        "daily_direction": r.get("daily_direction"),
        "btc_daily_direction": r.get("btc_daily_direction"),
        "family": family_name, "families": [family_name],
        "candidate_variant": variant_name,
    } for r in rows]

def cluster_composite(rows):
    """Keep the earliest same-asset/direction start in each seven-day episode."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row["asset"], row["direction"])].append(row)
    result = []
    for (asset, direction), group in grouped.items():
        group.sort(key=lambda x: (int(x["signal_time_ms"]), x["family"]))
        episode = None
        for row in group:
            stamp = int(row["signal_time_ms"])
            if episode is None or stamp - episode["signal_time_ms"] > CLUSTER_MS:
                if episode is not None:
                    episode["families"] = sorted(episode["families"])
                    result.append(episode)
                episode = {
                    "asset": asset, "venue": "futures", "timeframe": "4h",
                    "direction": direction, "signal_time_ms": stamp,
                    "daily_direction": row.get("daily_direction"),
                    "btc_daily_direction": row.get("btc_daily_direction"),
                    "families": {row["family"]},
                }
            else:
                episode["families"].add(row["family"])
        if episode is not None:
            episode["families"] = sorted(episode["families"])
            result.append(episode)
    return sorted(result, key=lambda x: (x["asset"], x["direction"], x["signal_time_ms"]))


def summarize(rows):
    if not rows:
        return {"signals": 0, "assets": 0}
    out = replay.summarize_basic(rows)
    out["assets"] = len({r["asset"] for r in rows})
    out["timeouts"] = sum(r.get("outcome") == "TIMEOUT" for r in rows)
    out["liquid_entries"] = sum(bool(r.get("liquid_entry")) for r in rows)
    return out


def diagnostics(rows, seed=3972026):
    liquid = [r for r in rows if r.get("liquid_entry")]
    if not liquid:
        return {"time_split": {}, "asset_folds": [], "asset_bootstrap_95": {}}
    ordered = sorted(liquid, key=lambda r: int(r["signal_time_ms"]))
    cut_index = max(0, min(len(ordered)-1, int(0.70 * (len(ordered)-1))))
    cut = int(ordered[cut_index]["signal_time_ms"])
    train = [r for r in liquid if int(r["signal_time_ms"]) <= cut]
    test = [r for r in liquid if int(r["signal_time_ms"]) > cut]
    assets = sorted({r["asset"] for r in liquid})
    folds = []
    for i in range(5):
        held = set(assets[i::5])
        sample = [r for r in liquid if r["asset"] in held]
        folds.append({"fold": i+1, "assets": len(held), **summarize(sample)})
    groups = {a: [r for r in liquid if r["asset"] == a] for a in assets}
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
        "time_split": {
            "cut_time_ms": cut, "earlier": summarize(train), "later_diagnostic": summarize(test),
            "warning": "Diagnostic only: families and thresholds were selected after inspecting this same frozen sample.",
        },
        "asset_folds": folds,
        "asset_bootstrap_95": {
            "net_r_10bps": [boot10[75], boot10[2924]],
            "net_r_20bps": [boot20[75], boot20[2924]],
        },
    }


def replay_group(data_dir, coverage, events, group_name, variant_name):
    if not events:
        return [], {}
    clean = [{
        "asset": e["asset"], "venue": "futures", "timeframe": "4h",
        "direction": e["direction"], "event_time_ms": int(e["event_time_ms"]),
        "daily_direction": e.get("daily_direction"),
        "btc_daily_direction": e.get("btc_daily_direction"),
    } for e in events]
    records, debug = replay.entry_family_replay(data_dir, coverage, clean)
    for row in records:
        row["start_family"] = group_name
        row["candidate_variant"] = variant_name
        row["start_time_ms"] = int(row["signal_time_ms"] - row["entry_delay_minutes"] * 60_000)
    return records, debug


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="scanner3_research_data")
    parser.add_argument("--output", default="scanner3_structural_entry_timing.json")
    args = parser.parse_args()
    data_dir = Path(args.data)
    coverage = replay.load_coverage(data_dir)
    structural_rows = load_structural_rows(data_dir, coverage)
    all_events, candidate_counts = [], {}
    family_index = {(name, family, side): [] for name, family, side in FAMILIES}

    for name, family, side in FAMILIES:
        family_index[(name, family, side)] = [
            r for r in structural_rows
            if r["timeframe"] == "4h" and r["venue"] == "futures"
            and r["family"] == family and r["direction"] == side
        ]

    for variant, predicate in VARIANTS.items():
        selected_for_composite = []
        for name, family, side in FAMILIES:
            selected = [r for r in family_index[(name, family, side)] if predicate(r)]
            candidate_counts[f"{variant}/{name}"] = {
                "events": len(selected), "assets": len({r["asset"] for r in selected}),
                "direction": side,
                "first_event_ms": min((int(r["signal_time_ms"]) for r in selected), default=None),
                "last_event_ms": max((int(r["signal_time_ms"]) for r in selected), default=None),
            }
            all_events.extend(make_events(selected, name, variant))
            selected_for_composite.extend([{**r, "family": name} for r in selected])

        clustered = cluster_composite(selected_for_composite)
        composite_events = [{
            "asset": r["asset"], "venue": "futures", "timeframe": "4h",
            "direction": r["direction"], "event_time_ms": int(r["signal_time_ms"]),
            "daily_direction": r.get("daily_direction"),
            "btc_daily_direction": r.get("btc_daily_direction"),
            "family": "three_family_composite", "families": r["families"],
            "candidate_variant": variant,
        } for r in clustered]
        candidate_counts[f"{variant}/three_family_composite"] = {
            "events": len(composite_events),
            "assets": len({r["asset"] for r in composite_events}),
            "direction_counts": {
                side: sum(e["direction"] == side for e in composite_events)
                for side in ("BUY", "SELL")
            },
        }
        all_events.extend(composite_events)

    # Replay every family/variant in one pass so each Futures series is loaded once.
    all_events.sort(key=lambda e: (e["asset"], e["venue"], int(e["event_time_ms"]), e["direction"], e["family"], e["candidate_variant"]))
    all_records, debug = replay.entry_family_replay(data_dir, coverage, all_events)
    for row in all_records:
        row["start_family"] = row.get("event_family", "unknown")
        row["start_families"] = row.get("event_families") or [row["start_family"]]
        row["start_time_ms"] = int(row.get("start_time_ms") or (
            row["signal_time_ms"] - row["entry_delay_minutes"] * 60_000
        ))

    report, diag_report = {}, {}
    group_names = [x[0] for x in FAMILIES] + ["three_family_composite"]
    for variant in VARIANTS:
        report[variant], diag_report[variant] = {}, {}
        for group in group_names:
            report[variant][group], diag_report[variant][group] = {}, {}
            for method in METHODS:
                report[variant][group][method], diag_report[variant][group][method] = {}, {}
                for stop in STOPS:
                    subset = [r for r in all_records
                              if r["candidate_variant"] == variant and r["start_family"] == group
                              and r["method"] == method and float(r["stop_atr"]) == stop
                              and r.get("liquid_entry")]
                    key = str(stop)
                    report[variant][group][method][key] = summarize(subset)
                    diag_report[variant][group][method][key] = diagnostics(subset)

    payload = {
        "method": "Causal 4h multi-family start replay; next-5m execution variants; 8h entry window; 24h trade horizon; 1.0/1.5/2.0 ATR stop sensitivities; 1.5R target; conservative same-bar stop first; 5/10/20 bps round-trip costs.",
        "dataset": {
            "frozen_assets": 100,
            "futures_contracts": len({k[0] for k in coverage if k[1] == "futures"}),
            "futures_5m_rows": sum(int(r.get("rows") or 0) for r in coverage.values() if r.get("venue") == "futures" and r.get("timeframe") == "5m"),
            "futures_15m_rows": sum(int(r.get("rows") or 0) for r in coverage.values() if r.get("venue") == "futures" and r.get("timeframe") == "15m"),
        },
        "families": [{"name": n, "family": f, "direction": d} for n, f, d in FAMILIES],
        "context_variants": list(VARIANTS),
        "candidate_event_counts": candidate_counts,
        "entry_debug": debug,
        "summary": report,
        "diagnostics": diag_report,
        "records": all_records,
        "limitations": [
            "The 4h families and context thresholds were discovered on this same 100-asset sample; chronological and asset splits are diagnostics, not untouched final tests.",
            "Lower-timeframe execution is Futures-only until the frozen Spot OHLCVT archive is mapped and merged.",
            "The 1h path is not a mandatory filter; observed same-direction 1h-to-4h linkage was low.",
            "The composite keeps the earliest event in a seven-day same-asset/same-direction cluster; overlapping families are not counted as independent trades.",
            "No historical order-book, funding, open-interest or liquidation data is synthesized.",
            "A 1m candle is not a mandatory trend-start gate.",
        ],
    }
    output = Path(args.output)
    output.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    if all_records:
        with output.with_suffix(".csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(all_records[0].keys()))
            writer.writeheader(); writer.writerows(all_records)
    md = [
        "# Scanner 3 — multi-family 4h start and lower-timeframe entry replay", "",
        f"- Frozen assets: 100; Futures contracts: {payload['dataset']['futures_contracts']}; 5m rows: {payload['dataset']['futures_5m_rows']}; 15m rows: {payload['dataset']['futures_15m_rows']}.",
        "- Three bearish start families are compared separately; their mirrored bullish forms are negative controls.",
        "- A seven-day composite clusters overlapping family events and retains the earliest start per asset/direction.",
        "- All start features use closed 4h bars; entry signals use closed lower-timeframe bars and next-5m-open fills.", "",
    ]
    for variant in VARIANTS:
        md += [f"## {variant}", ""]
        for group in group_names:
            count = candidate_counts.get(f"{variant}/{group}", {})
            md.append(f"### {group}: events={count.get('events', 0)}, assets={count.get('assets', 0)}")
            for method in METHODS:
                for stop in STOPS:
                    x = report[variant][group][method][str(stop)]
                    md.append(
                        f"- {method}, stop {stop} ATR: n={x.get('signals',0)}, assets={x.get('assets',0)}, "
                        f"win={x.get('win_rate')}, net10={x.get('avg_net_r_10bps')}, "
                        f"net20={x.get('avg_net_r_20bps')}, median delay={x.get('median_delay_minutes')}m."
                    )
            md.append("")
    md += ["## Limitations", ""] + ["- " + item for item in payload["limitations"]]
    output.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({"dataset": payload["dataset"], "candidate_event_counts": candidate_counts}, indent=2), flush=True)

if __name__ == "__main__":
    main()
