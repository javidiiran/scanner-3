#!/usr/bin/env python3
"""Collect the latest Kraken Spot 5m/15m OHLC candles for the frozen Scanner 3 sample."""
import argparse
import csv
import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from collect_research_data import get

FIELDS = ["time", "open", "high", "low", "close", "vwap", "volume", "count"]


def fetch_spot_ohlc(pair, interval):
    payload = get(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}")
    errors = payload.get("error") or []
    if errors:
        raise RuntimeError("; ".join(str(x) for x in errors))
    result = payload.get("result") or {}
    keys = [k for k in result if k != "last"]
    if not keys:
        raise RuntimeError("Kraken returned no OHLC pair key")
    candles = result[keys[0]]
    rows = {}
    for candle in candles:
        ts = int(float(candle[0]) * 1000)
        rows[ts] = [ts, *candle[1:7]]
    return [rows[k] for k in sorted(rows)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--frozen-assets-file", required=True)
    parser.add_argument("--source-artifact-id", default="16377447163")
    parser.add_argument("--out", default="scanner3_spot_entry_data")
    args = parser.parse_args()

    frozen = json.loads(Path(args.frozen_assets_file).read_text(encoding="utf-8"))
    assets = frozen.get("assets", [])
    if len(assets) != 100:
        raise RuntimeError(f"Expected the original 100-asset manifest, got {len(assets)}")

    out = Path(args.out)
    spot_dir = out / "spot"
    spot_dir.mkdir(parents=True, exist_ok=True)
    coverage = []
    errors = []

    for asset in assets:
        symbol = asset["symbol"]
        pairs = asset.get("spot_pairs") or []
        if not pairs:
            for tf, interval in (("5m", 5), ("15m", 15)):
                coverage.append({"symbol": symbol, "venue": "spot", "timeframe": tf,
                                 "pair": "", "file": "", "first": "", "last": "",
                                 "rows": 0, "error": "no frozen Spot pair"})
            continue
        pair = pairs[0]
        for tf, interval in (("5m", 5), ("15m", 15)):
            rel = f"spot/{symbol}_{tf}.csv.gz"
            path = out / rel
            error = ""
            rows = []
            try:
                rows = fetch_spot_ohlc(pair, interval)
                if not rows:
                    raise RuntimeError("empty OHLC response")
                with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(FIELDS)
                    writer.writerows(rows)
            except Exception as exc:
                error = str(exc)[:500]
                errors.append({"symbol": symbol, "timeframe": tf, "pair": pair, "error": error})
                if path.exists():
                    path.unlink()
            coverage.append({
                "symbol": symbol, "venue": "spot", "timeframe": tf, "pair": pair,
                "file": rel if rows else "", "first": rows[0][0] if rows else "",
                "last": rows[-1][0] if rows else "", "rows": len(rows), "error": error,
            })
            time.sleep(.25)

    with (out / "spot_entry_coverage.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["symbol", "venue", "timeframe", "pair",
            "file", "first", "last", "rows", "error"])
        writer.writeheader()
        writer.writerows(coverage)

    manifest = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source_artifact_id": args.source_artifact_id,
        "sample_count": len(assets),
        "timeframes": {"5m": "latest 720 Kraken REST candles", "15m": "latest 720 Kraken REST candles"},
        "successful_series": sum(1 for x in coverage if x["rows"]),
        "failed_series": len(errors),
        "errors": errors,
    }
    (out / "spot_entry_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({k: manifest[k] for k in ("sample_count", "successful_series", "failed_series")}, indent=2))
    if manifest["successful_series"] == 0:
        raise RuntimeError("No Spot entry series were collected")


if __name__ == "__main__":
    main()
