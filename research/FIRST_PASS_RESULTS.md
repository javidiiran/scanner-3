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


## 8. Lower-timeframe activity audit — important data qualification

The structural OHLC audit found no malformed candles or negative volume, but zero-volume bars are common in the Futures lower-timeframe data. These are no-trade/stale bars, not necessarily corrupt records; they must not be treated as evidence of active liquidity.

Median zero-volume share across the 51 Futures contracts:
- 1m: 71.5% (median active-bar share 28.5%).
- 5m: 28.5% (median active-bar share 71.5%).
- 15m: 6.6% (median active-bar share 93.4%).
- 1h: 1.9%.
- 4h: 0.0%.

The worst contracts have over 90% zero-volume 1m or 5m bars. A preliminary activity screen of 5m active share >=50% and 15m active share >=70% retains 31 of 51 Futures contracts. Adding 1m active share >=20% retains 28 of 51. These are research screens, not yet approved live thresholds.

The first exact-engine replay covered 2026-12-07 through 2026-12-09 and produced 14 signals over two matured days:
- BUY: 6 signals, 4 wins; gross average +0.667R and net average +0.297R at 10 bps.
- SELL: 8 signals, 2 wins; gross average -0.375R and net average -0.952R at 10 bps.
- Combined: 6 wins / 8 losses; gross average +0.071R; net average -0.417R at 10 bps.
- A 4-hour same-asset/same-direction de-clustering leaves 10 signals, 5 wins / 5 losses; gross average +0.250R but net average -0.259R at 10 bps.
- The SMC-only breakout control remains negative after costs: with a 24-hour same-asset/direction cooldown it has 174 events, 75 wins, 99 losses, gross average +0.078R and net average -0.574R at 10 bps.

This is too small to conclude that the production engine is invalid, but it exposes a direction asymmetry that must be investigated: the current SELL route is materially weaker than BUY in this short replay. The 1m confirmation path also needs a causal no-trade/liquidity check.

## 9. Early entry-family experiment — exploratory only

On the original 14-day 5m / 30-day 15m Futures history, an entry-family comparison was run around exact Scanner Impulse MACD crosses. Results below use a 1 ATR 5m stop and 1.5R target, 24-hour holding cap, conservative same-bar stop handling, and an exploratory liquidity subset of 31 Futures assets (5m active share >=50%, 15m active share >=70%). These figures are not out-of-sample and are not production evidence. The 31-asset subset was selected using the full available 14-day activity window, so it is a post-hoc research subset rather than a causal live liquidity gate. The updated replay script now calculates rolling activity ratios as of each entry time.

The strongest preliminary candidate was the 4h cross followed by a 5m SQZMOM trigger with 15m Impulse MACD direction aligned:
- 55 liquid-subset entries; 34 wins / 21 losses (61.8%).
- Gross average +0.545R; net average +0.344R at 5 bps, +0.142R at 10 bps, and -0.261R at 20 bps.
- Median delay from the 4h cross: 82.5 minutes.

For comparison, in the same liquid subset:
- 4h immediate entry: 69 entries, 52.2% wins, gross +0.304R, net -0.315R at 10 bps.
- 4h 5m SQZMOM alone: 70 entries, 54.3% wins, gross +0.357R, net -0.195R at 10 bps.
- 4h first EMA20 pullback then SQZMOM: 49 entries, 32.7% wins, gross -0.184R, net -0.611R at 10 bps.
- The tested 1h entry families did not show positive net expectancy at 10 bps in this short sample.

This makes the 4h + 5m SQZMOM + 15m Impulse alignment the next candidate to test, not an accepted rule. It still needs longer history, asset/time holdout, stop-distance sensitivity, and SMC order-block retest comparison.

A more specific interaction appeared when the entry records were split by daily Impulse MACD alignment. Within the 4h + 5m SQZMOM + 15m Impulse method and the causal 5m/15m liquidity screen:
- Daily-aligned subset: 20 entries, 15 wins (75.0%), gross average +0.875R, net average +0.435R at 10 bps with a 1 ATR stop.
- Daily-opposed/unaligned subset: 43 entries, 20 wins (46.5%), gross average +0.163R, net average -0.223R at 10 bps.
- With a 1.5 ATR stop, the daily-aligned subset remained positive at +0.332R net per trade at 10 bps; with a 2 ATR stop it was +0.155R.
- The 4h 5m SQZMOM trigger without 15m Impulse confirmation was weaker (24 daily-aligned entries, 66.7% wins, +0.152R net at 10 bps with a 1 ATR stop). The 15m SQZMOM color confirmation was materially worse.

This is the strongest current hypothesis: a 4h impulse start, daily Impulse direction aligned, 5m SQZMOM trigger, and 15m Impulse MACD aligned. It is still only 20 aligned entries in a 14-day lower-timeframe sample, so it is not validated. The longer frozen-sample collection and held-out entry replay are required before any threshold is considered.

## 10. Causal higher-timeframe cross validation

Using exact Scanner Impulse MACD transition markers and mature symmetric barrier labels, the cross study has 7,076 mature 1h events and 3,214 mature 4h events across Spot and Futures. A five-fold held-out-asset / latest-time-window test was used.

- 1h cross-only precision by fold: 44.9%, 45.1%, 40.0%, 49.6%, 40.6%.
- 1h daily-aligned precision by fold: 52.0%, 49.4%, 45.5%, 54.9%, 44.7%.
- 4h cross-only precision by fold: 25.5%, 36.8%, 33.5%, 32.1%, 36.7%.
- 4h daily-aligned precision by fold: 40.9%, 52.7%, 45.0%, 43.2%, 48.0%.

Daily alignment lifts total 4h cross precision in all five folds, but side-level results show much of the gain comes from excluding countertrend BUY events in the sampled bearish regime; SELL precision itself improves much less. For 1h, the gain is smaller and direction-dependent. Therefore daily context should initially be a score or asymmetric context modifier, not a hard universal gate. Bull-market and neutral-market periods still need validation.

## 11. Expanded lower-timeframe collection

To reduce the small entry sample and improve the exact-engine replay, a new collector run is using the exact same frozen 100-asset manifest and original Spot/Futures contract mappings, with Futures history extended to 1m = 7 days, 5m = 30 days, and 15m = 90 days. The collection workflow now retries transient 408/429/5xx/network failures. This run is separate from production and does not change main.


### SMC order-block entry tests

A causal SMC replay was added using the research backtest's streaming OB tracker. It tested fresh same-direction OB breaks formed after the higher-timeframe cross, followed by 5m SQZMOM; it also tested the first subsequent OB retest followed by SQZMOM.

On the same short liquid Futures subset, these mandatory SMC triggers were weaker and later:
- 4h fresh OB break + 5m SQZMOM: 44 entries, 38.6% wins, gross -0.034R, net -0.459R at 10 bps; median delay 190 minutes.
- 4h fresh OB break + 5m SQZMOM + 15m Impulse alignment: 38 entries, 39.5% wins, gross -0.013R, net -0.395R; median delay about 203 minutes.
- 4h OB retest + 5m SQZMOM: 11 entries, 27.3% wins, net -0.722R; median delay 230 minutes.
- 1h fresh OB break + 5m SQZMOM: 61 entries, 39.3% wins, net -0.463R.
- 1h OB retest + 5m SQZMOM: 9 entries, 33.3% wins, net -0.984R.

These results do not support making an OB break or retest a mandatory late entry gate. The next test treats SMC as optional confluence at the candidate entry (active same-direction zone, recent fresh break, recent retest, and distance to the zone), while keeping the 4h + daily + SQZMOM/15m-Impulse candidate independent.


## 12. New feature-discovery result: asset + BTC daily regime

The expanded feature study tested EMA20 slope normalized by ATR, MACD histogram acceleration, 3-bar ROC, relative ROC versus BTC, close location in the candle, range expansion, relative volume, active-bar share, ADX/ER, and the daily Impulse MACD direction of both the asset and BTC.

The strongest robust context feature so far is **both the asset's daily Impulse direction and BTC's daily Impulse direction matching the candidate direction**:
- 1h: full-sample precision 51.1% on 2,047 events versus 42.9% on all 7,076 cross events.
- 4h: full-sample precision 40.5% on 989 events versus 31.1% on all 3,214 cross events.
- In the five held-out asset/time folds, 1h precision was 55.7%, 54.8%, 46.3%, 57.8%, 48.2%; 4h precision was 42.4%, 56.1%, 46.3%, 44.7%, 49.5%. This beat the asset-only daily-alignment rule in every fold, although it reduces signal coverage.

The other tested features did not provide a comparable consistent improvement:
- BTC-relative 3-bar ROC by itself was weaker than the baseline.
- MACD histogram acceleration was almost always direction-aligned and added little discrimination.
- EMA slope, 3-bar ROC, close-location, and range expansion had small or inconsistent lifts.
- ADX-rising + ER reduced coverage substantially and did not outperform the dual-daily-context rule in the held-out folds.

Current research implication: use asset daily + BTC daily alignment as a context score or a selective high-confidence route, not yet as a universal hard gate. The sample is still dominated by one recent market regime; the next validation must include more history and separate BUY/SELL and Spot/Futures results.


## 13. Stop-distance sensitivity and SMC confluence

For the 4h cross + asset-daily alignment + 5m SQZMOM + 15m Impulse direction method, the same 20 liquid-subset entries were replayed with different stop distances (target remains 1.5R):
- 1.0 ATR stop: 15/20 wins (75.0%); net +0.435R/trade at 10 bps, approximately flat at 20 bps.
- 1.5 ATR stop: 13/20 wins (65.0%); net +0.332R at 10 bps and +0.039R at 20 bps.
- 2.0 ATR stop: 11/20 wins (55.0%); net +0.155R at 10 bps and -0.065R at 20 bps.

The 1.5 ATR stop is currently the most robust of these three under the harsher 20 bps cost assumption. It is not yet a final stop rule.

Adding BTC daily alignment to this entry family retained 19 entries and was slightly weaker than asset-daily alignment alone (1 ATR net +0.381R at 10 bps; 1.5 ATR +0.272R; 2 ATR +0.085R). The BTC daily context clearly improves the cross-event filter overall, but it does not automatically improve every later entry family. Keep these decisions separate.

A zero-delay 4h immediate-entry alternative, restricted to both asset and BTC daily alignment, produced 20 entries, 13 wins, and net +0.325R at 10 bps with a 2 ATR stop (+0.025R at 20 bps). This is a second early-entry hypothesis to compare with the 65-minute SQZMOM/15m-Impulse route.

SMC confluence at the candidate entry was also measured:
- The best 4h SQZMOM/15m-Impulse route had no same-direction active OB-zone matches in this small sample.
- A recent same-direction fresh OB break subset had 6 entries, 4 wins, and +0.108R net at 10 bps, below the full daily-aligned candidate's +0.435R.
- The recent OB-retest subset had only one entry and it lost.
- The zero-delay immediate route had two active-zone matches and both won, but two observations are not evidence.

Current implication: do not require a new SMC break/retest before entry. Test SMC as optional score/stop-location context; preserve the earlier SQZMOM/Impulse entry route. All these entry findings remain preliminary because they are based on only 14 days of 5m Futures history and a small set of daily-aligned entries.


## 14. Spot lower-timeframe supplement

A separate Kraken Spot REST supplement succeeded for the same frozen 100-asset sample:
- 95 Spot pairs were available; 5 sample assets had no frozen Spot pair.
- 190 series were collected (5m and 15m), approximately 721 candles per series. This provides about 2.5 days of 5m and 7.5 days of 15m history, not a long-term Spot entry history.
- No API failures occurred in this supplement.
- Median zero-volume share was 33.1% on 5m and 7.9% on 15m. Some pairs were almost entirely inactive (for example OUSD), so the Spot entry replay must apply the same as-of activity checks and report eligible coverage separately.

The entry replay workflow merges this Spot supplement with the frozen Futures/Spot research artifact. The first merged replay exposed a schema mismatch: the Spot supplement wrote its timestamp under "time", while the replay loader initially expected "timestamp_ms"; therefore that run did not actually load Spot lower-timeframe candles. The loader has now been corrected to accept both columns, and the Spot/Futures-separated entry replay must be rerun before any Spot entry conclusion is drawn. The official long-history Spot OHLCVT archive remains a separate future data option; it has not been downloaded.


## 15. Spot/Futures entry replay after timestamp fix

The merged replay was rerun after fixing the Spot timestamp parser. It now confirms that the Spot 5m/15m supplement is actually loaded:
- Spot lower-timeframe coverage: 95 assets; 1h cross events with a complete 24h 5m outcome window: 99; 4h events with a complete 24h outcome window: only 8.
- Futures on the initial lower-timeframe artifact: 390 1h and 113 4h events had a complete 24h outcome window.

Spot entry results are not strong enough to support a rule:
- Spot 1h entry families were negative after 10 bps costs (for example, immediate entry: 61 trades, 32.8% wins, -0.651R net average).
- Spot 4h has only 8 mature events. The best isolated result was 5 trades for the 15m-color variant (3 wins, +0.076R net at 10 bps), but its daily-aligned subset had only 2 trades and was negative. This is not meaningful evidence.
- SMC retest results with one trade are ignored.

This confirms the Spot supplement works technically, but 2.5 days of 5m history is far too short for a robust Spot entry study. The Spot long-history archive or a longer rolling collection is needed. The 4h Futures candidate remains the only promising entry hypothesis in the current small sample, and it still requires the extended Futures replay and independent validation.


**Daily-context timing caveat:** the preliminary 4h entry subset figures above used the asset/BTC daily context attached to the higher-timeframe cross event. A later correction moved the context check to the actual 5m entry timestamp to avoid any possible daily-close lookahead. Its first replay unexpectedly returned zero aligned entries, so I added explicit daily-series/index diagnostics and am rerunning it. Until that is resolved, the earlier daily-aligned entry figures are provisional cross-time-context results, not final entry-time-aligned performance.


## 16. Venue-separated trend-start validation

The same cross-event rules were evaluated separately on Spot and Futures, with five held-out asset/time folds per venue. Requiring both the asset's daily Impulse direction and BTC's daily Impulse direction to match the candidate direction improved precision over the unfiltered 1h/4h cross baseline in every fold:

| Venue / timeframe | Baseline precision | Dual-daily precision | Dual-daily OOS fold precision |
|---|---:|---:|---|
| Spot 1h | 41.5% | 49.8% | 48.4%, 50.0%, 46.9%, 52.5%, 42.9% |
| Spot 4h | 30.5% | 39.4% | 50.0%, 47.7%, 60.5%, 54.5%, 50.0% |
| Futures 1h | 43.3% | 51.6% | 51.6%, 51.3%, 48.8%, 56.6%, 58.3% |
| Futures 4h | 31.8% | 42.3% | 46.8%, 51.2%, 50.0%, 51.1%, 44.4% |

This is the most consistent trend-start filter found so far. It is a context/quality filter, not an entry trigger: it reduces event coverage, and the entry replay shows that a correctly classified trend can still have a poor entry if the timing rule is late. The result should be tested again on the extended collection before promotion.

## 17. Entry results with daily context evaluated at the actual entry timestamp

The daily context was corrected to be computed as of the actual 5m entry time, not copied from the later 1h/4h cross event. The corrected replay also includes BUY/SELL breakdowns.

- The 4h Futures SQZMOM 5m + 15m Impulse route with asset-daily alignment produced 20 liquid entries: 19 SELL and only 1 BUY. With a 1.5 ATR stop, the combined subset was +0.332R net per trade at 10 bps and +0.039R at 20 bps; the 19 SELL entries averaged +0.272R at 10 bps. This is a promising SELL-only hypothesis, not evidence for a symmetric BUY/SELL rule.
- At a 1 ATR stop, the same subset was +0.435R at 10 bps but approximately flat at 20 bps. The 1.5 ATR stop is more robust to the harsher cost assumption in this sample.
- Adding BTC daily alignment left 19 entries, all SELL, and slightly reduced the 1.5 ATR result to +0.272R at 10 bps and -0.035R at 20 bps. BTC daily alignment helps cross classification, but it does not necessarily improve the later entry.
- The zero-delay 4h immediate route with asset+BTC daily alignment produced 20 SELL entries; at a 2 ATR stop it was +0.325R net at 10 bps and +0.025R at 20 bps. This remains a small, regime-specific sample.
- The 1h post-cross entry families remained negative after costs. The best 1h early candidate was the last pre-cross 5m SQZMOM signal within the preceding hour, restricted to asset-daily alignment: 87 entries (14 BUY, 73 SELL), +0.137R at 10 bps with a 1 ATR stop, but -0.249R at 20 bps. With a 1.5 ATR stop it fell to +0.065R at 10 bps and -0.193R at 20 bps. This is not robust enough to accept.
- Spot entry results remain too short and too small to support a rule: only 99 Spot 1h and 8 Spot 4h events had complete 24h outcomes.

**Current decision:** keep the dual-daily context as the best cross-event quality filter; do not promote the current 1h entry logic; retain the 4h Futures SELL route only as a candidate for extended-history replication. BUY requires separate research rather than assuming symmetry.

## 18. Initial data quality audit

The merged initial research artifact plus Spot entry supplement passed the strict audit:
- 100 frozen assets.
- 781 candle series audited across Spot/Futures and available timeframes.
- Zero critical issues: no duplicate timestamps, invalid OHLC, negative volume, non-finite required fields, missing files, or coverage row-count mismatches.
- No irregular timestamp gaps were found in the audited series.
- Futures 1m data in this initial artifact is only 3 days (4,320 bars per contract), and Futures 5m is 14 days (4,032 bars per contract); the extended collection is still required for the longer replay.


## 19. Extended-history entry replay — short-sample 4h edge did not survive

The extended artifact (180d higher-timeframe history, 90d 15m, 30d 5m, 7d 1m) was merged with the Spot 5m/15m supplement and replayed. The audit covered 781 series for the same 100 assets and found zero critical issues or irregular timestamp gaps.

The expanded mature cross catalogue contains 10,308 events:
- Spot: 1,494 mature 1h and 1,734 mature 4h events.
- Futures: 5,589 mature 1h and 1,491 mature 4h events.

The asset+BTC daily context remains the strongest trend-start quality filter in all five held-out folds for both venues and both timeframes. However, **the entry results are materially weaker on extended history**:

- The earlier 14-day 4h Futures SQZMOM/15m-Impulse result (+0.332R at 10 bps on 20 daily-aligned entries) did not replicate. On the extended 30-day 5m sample, the 4h post-cross SQZMOM/15m-Impulse route had 140 liquid entries and -0.208R net average at 10 bps with a 1.5 ATR stop. The apparent early SELL edge was regime-specific and is rejected as a general rule.
- The best 1h Futures early candidate was the first pre-cross 5m SQZMOM trigger within the preceding hour. With a 2 ATR stop it produced 372 entries, 53.8% wins, +0.111R at 10 bps, but -0.121R at 20 bps. BUY averaged +0.230R at 10 bps while SELL was approximately flat; the five asset/time folds were mixed and direction-specific results were unstable.
- Adding 15m Impulse alignment to that 1h pre-cross candidate produced 353 entries and +0.093R at 10 bps but -0.138R at 20 bps; held-out folds and BUY/SELL splits were inconsistent.
- The 4h pre-cross first SQZMOM + 15m Impulse candidate produced 128 entries and +0.087R at 10 bps but -0.134R at 20 bps. Its held-out folds were highly variable; no robust BUY or SELL edge survived.
- The 4h SMC fresh-break route was also weak after costs and unstable across folds.
- Spot entry statistics remain too short for a meaningful conclusion: the latest Spot 5m supplement covers only about 2.5 days, yielding 99 mature 1h and 8 mature 4h entry events.

**Decision:** none of the tested entry methods is ready for production. The short-sample 4h result is explicitly withdrawn. The research has validated a useful trend-start classification filter, but not yet a reliable point-of-entry rule. Continue with new causal entry families and a genuinely untouched validation window; do not lower standards or promote a negative/near-zero expectancy method just to complete the scanner.


## 20. Exact current unified engine — six-day Futures replay

The exact current production engine_one was replayed over six matured days on all 51 Futures contracts in the frozen sample (85 signals total). It does not include a new 4h engine; this is a measurement of the current 1h start/continuation logic.

- 85 signals: 40 wins, 45 losses; 47.1% win rate.
- Gross average: +0.1765R. Net average: +0.0229R at 5 bps, **-0.1307R at 10 bps**, and -0.4379R at 20 bps.
- BUY: 39 signals, 48.7% wins, -0.1235R net at 10 bps.
- SELL: 46 signals, 45.7% wins, -0.1368R net at 10 bps.
- Neither direction has a cost-adjusted edge in this replay.

### One-minute confirmation gate diagnostic

The engine produced 457 raw one_minute_pending evaluations. After deduplication and maturity checks:
- 117 distinct pending candidates were evaluable.
- 74 (63.2%) later passed the 1m direction gate within four hours; average confirmation delay was 46.35 minutes.
- All 117 were pending because the 1m Impulse direction disagreed with the higher-timeframe candidate; none were pending due to missing or stale 1m data.
- Counterfactual next-5m-open entries for all pending candidates: 53.8% wins, +0.346R gross average, -0.0066R net at 10 bps, -0.359R at 20 bps.
- The 74 eventually confirmed candidates averaged +0.0139R net at 10 bps and -0.290R at 20 bps. The 43 not confirmed within four hours averaged -0.0418R net at 10 bps.

**Interpretation:** the 1m gate delays candidates by roughly 46 minutes on average, but its eventual confirmation does not create a meaningful cost-adjusted edge in this sample. The problem is not simply stale 1m data; the underlying entry candidates themselves are weak. The gate should be evaluated as an optional timing refinement, not assumed to be the missing source of profitability.

The engine rejection counters are raw per-bar evaluations, not unique candidate counts. The largest were continuation-hourly-range (38,084), continuation-hourly-trend-weak (13,494), continuation-hourly-exhaustion (11,852), and continuation-pullback-not-at-SMC-zone (19,521). These counts identify where the current continuation path spends most of its time rejecting bars; they are not independent counts of unique market setups.

**Decision:** the current unified engine is not ready for production. It still lacks the independent 4h start route requested for Scanner 3, and its current 1h signals are negative after 10 bps costs. Continue research; do not loosen filters merely to increase signal count.


## 21. Causal entry-time feature filters — first screening

The next experiment measured features only from candles closed by the candidate entry timestamp: 5m/15m relative volume, directional close location, body/range normalized by ATR, 5m EMA20 slope, Impulse MACD histogram acceleration, 5m/15m Impulse direction, and 5m BTC-relative ROC.

A few filters improved the 10 bps full-sample result, but none survived the 20 bps cost stress:
- 1h Futures pre-cross first SQZMOM + 15m relative volume ≥1.2: 103 entries, 55.3% wins, +0.089R at 10 bps, -0.205R at 20 bps.
- 1h Futures pre-cross first SQZMOM + 5m range expansion ≥1.2 ATR: 197 entries, 54.8% wins, +0.081R at 10 bps, -0.209R at 20 bps.
- 4h Futures SMC fresh-break + 5m Impulse alignment: 45 entries, 55.6% wins, +0.128R at 10 bps, -0.134R at 20 bps.
- 4h Futures pre-cross SQZMOM/15m Impulse + BTC-relative ROC alignment: 88 entries, 52.3% wins, +0.017R at 10 bps, -0.272R at 20 bps.

These are screening results, not accepted strategies. The filters were selected after looking at the same sample, and the most promising subsets are now being checked with held-out asset/time folds. No production rule is selected from this screen.


## 22. Entry-feature held-out diagnostics

The promising feature subsets were checked on held-out asset/time combinations. The result is not sufficient for acceptance:

- 1h pre-cross SQZMOM + 15m volume ratio ≥1.2: the five test folds contained only 15 entries total (8, 4, 2, 1, 0). Net expectancy varied sharply and was negative in the larger second fold.
- 1h pre-cross SQZMOM + 5m range expansion ≥1.2 ATR: 31 test entries across folds (15, 6, 6, 2, 2); net results were mixed, with no stable positive cost-adjusted pattern.
- 1h pre-cross SQZMOM/15m Impulse + range expansion: similarly small and mixed held-out folds.
- The two 4h feature subsets had only 10 and 10 held-out entries respectively, too few to support a conclusion.

These filters were selected after screening the same dataset, so the folds are diagnostic, not a fully untouched final test. No feature filter currently demonstrates enough sample size, stability across folds, and resilience at 20 bps costs. The next iteration must discover a genuinely different causal entry structure, not keep tuning thresholds on these same candidates.
