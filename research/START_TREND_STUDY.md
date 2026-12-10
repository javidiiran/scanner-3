# Scanner 3 — Empirical Trend-Start & Entry Study

Status: research design only. No production signal rules are changed by this document.

## Objective

Build a production engine that discovers high-quality trend starts on the 1h and 4h timeframes (with 1d context), then identifies the best executable entry: early breakout, first controlled pullback, or continuation/re-entry. The live scanner must continue to scan every eligible Spot and Futures instrument; the research sample is not a live universe filter.

The empirical results must decide which existing assumptions survive, which are modified, and which new features are added. Do not optimize to a single indicator or a single historical sample.

## Sample design

- Baseline: reproducible random sample of 100 assets drawn from market-cap ranks 1–300 at a frozen snapshot date.
- Expand to 60–75 assets only if event counts, market coverage, or asset-class coverage are inadequate.
- Stratify the random draw across rank bands (1–50, 51–100, 101–200, 201–300), volatility/liquidity bands, and assets available on Kraken Spot and/or Kraken Futures. Preserve the random seed and the exact rank snapshot.
- Record asset identity separately from venue/instrument identity. A coin listed in both Spot and Futures is one asset with two market observations, not two independent assets.
- Never replace delisted, illiquid, or missing-data assets silently. Record exclusions and reasons; select a replacement from the same stratum and preserve the original exclusion record.
- Start with at least 30 calendar days of fully matured data. Extend to 90 or 180 days if there are too few independent trend-start events or if regime diversity is insufficient. A one-month sample is not automatically considered statistically adequate.

## Data and venue constraints

- Kraken Futures chart history is the primary source for full multi-timeframe replay where supported.
- Kraken Spot public OHLC is capped at 720 recent candles. This is enough for roughly 30 days of 1h candles and much more for 4h/1d, but not a full month of 1m/5m/15m candles. Do not pretend otherwise.
- For Spot, use native Kraken data for 1h/4h/1d context and mark unavailable high-frequency entry history as missing. If a separate historical vendor or another exchange is used to extend 1m/5m/15m coverage, label it as cross-venue evidence and never merge it invisibly with Kraken fills.
- Store source, venue, instrument, interval, retrieval time, candle completeness, and missing ranges with every dataset.
- Include 4h candles in the research timeframe set. Existing backtest timeframe maps must be extended explicitly rather than treating 4h as 1h or 1d.
- BTC context must be calculated from the same venue and timestamp whenever possible. Cross-venue BTC is a separately labelled fallback.
- Historical funding, open interest, basis, taker flow, liquidation, and order-book data may be used only when an actual historical source exists. Missing values remain null; never synthesize them from OHLCV.

## Trend event reconstruction

Label events causally, using only information available at each historical timestamp.

For both BUY and SELL, reconstruct:
1. Pre-trend compression / accumulation or distribution.
2. First detectable expansion or directional impulse.
3. 1h trend-start candidate.
4. 4h trend-start candidate with 1d context.
5. First pullback after start.
6. Subsequent pullbacks / second-wave continuation between 1h MACD crosses.
7. Trend failure, reversal, or exhaustion.

Use a volatility-adjusted event definition, not a fixed percentage alone. Record event start, confirmation time, peak/trough, maximum favorable excursion, maximum adverse excursion, duration, and whether a tradable entry existed before the majority of the move.

Prevent overlapping events from being counted as independent samples. Keep separate labels for early start, confirmed start, continuation, and reversal.

## Entry experiments

Evaluate entry families separately, then in combinations:
- Early entry before a completed 1h MACD cross.
- Completed 1h MACD cross plus aligned 15m structure / Order Block break.
- First controlled pullback to a structure zone after a valid 1h or 4h start.
- 15m MACD line slope/turn and histogram acceleration between two 1h crosses.
- 5m SQZMOM transition and local structure as timing, not as a mandatory late confirmation.
- 1m confirmation as optional execution refinement, measuring how much edge it adds versus delay and missed moves.

For each setup, measure entry price, stop distance, invalidation structure, MFE/MAE before and after realistic exit, slippage/fees, missed-trend rate, false-start rate, and time-to-entry. Compare next-bar entries and realistic limit/retest entries without look-ahead.

## Existing hypotheses to test — do not assume true

- 1h MACD crossover is a useful start trigger.
- The crossover remains valid for four 1h candles.
- A 15m SMC / Order Block break should align with the 1h direction.
- The OB may form before the 1h cross and break after it.
- A wick-only retest should not automatically invalidate an OB; distinguish wick penetration, close-through, and structural invalidation.
- 15m MACD line slope can detect a second wave before a new 1h cross.
- SQZMOM 5m improves entry timing.
- ADX rising is more useful early than a high absolute ADX threshold.
- ER separates directional movement from noisy expansion.
- Higher-timeframe 4h/1d disagreement should be a graded context factor rather than a blanket block in every case.
- BTC regime affects altcoin signal quality, but BTC direction must not blindly veto independent relative-strength moves.
- 1m confirmation may reduce false positives but may also make entries late.

## New feature families to discover and test

All features are candidates, not assumed improvements:
- Relative volume: current volume versus rolling median/mean and percentile by time/asset.
- Volume impulse and OBV slope; CMF/MFI where data quality supports them.
- Candle body-to-range, close location value, wick imbalance, and consecutive directional closes.
- ATR percentile, true-range expansion, range compression, and volatility regime transition.
- Bollinger bandwidth / Keltner compression and squeeze release.
- Donchian or rolling swing breakout distance, normalized by ATR.
- ROC acceleration, MACD histogram slope/curvature, PPO, DMI spread, and moving-average slope normalized by ATR.
- Market-structure features: higher-low/lower-high sequence, BOS/CHoCH distance, sweep-and-reclaim, displacement candle, and retest quality.
- VWAP distance / anchored VWAP only where volume and anchor definition are valid.
- BTC-relative strength, rolling beta/correlation, residual return versus BTC, and BTC volatility/regime.
- Futures-only features: funding rate, funding change, open-interest change, basis/premium, and liquidation/taker-flow metrics only if trustworthy historical data is available.

Feature selection must be tested for incremental out-of-sample value. Avoid adding correlated indicators that merely duplicate the same momentum or volume information.

## Experiment protocol

1. Build a deterministic dataset manifest and freeze sample selection, date ranges, and random seed.
2. Validate candle continuity, duplicates, timezone, OHLC integrity, and closed-candle availability.
3. Reconstruct events and entries with strict as-of timestamps. No future candle, future rank, future market-cap membership, or revised indicator may leak into a signal.
4. Run ablation tests: each existing filter alone, each new feature family alone, and incremental additions to the baseline.
5. Compare early-start, confirmed-start, first-pullback, and continuation paths separately.
6. Split by time and asset: discovery/training, validation, and untouched out-of-sample test. Keep all events from one asset/time cluster in one split to reduce leakage.
7. Report BUY and SELL separately, Spot and Futures separately, 1h and 4h starts separately, and BTC-aligned versus BTC-opposed cases separately.
8. Include fees, spread, slippage, conservative same-bar resolution, and realistic stop/target execution. Report both trade outcomes and event-capture outcomes.
9. Use bootstrap confidence intervals and minimum sample-count warnings. Do not promote a rule based on a handful of trades.
10. Promote a change only when it improves out-of-sample net expectancy / risk-adjusted quality without unacceptable loss of early trend capture. If evidence is inconclusive, keep the current rule and mark the question unresolved.

## Required outputs

- Frozen sample manifest: rank snapshot, seed, asset, venue, instrument, inclusion/exclusion reason.
- Candle coverage report by asset, venue, timeframe, and missing interval.
- Event catalogue with start/confirmation/entry timestamps and annotated indicator state.
- Feature comparison and ablation tables.
- Entry comparison: early vs confirmed vs pullback vs continuation.
- False-start and missed-trend casebook.
- BTC-context analysis.
- Out-of-sample results with confidence intervals and cost assumptions.
- Final evidence-based rulebook: accepted, rejected, modified, and unresolved hypotheses.
- Reproducible machine-readable CSV/JSON outputs and a concise Markdown report.

## Production design principles after validation

- No baskets or basket-based symbol eligibility.
- Live scanning remains full-market and independent of the research sample.
- Separate 1h trend-start, 4h/1d trend-start, and continuation/re-entry paths can feed one unified signal/reporting layer.
- Trend maturity must not be a prerequisite for detecting the start.
- Entry quality and trend-start quality are distinct scores.
- Hard vetoes are reserved for data integrity and clear structural invalidation; most market context should be graded and empirically weighted.
- Preserve the current production engine until the candidate passes deterministic replay, out-of-sample tests, and live shadow validation.
- Never claim the 100-asset study or production changes are complete until the workflow has run and artifacts have been inspected.
