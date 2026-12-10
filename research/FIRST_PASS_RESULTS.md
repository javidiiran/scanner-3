# Scanner 3 — First empirical pass (2026-12-10)

Status: exploratory research only. No production signal rule is accepted or changed.

## 1. Frozen data artifact and integrity

- Source run: https://github.com/javidiiran/scanner-3/actions/runs/48494683193
- Artifact: scanner3-research-data-48494683193, 13.5 MB compressed.
- Collector commit: 9742f3e53e67a7e3e3e73a3662adc832bc6dc4b7.
- The collector source blob is unchanged on the current research branch; later branch commits only updated documentation/workflow state. The artifact therefore matches the collector implementation used to produce it.
- 100 unique assets in the frozen manifest; 95 have Spot candles and 51 have Futures contracts. Forty-six assets have both venue observations.
- 591 candle files/coverage rows; no zero-row coverage records and no per-file errors.
- Automated integrity audit: no duplicate timestamps, non-increasing timestamps, interval gaps larger than the expected candle interval, timestamp misalignment, invalid OHLC geometry, non-positive OHLC values, or negative volume were found in the inspected files.

### Actual coverage (not requested coverage)

| Venue | Timeframe | Files | Bars per file | Approximate coverage |
|---|---:|---:|---:|---:|
| Futures | 1h | 51 | 4,320 | 180 days |
| Futures | 4h | 51 | 1,080 | 180 days |
| Futures | 1d | 51 | 180 | 180 days |
| Futures | 15m | 51 | 2,880 | 30 days |
| Futures | 5m | 51 | 4,032 | 14 days |
| Futures | 1m | 51 | 4,320 | 3 days |
| Spot | 1h | 95 | 684–721 | up to 30 days |
| Spot | 4h | 95 | 221–721 | up to 120 days |
| Spot | 1d | 95 | 38–721 | up to 720 days |

Spot lower-timeframe candles are not in this artifact. Five assets have no Spot series; 49 assets have no Futures contract. Futures data is not substituted for missing Spot data. Some newer Spot listings have materially shorter history than the maximum shown.

## 2. Causal event-label definition

This first pass uses symmetric volatility barriers to avoid artificially favoring SELL events:

- 1h: within the next 48 hourly candles, the first touch of +3 ATR or -3 ATR determines BUY/SELL. If neither barrier is touched, or both are touched in the same candle, the observation is neutral.
- 4h: within the next 42 four-hour candles, the first touch of +4 ATR or -4 ATR determines BUY/SELL. The same neutral rule applies.
- ATR is calculated using information available at the candidate timestamp. Future high/low values are used only to label the later outcome, never as input features.
- The event catalogue clusters same-direction candidate labels within each asset × venue × timeframe by the forward horizon. Spot and Futures remain separate observations; they are not counted as independent assets.

First-pass clustered catalogue:
- 1h: 9,699 directional candidates (4,767 BUY / 4,932 SELL): 7,540 Futures and 2,159 Spot observations.
- 4h: 3,679 directional candidates (1,703 BUY / 1,976 SELL): 1,678 Futures and 2,001 Spot observations.

These are barrier-defined research candidates, not a claim that all are clean tradable trends. Event quality, persistence, execution and market-regime stratification remain to be tested.

## 3. Feature families tested

Alongside the existing ADX, ER, EMA slope/distance, RSI, MACD histogram, relative volume, candle structure, ATR percentile, Bollinger width, rolling breakout distance and ROC features, the exploratory pass added:
- OBV slope, CMF and MFI;
- volume z-score and relative-volume measures;
- sweep-and-reclaim / sweep-and-reject flags;
- RSI slope and simple RSI/price divergence proxies;
- ATR expansion, true-range expansion and body size normalized by ATR;
- Donchian position;
- previous fully closed 1d context and same-venue BTC context.

The feature model uses a time holdout and asset holdout: training is restricted to earlier timestamps and non-test assets; test observations come from held-out assets in the latest 30% of the time range. All observations for a given asset are kept on one side of the asset split.

## 4. Important correction to sampling

Three staggered sampling offsets are retained as three separate folds. Each fold uses non-overlapping forward-label windows within an instrument. The folds overlap each other in time and must not be pooled and described as independent observations. Reported validation metrics are calculated fold by fold and summarized across folds.

Per-fold sample counts:
- 1h: 5,722 observations in each offset fold.
- 4h: 2,612 / 2,561 / 2,558 observations in the three offset folds.

## 5. Initial out-of-sample findings

A small random-forest probe was run with local OHLCV features, then with daily/BTC context and the new feature families. Results vary by offset fold and are not strong enough to promote a rule.

Across the three offset folds:
- 1h local-feature balanced accuracy averaged 0.357 (fold standard deviation 0.035). Adding daily/BTC context or the expanded feature family reduced this score in this probe.
- 4h local-feature balanced accuracy averaged 0.405 (standard deviation 0.036). Daily/BTC context lifted it modestly to 0.422, while the full expanded feature set returned to 0.403.
- Hand-authored early-reversal, directional-expansion, squeeze-release and pullback rules were unstable across folds. Some folds show useful lifts for individual directions, but the lift does not persist consistently across offsets and the number of signals per rule is often small.

Interpretation:
1. No tested indicator combination is accepted as a production hard gate.
2. The expanded OBV/CMF/MFI/sweep/divergence/ATR feature family has not shown reliable incremental out-of-sample value yet.
3. Daily/BTC context may be useful for the 4h path, but the improvement is modest and needs more independent history.
4. BUY and SELL must continue to be evaluated separately. A single combined score would hide direction-specific failure.
5. The next priority is exact replay of the current production engine with historical 1m/5m/15m/1h candles, followed by separate entry-family experiments. The current artifact permits exact full-engine replay only on the last two matured days of the 51 Futures contracts because 1m history is only three days.

## 6. Current engine limitations confirmed by code audit

- The live production engine currently has a 1h start route and a continuation/re-entry route.
- The current shared signal core does not implement a separate 4h trend-start route.
- The 1m confirmation gate means the full current engine cannot be replayed across the full 180-day 1h/4h dataset with this artifact.
- The current replay workflow corrects the prior backtest's MFE/MAE accounting so trade-lifetime MFE/MAE stop at the simulated exit; full-horizon event MFE/MAE are reported separately.
- Costs are reported as 5/10/20 bps round-trip sensitivity, not claimed as the user's exact fee tier.

## 7. Decision

No production rule changes are approved from this first pass. Continue research on the isolated branch. Main and Scanner 7.97 remain untouched. The next decision depends on the exact-engine replay results and the 4h/entry-path experiments.
