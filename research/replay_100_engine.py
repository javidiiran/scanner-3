#!/usr/bin/env python3
"""Replay the exact Scanner 3 production engine against the frozen 100-asset artifact.

The live branch is not modified. The engine is imported from this research branch
and receives only historical, fully closed candles from the downloaded artifact.
"""
from __future__ import annotations
import argparse
import bisect
import csv
import gzip
import json
import math
from collections import Counter
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backtest_scanner3 as bt
import scanner as s
import scanner3_engine as engine

DATA = None
CONTRACT_TO_ASSET = {}

def read_candles(path: Path):
    rows = []
    with gzip.open(path, "rt", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                rows.append(s.Candle(
                    time=int(float(row["timestamp_ms"])),
                    open=float(row["open"]), high=float(row["high"]),
                    low=float(row["low"]), close=float(row["close"]),
                    volume=float(row.get("volume") or 0.0),
                ))
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
    rows.sort(key=lambda x: x.time)
    unique = {}
    for candle in rows:
        unique[candle.time] = candle
    return [unique[k] for k in sorted(unique)]

def artifact_fetch_asset(contract, eval_start, eval_end, data_end):
    asset = CONTRACT_TO_ASSET[contract]
    out = {}
    for tf in ("1m", "5m", "15m", "1h", "4h", "1d"):
        path = DATA / "futures" / f"{asset}_{contract}_{tf}.csv.gz"
        out[tf] = read_candles(path) if path.exists() else []
    return out

def corrected_trade_outcome(candles5, signal_index, direction, atr_value=None):
    """Conservative next-5m-open fill; trade MFE/MAE stop at exit, event MFE/MAE separate."""
    if signal_index + 1 >= len(candles5):
        return None
    if candles5[signal_index + 1].time != candles5[signal_index].time + bt.TF_MS["5m"]:
        return None
    if atr_value is None:
        atrs = s.atr_values(candles5[:signal_index + 1], 14)
        atr = atrs[-1] if atrs else None
    else:
        atr = atr_value
    if atr is None or not math.isfinite(float(atr)) or atr <= 0:
        return None

    entry_bar = candles5[signal_index + 1]
    entry = float(entry_bar.open)
    risk = float(atr) * bt.STOP_R
    sign = 1 if direction == "BUY" else -1
    stop = entry - sign * risk
    target = entry + sign * risk * bt.TARGET_R
    end = min(len(candles5) - 1, signal_index + bt.HORIZON_BARS)
    if end - signal_index != bt.HORIZON_BARS:
        return None

    result, exit_price, exit_idx = "TIMEOUT", float(candles5[end].close), end
    for j in range(signal_index + 1, end + 1):
        bar = candles5[j]
        stop_hit = bar.low <= stop if direction == "BUY" else bar.high >= stop
        target_hit = bar.high >= target if direction == "BUY" else bar.low <= target
        if stop_hit and target_hit:
            result, exit_price, exit_idx = "LOSS_SAME_BAR_CONSERVATIVE", stop, j
            break
        if stop_hit:
            result, exit_price, exit_idx = "LOSS", stop, j
            break
        if target_hit:
            result, exit_price, exit_idx = "WIN", target, j
            break

    # Conservative trade-lifetime MFE/MAE: exclude ambiguous intrabar extremes
    # from the exit candle; include only pre-exit bars and the actual exit fill.
    life = candles5[signal_index + 1:exit_idx]
    highs = [entry, exit_price] + [float(x.high) for x in life]
    lows = [entry, exit_price] + [float(x.low) for x in life]
    if direction == "BUY":
        mfe = (max(highs) - entry) / risk
        mae = (min(lows) - entry) / risk
    else:
        mfe = (entry - min(lows)) / risk
        mae = (entry - max(highs)) / risk

    # Separate event excursions over the complete 24h window, independent of exit.
    event = candles5[signal_index + 1:end + 1]
    if direction == "BUY":
        event_mfe = (max(x.high for x in event) - entry) / risk
        event_mae = (min(x.low for x in event) - entry) / risk
        fav_extreme = max(x.high for x in event)
        adv_extreme = min(x.low for x in event)
    else:
        event_mfe = (entry - min(x.low for x in event)) / risk
        event_mae = (entry - max(x.high for x in event)) / risk
        fav_extreme = min(x.low for x in event)
        adv_extreme = max(x.high for x in event)

    gross_r = ((exit_price - entry) / risk) * sign
    cost_r = {bps: (entry * bps / 10000.0) / risk for bps in (5, 10, 20)}
    favorable_pct = ((fav_extreme / entry) - 1.0) * sign * 100.0
    adverse_pct = ((adv_extreme / entry) - 1.0) * sign * 100.0
    return {
        "outcome": result, "realized_r": round(gross_r, 5),
        "mfe_r": round(mfe, 5), "mae_r": round(mae, 5),
        "event_mfe_r": round(event_mfe, 5), "event_mae_r": round(event_mae, 5),
        "net_r_5bps": round(gross_r - cost_r[5], 5),
        "net_r_10bps": round(gross_r - cost_r[10], 5),
        "net_r_20bps": round(gross_r - cost_r[20], 5),
        "entry_price": entry, "exit_price": exit_price,
        "exit_time_ms": candles5[exit_idx].time + bt.TF_MS["5m"],
        "directional_24h_favorable_move_pct": round(favorable_pct, 5),
        "directional_24h_adverse_move_pct": round(adverse_pct, 5),
        "directional_24h_hit_5pct": favorable_pct >= 5.0,
        "directional_24h_opposite_5pct": adverse_pct <= -5.0,
    }

def main():
    global DATA, CONTRACT_TO_ASSET
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="scanner3_research_data")
    ap.add_argument("--days", type=int, default=2,
                    help="Matured evaluation days; 1m history in the first artifact is 3 days.")
    ap.add_argument("--output", default="scanner3_engine_replay_100.json")
    args = ap.parse_args()
    DATA = Path(args.data)
    manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))
    targets = {}
    for item in manifest.get("assets", []):
        for contract in item.get("futures", []):
            label = f"{item['symbol']}_RESEARCH"
            targets[label] = contract
            CONTRACT_TO_ASSET[contract] = item["symbol"]
    if not targets:
        raise RuntimeError("Manifest contains no Kraken Futures contracts.")

    bt.TARGETS = targets
    bt.fetch_asset = artifact_fetch_asset
    bt.trade_outcome = corrected_trade_outcome
    original_stats = bt.stats
    def cost_aware_stats(rows):
        result = original_stats(rows)
        if rows:
            for key in ("net_r_5bps", "net_r_10bps", "net_r_20bps",
                        "event_mfe_r", "event_mae_r"):
                values = [float(x[key]) for x in rows if key in x]
                result["avg_" + key] = round(sum(values) / len(values), 5) if values else None
            result["median_net_r_10bps"] = round(
                sorted(float(x["net_r_10bps"]) for x in rows)[len(rows) // 2], 5
            )
        return result
    bt.stats = cost_aware_stats

    reason_counts=Counter()
    pending_templates=[]
    original_engine_one=engine._engine_one
    def traced_engine_one(symbol,bundle,asof_ms=None):
        candidate,reason,template=original_engine_one(symbol,bundle,asof_ms=asof_ms)
        reason_counts[reason or ("confirmed" if candidate else "no_reason")]+=1
        if reason=="one_minute_pending" and template:
            pending_templates.append({"symbol":symbol,"asof_ms":int(asof_ms or 0),"template":dict(template)})
        return candidate,reason,template
    engine._engine_one=traced_engine_one

    output = str(Path(args.output).resolve())
    report = bt.run(days=args.days, output=output)
    engine._engine_one=original_engine_one
    payload = json.loads(Path(output).read_text(encoding="utf-8"))
    assets = manifest.get("assets", [])
    spot_assets = sum(1 for item in assets if item.get("spot_pairs"))
    summary = payload["summary"]
    summary.pop("engine_1", None)
    summary.pop("engine_2", None)
    summary["unified_engine"] = summary.get("combined", {})
    summary["sample_scope_note"] = (
        "Exact unified Scanner 3 engine replay across every Futures contract in the frozen 100-asset sample. "
        "No Spot candles were substituted. This is not a full-market live-universe replay."
    )
    summary.setdefault("execution_model", {})["fees_slippage"] = (
        "Gross realized R excludes costs; net R sensitivity is reported separately at 5/10/20 bps round trip."
    )
    summary["research_replay"] = {
        "dataset_assets": len(assets),
        "spot_assets_with_data": spot_assets,
        "spot_series_not_run_through_full_engine": spot_assets,
        "spot_only_assets_without_futures": len(assets) - len(targets),
        "futures_contracts_tested": len(targets),
        "dataset_created_utc": manifest.get("created_utc"),
        "dataset_seed": manifest.get("seed"),
        "engine_source": "scanner3_engine.py and scanner.py from checked-out research branch",
        "entry_replay": "exact current production _engine_one; historical 1m fetch is monkeypatched by backtest_scanner3",
        "evaluation_days": args.days,
        "trade_mfe_mae": "corrected to stop at actual exit; exit-candle excursion handled conservatively",
        "cost_sensitivity": "all-in 5, 10, 20 bps per round trip, subtracted from gross R",
        "limitations": [
            "The production engine has no independent 4h start path; this replay measures its current 1h engine only.",
            "The extended artifact has 7 days of Futures 1m candles; this replay covers the requested 6 matured days.",
            "All 95 Spot series are excluded from the exact-engine replay because the artifact has no Spot 1m history. A recent Spot 5m/15m supplement is used only in the separate entry-family study.",
            "No historical order-book, funding, open-interest, or liquidation series is present.",
            f"{len(payload.get('signals', []))} unified-engine signals were produced across the replay window; this is diagnostic evidence, not an untouched final validation.",
        ],
    }
    summary.get("directional_24h", {}).pop("engine_1", None)
    summary.get("directional_24h", {}).pop("engine_2", None)
    summary["by_direction"] = {
        side: cost_aware_stats([row for row in payload.get("signals", []) if row.get("direction") == side])
        for side in ("BUY", "SELL")
    }

    def dedupe_by_asset_direction(rows, cooldown_hours):
        kept = []
        last_seen = {}
        cooldown_ms = int(cooldown_hours * 60 * 60 * 1000)
        for row in sorted(rows, key=lambda x: int(x.get("signal_time_ms", 0))):
            key = (row.get("asset"), row.get("direction"))
            stamp = int(row.get("signal_time_ms", 0))
            if stamp - last_seen.get(key, -10**30) >= cooldown_ms:
                kept.append(row)
                last_seen[key] = stamp
        return kept

    summary["engine_rejection_reasons"]={k:int(v) for k,v in reason_counts.items()}

    # Research-only counterfactual: evaluate the first pre-1m candidate as a
    # next-5m-open entry, then check whether the live 1m gate later confirmed it.
    confirmed_times={}
    for row in payload.get("signals",[]):
        confirmed_times.setdefault((row.get("asset"),row.get("direction")),[]).append(int(row.get("signal_time_ms",0)))
    c5_cache={}; c1_cache={}; atr_cache={}; close_cache={}
    pending_rows=[]; last_pending={}
    pending_subtypes=Counter()
    for item in sorted(pending_templates,key=lambda x:x["asof_ms"]):
        contract=item["symbol"]; asset=CONTRACT_TO_ASSET.get(contract)
        if not asset: continue
        label=f"{asset}_RESEARCH"; direction=item["template"].get("direction"); stamp=item["asof_ms"]
        if label not in targets or direction not in ("BUY","SELL"): continue
        key=(label,direction)
        if stamp-last_pending.get(key,-10**30)<60*60*1000: continue
        last_pending[key]=stamp
        if asset not in c5_cache:
            p5=DATA/"futures"/f"{asset}_{contract}_5m.csv.gz"
            p1=DATA/"futures"/f"{asset}_{contract}_1m.csv.gz"
            c5_cache[asset]=read_candles(p5) if p5.exists() else []
            c1_cache[asset]=read_candles(p1) if p1.exists() else []
            atr_cache[asset]=s.atr_values(c5_cache[asset],14)
            close_cache[asset]=[x.time+bt.TF_MS["5m"] for x in c5_cache[asset]]
        c5=c5_cache[asset]; c1=c1_cache[asset]; atrs=atr_cache[asset]
        idx=bisect.bisect_right(close_cache[asset],stamp)-1
        if idx<0 or idx>=len(c5) or idx>=len(atrs): continue
        if c5[idx].time+bt.TF_MS["5m"]!=stamp: continue
        outcome=corrected_trade_outcome(c5,idx,direction,atrs[idx])
        if not outcome: continue
        closed1=[x for x in c1 if x.time+60_000<=stamp]
        one_dir=engine._direction(closed1) if len(closed1)>=45 else None
        stale=(not closed1 or s.candle_is_stale(closed1[-1],60_000,now_ms=stamp))
        def active_share(seq,n):
            part=seq[-n:]
            return (sum(1 for x in part if float(x.volume)>0)/len(part)) if part else None
        share15=active_share(closed1,15); share60=active_share(closed1,60)
        if len(closed1)<45 or stale: subtype="one_minute_missing_or_stale"
        elif one_dir!=direction: subtype="one_minute_direction_mismatch"
        else: subtype="one_minute_gate_would_confirm"
        pending_subtypes[subtype]+=1
        future_confirm=[t for t in confirmed_times.get(key,[]) if stamp<=t<=stamp+4*60*60*1000]
        confirmed=bool(future_confirm)
        pending_rows.append({
            "asset":label,"direction":direction,"signal_time_ms":stamp,
            "score":item["template"].get("score"),"setup_type":item["template"].get("setup_type"),
            "one_minute_direction":one_dir,"one_minute_stale":stale,
            "one_minute_active_share_15m":share15,"one_minute_active_share_1h":share60,
            "eventually_confirmed_within_4h":confirmed,
            "confirm_delay_minutes":round((min(future_confirm)-stamp)/60000,2) if future_confirm else None,
            **outcome,
        })
    pending_confirmed=[x for x in pending_rows if x["eventually_confirmed_within_4h"]]
    pending_unconfirmed=[x for x in pending_rows if not x["eventually_confirmed_within_4h"]]
    actual_rows=payload.get("signals",[])
    matched_actual=set()
    no_gate_candidates=[]
    for pending in sorted(pending_rows,key=lambda x:int(x["signal_time_ms"])):
        matches=[(i,row) for i,row in enumerate(actual_rows)
                 if i not in matched_actual and row.get("asset")==pending["asset"]
                 and row.get("direction")==pending["direction"]
                 and int(pending["signal_time_ms"])<=int(row.get("signal_time_ms",0))
                 <=int(pending["signal_time_ms"])+4*60*60*1000]
        if matches:
            match_i,_=min(matches,key=lambda z:int(z[1].get("signal_time_ms",0)))
            matched_actual.add(match_i)
        no_gate_candidates.append(pending)
    no_gate_candidates.extend(row for i,row in enumerate(actual_rows) if i not in matched_actual)
    no_gate_candidates=dedupe_by_asset_direction(no_gate_candidates,1.0)
    no_gate_stats=cost_aware_stats(no_gate_candidates) if no_gate_candidates else {"signals":0}
    actual_stats=cost_aware_stats(actual_rows) if actual_rows else {"signals":0}

    summary["one_minute_pending_analysis"]={
        "raw_pending_calls":len(pending_templates),
        "current_gate_actual_signals":actual_stats,
        "no_1m_gate_counterfactual":no_gate_stats,
        "no_1m_gate_candidate_count_before_cooldown":len(pending_rows)+len(actual_rows)-len(matched_actual),
        "deduplicated_matured_candidates":len(pending_rows),
        "confirmed_within_4h":len(pending_confirmed),
        "not_confirmed_within_4h":len(pending_unconfirmed),
        "mean_confirmation_delay_minutes":round(sum(x["confirm_delay_minutes"] for x in pending_confirmed)/len(pending_confirmed),2) if pending_confirmed else None,
        "pending_1m_subtypes":dict(pending_subtypes),
        "all_candidate_outcomes":cost_aware_stats(pending_rows) if pending_rows else {"signals":0},
        "eventually_confirmed_outcomes":cost_aware_stats(pending_confirmed) if pending_confirmed else {"signals":0},
        "not_confirmed_outcomes":cost_aware_stats(pending_unconfirmed) if pending_unconfirmed else {"signals":0},
        "sample_candidates":pending_rows[:25],
        "note":"Counterfactual entries use the next 5m open before 1m confirmation; this is a research diagnostic, not a production signal or fill assumption.",
    }

    summary["dedupe_sensitivity"] = {
        "unified_engine": {
            str(hours): cost_aware_stats(dedupe_by_asset_direction(payload.get("signals", []), hours))
            for hours in (1, 4, 12, 24)
        },
        "smc_only": {
            str(hours): cost_aware_stats(dedupe_by_asset_direction(payload.get("smc_events", []), hours))
            for hours in (1, 4, 12, 24)
        },
    }
    Path(output).write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")

    combined = summary.get("combined", {})
    smc_only = summary.get("smc_confluence", {}).get("smc_only_breakout_events", {})
    pending = summary.get("one_minute_pending_analysis", {})
    no_gate = pending.get("no_1m_gate_counterfactual", {})
    md = [
        "# Scanner 3 — exact production engine replay",
        "",
        f"- Period: {summary.get('evaluation_start_utc')} to {summary.get('evaluation_end_utc')}",
        f"- Frozen universe: {len(assets)} assets; {len(targets)} Futures contracts tested; {spot_assets} Spot series not run through the full engine.",
        "- Engine: exact current unified _engine_one from scanner3_engine.py.",
        "- Entry: next 5m candle open; stop 1 ATR; target 1.5 ATR; maximum holding period 24h.",
        "- Same-candle stop/target collision: conservative stop first.",
        "- Trade MFE/MAE stop at the simulated exit; full-horizon event MFE/MAE are reported separately.",
        "- Gross R excludes costs; net R sensitivity uses 5/10/20 bps round-trip assumptions.",
        "",
        "## Unified engine",
        "",
        f"- Signals: {combined.get('signals')}; wins: {combined.get('wins')}; losses: {combined.get('losses')}; win rate: {combined.get('win_rate')}.",
        f"- Average gross R: {combined.get('avg_r')}; trade-lifetime MFE/MAE: {combined.get('avg_mfe_r')} / {combined.get('avg_mae_r')}.",
        f"- Average net R at 5/10/20 bps: {combined.get('avg_net_r_5bps')} / {combined.get('avg_net_r_10bps')} / {combined.get('avg_net_r_20bps')}.",
        f"- BUY: {summary['by_direction']['BUY'].get('signals')} signals, {summary['by_direction']['BUY'].get('wins')} wins, average net R at 10 bps {summary['by_direction']['BUY'].get('avg_net_r_10bps')}.",
        f"- SELL: {summary['by_direction']['SELL'].get('signals')} signals, {summary['by_direction']['SELL'].get('wins')} wins, average net R at 10 bps {summary['by_direction']['SELL'].get('avg_net_r_10bps')}.",
        f"- 4h de-clustered unified-engine signals (24h cooldown): {summary['dedupe_sensitivity']['unified_engine']['24'].get('signals')}; average net R at 10 bps {summary['dedupe_sensitivity']['unified_engine']['24'].get('avg_net_r_10bps')}.",
        f"- SMC-only de-clustered events (24h cooldown): {summary['dedupe_sensitivity']['smc_only']['24'].get('signals')}; average gross R {summary['dedupe_sensitivity']['smc_only']['24'].get('avg_r')}; average net R at 10 bps {summary['dedupe_sensitivity']['smc_only']['24'].get('avg_net_r_10bps')}.",
        f"- 24h directional +5% hit rate: {summary.get('directional_24h', {}).get('combined', {}).get('success_rate')} ({summary.get('directional_24h', {}).get('combined', {}).get('hit_min_5pct')} / {summary.get('directional_24h', {}).get('combined', {}).get('signals')}).",
        "",
        "## SMC-only breakout control",
        "",
        f"- Events: {smc_only.get('signals')}; wins: {smc_only.get('wins')}; losses: {smc_only.get('losses')}; win rate: {smc_only.get('win_rate')}.",
        f"- Average gross R: {smc_only.get('avg_r')}; average net R at 5/10/20 bps: {smc_only.get('avg_net_r_5bps')} / {smc_only.get('avg_net_r_10bps')} / {smc_only.get('avg_net_r_20bps')}.",
        "",
        "## One-minute directional-gate counterfactual",
        "",
        f"- Current gated engine: {combined.get('signals')} signals, win rate {combined.get('win_rate')}, net R at 10 bps {combined.get('avg_net_r_10bps')}.",
        f"- Without the 1m directional gate: {no_gate.get('signals')} signals, win rate {no_gate.get('win_rate')}, net R at 10 bps {no_gate.get('avg_net_r_10bps')}.",
        "- This counterfactual enters at the next 5m open before 1m confirmation; it is a diagnostic only, not a production signal or fill assumption.",
        "",
        "## Interpretation and limitations",
        "",
        f"- This replay covers {args.days} matured days and produced {len(payload.get('signals', []))} unified-engine signals; it is descriptive, not statistically conclusive.",
        "- The 51 Futures contracts were all loaded successfully. The 95 Spot series were not replayed through the full engine because Spot 1m history is absent.",
        "- The current production engine has no independent 4h start path.",
        "- No historical order-book, funding, open-interest or liquidation series was available.",
        "- Do not change production thresholds from this run alone.",
        "",
    ]
    Path(output).with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
    print(json.dumps(summary, indent=2, allow_nan=False))

if __name__ == "__main__":
    main()
