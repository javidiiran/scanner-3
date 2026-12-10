# Scanner 3 — Four-hour trend-start research decision

Date: 2026-12-10  
Scope: research branch only. This document does not authorize a production change.

## Decision

Use the **4h timeframe as the primary trend-start hypothesis** for the next research iteration. Do not hard-code a 4h-only gate yet. Retain a separate 1h early-detection path as a candidate, but it may not override a failed 4h setup unless its own out-of-sample results demonstrate independent value.

This is a research priority, not a production approval.

## Why 4h is the leading hypothesis

The existing 100-asset cross/entry replay found:

- 1h Futures entry families tested so far were negative after the 10 bps round-trip sensitivity. The 1h cross is not a suitable standalone entry.
- The leading 4h exploratory family is a 4h Impulse-MACD transition followed by the first 5m SQZMOM trigger, with 15m Impulse direction agreement.
- In the asset-daily-aligned 4h subset, the 1 ATR stop configuration had 20 observations, 15 wins, +0.875R gross mean and +0.435R net mean at 10 bps. This is promising but far too small to approve.
- The diagnostic holdout had only 19 test trades across five folds and mixed fold results. It is not an untouched final test.
- The exact current unified production engine replay over six days reported 85 signals, 47.06% wins, +0.1765R gross mean, but -0.13073R net mean at 10 bps. At a 24h de-duplication interval it reported 50 signals and -0.18353R net mean. The current engine has no independent 4h start path.

These results argue for researching a 4h-led design, not for shipping one.

## Trend-start definition to test

A trend start must be identified causally from closed candles and distinguished from an already mature trend.

For each asset and venue, test these stages without forcing all of them to be simultaneous hard gates:

1. **Context (1d):** broad direction, volatility regime, relative strength versus BTC, and whether the daily structure is supportive, neutral, or opposed. Daily opposition is a measured context variable, not an automatic veto.
2. **Pre-expansion (4h):** volatility/range compression, declining overlap or tightening range, followed by expansion in true range and directional close location. Measure ADX and ER levels and slopes rather than imposing a single high threshold.
3. **Structural initiation (4h):** close beyond a prior swing/range boundary, change of character or break of structure, with no look-ahead and with the level fixed before the break. SMC order blocks are contextual evidence, not a mandatory filter.
4. **Impulse confirmation (4h):** exact Scanner LazyBear Impulse-MACD state and transition, histogram slope/acceleration, and SQZMOM state. Compare first transition, early persistence, and pre-cross lead time.
5. **Early warning (1h):** detect an emerging move before 4h confirmation. Keep it as a distinct early-warning candidate; measure how often it leads, coincides with, or falsely anticipates a 4h start.
6. **Entry timing (15m/5m/1m):** compare first SQZMOM turn, 15m Impulse alignment, first pullback/reclaim, and structural break/retest. The 1m series is execution refinement only, not a trend-direction authority.

## Required experiment matrix

Evaluate BUY and SELL separately, Spot and Futures separately, and asset-daily/BTC-relative context as separate cohorts.

Compare at least:
- 4h primary start, entry immediately after confirmed 4h close;
- 4h primary start, first 15m confirmation;
- 4h primary start, first 5m SQZMOM trigger;
- 4h primary start, first orderly pullback/reclaim;
- 1h early-warning start before 4h confirmation;
- 1h early-warning plus subsequent 4h confirmation;
- 4h start with and without daily alignment;
- 4h start with and without BTC-relative strength alignment.

Test risk placement from structural invalidation and ATR-based stops (including 1.0, 1.5 and 2.0 ATR sensitivities), not just one fixed stop. Use realistic next-bar fills, fee tier, spread and slippage. Stop MFE/MAE at the simulated exit; separately report the full event's future excursion.

## Labels and statistics

Do not define a trend solely by an Impulse-MACD cross or a single ATR barrier. Build independent, causal labels for:
- sustained directional expansion;
- structural higher-high/higher-low or lower-low/lower-high progression;
- first pullback that preserves the new structure;
- continuation versus failed breakout / reversal;
- trend already mature at detection versus genuinely early start.

Cluster overlapping events by asset, venue, direction and time. Report unique event counts, BUY/SELL, venue, asset, regime, time period, win rate, expectancy, median R, drawdown, MFE/MAE, missed starts, late starts and false starts. Use purged chronological splits and an untouched final period after freezing the candidate. A candidate with too few independent clusters is inconclusive, even if its win rate is high.

## Data validity gates

- Actual candle timestamps, not requested API lookback, determine coverage.
- Missing lower-timeframe overlap is UNAVAILABLE, never a zero-signal or failed strategy result.
- Preserve missing-trade intervals: no synthetic zero-volume candles may be treated as executable fills.
- Report Spot and Futures independently; do not silently substitute one venue for the other.
- Correct stale Markdown summaries when they disagree with JSON; the two formats must be generated from the same payload and cross-checked before publication.

## Acceptance criteria before any production change

A 4h-led candidate is eligible for shadow testing only after:
1. complete and verified overlapping 4h/1h/15m/5m data for the evaluation window;
2. reproducible outputs and consistent JSON/Markdown/CSV totals;
3. no look-ahead, duplicate-event or forward-label leakage;
4. positive net expectancy after realistic costs in the untouched final period;
5. evidence across multiple assets, both directions, and more than one market regime;
6. stable results under reasonable stop, target, fee and slippage sensitivities;
7. a live shadow period confirming timing and data availability.

If those conditions fail, keep researching; do not lower standards to force a positive result.


## Latest expanded replay — 100-asset sample

The expanded 4h/entry replay completed successfully on 2026-12-10 (run 48510980499, artifact 16386995613). It reports 10,645 total Impulse-MACD transition events, 10,308 matured. Venue split: Spot 1h 1,618 events / 1,494 matured; Spot 4h 1,837 / 1,734; Futures 1h 5,648 / 5,589; Futures 4h 1,542 / 1,491.

**Critical remaining overlap limit:** Futures 5m history in this artifact covers only about 30 days. Of 1,542 Futures 4h events, only 284 fall inside the available 5m history, and only 281 have a full 24h outcome. The other 1,258 precede the 5m data window. Spot 5m history covers only about 2.5 days: of 1,837 Spot 4h events, only 20 fall inside it and only 8 have a full 24h outcome. Therefore this replay is not a full-history 4h entry test.

Within the currently evaluable Futures 4h window:
- The broad pre-cross first-5m-SQZMOM family with a 2 ATR stop has 173 trades, 52.0% wins, +0.172R mean net at 5 bps, +0.044R at 10 bps, and -0.213R at 20 bps. This is a weak, cost-sensitive lead, not robust proof.
- Adding 15m Impulse alignment to that pre-cross family (2 ATR) has 128 trades and +0.087R mean net at 10 bps, but this needs a proper untouched test.
- The SMC fresh-break + 5m SQZMOM family with 5m Impulse alignment (2 ATR) has 45 trades and +0.128R mean net at 10 bps. Its five-fold diagnostic has only 12 total test observations and mixed results, so it is inconclusive.
- The ordinary post-cross 5m SQZMOM family is negative at all tested stop sizes at 10 bps. The 1h entry families are also negative in the expanded run.

The latest replay supersedes the earlier small 20-trade daily-aligned 4h snapshot for candidate selection. Do not combine statistics across artifacts or claim the earlier +0.435R result as current evidence. The 4h timeframe remains the primary *research hypothesis* because the 1h cross families are consistently weak and 4h structure is the intended higher-timeframe context; the actual 4h strategy remains unproven.



## Exact current-engine replay and the 1m gate

The exact unified production engine was replayed on 51 Futures contracts over six matured days (2026-12-03 through 2026-12-09; run 48511333391, artifact 16387176457). This is the current 1h production engine, not a 4h candidate:

- 85 signals, 40 wins (47.1%), average gross +0.1765R; mean net -0.131R at 10 bps and -0.438R at 20 bps. A 24h cooldown leaves 50 signals at -0.184R net10.
- BUY: 39 signals, -0.124R net10. SELL: 46 signals, -0.137R net10.
- Counterfactual without the 1m directional gate: 121 signals, 53.7% wins, +0.343R gross, -0.004R net10. It remains -0.351R net20. The actual gated engine was -0.131R net10.
- 117 de-duplicated 1m-pending candidates: 74 eventually aligned within 4h (mean confirmation delay 46.35 minutes), while 43 did not. Their mean net10 was +0.014R and -0.042R respectively.

Interpretation: this small six-day replay does not establish that removing the 1m gate creates a profitable strategy, but it does show no evidence that 1m directional agreement improves the current engine's cost-adjusted results. Do not make 1m direction a mandatory 4h trend-start filter; keep 1m as optional execution refinement until a larger untouched test proves incremental value.

The artifact's JSON and Markdown were inconsistent: JSON correctly reported six days and 85 signals, while Markdown retained a stale two-day/14-signal note. The report generator has been corrected to derive those statements from the same payload and include the 1m counterfactual; a fresh replay is queued. Do not use the stale Markdown as evidence.


## Additional entry-family experiment — sweep/reclaim trigger

A subsequent successful replay (run 48511650546, artifact 16385788513) added causal 5m liquidity sweep/reclaim and EMA20 reclaim entry families. The best current exploratory 4h Futures candidate is **4h Impulse transition + 5m sweep/reclaim + 15m Impulse direction agreement**, with a 2 ATR stop and 1.5R target:

- 56 liquid-entry trades across 30 assets; 33 wins (58.9%); mean net +0.283R at 10 bps and +0.092R at 20 bps.
- BUY: 26 trades, 14 wins; mean net +0.115R at 10 bps, -0.115R at 20 bps.
- SELL: 30 trades, 19 wins; mean net +0.427R at 10 bps, +0.271R at 20 bps.
- Asset-daily aligned subset: 28 trades, 18 wins; mean net +0.460R at 10 bps, +0.313R at 20 bps. The unaligned subset: 28 trades, 15 wins; +0.105R at 10 bps and -0.129R at 20 bps.
- Diagnostic chronological 70/30 split: 39 earlier trades at +0.198R net10 / -0.015R net20; 17 later trades at +0.477R net10 / +0.337R net20. The method was selected after inspecting the same sample, so this is not an untouched test.
- The five asset/time diagnostic folds contained only 17 test trades and had one negative fold. Asset-cluster bootstrap 95% interval for net10 crossed zero (approximately -0.119R to +0.669R).


The daily-alignment effect in that 56-trade sweep/reclaim sample is not symmetric: among SELL trades, 26 were daily-aligned (17 wins, +0.483R net10, +0.331R net20), while four were not aligned (two wins, +0.067R net10, -0.115R net20). Among BUY trades, only two were daily-aligned; the other 24 had +0.111R net10 but -0.131R net20. Thus the apparent aggregate daily-aligned advantage is largely a SELL / market-regime effect, not evidence for a universal daily-direction hard gate.

This is the strongest current entry candidate, but it is still **inconclusive**: modest sample, cost-sensitive BUY side, mixed asset folds, selection bias, and incomplete 5m history. It is an entry trigger following an Impulse-based 4h event; it does not yet validate the independent structural 4h start definition.

The separate structural-start catalogue has now been added as research code. It compares 4h/1h range breakouts, sweep/reclaims, compression releases and Impulse transitions, with next-bar outcomes. It has not yet been executed or validated.


## Next mandatory data acquisition

Before the next 4h entry comparison, extend lower-timeframe coverage so 4h start events and execution bars overlap across the same historical window:
- Futures: target at least 180 days of 15m and 5m, preserving exact gaps and actual timestamps. 1m is not needed for trend-start discovery; use it only for a later execution refinement window.
- Spot: use Kraken's official historical OHLCVT archive for 5m and 15m candles through 2026-09-30, then append/merge verified REST candles after that cutoff. Kraken states its archive includes 1/5/15/60/240/720/1440-minute intervals, has no header row, and omits intervals without trades. Its REST OHLC endpoint is limited to the latest 720 candles. Source: https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data
- Only extract the 95 frozen Spot sample markets from the archive; do not retain the entire market universe unnecessarily. Validate pair mapping, duplicate timestamps, ordering, OHLC geometry, and archive/REST boundary overlap.
- Do not zero-fill missing no-trade intervals for executable backtests. Keep separate calendar-time and observed-trade-time representations so indicator semantics and fill availability are explicit.
- Regenerate JSON, CSV and Markdown from one payload and assert that key totals and evaluation dates match in all three outputs.


## Current status

No production change is approved. Keep main unchanged and keep Scanner 7.97 isolated. Continue on this research branch only.
