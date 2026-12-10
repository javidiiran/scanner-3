#!/usr/bin/env python3
"""Audit the frozen Scanner 3 research candle artifact before backtesting."""
import argparse
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

INTERVAL_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}


def as_float(row, key):
    value = row.get(key)
    if value in (None, ""):
        return None
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def audit_series(data_dir, item):
    rel = item.get("file") or ""
    path = data_dir / rel if rel else None
    result = {
        "symbol": item.get("symbol"), "venue": item.get("venue"),
        "timeframe": item.get("timeframe"), "file": rel,
        "coverage_rows": int(item.get("rows") or 0),
        "rows": 0, "first": None, "last": None,
        "duplicate_timestamps": 0, "gap_count": 0, "missing_intervals": 0,
        "large_gap_count": 0, "max_gap_ratio": 0.0, "span_days": 0.0,
        "invalid_ohlc": 0, "negative_volume": 0, "nonfinite": 0,
        "zero_volume_share": None, "error": "",
    }
    if not path or not path.exists():
        result["error"] = "missing file"
        return result
    times, volumes = [], []
    try:
        with path.open("r", newline="", encoding="utf-8") as raw:
            opener = raw
            if str(path).endswith(".gz"):
                import gzip
                raw.close()
                opener = gzip.open(path, "rt", newline="", encoding="utf-8")
            with opener:
                reader = csv.DictReader(opener)
                for row in reader:
                    ts_raw = row.get("timestamp_ms") or row.get("time")
                    try:
                        ts = int(float(ts_raw))
                    except (TypeError, ValueError):
                        result["nonfinite"] += 1
                        continue
                    times.append(ts)
                    vals = {k: as_float(row, k) for k in ("open", "high", "low", "close", "volume")}
                    if any(vals[k] is None for k in ("open", "high", "low", "close", "volume")):
                        result["nonfinite"] += 1
                    else:
                        o, h, l, close, volume = (vals[k] for k in ("open", "high", "low", "close", "volume"))
                        if h < max(o, close, l) or l > min(o, close, h) or h < l:
                            result["invalid_ohlc"] += 1
                        if volume < 0:
                            result["negative_volume"] += 1
                        volumes.append(volume)
        times_sorted = sorted(times)
        result["rows"] = len(times)
        result["first"] = times_sorted[0] if times_sorted else None
        result["last"] = times_sorted[-1] if times_sorted else None
        result["duplicate_timestamps"] = len(times_sorted) - len(set(times_sorted))
        interval = INTERVAL_MS.get(item.get("timeframe"))
        if interval and len(times_sorted) > 1:
            deltas = [b-a for a,b in zip(times_sorted,times_sorted[1:])]
            result["gap_count"] = sum(d != interval for d in deltas)
            result["missing_intervals"] = sum(max(0, d//interval-1) for d in deltas if d > interval)
            result["large_gap_count"] = sum(d > interval * 1.5 for d in deltas)
            result["max_gap_ratio"] = max(deltas) / interval if deltas else 0.0
            result["span_days"] = (times_sorted[-1] - times_sorted[0]) / 86_400_000
        if volumes:
            result["zero_volume_share"] = sum(v <= 0 for v in volumes) / len(volumes)
        if result["rows"] != result["coverage_rows"]:
            result["error"] = "coverage row-count mismatch"
    except Exception as exc:
        result["error"] = str(exc)[:500]
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--expected-assets", type=int, default=100)
    args = parser.parse_args()
    root = Path(args.data_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assets = manifest.get("assets", [])
    with (root / "coverage.csv").open(newline="", encoding="utf-8") as handle:
        coverage = list(csv.DictReader(handle))

    results = [audit_series(root, item) for item in coverage if item.get("file")]
    critical = []
    for row in results:
        for key in ("error", "duplicate_timestamps", "invalid_ohlc", "negative_volume", "nonfinite"):
            if row.get(key):
                critical.append({"symbol":row["symbol"],"venue":row["venue"],
                                 "timeframe":row["timeframe"],"issue":key,"value":row[key]})
        if row.get("venue") == "futures" and row.get("timeframe") in ("5m", "15m", "1h", "4h", "1d"):
            if row.get("large_gap_count", 0):
                critical.append({"symbol":row["symbol"],"venue":row["venue"],
                                 "timeframe":row["timeframe"],"issue":"large_time_gaps",
                                 "value":row["large_gap_count"],"max_gap_ratio":row.get("max_gap_ratio")})
            if row.get("span_days", 0) < 170:
                critical.append({"symbol":row["symbol"],"venue":row["venue"],
                                 "timeframe":row["timeframe"],"issue":"history_span_under_170_days",
                                 "value":row.get("span_days")})
    asset_count = len({x.get("symbol") for x in assets})
    if asset_count != args.expected_assets:
        critical.append({"issue":"asset_count","value":asset_count,"expected":args.expected_assets})

    grouped = defaultdict(list)
    for row in results:
        grouped[(row["venue"],row["timeframe"])].append(row)
    summary = {}
    for (venue,tf), rows in sorted(grouped.items()):
        valid = [x for x in rows if x["rows"]]
        z = [x["zero_volume_share"] for x in valid if x["zero_volume_share"] is not None]
        summary[f"{venue}:{tf}"] = {
            "series":len(rows),"series_with_data":len(valid),
            "rows_total":sum(x["rows"] for x in valid),
            "rows_min":min((x["rows"] for x in valid),default=0),
            "rows_median":statistics.median(x["rows"] for x in valid) if valid else 0,
            "rows_max":max((x["rows"] for x in valid),default=0),
            "gap_series":sum(x["gap_count"]>0 for x in valid),
            "large_gap_series":sum(x["large_gap_count"]>0 for x in valid),
            "max_gap_ratio":max((x["max_gap_ratio"] for x in valid),default=0.0),
            "span_days_min":min((x["span_days"] for x in valid),default=0.0),
            "missing_intervals":sum(x["missing_intervals"] for x in valid),
            "median_zero_volume_share":statistics.median(z) if z else None,
        }
    output = {
        "created_utc":datetime.now(timezone.utc).isoformat(),
        "expected_assets":args.expected_assets,"manifest_assets":asset_count,
        "coverage_rows":len(coverage),"audited_series":len(results),
        "critical_issue_count":len(critical),"critical_issues":critical[:200],
        "summary_by_venue_timeframe":summary,"series":results,
    }
    (root/"data_quality_audit.json").write_text(json.dumps(output,indent=2),encoding="utf-8")
    lines=["# Scanner 3 research data quality audit","",
        f"- Frozen assets: {asset_count}/{args.expected_assets}",
        f"- Coverage rows: {len(coverage)}; audited files: {len(results)}",
        f"- Critical issues: {len(critical)}","",
        "| Venue/TF | Series | Rows total | Rows min/median/max | Gap series | Large-gap series | Max gap ratio | Min span days | Missing intervals | Median zero-volume |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for key,x in summary.items():
        z="—" if x["median_zero_volume_share"] is None else f'{x["median_zero_volume_share"]:.1%}'
        lines.append(f'| {key} | {x["series_with_data"]}/{x["series"]} | {x["rows_total"]} | {x["rows_min"]}/{x["rows_median"]}/{x["rows_max"]} | {x["gap_series"]} | {x["large_gap_series"]} | {x["max_gap_ratio"]:.2f}x | {x["span_days_min"]:.1f} | {x["missing_intervals"]} | {z} |')
    if critical:
        lines += ["","## Critical issues",""]
        for x in critical[:100]:
            lines.append(f'- {x}')
    (root/"data_quality_audit.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    print(json.dumps({"assets":asset_count,"audited_series":len(results),
                      "critical_issue_count":len(critical),"summary":summary},indent=2))
    if critical:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
