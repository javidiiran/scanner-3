# Scanner 3 — Next Phase Execution Plan

Status: implementation plan only. No production signal code changed.

## Verified repository state (2026-12-10)

- Production branch: `main`, HEAD `9c9dcc1d316565c07d74d62b82665ecaf598eb52`.
- Research branch: `research/50-asset-start-study`.
- The production tree includes the full-market Spot + Futures scanner, unified signal engine, continuous runner, validation workflow, and six-symbol backtest.
- The research branch contains the study protocol and code audit. The README on this branch has been corrected to describe the actual current implementation and its limitations.
- Keep `main` unchanged until the research candidate passes replay, out-of-sample, and shadow validation.

## Latest baseline workflow evidence

GitHub Actions run: https://github.com/javidiiran/scanner-3/actions/runs/48490912879

- Run number: 50; commit: `9c9dcc1d316565c07d74d62b82665ecaf598eb52`.
- Job and self-tests completed successfully.
- Artifact: `scanner3-backtest-48490912879` (JSON, CSV, Markdown); artifact expires 2027-01-09.
- Requested evaluation window: 2026-11-09 06:50 UTC to 2026-12-09 06:50 UTC.
- Fixed sample: WLFI, STRK, ENA, LDO, WIF, ZRO; Kraken Futures only.
- Each symbol reported 20,142 1m, 4,428 5m, 1,999 15m, 1,243 1h, and 95 1d candles. These counts do not constitute a complete 30-day lower-timeframe series.
- Combined engine: 6 signals, 6 resolved, 1 win, 5 losses, 16.67% win rate, mean realized result -0.5833R.
- The legacy engine_1 / engine_2 subtotals are zero because the result label is ENGINE_ALL_MARKETS while the report still groups by old labels. Do not interpret those subtotals as engine performance.
- Reported average MFE +5.8677R and MAE -10.4998R are not trade-lifetime metrics: the implementation evaluates the full forward horizon after the simulated exit. They must not be used for entry/exit decisions.
- Independent SMC-only sample: 221 events, 95 wins, 126 losses, 42.99% hit rate, gross mean +0.0747R before transaction costs. This is not sufficient evidence of a tradable edge.
- Fees, spread, and slippage are absent from this baseline.

## Work order — execute in this order

### Phase A — reproducible sample and coverage

1. Freeze a dated market-cap ranking snapshot and random seed.
2. Select at least 50 assets stratified across rank, volatility, liquidity, and venue availability.
3. Save a manifest with canonical asset, rank, stratum, Kraken Spot pair, Kraken Futures contract, inclusion status, and explicit exclusion reason.
4. Never count the same coin on two venues as two independent assets. Preserve venue-level observations separately.
5. Produce a candle-coverage matrix per asset × venue × timeframe: first timestamp, last timestamp, expected bars, received bars, duplicate count, missing intervals, and source.
6. Mark unavailable lower-timeframe Spot history as missing. Do not silently substitute Futures or another exchange. Cross-venue data, if used, must be separately tagged.
7. Do not start performance evaluation until coverage is sufficient and data integrity checks pass.

### Phase B — causal trend-event catalogue

For both BUY and SELL, label independently:
- pre-expansion compression / accumulation or distribution;
- earliest detectable impulse;
- 1h trend-start candidate and confirmation;
- 4h trend-start candidate with 1d context;
- first pullback after start;
- later pullbacks and second-wave continuation before the next 1h MACD cross;
- failure, reversal, and exhaustion.

Every label must have an as-of timestamp and must use only candles available at that time. Overlapping moves must be clustered so one trend is not counted as many independent wins.

### Phase C — entry-family experiments

Run independent and combined comparisons:
1. Pre-1h-cross early impulse.
2. 1h MACD cross + 15m SMC/OB break.
3. OB formed before the 1h cross but broken after it.
4. First controlled pullback / retest after start.
5. 15m MACD line slope/turn and histogram acceleration between hourly crosses.
6. 5m SQZMOM peak/trough transition as a timing feature, not an assumed mandatory gate.
7. 1m confirmation as optional refinement; quantify delay and missed-trend cost.
8. 4h start with 1d context.
9. ADX rising versus absolute ADX; ER and volume/volatility features.
10. Wick-only OB penetration versus candle close-through and structural invalidation.

New features to test include relative-volume percentile, volume impulse, OBV/CMF/MFI, candle body/range and close-location value, wick imbalance, ATR percentile and expansion, Bollinger/Keltner squeeze, Donchian distance, ROC acceleration, MACD histogram slope/curvature, normalized moving-average slope, BOS/CHoCH and sweep/reclaim quality, BTC-relative strength and residual return. Futures-only OI/funding/basis/liquidation features require actual historical records; otherwise null.

### Phase D — correct execution and evaluation

- Use realistic next-bar or limit/retest fills without look-ahead.
- Calculate trade MFE/MAE only until the actual exit; separately calculate event-level MFE/MAE over a fixed event horizon.
- Include fees, spread, and slippage; report sensitivity under conservative and normal assumptions.
- Resolve same-bar stop/target ambiguity conservatively.
- Report net expectancy, median R, profit factor, drawdown, time in trade, early-capture rate, false-start rate, missed-trend rate, and delay from earliest detectable start.
- Break down BUY/SELL, Spot/Futures, 1h/4h, BTC-aligned/opposed, and asset strata.
- Split by both time and asset; keep related events from the same asset/time cluster in one split.
- Use bootstrap confidence intervals and minimum-sample warnings. No threshold tuning on the untouched test set.

### Phase E — decision and promotion

Each hypothesis is marked ACCEPT, REJECT, MODIFY, or INCONCLUSIVE with event count, out-of-sample effect, uncertainty, and costs.
A candidate is not promoted because it raises win rate alone. It must improve net expectancy/risk-adjusted quality while retaining early trend capture and not sharply increasing missed moves.
Only after deterministic replay, untouched out-of-sample testing, and live shadow validation may a production patch be proposed.

## Current blockers

- No frozen 50-asset manifest.
- No validated 50-asset Spot + Futures history package.
- No 4h event catalogue.
- No causal comparison of early start vs first pullback vs continuation entries.
- Baseline replay's MFE/MAE and engine subtotals are unsuitable for strategy selection.
- No cost-adjusted out-of-sample results.

## Explicit non-goals

- Do not change Scanner 7.97.
- Do not add a basket or rank-based restriction to live Scanner 3.
- Do not change production thresholds based on the six-symbol baseline.
- Do not claim the 50-asset study is complete until its data manifest, coverage report, event catalogue, ablations, and out-of-sample artifacts exist and have been inspected.


## Data collection implementation

- Added `research/collect_research_data.py` and isolated workflow `.github/workflows/scanner3-research-data.yml`.
- Baseline is 100 assets, selected from rank bands 1–50, 51–150, 151–300, and 301–500; BTC is forced into the sample.
- The collector writes a frozen manifest and separate Spot/Futures OHLC files. Futures coverage requests 180d 1h/4h/1d, 30d 15m, 14d 5m, and 3d 1m. Spot REST coverage is recorded separately and capped by Kraken's 720-candle OHLC limit.
- A draft research PR exists only to validate this isolated research workflow; it is not approved for merge. Production main remains unchanged.
- Initial collector attempts exposed a variable-scope bug before data collection. The failure was confirmed from Actions logs and corrected. Do not count those failed attempts as data or results.
- The corrected collector runs are in progress. A run is not accepted until its job succeeds, its artifact is downloaded, and its manifest plus coverage matrix are inspected.
