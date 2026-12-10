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


## Official Kraken Spot OHLCVT archive option

Kraken's official downloadable OHLCVT archive provides 1m, 5m, 15m, 60m, 240m, 720m and 1440m candles for each Spot pair. It contains only intervals where trades occurred; missing timestamps mean no trades and should remain explicit gaps rather than being silently filled. Kraken states that the REST OHLC endpoint is limited to the latest 720 candles per interval. The full archive is split into five parts of approximately 2 GB each and currently covers history through 30 September 2026; quarterly incremental archives are published separately.

Official reference: https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data

This archive has not yet been ingested into this study because it requires downloading and selectively extracting a very large multi-part archive and its latest complete data currently ends before the most recent 70-day period. It remains a potential source for longer historical Spot 5m/15m pattern research. The current research collector continues to use the Kraken REST 720-candle limit for Spot; it does not pretend that Spot lower-timeframe history is complete.

## Futures chart request ceiling correction — 2026-12-10

The first 180-day collector revision used 4,500-candle windows. The Kraken Futures chart endpoint silently returned only about 2,000 rows per request, so advancing by 4,500 intervals left large time gaps. That artifact (run 48517524542 / artifact 16391277974) is invalid and must not be used.

The collector now requests 1,900 epoch-aligned candle opens per window, stops at the last closed candle, advances by exactly one interval beyond the requested end, and runs `audit_research_data.py` before artifact upload. The audit fails if any Futures 5m/15m/1h/4h/1d series has a gap larger than 1.5 intervals or less than 170 days of coverage. Only the replacement artifact that passes this audit may be used for 180-day replay.
