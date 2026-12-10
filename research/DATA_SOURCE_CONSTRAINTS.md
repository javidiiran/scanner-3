# Data source constraints and research design decisions

Checked against Kraken's current public documentation on 2026-12-10.

## Kraken Spot

- Public REST OHLC returns at most 720 candles per requested interval. A 1h request therefore covers at most about 30 days; 4h about 120 days; 1d about 720 days.
- Kraken also publishes a complete historical OHLCVT archive, currently covering available Spot pair history through 2026-09-30. It includes 1, 5, 15, 60, 240, 720 and 1440 minute intervals.
- The full archive is split into five approximately 2 GB parts. It is too large to download casually on every research run. The current collector therefore records the bounded REST Spot coverage explicitly; it does not pretend this is a full 180-day Spot history.
- Follow-up option: build a one-time archive ingestion job that downloads all parts, verifies the published SHA-256 checksums, streams only the selected sample's pair files from the ZIP, normalizes timestamps, and stores selected OHLCVT only. Before enabling it, check runner free disk space and ensure archive extraction does not expand the entire dataset to disk.

## Kraken Futures

- Public chart candles support trade/spot/mark tick types and resolutions including 1m, 5m, 15m, 1h, 4h, 12h, 1d and 1w, with explicit from/to timestamps.
- The collector requests Futures trade candles. It keeps Spot and Futures as separate venue datasets.
- The first research pass stores 180 days of 1h/4h/1d Futures history, 30 days of 15m, 14 days of 5m, and 3 days of 1m. These different lookbacks are intentional and are written into the manifest.
- Contract selection is deterministic: one preferred PF perpetual per asset where available, otherwise one PI contract. Dated contracts are not pooled with the perpetual series.

## Sample selection

- The baseline is 100 unique assets, not 50.
- CoinGecko USD market-cap rank is snapshotted at collection time; 100 assets are sampled with stratification across ranks 1–50, 51–150, 151–300, and 301–500.
- BTC is forcibly included as a context control. Stablecoins are excluded from the directional asset sample.
- The manifest stores the rank, venue mappings, contract mapping, and exact candle coverage. Missing data remains missing.
- If the 100-asset sample produces too few independent 1h/4h trend events, expand the sample deterministically to 150 or 200 and/or extend history; do not lower event-quality definitions just to increase counts.

## Evidence and limitations

- Spot REST observations are not a substitute for the Spot full-history archive. They are marked with the 720-candle limitation in the coverage report.
- Futures history is not used as a hidden replacement for missing Spot history.
- CoinGecko rank is a sample-stratification snapshot, not historical rank. Historical survivorship bias remains a limitation until historical constituents/ranks can be sourced.
- The collection job uses public endpoints only. No account keys, trading permissions, or order placement are required.
