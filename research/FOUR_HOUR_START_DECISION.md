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



## Independent structural-start results — first 4h catalogue

The first independent structural study completed successfully (run 48512266401, artifact 16387041834). It tested prior-20-bar range sweeps/reclaims, range breaks, compression releases and Impulse transitions on closed 4h and 1h candles, with next-bar 4h/1h open entries, 1.5 ATR stop, 1.5R target, conservative same-bar resolution and 5/10/20 bps cost sensitivity.

The broad result is important:
- **1h candidates were negative** across the tested structural and momentum families on both venues.
- 4h range-break and Impulse-transition families were also mostly negative.
- The strongest unfiltered 4h family was a **SELL-side sweep/reclaim**: the 4h candle sweeps above the prior 20-bar high and closes back below that level, with close-location value in the lower 35% of the candle. It was +0.108R net10 / +0.068R net20 on Futures (484 family-deduplicated events) and +0.045R net10 / -0.050R net20 on Spot (589 events).
- The BUY-side mirror of this sweep/reclaim family was negative on both venues.

A candidate context combination then stood out on both venues:
1. 4h SELL sweep/reclaim of the prior 20-bar high, closing back below it;
2. daily direction also SELL (daily close below its EMA20);
3. previous 4h ATR percentile rank over the trailing 60 observations at or below 25%;
4. 4h ADX not rising over the prior three bars;
5. 4h volume ratio below 4.0 versus the preceding 20-bar median.

With next-4h-open entry, 1.5 ATR stop, 1.5R target:
- Futures: 71 trades across 41 assets, 63.4% wins, +0.587R net10 and +0.542R net20.
- Spot: 69 trades across 47 assets, 69.6% wins, +0.698R net10 and +0.657R net20.
- The time-split diagnostic and asset-cluster bootstrap intervals were positive on both venues. Futures asset-bootstrap 95% net10 interval was approximately +0.343R to +0.824R; Spot was +0.438R to +0.953R. Every one of five asset folds was positive for this selected combination.







### The three families have different pre-start states

Their 4h/1h indicator states are not interchangeable:
- **Sweep/reclaim:** in the strict candidate, 4h Impulse histogram was positive in 100% of Futures events, rising in 95.8%, SQZMOM positive in 91.5%, and 4h EMA20 slope positive in 94.4%. The 1h direction was still opposed in 80.3% of Futures events. This is a failed upside sweep during a still-bullish 4h pullback; do not require bearish 4h/1h momentum confirmation.
- **10-bar range break:** 4h EMA20 slope was negative in 95.5% of Futures events, and the 1h direction was not opposed in the sample. This is more like an established 4h downside break; 1h alignment can be a confluence for this family.
- **Compression release:** median current range was about 1.59 prior ATR on Futures, and 1h direction was rarely opposed. This is a volatility-expansion family; entry timing should be tested separately from the sweep/reversal family.

Therefore, the 1h rule must be family-specific. A universal 1h-alignment gate would remove many of the best sweep/reclaim starts.


### Composite result after merging overlapping start families

Because the three patterns often occur in the same 4h episode, I also merged same-asset, same-direction events within a seven-day horizon and kept only the earliest start event in each cluster. This is a more realistic "any of the three start types" composite than adding family counts:

- Futures: 309 unique directional episodes across 51 assets; 53.7% wins; +0.297R net10 and +0.251R net20.
- Spot: 376 unique directional episodes across 94 assets; 52.1% wins; +0.206R net10 and +0.097R net20.

The composite remains regime-sensitive:
- Futures monthly net10: July +0.200R, August -0.447R, September +0.037R, October +0.488R, November +0.642R, December +1.158R.
- Spot monthly net10: August -0.483R, September -0.349R, October +0.075R, November +0.448R, December +0.893R.

So the three families are better treated as a **single scored 4h bearish-start model with three structural evidence types**, not three independent alerts. It needs a market-regime classifier or stronger BTC-relative context to avoid the weak August/September periods.


### Three distinct 4h bearish-start families emerged

Under the same daily-aligned / ATR-rank <=25% / ADX-not-rising / volume-ratio <4 context, three different 4h structures show positive net expectancy in both venues:

| 4h start family | Futures trades / net10 / net20 | Spot trades / net10 / net20 |
|---|---:|---:|
| Failed upside sweep and reclaim (20-bar high) | 71 / +0.587R / +0.542R | 69 / +0.698R / +0.657R |
| Downside range break (10-bar low) | 110 / +0.293R / +0.244R | 119 / +0.344R / +0.284R |
| Compression-to-downside expansion | 167 / +0.298R / +0.251R | 178 / +0.168R / +0.095R |

The 20-bar downside range break was also positive but had fewer observations (49 Futures / 67 Spot). The BUY-side counterparts of these families did not show a reliable positive result in this sample.

These are three different *candidate start types*, not yet three approved engines. Their event windows can overlap, so their counts must not be added as independent trades. The entry-timing study has so far been run only after the failed-upside-sweep family; the range-break and compression-release families still need their own 5m/15m entry comparison. The strict filter also remains regime-sensitive, particularly in August/September.



### 1h-to-4h linkage result

The automated episode-linkage replay found that only 10.1%–13.6% of same-direction 1h structural episodes were followed by a same-direction 4h structural start within 24 hours (Spot BUY 10.1%, Spot SELL 12.4%, Futures BUY 13.6%, Futures SELL 13.6%). Median lead times among matched events were 4–12 hours. Most 1h episodes did not lead to a 4h event in that window.

This rejects using the 1h structural engine as a mandatory early-warning gate for the 4h start. The primary trend-start anchor should remain 4h; 1h can be shown as context or used for entry timing, but not required to agree.


### The early-start clue: momentum is still bullish at the bearish 4h reversal

A feature check on the strict 4h SELL candidate found a particularly important pattern:
- Futures: 71/71 events had a positive 4h Impulse-MACD histogram; 68/71 had a rising histogram over the prior three bars; 65/71 had positive SQZMOM (mostly light-green); and 67/71 had a positive 4h EMA20 slope.
- In those same Futures events, 57/71 still had the 1h EMA20 direction opposed to the SELL setup (still pointing up).
- Spot showed the same tendency: 66/69 positive Impulse histogram, 64/69 rising histogram, 63/69 positive SQZMOM and 63/69 positive 4h EMA20 slope.

This means the candidate is not waiting for 4h MACD/SQZMOM to turn bearish. It detects a **failed upside liquidity sweep while the 4h pullback still looks bullish**, inside a bearish daily regime. That is likely why it can identify the next bearish leg earlier. A mandatory bearish 4h Impulse, bearish 4h SQZMOM, or bearish 1h alignment would reject most of these events and likely make the scanner late. Treat these momentum readings as pre-reversal context, not hard directional gates.


## Regime stability and BTC-relative context

A month-by-month check weakens any claim of general robustness. For the strict candidate (daily aligned, ATR rank <=25%, ADX not rising, volume ratio <4):
- Futures monthly net10: July 5 trades +0.936R; August 9 -0.679R; September 8 -0.437R; October 38 +0.932R; November 10 +0.973R; December 1 +1.469R.
- Spot monthly net10: September 6 trades -0.641R; October 42 +0.806R; November 18 +0.914R; December 3 +0.570R.

The apparent positive chronological 70/30 test is concentrated in the later October–December market regime. Asset folds share this same time regime, so positive cross-sectional folds do not prove time-regime robustness. Treat this as a regime-sensitive candidate, not a validated all-weather setup.

BTC context adds useful exploratory information:
- Requiring BTC daily direction to be bearish raises the strict candidate to 41 Futures trades at +0.650R net10 and 48 Spot trades at +0.833R.
- Asset 12-hour relative weakness versus BTC (asset 4h ROC3 minus BTC 4h ROC3 below zero) leaves 26 Futures trades at +0.915R and 17 Spot trades at +1.149R net10, but sample sizes are small.
- Seven-day relative weakness versus BTC is less restrictive: 57 Futures trades at +0.528R and 54 Spot trades at +0.677R net10.

Relative weakness versus BTC should be included as a graded context feature in the next replay, not yet as a hard gate. The next test must separate market regimes and include a genuinely forward shadow period; it must not rely on the current late-period concentration.



The corrected EMA20-based BTC daily context is useful but not sufficient: adding BTC daily bearish direction to daily-aligned + low-ATR sweep events gives 61 Futures trades at +0.605R net10 and 98 Spot trades at +0.476R net10, yet August/September weaknesses remain. Adding 12-hour relative weakness versus BTC (asset 4h ROC3 minus BTC 4h ROC3 <0) to the stricter ADX/volume-filtered sample gives 26 Futures trades at +0.915R net10 and 17 Spot trades at +1.149R net10. The broader daily-aligned + low-ATR + relative-weakness variant gives 47 Futures trades at +0.708R and 41 Spot trades at +0.790R net10. These are different nested filters; neither removes every weak month. Relative strength is a graded feature, not a proven hard gate.


### Filter ablation inside the 4h SELL sweep/reclaim family

The strongest candidate is not dependent on all five conditions being hard gates. The nested sample comparison was:

| Context / filter | Futures n / net10 / net20 | Spot n / net10 / net20 |
|---|---:|---:|
| Daily direction aligned | 205 / +0.403R / +0.358R | 268 / +0.313R / +0.235R |
| Daily aligned + ATR rank <=25% | 112 / +0.535R / +0.490R | 139 / +0.351R / +0.284R |
| Above + ADX not rising | 88 / +0.471R / +0.426R | 93 / +0.563R / +0.498R |
| Above + volume ratio <4 | 71 / +0.587R / +0.542R | 69 / +0.698R / +0.657R |

The simplest cross-venue core is therefore **4h SELL sweep/reclaim + daily bearish context + low prior ATR percentile**. ADX not rising and avoiding extreme volume spikes are promising graded confluences, but their effect differs by venue; do not make them universal hard vetoes before the next frozen test.


This is the strongest candidate found so far and the first structural result that replicated directionally across Spot and Futures. It suggests that early bearish starts may be better identified by **a failed 4h upside liquidity sweep in a compressed, daily-bearish regime** than by a simple breakout or a high-ADX / MACD-cross rule. It also suggests that ADX rising and very large volume spikes should not be mandatory early-start gates.

However, these thresholds were selected after inspecting this same 100-asset sample. The time split, asset folds and bootstrap are therefore diagnostics, not an untouched final test. Do not promote the candidate yet. The BUY-side mirror is not accepted; a separate BUY model must be discovered rather than forcing symmetry.

Important count caveat: the structural report's 69,721 "deduplicated" total is a sum of per-family de-duplication, not the number of unique market episodes across different families. Per-family metrics are valid for their own comparison, but cross-family counts must not be interpreted as independent events. The reporting code will be corrected to publish unique directional episodes separately.



## Entry timing after the 4h structural start — first replay

The first lower-timeframe replay after the filtered 4h structural SELL event completed (run 48513431592, artifact 16387093047). It used only the available Futures lower-timeframe window (30 days of 5m and 90 days of 15m), so event counts are small:

- Core daily-bearish + ATR-rank <=25% variant: immediate next-5m entry, 1.5 ATR stop: 15 trades, 66.7% wins, +0.367R net10 / +0.068R net20.
- Adding ADX-not-rising: immediate next-5m entry, 1.5 ATR stop: 11 trades, 72.7% wins, +0.552R net10 / +0.286R net20.
- Adding ADX-not-rising and volume ratio <4: immediate next-5m entry, 1.5 ATR stop: 9 trades, 77.8% wins, +0.675R net10 / +0.405R net20.
- The strongest pullback-style result was a 15m EMA20 pullback followed by a 5m SQZMOM trigger: 9 trades in the ADX-not-rising variant, 7 wins, +0.694R net10 / +0.444R net20. The stricter volume variant had 8 trades, +0.606R net10 / +0.337R net20.
- A 5m SQZMOM trigger with 15m SQZMOM color agreement (stop 2 ATR) had 9 trades and +0.429R net10 / +0.192R net20 in the strict variant. The 15m Impulse agreement variant was weaker.
- SMC fresh-break/retest was absent in all nine pullback-SQZMOM trades; the nearest recorded SMC distance was beyond 2 ATR. SMC should not be mandatory for this setup.


The 5m SQZMOM trigger with **15m SQZMOM color agreement** also deserves a separate test: in the ADX-not-rising variant it produced 9 trades at a 2 ATR stop, 66.7% wins, +0.429R net10 / +0.192R net20. The pre-event pre_cross_last_sqzmom5 and pre_cross_last_sweep_reclaim5 diagnostics were even stronger, but they select the last trigger before a future-known 4h event; that is look-ahead selection and is **not a valid live entry rule**. It only suggests a possible precursor to investigate with a causal 1h/5m state machine.


This suggests the practical sequence to test is **4h structural SELL start → wait for a controlled 15m EMA20 pullback → 5m SQZMOM re-acceleration**. An immediate 5m entry is a valid baseline. The 15m Impulse filter did not show incremental value in this tiny sample; 15m SQZMOM color is worth testing separately. These are exploratory results, not approval: fewer than 15 trades per method, lower-timeframe history was only 30/90 days, and the 180-day Futures collection is still running.


## Next mandatory data acquisition

Before the next 4h entry comparison, extend lower-timeframe coverage so 4h start events and execution bars overlap across the same historical window:
- Futures: target at least 180 days of 15m and 5m, preserving exact gaps and actual timestamps. 1m is not needed for trend-start discovery; use it only for a later execution refinement window.
- Spot: use Kraken's official historical OHLCVT archive for 5m and 15m candles through 2026-09-30, then append/merge verified REST candles after that cutoff. Kraken states its archive includes 1/5/15/60/240/720/1440-minute intervals, has no header row, and omits intervals without trades. Its REST OHLC endpoint is limited to the latest 720 candles. Source: https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data
- Only extract the 95 frozen Spot sample markets from the archive; do not retain the entire market universe unnecessarily. Validate pair mapping, duplicate timestamps, ordering, OHLC geometry, and archive/REST boundary overlap.
- Do not zero-fill missing no-trade intervals for executable backtests. Keep separate calendar-time and observed-trade-time representations so indicator semantics and fill availability are explicit.
- Regenerate JSON, CSV and Markdown from one payload and assert that key totals and evaluation dates match in all three outputs.


## Current status

No production change is approved. Keep main unchanged and keep Scanner 7.97 isolated. Continue on this research branch only.

## Research-branch engine update — 2026-12-10

The shared live signal core on `research/50-asset-start-study` now receives closed 4h context plus daily direction/ADX/ER from the hourly cached daily-rank pass. A candidate is rejected when neither timeframe has a directional bias matching the candidate. It deliberately does **not** require 4h and daily to agree: the strongest bearish structural reversal candidates often occur while 4h momentum/EMA structure is still temporarily bullish inside a bearish daily regime. The 1m Impulse direction is now informational, not blocking: the signal is issued on the closed 5m bar and evaluated at the next 5m open, while 1m alignment/opposition is reported as a diagnostic.

This corrects the earlier implementation gap where `higher_context` existed as an argument but was not populated by the active engine. The exact-engine replay has been extended to load historical 4h candles and is being rerun against the frozen Futures sample.

This is still a context gate on the existing 1h start/continuation core, not yet the independent 4h structural start motor. The three 4h families remain research-only until the full lower-timeframe entry comparison, cost sensitivity, asset/time holdouts and forward shadow evaluation are complete. Production `main` and Scanner 7.97 remain unchanged.

## Latest 100-asset structural and entry replay — preliminary, 2026-12-10

The newest successful 100-asset run compared the three 4h structural families separately. These are **4h outcome-label results**, not proof of an executable entry:

| 4h start family + context | Spot: n / net10 / net20 | Futures: n / net10 / net20 |
|---|---:|---:|
| Failed upside sweep/reclaim 20 + daily aligned + ATR rank <=25% + ADX not rising + volume ratio <4 | 69 / +0.698R / +0.657R | 71 / +0.587R / +0.542R |
| Downside range break 10 + same context | 119 / +0.344R / +0.284R | 110 / +0.293R / +0.244R |
| Compression release down + same context | 178 / +0.168R / +0.095R | 167 / +0.298R / +0.251R |

The failed-upside-sweep family is the strongest structural candidate in both venues. A relative-4h-weakness-versus-BTC filter improves its label results further (Spot 41 events: +0.790R net10; Futures 47: +0.708R net10), but those are smaller, selected samples. Results are regime-sensitive: August/September were weak while October/November were much stronger. Do not treat these averages as stable expectancy.

The first lower-timeframe entry replay used only the old 30-day Futures 5m window and did not provide a usable Spot entry sample. Of 3,371 selected 4h event instances across family/context variants, 606 were inside the available Futures 5m window with a full 24h outcome; the mirrored BUY controls had no eligible overlap. Preliminary entry observations:
- Failed upside sweep + strict context: immediate next-5m entry, 1.5 ATR stop, n=9, net10 +0.675R and net20 +0.405R; 15m pullback then 5m SQZMOM, n=8, net10 +0.606R and net20 +0.337R.
- Compression release + strict context: immediate next-5m entry, 1.5 ATR stop, n=25, net10 +0.260R and net20 +0.020R; asset folds were positive, but the bootstrap interval still crossed zero.
- Downside range-break entries were negative in this short execution window; keep this family out of the first live candidate set pending longer-history retest.

The separate Impulse-cross replay was also negative for the current 1h/4h MACD-cross trigger: Futures 1h immediate 5m entry at 1.5 ATR had n=538 and net10 -0.259R; Futures 4h immediate 5m entry at 1.5 ATR had n=179 and net10 -0.228R. This supports replacing the old cross as the primary start detector rather than merely changing its timeframe.

**Data correction:** the first attempted 180-day Futures supplement used 4,500-bar request windows. The Kraken chart endpoint returned at most about 2,000 rows per request, so that artifact had skipped intervals and is invalid for research. It is explicitly rejected. The collector has been corrected to request 1,900 bars per window and now runs a mandatory audit that fails on large Futures gaps or less than 170 days of 5m/15m/1h/4h/1d coverage. Do not use the invalid 4,500-window artifact.

## One-minute gate correction — research branch, 2026-12-10

The exact-engine replay with the new 4h/daily context but the old mandatory 1m gate produced 52 signals (48.1% wins; net10 -0.127R). Its causal next-5m-open no-gate counterfactual produced 75 signals (56.0% wins; net10 +0.035R; net20 -0.330R). Within the 73 de-duplicated matured candidates, the 49 that eventually aligned within 4h averaged +0.163R net10, while the 24 that never aligned averaged -0.124R net10; mean confirmation delay was 50.4 minutes.

Interpretation: 1m alignment contains useful quality information, but making it a mandatory gate delays or suppresses early candidates and did not improve the tested engine's net10 result. The research branch therefore now issues on the closed 5m bar / next 5m open and records 1m status as `aligned`, `opposed`, or `unavailable` without blocking. The signal report also displays the 4h and daily directions. Architecture version was bumped to 4 to clear old pending-1m state. Self-tests passed; the exact-engine replay of this new behavior is pending.

The strict audit also correctly rejected a later replay attempt against the older 30d/90d supplement: Futures 5m spanned only ~30 days, 15m ~90 days, and 1h ~83 days. No replay was run on that artifact. The corrected 1,900-bar collector is the only path to a valid 180-day lower-timeframe replay.
